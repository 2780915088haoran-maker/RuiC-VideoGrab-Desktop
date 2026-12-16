"""VideoGrab FastAPI 应用：薄路由层，逻辑全部在 engine/tasks 深模块里。"""
from __future__ import annotations

import logging
import mimetypes
import asyncio
import httpx
from contextlib import asynccontextmanager
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

try:
    from pydantic_core import to_json as _encode_payload
except ImportError:  # Older source installations can still use Pydantic v1.
    _encode_payload = None

from .engine import DownloadError, EngineConfig, build_engine
from .detail_readers import DetailReaders
from .platforms import extract_urls
from .tasks import SOURCE_KINDS, SOURCE_STATES, TaskManager
from .scanner import Scanner, classify_url, resolve_source
from .preferences import UiPreferences
from .ui_assets import (UI_FONTS, UI_FONT_FILES, desktop_asset, homepage, ui_font,
                        workspace_style)
from .identity import media_identity, resolve_identity_metadata
from .network import network_status, check_youtube
from .cookie_config import check_legacy_config, save_config
from .history import HistoryBusyError
from .selection_preview import creator_previews, read_preview, save_preview
from .library import ArchiveBusyError
from .creator_removal import CreatorRemoval, RemovalChanged
from .task_removal import TaskRemoval
from .live import LiveRooms

BASE = Path(__file__).resolve().parent.parent
RUNTIME = Path(os.environ.get("VIDEOGRAB_HOME", str(BASE))).resolve()
DOWNLOADS = RUNTIME / "downloads"
DATA = RUNTIME / "data"
COOKIE_FILE = DATA / "cookies.txt"
HISTORY_FILE = DATA / "history.json"

DOWNLOADS.mkdir(parents=True, exist_ok=True)
DATA.mkdir(parents=True, exist_ok=True)

@asynccontextmanager
async def lifespan(app):
    app.state.cookie_notice = check_legacy_config(COOKIE_FILE)
    await asyncio.to_thread(tm.recover_removals)
    live_rooms.load()
    maintenance = asyncio.create_task(tm.maintain_library(_retain_early_scans))
    try:
        yield
    finally:
        tm.stop_undo_resumes()
        await live_rooms.close()
        tm.stop_maintenance()
        await maintenance
        for job in scanner.jobs.values():
            if job.status in ('scanning', 'cancelling'): scanner.cancel(job.id)
        try:
            await tm.shutdown()
        finally:
            if not await asyncio.to_thread(detail_readers.close):
                logging.warning('A detail reader is still closing its browser at shutdown')
            scanner.avatars.close()


app = FastAPI(title="VideoGrab", version="1.8.20", lifespan=lifespan)
preferences = UiPreferences(DATA/'ui-preferences.json')
scanner = Scanner(EngineConfig(downloads_root=str(DOWNLOADS), cookie_file=str(COOKIE_FILE), data_dir=str(DATA)))

detail_readers = DetailReaders()
tm = TaskManager(
    engine_factory=lambda url: build_engine(
        url, EngineConfig(downloads_root=str(DOWNLOADS),
                          cookie_file=str(COOKIE_FILE),
                          data_dir=str(DATA)), detail_readers=detail_readers),
    concurrency=4,
    persist_path=str(HISTORY_FILE),
    dest_root=str(DOWNLOADS),
    data_dir=str(DATA),
    # The desktop can render, accept a link and show progress while a slow
    # drive is validating archives. Mutations remain gated by history_pending.
    defer_history=bool(getattr(sys, 'frozen', False)),
)


def _json_payload(result, headers=None):
    if _encode_payload is None:
        return JSONResponse(result, headers=headers)
    try:
        body = _encode_payload(result, inf_nan_mode='null')
    except TypeError:  # Older pydantic-core versions lack this option.
        return JSONResponse(result, headers=headers)
    return Response(body, headers=headers, media_type='application/json')


@app.exception_handler(HistoryBusyError)
@app.exception_handler(ArchiveBusyError)
async def locked_file_response(request, exc):
    return JSONResponse(status_code=423, content={'detail':str(exc) or '作品库暂不可写，请稍后重试。'})


