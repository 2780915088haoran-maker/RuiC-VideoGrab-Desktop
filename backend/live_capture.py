"""Record to an exclusive TS staging file, then remux and validate before publishing."""
import contextlib
from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
import uuid

from .live_vendor.streamcap.video.ts import TSCommandBuilder
from .engine import DownloadError
from .live_remux import LiveRemux
from .media_validation import validate_tracks, validate_video
from .removal_journal import plain_under

NO_WINDOW = getattr(subprocess,'CREATE_NO_WINDOW',0)

class CaptureError(Exception):
    pass

def ffmpeg():
    name = 'ffmpeg.exe' if os.name=='nt' else 'ffmpeg'
    root = os.environ.get('VIDEOGRAB_FFMPEG')
    tool = str(Path(root)/name) if root else shutil.which(name)
    if not tool or not Path(tool).is_file():
        raise CaptureError('缺少 FFmpeg，无法录制')
    return tool

def _finish(proc):
    if proc.poll() is None:
        with contextlib.suppress(OSError,ValueError):
            proc.stdin.write(b'q\n')
            proc.stdin.flush()
        try:
            proc.wait(4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    proc.stdin.close()

def _pull_command(room, url, dest):
    args=TSCommandBuilder(record_url=url, platform_key=room.platform,
                          full_path=str(dest), is_overseas=room.platform=='tiktok').build_command()
    args[0]=ffmpeg()
    options=['-nostats','-stats_period','1']
    # FLV carries timestamps. Shorten only the frame-rate estimate, leaving
    # the full byte/time budget for codec headers and delayed audio.
    if urlsplit(url).path.lower().endswith('.flv'):
        options+=['-fpsprobesize','4']
    args[1:1]=options
    return args

def _pull(room, url, dest, stop, mux):
    args=_pull_command(room,url,dest)
    proc=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                          creationflags=NO_WINDOW)
    last=time.monotonic()
    check_space=last+.4
    room.size=0
    try:
        while proc.poll() is None:
            connecting=not room.size and time.monotonic()-last<3
            if stop.wait(.08 if connecting else .4):
                break
            now=time.monotonic()
            size=_size(dest)
            if size!=room.size:
                room.size=size
                if size and room.state=='starting' and not stop.is_set():
                    room.state='recording'
                last=now
            if now-last>45:
                break
            if now>=check_space:
                check_space=now+.4
                free=shutil.disk_usage(dest.parent).free
                mux.observe(args[0],size,free)
                # The optional writer may just have released its staging file.
                if free < 128*1024*1024 and shutil.disk_usage(dest.parent).free < 128*1024*1024:
                    raise CaptureError('磁盘空间不足，已停止录制，临时文件已保留')
    finally:
        _finish(proc)
    room.size=_size(dest)
    return proc.returncode

def _size(dest):
    try:
        return dest.stat().st_size
    except FileNotFoundError:
        return 0

def _index_space(size, elapsed):
    # Keep small clips compact. Allow 2 KiB/s for typical 60 fps + AAC
    # sample tables, with a fixed ceiling for very long recordings.
    if size < 64*1024*1024 or elapsed<=0:
        return 0
    return min(32*1024*1024, 65536 + int(elapsed*2048))

def _remux(ts, target, reserve):
    cmd=[ffmpeg(),'-n','-loglevel','error','-protocol_whitelist','file,pipe','-i',str(ts),
         '-map','0:v:0','-map','0:a:0?','-c','copy']
    opts=dict(stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,timeout=600,check=True,creationflags=NO_WINDOW)
    if reserve:
        # Write the index at the front without shifting the whole payload.
        # Never retry disk/codec errors or overwrite an unrelated file.
        with tempfile.TemporaryFile(dir=ts.parent) as log:
            try:
                subprocess.run([*cmd,'-moov_size',str(reserve),str(target)],stderr=log,**opts)
                return
            except subprocess.CalledProcessError:
                log.seek(max(0,log.tell()-4096))
                if b'reserved_moov_size is too small' not in log.read():
                    raise
        target.unlink(missing_ok=True)
    subprocess.run([*cmd,'-movflags','+faststart',str(target)],stderr=subprocess.DEVNULL,**opts)

def record(room, stream, stop, manager):
    work=manager._library.work
    session=uuid.uuid4().hex[:12]
    folder=work/('live-'+session)
    if not plain_under(folder,work):
        raise CaptureError('录制目录不可用，请检查下载设置')
    folder.mkdir(parents=True,exist_ok=False)
    room.staging=folder
    target=folder/'output.mp4'
    ts=None
    try:
        if shutil.disk_usage(folder).free < 128*1024*1024:
            raise CaptureError('磁盘空间不足，请清理后继续')
        for n,url in enumerate((stream.url,stream.fallback)):
            if not url or stop.is_set():
                break
            ts=folder/('video'+str(n)+'.ts')
            with contextlib.closing(LiveRemux(ts)) as mux:
                code=_pull(room,url,ts,stop,mux)
                if room.size:
                    room.state='saving'
                    ready=mux.close(room.size)
                    break
            ts.unlink(missing_ok=True)
        if not ts or not room.size:
            if stop.is_set(): return '',False
            raise CaptureError('未收到可用视频，检查直播状态或切换画质')
        # A failed remux must not destroy a valid recording.
        try:
            if ready is None:
                _remux(ts,target,_index_space(room.size,time.time()-room.started))
                validate_video(target)
                ready=target
        except (subprocess.SubprocessError, DownloadError, ValueError, OSError) as exc:
            try:
                validate_tracks(ts)
            except Exception:
                raise CaptureError('录制内容未通过校验，临时文件已保留') from exc
            ready=ts
            target.unlink(missing_ok=True)
        date=datetime.fromtimestamp(room.started).strftime('%H时%M分%S秒')
        metadata=dict(url=room.url, platform=room.platform, author=stream.author or room.name,
                      title='直播 '+date+' · '+(stream.title or room.name),
                      media_id='live_'+session, published_at=room.started,
                      author_id=stream.author_id or None, author_sec_uid=stream.sec_uid or None)
        row=manager.archive_live(ready, metadata)
        if ready!=ts:
            with contextlib.suppress(OSError): ts.unlink(missing_ok=True)
        room.staging=None
        return row,bool(code and not stop.is_set())
    finally:
        with contextlib.suppress(OSError):
            folder.rmdir()
            room.staging=None
