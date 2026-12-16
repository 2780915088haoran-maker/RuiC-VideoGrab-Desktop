"""Per-room scheduling for the local Windows app. Monitoring runs only while the app is open."""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import json
from pathlib import Path
import re
import threading
import time
import uuid

from .douyin_session import _atomic_json
from .live_sources import QUALITY, room_url, resolve_room, RoomLookupError
from .live_capture import CaptureError, record
from .platforms import extract_urls

ACTIVE = ('starting','recording','saving','stopping')
WINDOW = re.compile(r'(?:[01]\d|2[0-3]):[0-5]\d')

def in_window(start, end, now):
    if not start: return True
    if start<end: return start<=now<end
    return now>=start or now<end

@dataclass
class Room:
    url: str
    platform: str
    name: str
    id: str = field(default_factory=lambda:uuid.uuid4().hex[:12])
    quality: str = 'OD'
    auto: bool = False
    start: str = ''
    end: str = ''
    state: str = 'paused'
    note: str = ''
    title: str = ''
    size: int = 0
    started: float = 0
    checked: float = 0
    last: str = ''
    web_rid: str = ''  # Validated profile cache, never persisted.
    staging: Path | None = None
    stop: threading.Event = field(default_factory=threading.Event)
    worker: asyncio.Task | None = None

    def settings(self):
        return {k:getattr(self,k) for k in ('id','url','name','quality','auto','start','end','last')}

    def view(self):
        return dict(self.settings(),platform=self.platform, state=self.state,note=self.note,
                    size=self.size,started=self.started,title=self.title,checked=self.checked,
                    temporary=bool(self.staging and self.staging.is_dir()))