class SubmitBody(BaseModel):
    text: str = Field(max_length=100000)


app.get('/workspace.css', include_in_schema=False)(workspace_style)
app.get('/fonts/{name}', include_in_schema=False)(ui_font)
app.get('/desktop/{asset}', include_in_schema=False)(desktop_asset)

@app.get('/api/network')
async def get_network():
    return network_status()


@app.post('/api/network/check')
async def test_network():
    return await asyncio.to_thread(check_youtube)


class CookiesBody(BaseModel):
    content: str


class CreatorPin(BaseModel):
    key: str = Field(min_length=1)
    name: str
    platform: str
    profile_url: str | None = None
    author_avatar: str | None = Field(default=None, pattern=r'^/api/avatars/(?:douyin|youtube)-[A-Za-z0-9_-]{1,128}$')


class PreferencesBody(BaseModel):
    theme: Literal['system','light','dark'] | None = None
    scan_limit: Literal[20,100,500,2000,5000] | None = None
    interactive_scan: bool | None = None
    pinned_creators: list[str | CreatorPin] | None = None
    library_grouping: Literal['time', 'creator'] | None = None


@app.get('/api/avatars/{key}')
async def creator_avatar(key: str):
    image = await scanner.avatars.read(key)
    if not image:
        return Response(status_code=204, headers={'Cache-Control':'no-store'})
    data, mime, age = image
    return Response(data, media_type=mime, headers={'Cache-Control':f'private, max-age={age}'})


@app.get('/api/preferences')
async def get_preferences():
    return await asyncio.to_thread(preferences.get)


@app.post('/api/preferences')
async def save_preferences(body: PreferencesBody):
    try:
        return await asyncio.to_thread(preferences.update, **body.model_dump(exclude_none=True))
    except OSError as exc:
        raise HTTPException(500,'设置无法保存，请检查软件数据目录是否可写') from exc


class ScanBody(BaseModel):
    text: str = Field(max_length=100000)
    max_items: int = Field(default=500, ge=1, le=5000)
    interactive: bool = False
    selection_task_id: str | None = None
    refresh_selection: bool = False


class SelectionBody(BaseModel):
    keys: list[str] = Field(min_length=1, max_length=5000)


@app.post("/api/scans")
async def start_scan(body: ScanBody):
    parent = None
    if body.selection_task_id:
        parent = await asyncio.to_thread(tm.get, body.selection_task_id)
        if not parent or parent.status not in SOURCE_STATES or parent.url != body.text.strip():
            raise HTTPException(409, '来源记录已变化，请重新打开待选作品')
    saved = None
    scan_url = body.text
    short_profile = (parent and parent.platform == 'douyin' and parent.source_kind == 'profile'
                     and urlsplit(parent.url).hostname in ('v.douyin.com', 'v.iesdouyin.com'))
    if parent and (not body.refresh_selection or short_profile):
        try:
            saved = await asyncio.to_thread(read_preview, DATA, parent)
        except OSError as exc:
            raise HTTPException(423, '本机作品清单暂时无法读取，请检查目录权限或解除占用后重试') from exc
        if short_profile and body.refresh_selection:
            # Keep the original share link as the record key, even after it expires.
            resolved = saved['sources'][0]['url'] if saved else parent.source_url
            if (resolved and urlsplit(resolved).hostname == 'www.douyin.com'
                    and classify_url(resolved) == 'profile'):
                scan_url = resolved
    try:
        if saved and not body.refresh_selection:
            job = scanner.reopen_selection(parent.id,saved)
        else:
            job = scanner.start(scan_url, body.max_items, body.interactive)
            with job._lock:
                if parent:
                    job.selection_task_id = parent.id
                    job._selection_input = parent.url
                job._on_finished = retain_scan
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return await asyncio.to_thread(_json_payload, await scan_snapshot(job))


