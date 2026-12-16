import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import threading
import time

import pytest

from backend import live_capture as capture
from backend import live_remux
from backend.live import LiveRooms, Room, in_window
from backend.live_capture import ffmpeg
from backend.live_sources import Broadcast, room_url
from backend.media_validation import validate_video
from backend.tasks import TaskManager


ROOM='https://live.douyin.com/700001'
PROFILE='https://www.douyin.com/user/test-account'

def manager(root):
    return TaskManager(None,persist_path=str(root/'data/history.json'),
                       dest_root=str(root/'downloads'),data_dir=str(root/'data'))

async def wait_until(f,seconds=12):
    until=time.monotonic()+seconds
    while time.monotonic()<until and not f(): await asyncio.sleep(.05)
    assert f()

def test_room_inputs():
    for raw,platform in [(ROOM,'douyin'),(PROFILE,'douyin'),('https://v.douyin.com/x-y/','douyin'),
                         ('https://live.bilibili.com/23456','bilibili'),
                         ('https://live.kuaishou.com/u/user','kuaishou'),('https://www.huya.com/abc','huya'),
                         ('https://www.douyu.com/123','douyu'),('https://www.tiktok.com/@example/live','tiktok'),
                         ('https://xhslink.com/abc','xhs')]:
        assert room_url(raw+'?from=demo')==(platform,raw)
    for raw in ['http://localhost:9000/live','file:///C:/admin','https://live.douyin.com.invalid/123',
                'https://www.douyin.com/video/123',PROFILE+'?modal_id=1','https://x@live.douyin.com/123']:
        with pytest.raises(ValueError): room_url(raw)
    assert in_window('21:00','03:00','01:00') and not in_window('21:00','03:00','04:00')

@pytest.mark.asyncio
async def test_watch_resume_dedupe_and_pause(tmp_path):
    async def offline(r): return Broadcast('离线样本')
    tm=manager(tmp_path)
    a=LiveRooms(tm,tmp_path/'data',offline)
    a.add(ROOM+'\n'+PROFILE+'\n'+ROOM+'?tracking=a',quality='HD')
    assert len(a.rooms)==2
    await wait_until(lambda:all(r.state=='waiting' for r in a.rooms.values()))
    first,second=a.rooms
    a.command(first,'stop')
    a.command(second,'quality','UHD')
    await a.close()
    b=LiveRooms(tm,tmp_path/'data',offline)
    b.load()
    await wait_until(lambda:b.rooms[second].state=='waiting')
    assert b.rooms[first].state=='paused' and b.rooms[second].quality=='UHD'
    b.command(first,'remove')
    assert len(b.rooms)==1 and not tm.list_tasks()
    await b.close()