class LiveRooms:
    def __init__(self, manager, data, resolver=None, recorder=record):
        self.manager=manager
        self.path=Path(data)/'live-rooms.json'
        self.resolve=resolver or partial(resolve_room, data_dir=self.path.parent)
        self.record=recorder
        self.rooms={}
        self.closing=False
        self.notice=''
        self.probes=asyncio.Semaphore(4)

    def load(self):
        self.closing=False
        try:
            records=json.loads(self.path.read_text('utf-8'))
            restored={}
            for row in records:
                platform,url=room_url(row['url'])
                if (url!=row['url'] or not re.fullmatch('[0-9a-f]{12}',row['id'])
                        or row['quality'] not in QUALITY or type(row['auto']) is not bool
                        or not isinstance(row['name'],str) or row['id'] in restored):
                    raise ValueError()
                self._window(row.get('start',''),row.get('end',''))
                room=Room(**row,platform=platform)
                restored[room.id]=room
            self.rooms=restored
        except FileNotFoundError:
            return
        except (OSError,TypeError,ValueError,KeyError):
            self.notice='直播间清单暂时无法读取，已保留原文件。请检查数据目录。'
            return
        for room in self.rooms.values():
            if room.auto: self._start(room)

    def snapshot(self):
        return {'rooms':[r.view() for r in self.rooms.values()],'notice':self.notice}

    @staticmethod
    def _window(start,end):
        if (start or end) and not (WINDOW.fullmatch(start) and WINDOW.fullmatch(end) and start!=end):
            raise ValueError('请选择不同的开始和结束时间')

    def _save(self):
        if self.notice or self.closing:
            raise ValueError(self.notice or '应用正在关闭')
        _atomic_json(self.path,[r.settings() for r in self.rooms.values()])

    def add(self,text,quality='OD',auto=True,start='',end='',name=''):
        urls=extract_urls(text)
        if not 1<=len(urls)<=100: raise ValueError('请粘贴 1 到 100 个直播间链接')
        self._window(start,end)
        if quality not in QUALITY: raise ValueError('请选择录制画质')
        known={r.url for r in self.rooms.values()}
        created=[]
        for source in urls:
            platform,url=room_url(source)
            if url in known: continue
            known.add(url)
            label=(name.strip() if len(urls)==1 else '') or url.rstrip('/').rsplit('/',1)[-1]
            created.append(Room(url,platform,label[:100],quality=quality,auto=auto,
                                start=start if auto else '',end=end if auto else ''))
        if not created: raise ValueError('直播间已添加，可在列表里开始监控或立即录制')
        self.rooms.update({r.id:r for r in created})
        try:
            self._save()
        except Exception:
            for room in created: self.rooms.pop(room.id,None)
            raise
        for room in created: self._start(room,once=not auto)
        return dict(self.snapshot(),added=len(created),skipped=len(urls)-len(created))

    def command(self,key,action,quality=None):
        room=self.rooms.get(key)
        if not room: raise ValueError('直播间已移除')
        if action not in ('stop','watch','once','remove','quality','check'):
            raise ValueError('不支持的直播操作')
        if room.state in ACTIVE and action not in ('stop','quality'):
            raise ValueError('请先停止录制并等待文件保存')
        if quality is not None and quality not in QUALITY: raise ValueError('请选择录制画质')
        old_auto,old_quality=room.auto,room.quality
        if action in ('watch','once','stop'): room.auto=action=='watch'
        if quality: room.quality=quality
        if action=='remove': del self.rooms[key]
        try:
            self._save()
        except Exception:
            room.auto,room.quality=old_auto,old_quality
            self.rooms[key]=room
            raise
        if action=='quality':
            return self.snapshot()
        self._stop(room)
        if action in ('watch','once','check'):
            self._start(room,once=(action=='once' or not room.auto),immediate=action=='check')
        return self.snapshot()

    def _stop(self,room):
        room.stop.set()
        if room.state in ACTIVE:
            if room.state!='saving': room.state='stopping'
        else:
            if room.worker: room.worker.cancel()
            room.state='paused'
            room.note=''

    def _start(self,room,once=False,immediate=False):
        room.stop=threading.Event()
        room.state='checking'
        room.note=''
        room.worker=asyncio.create_task(self._watch(room,room.stop,once,immediate))

    async def _watch(self,room,stop,once,immediate):
        errors=0
        while not stop.is_set() and not self.closing:
            if getattr(self.manager, 'history_pending', False):
                room.state,room.note='checking',''
                await asyncio.sleep(.25)
                continue
            if not once and not immediate and not in_window(room.start,room.end,datetime.now().strftime('%H:%M')):
                room.state,room.note='scheduled',''
                await asyncio.sleep(15)
                continue
            immediate=False
            room.state,room.note='checking',''
            try:
                async with self.probes:
                    stream=await asyncio.wait_for(self.resolve(room),30)
                if stop.is_set() or self.closing: return
                room.checked=time.time()
                room.name=stream.author or room.name
                room.title=stream.title
                if not stream.url:
                    errors=0
                    room.state='paused' if once else 'waiting'
                    room.note='主播尚未开播' if once else ''
                else:
                    room.state='starting'
                    room.started=time.time()
                    room.size=0
                    task_id,dropped=await asyncio.to_thread(self.record,room,stream,stop,self.manager)
                    if task_id:
                        room.last=task_id
                        room.note='已保存当前片段' if dropped else '录制已保存'
                    else: room.note='已停止，尚未收到视频'
                    room.state='completed' if task_id and (once or stop.is_set()) else 'paused' if stop.is_set() else 'waiting'
                    errors=0
                    if not self.closing:
                        try: self._save()
                        except OSError: room.note+=' · 直播间信息未保存'
                    if not once and not stop.is_set():
                        await asyncio.sleep(6 if dropped else 20)
                        continue
            except Exception as exc:
                if stop is not room.stop: return
                room.state='error'
                room.checked=time.time()
                errors+=1
                room.note=(str(exc) if isinstance(exc,(CaptureError,RoomLookupError)) else
                           '查询直播状态超时，请检查网络' if isinstance(exc,TimeoutError) else
                           '录制未完成，请检查磁盘和临时文件' if room.staging else
                           '无法确认直播状态，请检查链接、网络或平台访问权限')
                if room.auto and not self.closing:
                    room.note+='，稍后重试'
            if once or stop.is_set() or self.closing: return
            await asyncio.sleep(min(300,60*(2**min(errors,3))))

    def busy(self):
        return any(r.state in ACTIVE for r in tuple(self.rooms.values()))

    async def close(self):
        self.closing=True
        running=[]
        for room in self.rooms.values():
            self._stop(room)
            if room.worker: running.append(room.worker)
        if running: await asyncio.gather(*running,return_exceptions=True)