@app.get("/api/scans/{scan_id}")
async def get_scan(scan_id: str, since_count: int | None = None):
    job = scanner.jobs.get(scan_id)
    if not job:
        raise HTTPException(404, "解析记录不存在，请重新解析")
    # Let an interested client wait up to one second for a new work or final
    # state, so it doesn't need to request the full list ten times a second.
    if since_count is not None:
        for _ in range(12):
            if job.status != 'scanning' or len(job.items) != since_count:
                break
            await asyncio.sleep(.08)
    return await asyncio.to_thread(_json_payload, await scan_snapshot(job))


def _retain_early_scans():
    # A fast scan may finish while the existing library is still read-only.
    # The usual save lock also covers a simultaneous terminal poll from the UI.
    for job in list(scanner.jobs.values()):
        if (job._on_finished is retain_scan and not job._selection_saved
                and job.status in ('done', 'cancelled')):
            retain_scan(job, job.snapshot())


def retain_scan(job, snapshot):
    """Share one write between the scanner, a terminal poll and an immediate download."""
    if snapshot['status'] not in ('done', 'cancelled') or not snapshot['items']:
        return
    origins = {s['url']:s for s in snapshot['sources'] if s['kind'] in SOURCE_KINDS}
    if not origins:
        return
    if getattr(tm, 'history_pending', False) and not tm.history_notice:
        return  # Retried once the complete history has been published.
    with job._save_lock:
        if job._selection_saved:
            return
        try:
            if job.selection_task_id:
                parent = tm.get(job.selection_task_id)
                if parent and parent.status in SOURCE_STATES:
                    job._selection_saved = save_preview(DATA, parent, snapshot)
            else:
                groups = {}
                for item in snapshot['items']:
                    if item.get('source') in origins:
                        groups.setdefault(item['source'], []).append(item)
                stored = []
                for url, items in groups.items():
                    source = origins[url]
                    part = dict(snapshot, sources=[source], items=items)
                    # A batch can deduplicate the same work across two sources.
                    # Do not certify an entire profile from that partial set.
                    if len(snapshot['sources']) != 1:
                        part['complete'] = False
                    parent = tm.retain_source(DATA, part)
                    if parent:
                        stored.append(parent)
                job._selection_saved = bool(stored) and len(stored) == len(groups)
                if job._selection_saved and len(snapshot['sources']) == 1:
                    if stored[0].url == snapshot['sources'][0].get('input_url'):
                        job.selection_task_id = stored[0].id
        except (OSError, ValueError):
            pass
        if not job._selection_saved:
            snapshot['errors'].append('作品列表暂时无法保存到本机，下次打开时可重新解析')


async def scan_snapshot(job):
    snapshot = job.snapshot()
    if (snapshot['status'] in ('done','cancelled') and snapshot['items']
            and any(s['kind'] in SOURCE_KINDS for s in snapshot['sources'])):
        if not job._selection_saved:
            await asyncio.to_thread(retain_scan, job, snapshot)
        if job._selection_saved:
            snapshot['selection_saved'] = True
            if job.selection_task_id:
                snapshot['selection_task_id'] = job.selection_task_id
    if snapshot['status'] not in ('scanning','cancelling'):
        origins = {s['url'] for s in snapshot['sources'] if s['kind'] in SOURCE_KINDS}
        items = snapshot['items']
        states = await asyncio.to_thread(tm.selection_states,items) if items else {}
        for item in items:
            state = states.get((item['platform'],item['id']))
            if state == 'archived': item['library_state'] = state
            elif state == 'restricted' and item.get('source') in origins:
                item.update(availability='restricted',download_reason='上次检查时平台未开放下载，可从未开放下载列表重新检查')
    return snapshot


@app.post("/api/scans/{scan_id}/cancel")
async def cancel_scan(scan_id: str):
    return {"ok": scanner.cancel(scan_id)}