@pytest.fixture
def feed(tmp_path):
    path=tmp_path/'sample.ts'
    subprocess.run([ffmpeg(),'-hide_banner','-loglevel','error','-f','lavfi','-i','testsrc2=size=320x240:rate=25',
                    '-f','lavfi','-i','sine=frequency=440','-t','3','-c:v','libx264','-preset','ultrafast',
                    '-g','25','-c:a','aac','-f','mpegts',str(path)],check=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    flv=tmp_path/'sample.flv'
    subprocess.run([ffmpeg(),'-loglevel','error','-i',str(path),'-c','copy',str(flv)],
                   check=True,creationflags=capture.NO_WINDOW)
    content=path.read_bytes()
    class Stream(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            self.send_response(200)
            is_flv=self.path.startswith('/sample.flv')
            self.send_header('Content-Type','video/x-flv' if is_flv else 'video/mp2t')
            self.end_headers()
            try:
                for _ in range(20 if self.path.startswith('/long') else 1):
                    self.wfile.write(flv.read_bytes() if is_flv else content)
                    self.wfile.flush()
                    time.sleep(.4)
            except OSError: pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Stream)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try: yield 'http://127.0.0.1:'+str(server.server_port)
    finally:
        server.shutdown();server.server_close();thread.join(2)

@pytest.mark.asyncio
@pytest.mark.parametrize('stop',[False,True])
async def test_real_ffmpeg_archive(tmp_path,feed,stop):
    tm=manager(tmp_path)
    async def probe(r):
        return Broadcast('测试主播','节目',feed+('/long' if stop else '/short')+'.ts?token=private',sec_uid='test-account')
    a=LiveRooms(tm,tmp_path/'data',probe)
    a.add(PROFILE,auto=stop)
    r,=a.rooms.values()
    if stop:
        await wait_until(lambda:r.size>0 or r.state=='error')
        assert r.state=='recording',r.note
        a.command(r.id,'stop')
    await wait_until(lambda:r.state in ('completed','error'))
    assert r.state=='completed',r.note
    t,=tm.list_tasks()
    assert t.id==r.last and t.source_kind=='live' and t.status=='done' and t.size>0
    assert Path(t.file).parent.name=='测试主播（抖音）' and validate_video(t.file)=='.mp4'
    assert not any('private' in file.read_text('utf-8') for file in (tmp_path/'data').glob('*.json'))
    assert t.url==PROFILE and t.author_sec_uid=='test-account'
    await a.close()
    assert manager(tmp_path).get(t.id).status=='done'

def test_probe_changes_only_frame_rate_for_flv(tmp_path):
    room=Room(ROOM,'douyin','测试')
    dest=tmp_path/'capture.ts'
    flv=capture._pull_command(room,'https://example.org/live.FLV?key=abc',dest)
    hls=capture._pull_command(room,'https://example.org/live.m3u8?source=.flv',dest)
    assert '-fpsprobesize' not in hls
    assert flv.index('-fpsprobesize') < flv.index('-i')
    assert flv[flv.index('-fpsprobesize')+1]=='4'
    for key in ('-analyzeduration','-probesize','-rw_timeout','-c:v','-c:a'):
        assert flv[flv.index(key)+1]==hls[hls.index(key)+1]
    assert '0:a:0?' in flv

def test_record_flv_preserves_both_tracks(tmp_path,feed):
    room=Room(ROOM,'douyin','测试',state='starting',started=time.time())
    tm=manager(tmp_path)
    tid,dropped=capture.record(room,Broadcast('测试','节目',feed+'/sample.flv?sig=ignored'),room.stop,tm)
    assert not dropped
    saved=Path(tm.get(tid).file)
    assert validate_video(saved)=='.mp4'
    subprocess.run([ffmpeg(),'-v','error','-xerror','-i',str(saved),'-map','0:v:0','-map','0:a:0','-f','null','-'],
                   check=True,timeout=15,creationflags=capture.NO_WINDOW)

def test_index_budget_for_long_recordings():
    big=1<<30
    assert capture._index_space(1<<20,3600)==0
    assert capture._index_space(big,0)==0
    assert 1<<20 < capture._index_space(big,600) < 2<<20
    assert capture._index_space(big,86400)==32<<20

def test_front_index_and_short_reservation_retry(tmp_path,feed):
    source=tmp_path/'sample.ts'
    original=source.read_bytes()
    for budget in (65536,128):
        target=tmp_path/f'clip-{budget}.mp4'
        capture._remux(source,target,budget)
        assert validate_video(target)=='.mp4'
        data=target.read_bytes()
        assert data.index(b'moov') < data.index(b'mdat')
        if budget==65536: assert data.index(b'mdat')>=budget
        assert source.read_bytes()==original

def test_remux_does_not_retry_unrelated_errors(tmp_path,monkeypatch):
    commands=[]
    def fail(cmd,**kw):
        commands.append(cmd)
        kw['stderr'].write(b'No space left on device')
        raise subprocess.CalledProcessError(1,cmd)
    monkeypatch.setattr(capture.subprocess,'run',fail)
    source=tmp_path/'input.ts'
    source.write_bytes(b'original')
    with pytest.raises(subprocess.CalledProcessError):
        capture._remux(source,tmp_path/'out.mp4',65536)
    assert len(commands)==1 and source.read_bytes()==b'original'


@pytest.mark.parametrize('case',['normal','low_space','index_full','no_slot','short'])
def test_record_prepares_long_clips_and_keeps_ts_until_commit(tmp_path,feed,monkeypatch,case):
    sample=(tmp_path/'sample.ts').read_bytes()
    tm=manager(tmp_path)
    room=Room(ROOM,'douyin','测试',state='starting',started=time.time())
    calls=[]
    original,archive=capture._remux,tm.archive_live
    monkeypatch.setattr(live_remux,'START_BYTES',len(sample)+1 if case=='short' else 1)
    monkeypatch.setattr(live_remux,'INDEX_BYTES',128 if case=='index_full' else 65536)
    slots=threading.BoundedSemaphore(1)
    if case=='no_slot': slots.acquire()
    monkeypatch.setattr(live_remux,'_SLOTS',slots)

    def pull(room,url,path,stop,mux):
        middle=len(sample)//2
        with path.open('wb') as stream:
            stream.write(sample[:middle])
            stream.flush()
            mux.observe(ffmpeg(),middle,4*1024**3)
            if case=='low_space': mux.observe(ffmpeg(),middle,64*1024**2)
            stream.write(sample[middle:])
        room.size=len(sample)
        return 0

    def fallback(*args):
        calls.append(True)
        return original(*args)

    def commit(file,meta):
        assert (room.staging/'video0.ts').read_bytes()==sample
        assert validate_video(file)=='.mp4'
        return archive(file,meta)

    monkeypatch.setattr(capture,'_pull',pull)
    monkeypatch.setattr(capture,'_remux',fallback)
    monkeypatch.setattr(tm,'archive_live',commit)
    tid,dropped=capture.record(room,Broadcast('测试','节目',feed+'/short.ts'),room.stop,tm)
    assert not dropped and validate_video(tm.get(tid).file)=='.mp4'
    assert room.staging is None and not list(tm._library.work.glob('live-*'))
    assert len(calls)==(0 if case=='normal' else 1)
    if case=='no_slot': slots.release()
    assert slots.acquire(blocking=False)
    slots.release()


def test_early_remux_rejects_incomplete_copy_and_does_not_touch_ts(tmp_path,feed,monkeypatch):
    source=tmp_path/'sample.ts'
    data=source.read_bytes()
    monkeypatch.setattr(live_remux,'START_BYTES',1)
    monkeypatch.setattr(live_remux,'INDEX_BYTES',65536)
    mux=live_remux.LiveRemux(source)
    mux.observe(ffmpeg(),len(data),4*1024**3)
    assert mux.close(len(data)+188) is None
    assert not mux.output.exists() and source.read_bytes()==data


def test_live_abort_keeps_source_and_closes_early_mux(tmp_path,feed,monkeypatch):
    room=Room(ROOM,'douyin','测试',state='starting',started=time.time())
    data=(tmp_path/'sample.ts').read_bytes()
    monkeypatch.setattr(live_remux,'START_BYTES',1)
    def fail(room,url,path,stop,mux):
        path.write_bytes(data)
        mux.observe(ffmpeg(),len(data),4*1024**3)
        raise capture.CaptureError('test interruption')
    monkeypatch.setattr(capture,'_pull',fail)
    with pytest.raises(capture.CaptureError,match='test interruption'):
        capture.record(room,Broadcast('测试','节目',feed+'/long.ts'),room.stop,manager(tmp_path))
    assert (room.staging/'video0.ts').read_bytes()==data
    assert not list(room.staging.glob('*.mp4'))


def test_early_mux_launch_failure_leaves_slot_available(tmp_path,monkeypatch):
    source=tmp_path/'recording.ts'
    source.write_bytes(b'original')
    slots=threading.BoundedSemaphore(1)
    monkeypatch.setattr(live_remux,'_SLOTS',slots)
    mux=live_remux.LiveRemux(source)
    mux.observe(str(tmp_path/'missing-tool.exe'),live_remux.START_BYTES,4*1024**3)
    assert mux.close(8) is None and source.read_bytes()==b'original'
    assert slots.acquire(blocking=False)
    slots.release()