@app.post("/api/scans/{scan_id}/download")
async def download_selection(scan_id: str, body: SelectionBody):
    job = scanner.jobs.get(scan_id)
    if not job:
        raise HTTPException(404, "解析记录不存在，请重新解析")
    if job.status in ("scanning", "cancelling"):
        raise HTTPException(409, "请等待解析完成，或停止解析后下载已找到的作品")
    snapshot = job.snapshot()
    items = {x['platform'] + ':' + x['id']: x for x in snapshot['items']}
    keys = list(dict.fromkeys(body.keys))
    if any(k not in items for k in keys):
        raise HTTPException(400, "选中作品不在当前解析列表中")
    selected = [items[k] for k in keys]
    if not job._selection_saved and any(s['kind'] in SOURCE_KINDS for s in snapshot['sources']):
        await asyncio.to_thread(retain_scan, job, snapshot)
    restricted = next((i for i in selected if i.get('availability')=='restricted'), None)
    if restricted: raise HTTPException(409, restricted['download_reason'])
    groups = {}
    for item in selected:
        groups.setdefault(item.get('source'), []).append(item)
    selections = []
    checked = set()
    for source in snapshot.get('sources', []):
        canonical = source['url']
        members = groups.get(canonical, [])
        if not members: continue
        if source['kind'] in SOURCE_KINDS:
            aliases = {media_identity(canonical), media_identity(source.get('input_url') or canonical)}
            authors = {i.get('author') for i in members if i.get('author')}
            author = authors.pop() if source['kind']=='profile' and len(authors)==1 else None
            selections.append((source['kind'], aliases, canonical, {i['url'] for i in members}, author))
        elif source['kind']=='single':
            checked.update(i['url'] for i in members if i.get('availability') not in ('unverified','restricted'))
    return await submit_links([x['url'] for x in selected], {x['url']:x for x in selected},
                              selections=selections, checked_works=checked)


async def submit_links(urls, metadata, *, selections=(), checked_works=()):
    busy = set()
    restricted = set()
    created = await asyncio.to_thread(tm.submit, urls, metadata=metadata, busy=busy, selections=selections,
                                      checked_works=checked_works, restricted=restricted,
                                      loop=asyncio.get_running_loop()) if urls else []
    result = {'tasks':[t.to_dict() for t in created], 'skipped':len(urls)-len(created)}
    if busy: result.update(busy=len(busy), busy_urls=sorted(busy))
    if restricted: result.update(restricted=len(restricted), restricted_urls=sorted(restricted))
    return result


@app.get("/")
async def index():
    return homepage(preferences)


@app.get("/api/health")
async def health():
    import yt_dlp
    return {"ok": True, "version": app.version, "yt_dlp_version": yt_dlp.version.__version__}


@app.post("/api/submit")
async def submit(body: SubmitBody):
    urls = extract_urls(body.text)
    if not urls:
        raise HTTPException(status_code=400, detail="没有识别到有效链接")
    if len(urls) > 100:
        raise HTTPException(400, '每次最多直接提交 100 个链接；批量作品请从解析列表勾选')
    gate = asyncio.Semaphore(4)
    async def metadata(url):
        async with gate:
            meta = await resolve_identity_metadata(url)
            if meta.get('platform')=='douyin' and not meta.get('media_id'):
                address = meta.get('resolved_url') or url
                kind = classify_url(address)
                if kind in SOURCE_KINDS:
                    meta['resolved_url'], meta['source_kind'] = resolve_source(address)
            return url, meta
    resolved = dict(await asyncio.gather(*(metadata(url) for url in urls)))
    return await submit_links(urls, resolved)


class TaskChoice(BaseModel):
    ids: list[str] | None = Field(default=None,max_length=20000)

def chosen(body):
    return None if body is None or body.ids is None else set(body.ids)

@app.post('/api/tasks/pause-all')
async def pause_all(body: TaskChoice | None = None):
    return {'count':tm.pause_all(chosen(body))}


@app.post('/api/tasks/resume-all')
async def resume_all(body: TaskChoice | None = None):
    return await asyncio.to_thread(tm.resume_all, chosen(body), details=True, loop=asyncio.get_running_loop())


async def classify_retry_sources(tasks):
    urls = {t.url for t in tasks if t.platform=='douyin' and t.status in ('error','cancelled')
            and not t.media_id and not t.source_kind}
    gate = asyncio.Semaphore(4)
    async def identify(url):
        kind = classify_url(url)
        if kind=='unknown' and urlsplit(url).hostname in ('v.douyin.com','v.iesdouyin.com'):
            try:
                async with gate:
                    _, kind = await asyncio.to_thread(resolve_source, url, timeout=5)
            except (httpx.HTTPError, ValueError, DownloadError):
                return url, None
        return url, kind
    if urls:
        kinds = dict(await asyncio.gather(*(identify(url) for url in urls)))
        await asyncio.to_thread(tm.mark_selection_sources, kinds)


@app.post('/api/tasks/retry-failed')
async def retry_failed():
    await classify_retry_sources([t for t in await asyncio.to_thread(tm.list_tasks) if t.status=='error'])
    result = await asyncio.to_thread(tm.retry_failed, loop=asyncio.get_running_loop())
    waiting = sum(t.status=='awaiting_selection' for t in await asyncio.to_thread(tm.list_tasks))
    if waiting: result['selection_required'] = waiting
    return result


@app.post('/api/tasks/{task_id}/pause')
async def pause_task(task_id: str):
    if not tm.get(task_id): raise HTTPException(404, '任务不存在')
    return {'ok':tm.pause(task_id)}


@app.post('/api/tasks/{task_id}/resume')
async def resume_task(task_id: str):
    if not await asyncio.to_thread(tm.get, task_id): raise HTTPException(404, '任务不存在')
    return {'ok':await asyncio.to_thread(tm.resume, task_id, loop=asyncio.get_running_loop())}


@app.post('/api/tasks/{task_id}/retry')
async def retry_task(task_id: str):
    task = await asyncio.to_thread(tm.get, task_id)
    if not task: raise HTTPException(404, '任务不存在')
    await classify_retry_sources([task])
    if task.status=='skipped' and task.source_kind in SOURCE_KINDS and task.duplicate_of:
        task = await asyncio.to_thread(tm.get, task.duplicate_of) or task
    if task.status=='cancelled' and task.source_kind in SOURCE_KINDS:
        await asyncio.to_thread(tm.mark_selection_sources, {task.url:task.source_kind})
        if task.duplicate_of: task = await asyncio.to_thread(tm.get, task.duplicate_of) or task
    if task.status in SOURCE_STATES:
        return {'ok':False, 'action':'select', 'source_kind':task.source_kind, 'url':task.url, 'task_id':task.id}
    if task.status=='restricted':
        return {'ok':False, 'action':'check', 'url':task.url}
    return {'ok':await asyncio.to_thread(tm.retry, task_id, loop=asyncio.get_running_loop())}


@app.get("/api/creator-previews")
async def list_creator_previews():
    def read_directory():
        return _json_payload({'sources': creator_previews(DATA, tm.list_tasks())})

    try:
        return await asyncio.to_thread(read_directory)
    except OSError as exc:
        raise HTTPException(423, "本机作品清单暂时无法读取，请重新打开博主库重试") from exc


@app.get('/api/creator-previews/{task_id}')
async def creator_preview_items(task_id: str):
    """展开博主卡片时用：没下载的作品的标题、封面和时间。只读本机存过的清单，不联网。"""
    def read_items():
        task = tm.get(task_id)
        if not task or task.status not in SOURCE_STATES:
            raise HTTPException(404, '没有这份作品清单')
        saved = read_preview(DATA, task)
        return _json_payload({'items': saved['items'] if saved else []})

    try:
        return await asyncio.to_thread(read_items)
    except OSError as exc:
        raise HTTPException(423, '本机作品清单暂时无法读取') from exc


creator_removal = CreatorRemoval(tm,preferences)
task_removal = TaskRemoval(tm)   # 要放在 CreatorRemoval 后面：两者共用一个恢复入口

live_rooms = LiveRooms(tm,DATA)

class LiveAdd(BaseModel):
    text: str = Field(min_length=1,max_length=50000)
    quality: Literal['OD','UHD','HD','SD','LD'] = 'OD'
    auto: bool = True
    start: str = Field(default='', max_length=5)
    end: str = Field(default='', max_length=5)
    name: str = Field(default='',max_length=100)

class LiveAction(BaseModel):
    action: Literal['stop','watch','once','check','remove','quality','folder']
    quality: str | None = None

def check_local(request):
    origin=request.headers.get('origin')
    if request.url.hostname not in ('127.0.0.1','localhost','::1') or (origin and origin!=str(request.base_url).rstrip('/')):
        raise HTTPException(403,'请从本机软件操作')

@app.get('/api/live')
async def list_live():
    return live_rooms.snapshot()

@app.post('/api/live')
async def add_live(body:LiveAdd,request:Request):
    check_local(request)
    try:
        return live_rooms.add(**body.model_dump())
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503,'直播间清单无法保存，请检查磁盘') from exc

@app.post('/api/live/{room_id}')
async def control_live(room_id:str,body:LiveAction,request:Request):
    check_local(request)
    try:
        if body.action=='folder':
            room=live_rooms.rooms.get(room_id)
            if not room or not room.staging or not room.staging.resolve().is_relative_to(tm._library.work.resolve()):
                raise ValueError('没有可打开的临时目录')
            open_with_system_app(str(room.staging))
            return live_rooms.snapshot()
        return live_rooms.command(room_id,body.action,body.quality)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503,'直播间操作未完成，请检查本地目录') from exc

class CreatorScope(BaseModel):
    platform: str = Field(min_length=1,max_length=40)
    key: str = Field(min_length=3,max_length=4096)

class CreatorRemovalBody(CreatorScope):
    token: str = Field(pattern=r'^[a-f0-9]{64}$')
    remove_tasks: bool
    remove_files: bool

def check_creator_scope(request, body):
    check_local(request)
    if not body.key.startswith(body.platform+':') or len(body.key)<=len(body.platform)+1:
        raise HTTPException(400,'博主标识无效')

@app.post('/api/creators/removal/preview')
async def preview_creator_removal(body: CreatorScope, request: Request):
    check_creator_scope(request,body)
    try:
        return await asyncio.to_thread(creator_removal.preview,body.platform,body.key)
    except (HistoryBusyError,ArchiveBusyError): raise
    except OSError as exc:
        raise HTTPException(423,'无法核对本地文件，请稍后重试') from exc

@app.post('/api/creators/removal/confirm')
async def confirm_creator_removal(body: CreatorRemovalBody, request: Request):
    check_creator_scope(request,body)
    try:
        return await asyncio.to_thread(creator_removal.apply,body.platform,body.key,body.token,body.remove_tasks,body.remove_files)
    except RemovalChanged as exc: raise HTTPException(409,str(exc)) from exc
    except (HistoryBusyError,ArchiveBusyError): raise
    except (OSError,ValueError) as exc:
        raise HTTPException(423,'未能完成清理，请核对文件占用和数据目录后重试') from exc


class TaskRemovalScope(BaseModel):
    ids: list[str] = Field(min_length=1,max_length=20000)

class TaskRemovalBody(TaskRemovalScope):
    finished: Literal['keep','forget','recycle'] = 'keep'

@app.post('/api/tasks/removal/hold')
async def hold_removed_tasks(body: TaskRemovalScope, request: Request):
    check_local(request)
    return task_removal.hold(body.ids)

@app.post('/api/tasks/removal/undo')
async def undo_task_removal(body: TaskRemovalScope, request: Request):
    check_local(request)
    return await task_removal.undo(body.ids)

@app.post('/api/tasks/removal/confirm')
async def confirm_task_removal(body: TaskRemovalBody, request: Request):
    check_local(request)
    try:
        return await task_removal.confirm(body.ids,body.finished)
    except RemovalChanged as exc: raise HTTPException(409,str(exc)) from exc
    except (HistoryBusyError,ArchiveBusyError): raise
    except (OSError,ValueError) as exc:
        raise HTTPException(423,'没能完成移除，请检查文件是否被占用后重试') from exc


def _task_response(since):
    # Snapshot under the queue lock, then encode immutable rows on the same
    # worker. Large restores must not serialize on the HTTP event loop.
    result = tm.task_updates(since)
    headers = {'Cache-Control': 'no-store'}
    if result is None:
        return Response(status_code=204, headers=headers)
    return _json_payload(result, headers)


@app.get("/api/tasks")
async def list_tasks(since: str | None = None, wait_history: bool = False):
    if wait_history:
        await tm.wait_for_initial_history()
    return await asyncio.to_thread(_task_response, since)


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str):
    task = await asyncio.to_thread(tm.get, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task.to_dict()


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str):
    return {"ok": tm.cancel(task_id)}


@app.head("/api/files/{task_id}", include_in_schema=False)
@app.get("/api/files/{task_id}")
async def get_file(task_id: str, dl: int = 0):
    try:
        path = await asyncio.to_thread(resolve_task_file, task_id)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    media_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    disposition = "attachment" if dl else "inline"
    return FileResponse(path, media_type=media_type, filename=Path(path).name,
                        content_disposition_type=disposition)


def resolve_task_file(task_id: str) -> str:
    """校验任务状态与路径安全，返回可访问的文件绝对路径。"""
    task = tm.get(task_id)
    if task is None or task.status != "done" or not task.file:
        raise FileNotFoundError("文件不存在或任务未完成")
    try: path = Path(task.file).resolve()
    except PermissionError as exc: raise ArchiveBusyError() from exc
    if not path.is_relative_to(DOWNLOADS.resolve()):
        raise ValueError("非法路径")
    if not tm.check_archive(task, root=DOWNLOADS.resolve(), verify_content=True):
        raise FileNotFoundError(task.error or '文件已移动，请重新下载')
    return str(path)


def open_with_system_app(path: str) -> None:
    """用系统默认播放器打开文件（macOS: open / Windows: startfile / Linux: xdg-open）。"""
    if not os.path.exists(path):
        raise FileNotFoundError("文件已丢失（可能已被删除）")
    if sys.platform == "darwin":
        subprocess.run(["open", path], check=False)
    elif sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.run(["xdg-open", path], check=False)


@app.post("/api/files/{task_id}/open")
async def open_file(task_id: str):
    """在本机用系统默认播放器打开已下载文件。"""
    try:
        path = await asyncio.to_thread(resolve_task_file, task_id)
        await asyncio.to_thread(open_with_system_app, path)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"ok": True, "path": path}


@app.post("/api/downloads/open")
async def open_downloads():
    await asyncio.to_thread(open_with_system_app, str(DOWNLOADS))
    return {"ok": True}


@app.post('/api/files/{task_id}/folder')
async def open_author_folder(task_id: str):
    try:
        path = await asyncio.to_thread(resolve_task_file, task_id)
        await asyncio.to_thread(open_with_system_app, str(Path(path).parent))
    except ValueError as exc:
        raise HTTPException(403,str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(404,str(exc))
    return {'ok':True}


@app.post("/api/cookies")
async def save_cookies(body: CookiesBody):
    if not body.content.strip():
        return {"ok": True, "configured": COOKIE_FILE.is_file()}
    try:
        save_config(COOKIE_FILE, body.content)
    except ValueError:
        raise HTTPException(400,'Cookies 格式无效，请粘贴浏览器导出的 Netscape 格式文件内容') from None
    app.state.cookie_notice = ''
    return {"ok": True, "configured": True}


@app.post('/api/cookies/clear')
async def clear_cookies():
    COOKIE_FILE.unlink(missing_ok=True)
    app.state.cookie_notice = ''
    return {'ok':True,'configured':False}


@app.get("/api/cookies")
async def cookie_status():
    return {"configured": COOKIE_FILE.is_file(),"notice": getattr(app.state,'cookie_notice','')}
