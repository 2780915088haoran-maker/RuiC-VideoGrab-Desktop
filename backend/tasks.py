"""Durable task queue: cooperative pause, bounded retry and media identities."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat as stat_mode
from pathlib import Path
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .archive_watch import ArchiveWatch
from .task_feed import TaskFeed, TaskTable, WatchedRow, encode_history
from .control import DownloadControl, DownloadPaused, DuplicateDownload
from .engine import DownloadError, _error_kind
from .identity import identity_metadata, media_identity
from .library import ArchiveBusyError, MediaLibrary, file_change_token, file_digest, gallery_originals
from .history import HistoryBusyError, load_rows, write_history, write_snapshot
from .media_validation import mp4_has_payload
from .restore_cache import RestoreCache, ordered_reads
from .selection_preview import read_preview, save_preview

SOURCE_KINDS = {'profile', 'collection'}
SOURCE_STATES = {'awaiting_selection', 'selection_submitted'}
STATUS_TERMINAL = {'done', 'error', 'cancelled', 'skipped', 'restricted'} | SOURCE_STATES
STATUS_ACTIVE = {'queued', 'downloading', 'pausing', 'retrying', 'finalizing'}
STATUS_RESERVED = STATUS_ACTIVE | {'paused'}
COMPLETION_WAIT_NOTE = '成品已归档，等待自动保存任务记录'
HISTORY_WAIT_NOTE = '等待保存任务记录，恢复写入后自动继续'
HISTORY_RETRY_SECONDS = 1


@dataclass
class Task(WatchedRow):
    id: str
    url: str
    platform: str
    status: str = 'queued'
    title: Optional[str] = None
    thumbnail: Optional[str] = None
    file: Optional[str] = None
    size: Optional[int] = None
    progress: Optional[float] = 0.0
    speed: Optional[str] = None
    eta: Optional[float] = None
    error: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    author: Optional[str] = None
    author_id: Optional[str] = None
    media_id: Optional[str] = None
    published_at: Optional[float | str] = None
    relative_file: Optional[str] = None
    identity: Optional[str] = None
    attempts: int = 0
    auto_retries: int = 0
    error_kind: Optional[str] = None
    retryable: bool = False
    retry_at: Optional[float] = None
    note: Optional[str] = None
    duplicate_of: Optional[str] = None
    wants_gallery: bool = False
    source_kind: Optional[str] = None
    source_url: Optional[str] = None
    expected_images: int = 0
    author_sec_uid: Optional[str] = None
    author_avatar: Optional[str] = None
    file_sha256: Optional[str] = None
    file_mtime_ns: Optional[int] = None
    file_ctime_ns: Optional[int] = None
    file_change_token: Optional[int] = None
    index_pending: bool = False
    batch_id: Optional[str] = None

    def to_dict(self):
        return vars(self).copy()

    def verify_gallery(self, originals):
        if not self.wants_gallery: return
        if originals is None:
            raise DownloadError('本次解析未返回图集原图，请重新解析该作品后重试', category='incomplete_gallery')
        if originals < max(1, self.expected_images):
            raise DownloadError(f'预览需 {max(1, self.expected_images)} 张原图，归档仅有 {originals} 张，请重新解析',
                                category='incomplete_gallery')

    @classmethod
    def from_dict(cls, data):
        # Current history rows already contain every default. Legacy rows still
        # run the constructor for missing fields, factories and required IDs.
        if tuple(data) == tuple(cls.__dataclass_fields__):
            task = cls.__new__(cls)
            task.apply_snapshot(data)
            return task
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class PendingCompletion:
    source_file: str | None
    note: str | None
    verify_content: bool = False


class TaskManager:
    def __init__(self, engine_factory, concurrency=2, persist_path=None,
                 dest_root=None, data_dir=None, retry_delays=(2, 5), *, defer_history=False):
        self._engine_factory = engine_factory
        self._concurrency = concurrency
        self._persist_path = persist_path
        self._dest_root = dest_root
        self._library = MediaLibrary(dest_root, data_dir or str(Path(dest_root).parent/'data')) if dest_root else None
        self._queue = asyncio.Queue()
        self._tasks = TaskTable()
        self._generation = {}
        self._running = {}
        self._pending_completions: dict[str, PendingCompletion] = {}
        self._retry_timers = {}
        self._retry_delays = tuple(retry_delays)
        self._lock = threading.RLock()
        self._index_writer = threading.Lock()
        self._indexed_completions = set()
        self._removal_tasks = set()
        # Session-only reservations. Neither a saved task nor a restart grants
        # permission to resume after an undo.
        self._removal_holds = {}
        self._undo_pending = {}
        self._undo_timer = None
        self.removal_notice = ''
        self.task_removal_notice = ''
        self.creator_revision = 0
        self.recover_removals = None
        self._workers_started = False
        self._workers = set()
        self._transition_batches = {}
        self._closing = False
        self.history_notice = ''
        self.history_pending = False
        self._feed = TaskFeed()
        self._source_migration_pending = True
        self._maintenance_stop = asyncio.Event()
        self._first_restore = asyncio.Event()
        if defer_history and self._persist_path:
            self.history_pending = True
        else:
            self._load_history()

    async def wait_for_initial_history(self, timeout=1.0):
        """Let the first UI read follow restoration without blocking the server."""
        if not self.history_pending or self.history_notice or self._first_restore.is_set():
            return
        try:
            await asyncio.wait_for(self._first_restore.wait(), timeout)
        except asyncio.TimeoutError:
            # Slow or offline drives still get a bounded, read-only pending snapshot.
            pass

    def get(self, task_id):
        with self._lock:
            if self.history_pending: raise HistoryBusyError(self.history_notice)
            return self._tasks.get(task_id)

    def list_tasks(self):
        with self._lock:
            return sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)

    def task_updates(self, since=None):
        """Snapshot live progress as well as persisted changes. Old clients can always request the full list."""
        # During a commit the last published revision is still valid. Only a
        # client already at that revision may skip waiting for the next poll.
        current = since is not None and since == self._feed.revision
        if not self._lock.acquire(blocking=not current):
            return None
        try:
            if not isinstance(self._tasks, TaskTable):
                self._tasks = TaskTable(self._tasks)
            notice = ' · '.join(filter(None, (self.history_notice, self.removal_notice, self.task_removal_notice)))
            history = (notice, self.history_pending, self.creator_revision)
            undo = {key for key in self._undo_pending.copy() if self._owns_undo(key)}
            return self._feed.read(self._tasks, history, undo, since)
        finally:
            self._lock.release()

    def _key(self, task):
        return task.identity or media_identity(task.url, task.platform, task.media_id)

    def _archive_issue(self, task, kind, message):
        task.status, task.error_kind, task.error = 'error', kind, message
        task.progress, task.index_pending = 0, bool(task.relative_file)
        task.note = '可在原任务上重试'

    @contextmanager
    def _change_tasks(self, *, persist=True):
        """Commit the batch once, before touching workers, timers or queue entries."""
        with self._lock:
            if self.history_pending: raise HistoryBusyError(self.history_notice)
            previous = {}
            try:
                yield previous
                if self._removal_tasks.intersection(previous):
                    raise HistoryBusyError('该作品正在清理，完成后可再操作')
                if previous and persist: self._save()
            except Exception:
                for task_id, snapshot in previous.items():
                    if snapshot is None:
                        self._tasks.pop(task_id, None)
                    else:
                        self._tasks[task_id].apply_snapshot(snapshot)
                raise

    def _inspect_file(self, task, path, stat, *, verify_content=False, verify_gallery=False, baseline=False):
        """Check a live or private task. Return a change token for deferred commits."""
        if not stat_mode.S_ISREG(stat.st_mode) or not stat.st_size or (task.size and stat.st_size != task.size):
            self._archive_issue(task,'integrity','成品大小已改变，请重新下载')
            return
        times = stat.st_mtime_ns, stat.st_ctime_ns
        same = task.file_sha256 and (task.file_mtime_ns, task.file_ctime_ns) == times
        if same and not (verify_content or verify_gallery):
            return
        token = file_change_token(path, stat) if baseline else None
        if (task.wants_gallery and path.suffix.lower()=='.zip'
                and (verify_gallery or not task.file_sha256 or (verify_content and not task.expected_images))
                and (problem := self._gallery_problem(task, path, verify_content or verify_gallery))):
            self._archive_issue(task, 'incomplete_gallery', problem)
        elif task.file_sha256 or baseline:
            if same:
                if not verify_content:
                    return
                stamp = file_change_token(path, stat)
                if stamp is not None and stamp == task.file_change_token:
                    return
            checksum = file_digest(path)
            if task.file_sha256 and checksum != task.file_sha256:
                self._archive_issue(task,'integrity','本地文件已被替换，请重新下载原作品')
            else:
                task.file_sha256 = checksum
                task.file_mtime_ns, task.file_ctime_ns = times
                task.file_change_token = token if baseline else file_change_token(path, stat)
        elif verify_content:
            with path.open('rb'): pass
        return token

    def check_archive(self, task, *, persist=True, root=None, verify_content=False, verify_gallery=False, changes=None):
        with self._lock:
            if task.id in self._removal_tasks:
                if verify_content: raise ArchiveBusyError()
                return False
            if task.status != 'done' or not task.file: return False
            path = Path(task.file)
            root = root or (self._library.root if self._library else None)
            before = task.to_dict()
            try:
                if root and not path.resolve().is_relative_to(root): return False
                self._inspect_file(task, path, path.stat(), verify_content=verify_content, verify_gallery=verify_gallery)
                if vars(task) == before:
                    return True
            except FileNotFoundError:
                self._archive_issue(task,'missing_file','文件已移动或丢失，请重新下载')
            except OSError as exc:
                if verify_content: raise ArchiveBusyError() from exc
                return False
            if changes is not None:
                changes.setdefault(task.id, before)
            elif persist:
                try: self._save()
                except Exception:
                    task.apply_snapshot(before)
                    raise
            return task.status == 'done'

    @staticmethod
    def _gallery_problem(task, path, verify):
        verify_entries = not task.file_sha256 or (verify and not task.expected_images)
        count = gallery_originals(path, verify_contents=verify_entries)
        if not count:
            return '图集 ZIP 损坏或缺少有效原图，请重新下载'
        if count < task.expected_images:
            return f'图集应有 {task.expected_images} 张原图，归档仅有 {count} 张'
        return None

    def _identity_index(self):
        index = {}
        for task in self._tasks.values():
            index.setdefault(self._key(task), []).append(task)
        return index

    def _duplicate(self, key, exclude=None, *, wants_gallery=False, expected_images=0, index=None, changes=None,
                   report_busy=False):
        # Call under _lock; claims also run from engine threads.
        for other in (index.get(key, ()) if index is not None else self._tasks.values()):
            if other.id == exclude or self._key(other) != key:
                continue
            if other.id in self._removal_tasks:
                if report_busy: raise ArchiveBusyError()
                return other
            valid_file = False
            if other.status == 'done' and other.file:
                try:
                    path = Path(other.file)
                    if wants_gallery and path.suffix.lower() != '.zip':
                        continue
                    valid_file = self.check_archive(other, verify_content=True, changes=changes)
                    needed = max(expected_images, other.expected_images)
                    if (valid_file and needed and path.suffix.lower()=='.zip'
                            and (not other.wants_gallery or needed>other.expected_images)):
                        try: valid_file = gallery_originals(path) >= needed
                        except FileNotFoundError: valid_file = False
                        except OSError as exc: raise ArchiveBusyError() from exc
                except ArchiveBusyError:
                    if report_busy: raise
                    return other
            if other.status in STATUS_RESERVED or valid_file:
                return other
        return None

    def selection_states(self, items):
        """Resolve actual archived files for a completed source preview."""
        if self.history_pending or not items: return {}
        states = {}
        with self._change_tasks() as previous:
            index = self._identity_index()
            for item in items:
                key = media_identity(item['url'], item['platform'], item['id'])
                try:
                    owner = self._duplicate(key, index=index, changes=previous, report_busy=True,
                                            wants_gallery=item.get('kind')=='images',
                                            expected_images=item.get('image_count') or 0)
                except ArchiveBusyError:
                    continue
                if owner and owner.status=='done':
                    states[item['platform'],item['id']] = 'archived'
                elif any(t.status=='restricted' for t in index.get(key, ())):
                    states[item['platform'],item['id']] = 'restricted'
        return states

    def archive_live(self, path, meta):
        """Publish a validated local recording through the existing author library."""
        with self._change_tasks() as previous:
            if self._closing or not self._library:
                raise HistoryBusyError('资料库暂时不可用')
            meta = dict(meta)
            if meta.get('author_sec_uid'):
                old = next((t for t in self._tasks.values() if t.platform==meta['platform']
                            and t.author_sec_uid==meta['author_sec_uid'] and t.author_id),None)
                if old:
                    meta['author_id'] = old.author_id
                    meta['author_avatar'] = old.author_avatar
            task = Task(id=uuid.uuid4().hex[:8], status='done', source_kind='live', progress=100, **meta)
            if task.id in self._tasks:
                raise HistoryBusyError('请重新保存')
            task.identity = media_identity(task.url,task.platform,task.media_id)
            target = self._library.place(path,meta)
            task.file = str(target)
            task.relative_file = str(target.relative_to(self._library.root))
            task.size = target.stat().st_size
            task.index_pending = True
            previous[task.id] = None
            self._tasks[task.id] = task
        try:
            self._library.remove_original(path,target)
        except OSError:
            pass
        return task.id

    def retain_source(self, data, snapshot):
        """Bind a finished scan to one non-downloadable source, even before the first selection."""
        origin = snapshot['sources'][0]
        kind, canonical = origin['kind'], origin['url']
        raw = origin.get('input_url') or canonical
        platform = identity_metadata(canonical)['platform']
        keys = {media_identity(raw), media_identity(canonical)}
        if kind not in SOURCE_KINDS or identity_metadata(raw)['platform'] != platform:
            return None
        with self._change_tasks() as previous:
            if self._closing:
                return None
            matches = []
            for task in self._tasks.values():
                if task.status not in SOURCE_STATES or task.source_kind != kind or task.platform != platform:
                    continue
                resolved = task.source_url
                if not resolved and self._key(task) not in keys:
                    # Older share links stored the resolved profile only in their preview.
                    old = read_preview(data, task)
                    if old:
                        resolved = old['sources'][0]['url']
                if self._key(task) in keys or (resolved and media_identity(resolved) in keys):
                    matches.append(task)
            if matches:
                parent = max(matches, key=lambda t:(t.status=='selection_submitted',t.created_at,t.id))
                if parent.id in self._removal_tasks:
                    return None
            else:
                parent = Task(id=uuid.uuid4().hex[:8], url=raw, identity=media_identity(raw), platform=platform,
                              source_kind=kind, source_url=canonical, status='awaiting_selection',
                              error_kind='selection_required')
                if parent.id in self._tasks:
                    return None
                if kind == 'profile':
                    first = snapshot['items'][0]
                    for field in ('author', 'author_id', 'author_sec_uid', 'author_avatar'):
                        setattr(parent, field, origin.get(field) or first.get(field))
            bound = dict(snapshot, sources=[dict(origin, input_url=parent.url)])
            if not save_preview(data, parent, bound):
                return None
            if not matches:
                previous[parent.id] = None
                self._tasks[parent.id] = parent
            elif not parent.source_url:
                previous[parent.id] = parent.to_dict()
                parent.source_url = canonical
            return parent

    def submit(self, urls, metadata=None, *, busy=None, selections=(), checked_works=(), restricted=None, loop=None):
        created = []
        strengthened = {}
        blocked = set()
        batch_id = uuid.uuid4().hex
        with self._change_tasks() as previous:
            if self._closing:
                raise ValueError('软件正在退出，请重新打开后再添加任务')
            index = self._identity_index()
            for url in urls:
                meta = {**identity_metadata(url), **((metadata or {}).get(url) or {})}
                platform = meta.get('platform') or 'other'
                media_id = meta.get('media_id') or meta.get('id')
                key = media_identity(url, platform, media_id)
                kind = meta.get('source_kind')
                if not kind and not media_id and any(t.status in SOURCE_STATES for t in index.get(key, ())):
                    continue
                if kind in SOURCE_KINDS and not media_id:
                    canonical = meta.get('resolved_url') or url
                    keys = {key, media_identity(canonical)}
                    if any(t.source_kind == kind and t.status in SOURCE_STATES and
                           (self._key(t) in keys or (t.source_url and media_identity(t.source_url) in keys))
                           for t in self._tasks.values()):
                        continue
                    task = Task(id=uuid.uuid4().hex[:8], url=url, platform=platform, identity=key,
                                status='awaiting_selection', source_kind=kind, source_url=canonical,
                                error_kind='selection_required')
                    previous[task.id] = None
                    self._tasks[task.id] = task
                    created.append(task)
                    continue
                wants_gallery = platform == 'douyin' and meta.get('kind') == 'images'
                expected = meta.get('image_count') if wants_gallery else 0
                if not isinstance(expected, int) or expected < 0: expected = 0
                try:
                    owner = self._duplicate(key, wants_gallery=wants_gallery, expected_images=expected, index=index,
                                            changes=previous, report_busy=True)
                except ArchiveBusyError:
                    blocked.add(url)
                    if busy is not None: busy.add(url)
                    continue
                if owner:
                    if meta.get('author_avatar') and meta['author_avatar'] != owner.author_avatar:
                        previous.setdefault(owner.id, owner.to_dict())
                        owner.author_avatar = meta['author_avatar']
                    if (self._library and owner.status == 'done' and owner.platform == platform == 'douyin'
                            and owner.media_id == media_id and owner.relative_file and not owner.author_id
                            and meta.get('author_id') and meta.get('author_sec_uid')):
                        # Older CSVs have no account IDs. An exact archived work now ties them to its folder.
                        try:
                            self._library.remember_author({**meta, 'relative_file':owner.relative_file})
                        except (ValueError, OSError):
                            logging.warning('Could not restore creator folder for task %s', owner.id)
                    if owner.status in STATUS_RESERVED and wants_gallery and (not owner.wants_gallery or expected>owner.expected_images):
                        previous.setdefault(owner.id, owner.to_dict())
                        strengthened[owner.id] = owner
                        owner.wants_gallery, owner.expected_images = True, max(expected,owner.expected_images)
                    elif owner.status == 'done' and wants_gallery and expected>owner.expected_images:
                        # A fresh preview supplied the total and the local copy already passed the count check.
                        previous.setdefault(owner.id,owner.to_dict())
                        owner.wants_gallery, owner.expected_images = True, expected
                        owner.index_pending = bool(owner.relative_file)
                    continue
                if url not in checked_works and any(t.status=='restricted' for t in index.get(key, ())):
                    blocked.add(url)
                    if restricted is not None: restricted.add(url)
                    continue
                candidates = [t for t in index.get(key, ()) if re.fullmatch(r'[a-f0-9]{8}', t.id) and
                              (t.status in ('error', 'cancelled', 'restricted') or
                               (wants_gallery and t.status=='done' and t.file))]
                task = max(candidates, key=lambda t:(bool(t.relative_file), t.created_at), default=None)
                if task:
                    previous.setdefault(task.id, task.to_dict())
                    task.status, task.error, task.error_kind, task.note = 'queued', None, None, None
                    task.url, task.auto_retries, task.retryable = url, 0, False
                    task.retry_at = task.speed = task.eta = None
                    task.wants_gallery |= wants_gallery
                else:
                    task = Task(id=uuid.uuid4().hex[:8], url=url, platform=platform,
                                identity=key, media_id=media_id, wants_gallery=wants_gallery)
                    previous[task.id] = None
                    index.setdefault(key, []).append(task)
                task.batch_id = batch_id
                task.expected_images = max(task.expected_images, expected)
                for name in ('title', 'thumbnail', 'author', 'author_id', 'author_sec_uid', 'author_avatar'):
                    if meta.get(name): setattr(task, name, meta[name])
                task.published_at = meta.get('published_at') or meta.get('timestamp') or task.published_at
                self._tasks[task.id] = task
                created.append(task)
            for kind, source_urls, canonical, work_urls, author in selections:
                if blocked.intersection(work_urls): continue
                parents = [t for t in self._tasks.values() if t.source_kind == kind and t.status in SOURCE_STATES
                           and (self._key(t) in source_urls or (t.source_url and media_identity(t.source_url) in source_urls))]
                if not parents: continue
                owner = max(parents, key=lambda t:(t.status=='selection_submitted',t.created_at,t.id))
                previous.setdefault(owner.id,owner.to_dict())
                owner.source_url = canonical
                if author:
                    owner.author = author
                    owner.author_avatar = next((meta['author_avatar'] for work in work_urls
                        if (meta := (metadata or {}).get(work, {})).get('author_avatar') and meta.get('author')==author),
                        owner.author_avatar)
                owner.status, owner.error_kind, owner.error = 'selection_submitted', None, None
                owner.note = f'最近一次选择了 {len(work_urls)} 条作品，可在作品记录中查看状态'
                for other in parents:
                    if other is not owner:
                        self._merge_source(other, owner, previous)
            queued = [(t, self._generation.get(t.id)) for t in created if t.status == 'queued']
            # An HTTP submission runs on a worker thread. Freeze the response before
            # handing committed rows to the event loop that owns the asyncio.Queue.
            result = [Task.from_dict(t.to_dict()) for t in created] if loop else created
        self._dispatch_committed(queued, loop, strengthened.values())
        return result

    def _dispatch_committed(self, queued, loop, strengthened=()):
        # File checks and durable history commits may run on a worker. Queue
        # operations and timers always belong to the owning asyncio loop.
        if loop:
            loop.call_soon_threadsafe(self._dispatch_submission, strengthened, queued)
        else:
            self._dispatch_submission(strengthened, queued)

    def _dispatch_submission(self, strengthened, queued):
        for owner in strengthened:
            if owner.id in self._running: self._running[owner.id].expected_images = owner.expected_images
        for task, generation in queued:
            if (not self._closing and self._tasks.get(task.id) is task and task.status == 'queued'
                    and self._generation.get(task.id) == generation):
                self._enqueue(task)

    def _enqueue(self, task):
        self._cancel_undo(task.id)
        token = self._generation.get(task.id, 0) + 1
        self._generation[task.id] = token
        self._queue.put_nowait((task.id, token))
        self._ensure_workers()

    def _invalidate(self, task):
        self._generation[task.id] = self._generation.get(task.id, 0) + 1
        timer = self._retry_timers.pop(task.id, None)
        if timer: timer.cancel()
        task.retry_at = None

    def _cancel_undo(self, task_id):
        self._removal_holds.pop(task_id, None)
        pending = self._undo_pending.pop(task_id, None)
        if not self._undo_pending and self._undo_timer:
            self._undo_timer.cancel()
            self._undo_timer = None
        return pending is not None

    def _owns_undo(self, task_id):
        ticket = self._undo_pending.get(task_id)
        if not ticket:
            return False
        task, generation = ticket
        return (not self._closing and self._tasks.get(task_id) is task
                and self._generation.get(task_id) == generation and task.status in ('paused', 'pausing')
                and task_id not in self._removal_tasks and task_id not in self._pending_completions)

    def _resume_undo(self, batch, delay=0.25):
        # Use the normal transactional queue path. A transient lock rolls back
        # the task state, but must not consume this session's undo request.
        with self._lock:
            ready = set()
            for tid, ticket in list(batch.items()):
                if self._undo_pending.get(tid) is not ticket:
                    continue
                if not self._owns_undo(tid):
                    self._cancel_undo(tid)
                elif ticket[0].status == 'paused' and tid not in self._running:
                    ready.add(tid)
            resumed = 0
            if ready and not self.history_pending:
                try:
                    resumed = self._bulk_activate('paused', ready)['count']
                except OSError as exc:
                    logging.debug('Deferring undo until task history is writable: %s', exc)
                for tid in ready:
                    if tid in self._undo_pending and not self._owns_undo(tid):
                        self._cancel_undo(tid)
            if self._undo_pending and not self._undo_timer:
                self._undo_timer = asyncio.get_running_loop().call_later(delay, self._retry_undo, delay)
            return resumed

    def _retry_undo(self, delay):
        self._undo_timer = None
        self._resume_undo(self._undo_pending, min(3, delay * 2))

    def _stop_tasks(self, tasks, *, cancel=False, persist=True, holding=False):
        allowed = ('queued','paused','retrying') if cancel else ('queued','downloading','retrying')
        # A manual pause also cancels a delayed restart, even if the history
        # file is locked and the download itself is already paused.
        tasks = [task for task in tasks if task]
        stopped = 0
        for task in tasks:
            if not holding or task.id in self._undo_pending:
                stopped += self._cancel_undo(task.id)
        if (stopped or holding) and not any(task.status in allowed for task in tasks):
            return 0 if holding else stopped
        with self._change_tasks(persist=persist) as previous:
            selected = [task for task in tasks if task.status in allowed and task.id not in self._removal_tasks]
            for task in selected:
                previous[task.id] = task.to_dict()
                task.speed = task.eta = task.retry_at = None
                if cancel:
                    task.status, task.note = 'cancelled', '已取消，临时文件保留，可重试此任务'
                elif task.id in self._running:
                    task.status, task.note = 'pausing', '正在安全暂停，连接或合并结束后停止'
                else:
                    task.status, task.note = 'paused', '已暂停，点击继续可恢复原任务'
        for task in selected:
            self._invalidate(task)
            if holding:
                self._removal_holds[task.id] = (task, self._generation[task.id])
            if task.status == 'pausing': self._running[task.id].pause()
        return len(selected) + (0 if holding or cancel else stopped)

    def cancel(self, task_id):
        if self.history_pending:
            self._cancel_undo(task_id)
        return bool(self._stop_tasks([self.get(task_id)], cancel=True))

    def pause(self, task_id, *, persist=True):
        if self.history_pending and self._cancel_undo(task_id):
            return True
        return bool(self._stop_tasks([self.get(task_id)], persist=persist))

    def _prepare_retry(self, task, previous, *, index=None):
        if task.id in self._removal_tasks: raise ArchiveBusyError()
        if self._closing or task.id in self._running or task.source_kind in ('profile','collection'):
            return False
        if not re.fullmatch(r'[a-f0-9]{8}', task.id):
            previous.setdefault(task.id, task.to_dict())
            task.error = '历史任务标识不安全，请重新解析链接创建任务'
            return False
        other = self._duplicate(self._key(task), exclude=task.id, wants_gallery=task.wants_gallery,
                                expected_images=task.expected_images, index=index, changes=previous, report_busy=True)
        previous.setdefault(task.id, task.to_dict())
        if other:
            task.status = 'skipped'
            task.duplicate_of = other.id
            task.note = '该作品已有任务，已跳过重复下载'
            task.error = None
            return False
        task.status = 'queued'
        task.error = task.error_kind = task.retry_at = None
        task.speed = task.eta = None
        task.auto_retries = 0
        task.retryable = False
        task.note = '等待继续，下载时将检查已有临时文件'
        return True

    def _activate(self, task_id, allowed, loop):
        with self._change_tasks() as previous:
            task = self._tasks.get(task_id)
            if task is None or task.status not in allowed:
                return False
            activated = self._prepare_retry(task, previous)
            generation = self._generation.get(task_id)
        if activated:
            self._dispatch_committed([(task, generation)], loop)
        return activated

    def resume(self, task_id, *, loop=None):
        return self._activate(task_id, ('paused',), loop)

    def retry(self, task_id, *, loop=None):
        return self._activate(task_id, ('error', 'cancelled'), loop)

    def _merge_source(self, task, owner, previous):
        previous.setdefault(task.id,task.to_dict())
        task.status, task.duplicate_of = 'skipped', owner.id
        task.error = task.error_kind = None
        task.note = '已合并到同一来源的选作品记录'
        for alias in self._tasks.values():
            if alias.status=='skipped' and alias.source_kind in SOURCE_KINDS and alias.duplicate_of==task.id:
                previous.setdefault(alias.id,alias.to_dict())
                alias.duplicate_of = owner.id

    def mark_selection_sources(self, kinds):
        with self._change_tasks() as previous:
            owners = {}
            ordered = sorted(self._tasks.values(), key=lambda t:(t.status=='selection_submitted',t.created_at,t.id), reverse=True)
            for task in ordered:
                if task.id in self._removal_tasks: continue
                if task.status=='error' and task.error_kind=='download_restricted':
                    previous[task.id] = task.to_dict()
                    task.status, task.retryable = 'restricted', False
                kind = kinds.get(task.url) or task.source_kind
                if task.media_id or task.file or kind not in SOURCE_KINDS: continue
                if task.status=='error' or (task.status=='cancelled' and task.url in kinds):
                    previous.setdefault(task.id,task.to_dict())
                    task.status, task.source_kind, task.error_kind = 'awaiting_selection', kind, 'selection_required'
                    task.error = task.note = None
                    task.retryable = False
                if task.status not in SOURCE_STATES: continue
                key = kind, media_identity(task.source_url or task.url)
                if key in owners:
                    self._merge_source(task,owners[key],previous)
                else:
                    owners[key] = task
        self._source_migration_pending = False

    def pause_all(self, ids=None):
        return self._stop_tasks([t for t in self.list_tasks() if ids is None or t.id in ids])

    def _bulk_activate(self, status, ids=None, *, loop=None):
        with self._change_tasks() as previous:
            selected = [t for t in reversed(self.list_tasks()) if t.status == status and (ids is None or t.id in ids)
                        and not (status=='error' and (t.source_kind in ('profile','collection') or t.error_kind in ('download_restricted','recycle_unconfirmed')))]
            index = self._identity_index()
            activated = []
            busy = 0
            for task in selected:
                try:
                    if self._prepare_retry(task, previous, index=index): activated.append(task)
                except ArchiveBusyError:
                    busy += 1
            queued = [(t, self._generation.get(t.id)) for t in activated]
            result = {'count':len(activated), 'skipped':sum(t.status == 'skipped' for t in selected)}
        if queued:
            self._dispatch_committed(queued, loop)
        if busy: result['busy'] = busy
        return result

    def resume_all(self, ids=None, *, details=False, loop=None):
        result = self._bulk_activate('paused', ids, loop=loop)
        if details: return {k:v for k,v in result.items() if k == 'count' or v}
        return result['count']

    def retry_failed(self, *, loop=None):
        return self._bulk_activate('error', loop=loop)

    def _ensure_workers(self):
        if self._workers_started or self._closing: return
        self._workers_started = True
        for _ in range(self._concurrency):
            worker = asyncio.create_task(self._worker())
            self._workers.add(worker)
            worker.add_done_callback(self._workers.discard)

    def _claim(self, task, platform, media_id, *, persist=True, changes=None):
        with self._lock:
            key = media_identity(task.url, platform, media_id)
            other = self._duplicate(key, exclude=task.id, wants_gallery=task.wants_gallery,
                                    expected_images=task.expected_images, changes=changes)
            if other: raise DuplicateDownload(other.id)
            changed = task.identity != key or bool(media_id and task.media_id != media_id)
            task.identity = key
            if media_id: task.media_id = media_id
            if platform and platform != 'other': task.platform = platform
            if changed and persist: self._save()

    def _progress_for(self, task, control=None):
        def on_progress(percent, speed, eta):
            if control: control.checkpoint()
            if task.status == 'downloading':
                task.apply_snapshot({'progress': percent, 'speed': speed, 'eta': eta})
        on_progress.control = control or DownloadControl()
        return on_progress

    def _verify_returned_file(self, task):
        """Recognise an archived original put back in place before a retry."""
        try:
            path = Path(task.file).resolve()
            root = self._library.root
            if not path.is_relative_to(root) or (task.relative_file and (root/task.relative_file).resolve() != path):
                return None
            before = path.stat()
            if not stat_mode.S_ISREG(before.st_mode) or not before.st_size or before.st_size != task.size:
                return None
            stamp = file_change_token(path, before)
            if file_digest(path) != task.file_sha256:
                return None
            if path.suffix.lower() == '.mp4' and task.platform in ('douyin','other') and mp4_has_payload(path) is False:
                return None
            photos = gallery_originals(path) if task.platform == 'douyin' and path.suffix.lower() == '.zip' else None
            if photos == 0:
                return None
            after = path.stat()
            if (not os.path.samestat(before, after) or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns
                    or stamp != file_change_token(path, after)):
                return None
            return after, stamp, photos
        except (OSError, ValueError):
            return None

    def _completion_receipt(self, task_id):
        if self._library and self._persist_path and re.fullmatch(r'[a-f0-9]{8}', task_id):
            return Path(self._persist_path).parent/'pending-completions'/f'{task_id}.json'
        return None

    def _mark_done(self, task, source_file=None, originals=None):
        result = self._finish_attempts([(task, source_file, originals)])[task.id]
        if isinstance(result, DownloadError):
            raise result
        return result

    def _finish_attempts(self, entries):
        results, verified = {}, []
        with self._lock:
            for task, source_file, originals in entries:
                # A selection can raise the required count during indexing or batching.
                try:
                    task.verify_gallery(originals)
                except DownloadError as exc:
                    results[task.id] = exc
                    continue
                task.status, task.progress, task.error = 'done', 100.0, None
                task.speed = task.eta = task.retry_at = task.error_kind = None
                task.retryable = False
                verified.append((task, source_file))
            if not verified:
                return results
            try:
                self._save()
            except OSError:
                for task, source_file in verified:
                    self._defer_completion(task, source_file)
                    results[task.id] = False
            else:
                results.update((task.id, True) for task, _ in verified)
        return results

    def _defer_completion(self, task, source_file):
        # A verified archive is already on disk. Keep staging and resume just the commit.
        receipt = self._completion_receipt(task.id)
        if task.relative_file and Path(task.relative_file).parent != Path('.'):
            task.index_pending = True
        if receipt and task.relative_file and task.file_sha256:
            try:
                source = Path(source_file).resolve() if source_file else None
                name = source.name if source and source.parent == self._library.work/task.id else None
                raw = json.dumps({'task': task.to_dict(), 'source_name': name}, ensure_ascii=False)
                receipt.parent.mkdir(parents=True, exist_ok=True)
                write_snapshot(receipt, raw.encode('utf-8'))
            except (OSError, ValueError):
                logging.exception('Could not store the completion receipt for %s', task.id)
        self._pending_completions[task.id] = PendingCompletion(source_file, task.note)
        task.status, task.note = 'finalizing', COMPLETION_WAIT_NOTE

    def _recover_completion(self, task):
        if task.status != 'paused':
            return task
        receipt = self._completion_receipt(task.id)
        if receipt is None:
            return task
        try:
            data = json.loads(receipt.read_bytes())
            finished = Task.from_dict(data['task'])
            if ((finished.id, finished.url, finished.created_at, finished.attempts)
                    != (task.id, task.url, task.created_at, task.attempts)
                    or finished.status != 'done' or not finished.relative_file or not finished.file
                    or not re.fullmatch(r'[a-f0-9]{64}', finished.file_sha256 or '')):
                return task
            self._reanchor_file(finished)
            if finished.status != 'done':
                return task
            finished.identity = media_identity(finished.url, finished.platform, finished.media_id)
            finished.wants_gallery |= task.wants_gallery
            finished.expected_images = max(finished.expected_images, task.expected_images)
            source = None
            source_name = data.get('source_name')
            if isinstance(source_name, str) and Path(source_name).name == source_name:
                folder = self._library.work/task.id
                candidate = (folder/source_name).resolve()
                if candidate.parent == folder:
                    source = str(candidate)
            self._pending_completions[task.id] = PendingCompletion(source, finished.note, verify_content=True)
            finished.status, finished.note = 'finalizing', COMPLETION_WAIT_NOTE
            return finished
        except FileNotFoundError:
            return task
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logging.warning('Could not recover the completion receipt for %s', task.id, exc_info=True)
            return task

    async def _cleanup_archive(self, task, source_file):
        if self._library and source_file:
            try:
                await asyncio.to_thread(self._library.remove_original, source_file, task.file)
                await asyncio.to_thread(self._library.cleanup_completed_work, task.id, task.file)
            except Exception:
                logging.exception('Media saved; staging cleanup deferred')

    async def _flush_completions(self):
        for task_id, pending in list(self._pending_completions.items()):
            task = self._tasks[task_id]
            completed = Task.from_dict(task.to_dict())
            completed.status, completed.note = 'done', pending.note
            if self._library:
                try:
                    if completed.wants_gallery and Path(completed.file).suffix.lower() != '.zip':
                        self._archive_issue(completed, 'incomplete_gallery', '旧归档缺少图集原图，点击重试补齐')
                    else:
                        valid = await asyncio.to_thread(self.check_archive, completed, persist=False,
                                                        verify_content=pending.verify_content, verify_gallery=True)
                        if not valid and completed.status == 'done':
                            continue
                except ArchiveBusyError:
                    continue
            # A new selection can raise the required count while archive verification is in flight.
            with self._lock:
                if (task.wants_gallery, task.expected_images) != (completed.wants_gallery, completed.expected_images):
                    continue
                before = task.to_dict()
                task.apply_snapshot(vars(completed))
                try:
                    self._save()
                except OSError:
                    task.apply_snapshot(before)
                    continue
                del self._pending_completions[task_id]
            receipt = self._completion_receipt(task_id)
            if receipt:
                try:
                    receipt.unlink(missing_ok=True)
                except OSError:
                    logging.warning('Could not remove the committed completion receipt for %s', task_id)
            if task.status == 'done':
                await self._cleanup_archive(task, pending.source_file)

    def _can_advance(self, task, token, status):
        return not self._closing and task.status == status and self._generation.get(task.id) == token

    @staticmethod
    def _mark_duplicate(task, exc):
        task.status, task.duplicate_of = 'skipped', exc.task_id
        task.note, task.error = str(exc), None
        task.speed = task.eta = None

    async def _commit_together(self, commit, entry, delay=0):
        """Collect adjacent worker transitions on the loop, then share one durable save."""
        if commit not in self._transition_batches:
            async def flush():
                if delay:
                    await asyncio.sleep(delay)
                entries, _ = self._transition_batches.pop(commit)
                return await asyncio.to_thread(commit, entries)
            self._transition_batches[commit] = ([], asyncio.create_task(flush()))
        batch, writer = self._transition_batches[commit]
        batch.append(entry)
        return await asyncio.shield(writer)

    def _start_attempts(self, entries):
        with self._change_tasks() as previous:
            for task, token in entries:
                if not self._can_advance(task, token, 'queued'):
                    continue
                previous[task.id] = task.to_dict()
                task.status, task.note = 'downloading', None
                task.attempts += 1
                try:
                    self._claim(task, task.platform, task.media_id, persist=False, changes=previous)
                except DuplicateDownload as exc:
                    self._mark_duplicate(task, exc)

    async def _begin_attempt(self, task, token):
        while self._can_advance(task, token, 'queued'):
            try:
                await self._commit_together(self._start_attempts, (task, token))
                return self._can_advance(task, token, 'downloading')
            except HistoryBusyError:
                if not self._can_advance(task, token, 'queued'):
                    return False
                task.note = HISTORY_WAIT_NOTE
                await asyncio.sleep(HISTORY_RETRY_SECONDS)
        return False

    async def _finish_attempt(self, task, source_file, originals):
        task.status = 'finalizing'
        # Allow other concurrent transfers a short window to finish their file checks.
        if self._concurrency == 1:
            return await asyncio.to_thread(self._mark_done, task, source_file, originals)
        # Even an immediately available first file must let the other workers
        # dispatched in this turn join before starting the write.
        delay = .04 if len(self._running) > 1 else 0
        results = await self._commit_together(self._finish_attempts, (task, source_file, originals), delay)
        result = results[task.id]
        if isinstance(result, DownloadError):
            raise result
        return result

    async def _worker(self):
        while True:
            task_id, token = await self._queue.get()
            task = self.get(task_id)
            try:
                if not task:
                    continue
                control = None
                try:
                    if not await self._begin_attempt(task, token):
                        continue
                    control = DownloadControl(on_note=lambda message, t=task: setattr(t, 'note', message),
                        on_identity=lambda platform, media_id, t=task: self._claim(t, platform, media_id),
                        expected_images=task.expected_images)
                    self._running[task.id] = control
                    if self._library and task.file and task.file_sha256:
                        local = await asyncio.to_thread(self._verify_returned_file, task)
                        control.checkpoint()
                        if local:
                            state, stamp, photos = local
                            # A selection can raise the expected count while hashing.
                            if not task.wants_gallery or (photos or 0) >= max(1, task.expected_images):
                                task.file_mtime_ns, task.file_ctime_ns = state.st_mtime_ns, state.st_ctime_ns
                                task.file_change_token = stamp
                                if photos:
                                    task.wants_gallery = True
                                    task.expected_images = max(photos, task.expected_images)
                                task.index_pending = bool(task.relative_file and Path(task.relative_file).parent != Path('.'))
                                task.note = '已核对本地原文件'
                                await self._finish_attempt(task, None, photos)
                                continue
                    dest_dir = str(self._library.work/task.id) if self._library else task.id
                    result = await self._engine_factory(task.url).download(
                        task.url, dest_dir=dest_dir, progress_cb=self._progress_for(task, control))
                    control.checkpoint()
                    if result.media_id:
                        # A sibling may be flushing the history under this same
                        # lock. Do not stall unrelated requests while verifying IDs.
                        try:
                            await asyncio.to_thread(self._claim, task, task.platform, result.media_id, persist=False)
                        finally:
                            control.checkpoint()
                    originals = None
                    if task.platform=='douyin' and Path(result.file_path).suffix.lower()=='.zip':
                        originals = await asyncio.to_thread(gallery_originals, result.file_path)
                        control.checkpoint()
                        task.wants_gallery = True
                    task.verify_gallery(originals)
                    if originals: task.expected_images = max(task.expected_images, originals)
                    task.status = 'finalizing'
                    task.title, task.thumbnail = result.title, result.thumbnail
                    for name in ('author', 'author_id', 'author_sec_uid', 'author_avatar', 'media_id', 'published_at'):
                        if getattr(result, name, None): setattr(task, name, getattr(result, name))
                    if self._library:
                        final = await asyncio.to_thread(self._place_file, task, result.file_path, result.size_bytes)
                        task.file_sha256 = await asyncio.to_thread(file_digest,final)
                        stat = final.stat()
                        task.file_mtime_ns, task.file_ctime_ns = stat.st_mtime_ns, stat.st_ctime_ns
                        task.file_change_token = file_change_token(final, stat)
                        try:
                            await asyncio.to_thread(self.write_current_index, final.parent, task.id)
                            task.index_pending = False
                        except Exception:
                            task.index_pending = True
                            logging.exception('Media saved; author index update deferred')
                    else:
                        task.file, task.size = result.file_path, result.size_bytes
                    if await self._finish_attempt(task, result.file_path, originals):
                        await self._cleanup_archive(task, result.file_path)
                except DownloadPaused:
                    task.status, task.note = 'paused', '已暂停，临时文件已保留，点击继续可恢复'
                    task.speed = task.eta = task.retry_at = None
                    task.error = None
                    self._save()
                except DuplicateDownload as exc:
                    self._mark_duplicate(task, exc)
                    self._save()
                except Exception as exc:
                    if control and control.event.is_set():
                        task.status, task.note = 'paused', '已暂停，临时文件保留'
                        task.error = None
                    else:
                        task.status, task.error = 'error', str(exc) if isinstance(exc, DownloadError) else f'下载失败：{exc}'
                        task.error_kind = getattr(exc, 'category', None)
                        task.retryable = bool(getattr(exc, 'retryable', False))
                        if not task.error_kind or task.error_kind == 'unknown':
                            task.error_kind, task.retryable = _error_kind(exc)
                        if task.error_kind=='download_restricted':
                            task.status, task.retryable = 'restricted', False
                        if task.error_kind=='incomplete_gallery' and task.relative_file: task.index_pending = True
                        logging.warning('Download attempt failed: task=%s platform=%s attempt=%d kind=%s cause=%s',
                                        task.id, task.platform, task.attempts, task.error_kind,
                                        type(exc.__cause__ or exc).__name__)
                        if task.retryable and task.auto_retries < len(self._retry_delays) and not self._closing:
                            delay = self._retry_delays[task.auto_retries]
                            task.auto_retries += 1
                            task.status, task.retry_at = 'retrying', time.time()+delay
                            task.note = f'临时网络错误，{delay:g} 秒后自动重试（{task.auto_retries}/{len(self._retry_delays)}）'
                            self._retry_timers[task.id] = asyncio.create_task(self._retry_later(task, token, delay))
                    task.speed = task.eta = None
                    self._save()
                finally:
                    if control is not None and self._running.get(task.id) is control:
                        self._running.pop(task.id, None)
            except Exception:
                logging.exception('Unable to persist task transition; staging is preserved')
            finally:
                self._queue.task_done()

    async def _retry_later(self, task, token, delay):
        try:
            await asyncio.sleep(delay)
            while self._can_advance(task, token, 'retrying'):
                try:
                    with self._change_tasks() as previous:
                        previous[task.id] = task.to_dict()
                        task.status, task.retry_at = 'queued', None
                        if task.note == HISTORY_WAIT_NOTE:
                            task.note = None
                    self._enqueue(task)
                    return
                except HistoryBusyError:
                    task.note = HISTORY_WAIT_NOTE
                    task.retry_at = None
                    await asyncio.sleep(HISTORY_RETRY_SECONDS)
        except Exception:
            task.status = 'error'
            task.error = '自动重试未能保存，请检查磁盘空间或目录权限后手动重试'
            task.error_kind, task.retryable, task.retry_at = 'filesystem', False, None
            task.note = '临时文件已保留，任务没有继续下载'
            try: self._save()
            except OSError: logging.exception('Unable to persist retry failure')
        finally:
            if self._retry_timers.get(task.id) is asyncio.current_task():
                self._retry_timers.pop(task.id, None)

    def stop_undo_resumes(self):
        if self._undo_timer:
            self._undo_timer.cancel()
            self._undo_timer = None
        self._removal_holds.clear()
        self._undo_pending.clear()

    async def shutdown(self, timeout=12):
        self._closing = True
        self.stop_undo_resumes()
        if self.history_pending: return True  # Opening a locked library never grants permission to replace it.
        try: self.pause_all()
        except OSError:
            # At exit, stop writers even when Windows is holding the history file.
            # Last committed active entries will be offered as paused on restart.
            self._stop_tasks(self.list_tasks(), persist=False)
            logging.warning('History is unavailable while stopping downloads')
        # Do not cancel a live to_thread writer. It must acknowledge pause first.
        deadline = asyncio.get_running_loop().time() + timeout
        while self._running and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(.05)
        if not self._running:
            for worker in list(self._workers): worker.cancel()
            if self._workers: await asyncio.gather(*self._workers, return_exceptions=True)
        try: self._save()
        except OSError: logging.warning('Leaving the last committed history intact on exit')
        return not self._running

    def stop_maintenance(self):
        self._maintenance_stop.set()
        self._first_restore.set()

    def _place_file(self, task, source, size):
        # Publish the new owner before another thread can reserve this destination.
        with self._library._lock:
            final = self._library.place(source, task.to_dict())
            task.file, task.size = str(final), size
            task.relative_file = final.relative_to(self._library.root).as_posix()
            return final

    def write_current_index(self, folder, completing=None):
        # Acquire the writer before taking the snapshot so an older CSV cannot win.
        with self._index_writer:
            with self._lock:
                rows = [task.to_dict() for task in self._tasks.values()]
            self._indexed_completions.intersection_update(row['id'] for row in rows if row['status'] == 'finalizing')
            if completing is not None:
                self._indexed_completions.add(completing)
            for row in rows:
                if row['id'] in self._indexed_completions:
                    row['status'] = 'done'
            self._library.write_indexes(rows, folder)

    def _check_archive_batch(self, tasks):
        """Keep disk scans and hashes out of the queue lock. Publish a checked batch once."""
        updates = []
        complete = True
        root = self._library.root
        for task in tasks:
            if self._maintenance_stop.is_set():
                break
            with self._lock:
                if (self._tasks.get(task.id) is not task or task.id in self._removal_tasks
                        or task.status != 'done' or not task.file):
                    continue
                before = task.to_dict()
            path = Path(before['file'])
            try:
                if not path.resolve().is_relative_to(root):
                    continue
                state = path.stat()
                checked = Task.from_dict(before)
                token = self._inspect_file(checked, path, state, baseline=True)
            except FileNotFoundError:
                state = token = None
                checked = Task.from_dict(before)
                self._archive_issue(checked,'missing_file','文件已移动或丢失，请重新下载')
            except OSError:
                complete = False
                continue  # Temporary access errors are not evidence of corruption.
            if vars(checked) != before:
                updates.append((task, before, checked, path, state, token))
        if not updates:
            return complete

        with self._change_tasks() as previous:
            for task, before, checked, path, state, token in updates:
                if (self._tasks.get(task.id) is not task or task.id in self._removal_tasks
                        or vars(task) != before):
                    complete = False
                    continue
                try:
                    if not path.resolve().is_relative_to(root):
                        continue
                    now = path.stat()
                    if (state is None or not os.path.samestat(state,now) or state.st_size!=now.st_size
                            or state.st_mtime_ns!=now.st_mtime_ns or state.st_ctime_ns!=now.st_ctime_ns
                            or (token is not None and file_change_token(path,now)!=token)):
                        complete = False
                        continue
                except FileNotFoundError:
                    if state is not None:
                        complete = False
                        continue
                except OSError:
                    complete = False
                    continue
                previous[task.id] = before
                task.apply_snapshot(vars(checked))
        return complete

    def _repair_pending_indexes(self):
        """Repair each folder independently, then persist successful flags in one commit."""
        with self._lock:
            candidates = [(t, t.to_dict()) for t in self._tasks.values()
                          if t.index_pending and t.relative_file and t.id not in self._pending_completions
                          and t.id not in self._removal_tasks]
        pending = {}
        root = self._library.root
        for task, before in candidates:
            folder = (root/Path(before['relative_file']).parent).resolve()
            if folder != root and folder.is_relative_to(root):
                pending.setdefault(folder, []).append((task, before))
        written = []
        for folder, group in pending.items():
            if self._maintenance_stop.is_set():
                break
            try: self.write_current_index(folder)
            except (OSError,ValueError): continue
            written.extend(group)
        if written:
            with self._change_tasks() as previous:
                for task, before in written:
                    if (self._tasks.get(task.id) is task and vars(task)==before
                            and task.id not in self._removal_tasks and task.id not in self._pending_completions):
                        previous[task.id] = before
                        task.index_pending = False

    def _restore_pending_history(self):
        """Validate off the event loop. Never expose a partial queue, even on a retry."""
        try:
            loaded = self._read_history()
            if self._maintenance_stop.is_set() or self._closing:
                return
            staged = TaskManager(self._engine_factory, persist_path=self._persist_path, defer_history=True)
            staged._library, staged._dest_root = self._library, self._dest_root
            staged._load_history(loaded)
        except (OSError, ValueError, TypeError) as exc:
            with self._lock:
                self.history_notice = (str(exc) if isinstance(exc, HistoryBusyError)
                                       else '历史文件暂时无法读取，解除占用后会自动重试。')
            return
        with self._lock:
            if self._closing or self._maintenance_stop.is_set() or not self.history_pending:
                return
            self.history_notice = staged.history_notice
            if staged.history_pending:
                return
            self._tasks = staged._tasks
            self._pending_completions = staged._pending_completions
            self._source_migration_pending = staged._source_migration_pending
            self.history_pending = False
            # Finish any interrupted removal before the first full snapshot.
            if self.recover_removals:
                self.recover_removals()

    async def _maintain_archive_files(self, watch, restoring):
        # A restore already verified each saved file. Do not consume the first
        # watch pass until the next tick, so edits made during restore are seen.
        if not restoring and not await asyncio.to_thread(watch.need_scan):
            return
        archived = [t for t in await asyncio.to_thread(self.list_tasks)
                    if t.status=='done' and t.file and not (restoring and t.file_sha256)]
        for start in range(0, len(archived), 32):
            if self._maintenance_stop.is_set():
                return
            if not await asyncio.to_thread(self._check_archive_batch, archived[start:start+32]):
                watch.invalidate()  # Busy or racing files need another pass even on a quiet drive.

    async def maintain_library(self, on_restored=None):
        """Repair pending CSV writes and baseline older files off the UI thread."""
        watch = ArchiveWatch(self._library.root) if self._library else None
        try:
            await self._maintenance_loop(on_restored, watch)
        finally:
            if watch is not None:
                watch.close()

    async def _maintenance_loop(self, on_restored, watch):
        while not self._maintenance_stop.is_set():
            try:
                restoring = self.history_pending
                if restoring:
                    try:
                        await asyncio.to_thread(self._restore_pending_history)
                    finally:
                        # The event belongs to the server loop, not the disk worker.
                        self._first_restore.set()
                    if self._maintenance_stop.is_set():
                        return
                    if not self.history_pending and on_restored:
                        await asyncio.to_thread(on_restored)
                elif self.recover_removals:
                    await asyncio.to_thread(self.recover_removals)
                await self._flush_completions()
                if not self.history_pending and self._source_migration_pending:
                    await asyncio.to_thread(self.mark_selection_sources, {})
                if watch is not None:
                    await self._maintain_archive_files(watch, restoring)
                    if self._maintenance_stop.is_set():
                        return
                    await asyncio.to_thread(self._repair_pending_indexes)
            except (OSError,ValueError):
                if watch is not None:
                    watch.invalidate()
                logging.exception('Library maintenance will retry')
            try: await asyncio.wait_for(self._maintenance_stop.wait(),timeout=3)
            except asyncio.TimeoutError: pass

    def _save(self):
        if not self._persist_path: return
        with self._lock:
            if self.history_pending: raise HistoryBusyError(self.history_notice)
            path = Path(self._persist_path)
            raw = encode_history(self._tasks.values())
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                write_history(path,raw)
            except PermissionError as exc:
                raise HistoryBusyError('任务记录暂时无法保存，请关闭占用程序或检查数据目录权限后重试') from exc

    def _read_history(self):
        return load_rows(Path(self._persist_path), self._library.root if self._library else None)

    def _load_history(self, loaded=None):
        if not self._persist_path: return
        try:
            rows, self.history_notice = loaded if loaded is not None else self._read_history()
        except OSError as exc:
            self.history_pending = True
            self.history_notice = (str(exc) if isinstance(exc, HistoryBusyError)
                                   else '历史文件暂时无法读取，可能正被其他程序占用。文件可读取后会自动恢复任务列表')
            return
        self.history_pending = False
        complete = False
        try:
            affected = set()
            metadata_changed = False
            archived = {}
            checks = RestoreCache(self._library.data) if self._library else None
            # Group the small metadata reads together instead of seeking back
            # and forth between the media cache and a different movie each time.
            restored = []
            for row in rows:
                task = Task.from_dict(row)
                task.identity = media_identity(task.url, task.platform, task.media_id)
                if task.status in STATUS_ACTIVE or task.status == 'paused':
                    task.status = 'paused'
                    task.note = '上次未完成的任务已恢复，点击继续；将检查服务器是否支持续传'
                    task.error = None
                    task.speed = task.eta = task.retry_at = None
                elif task.status not in STATUS_TERMINAL:
                    task.status, task.error = 'error', '无法识别的历史任务状态，可重试'
                restored.append(task)
            if checks:
                works = [t for t in restored if t.platform=='douyin' and (t.file or t.wants_gallery)]
                for task, meta in checks.metadata_rows(works):
                    if meta.get('author_avatar') and not task.author_avatar:
                        task.author_avatar = meta['author_avatar']
                        metadata_changed = True
                    if meta.get('image_count') and not task.expected_images:
                        task.wants_gallery, task.expected_images = True, meta['image_count']
                        metadata_changed = True
                    if (meta.get('author_sec_uid') and task.relative_file and task.file
                            and task.author_id in (None,'',meta.get('author_id'),meta['author_sec_uid'])):
                        if not task.author_sec_uid or not task.author_id:
                            task.author_sec_uid = meta['author_sec_uid']
                            task.author_id = meta.get('author_id') or task.author_sec_uid
                            metadata_changed = True
                    if task.file and Path(task.file).suffix.lower()=='.zip' and not task.wants_gallery:
                        task.wants_gallery = True
                        metadata_changed = True

            # Workers own one private row each. Receipt recovery, deduplication,
            # indexing and publication stay on this thread in history order.
            content_lock = threading.Lock()
            def inspect_row(task):
                path = self._reanchor_file(task)
                if not checks or task.status != 'done' or not task.file:
                    return None
                if task.wants_gallery and path and path.suffix.lower() != '.zip':
                    self._archive_issue(task,'incomplete_gallery','旧归档缺少图集原图，点击重试补齐')
                    return False
                return self._check_restored_archive(task, path, checks, content_lock)

            for task, verified in ordered_reads(restored, inspect_row):
                task = self._recover_completion(task)
                if verified is not None:
                    if verified and task.relative_file:
                        key = self._key(task), os.path.normcase(task.file)
                        if task.status=='done' and key in archived:
                            task.status, task.duplicate_of = 'skipped', archived[key]
                            task.note, task.index_pending = '已合并到同一作品的归档记录', True
                        elif task.status=='done':
                            archived[key] = task.id
                    if task.index_pending: affected.add(Path(task.file).parent)
                self._tasks[task.id] = task
            complete = True
            if self._library:
                checks.finish()
                try:
                    self._library.remember_authors(vars(t) for t in self._tasks.values() if t.file and t.relative_file)
                except (OSError, ValueError):
                    logging.warning('Could not restore creator folder aliases from history')
            if affected or self.history_notice or metadata_changed:
                self._save()
                records = [task.to_dict() for task in self._tasks.values()]
                for folder in affected:
                    if folder == self._library.root:
                        continue  # Older flat downloads do not have an author index.
                    try:
                        self._library.write_indexes(records, folder)
                    except (OSError, ValueError):
                        logging.exception('Could not refresh author index for recovered history')
            self.mark_selection_sources({})
        except (json.JSONDecodeError, OSError):
            if not complete:
                self._tasks.clear()
                self._pending_completions.clear()
                self.history_pending = True
                self.history_notice = '作品记录尚未读完，正在重试。'
            logging.exception('Could not read or update history or its author index')

    def _check_restored_archive(self, task, path, checks, content_lock):
        """Check the private startup row using the path just resolved by _reanchor_file."""
        if path is None:
            return False
        try:
            state = path.stat()
            # Full hashes and ZIP checks can be large. Never run several
            # of these at once, even on a disk with very slow small reads.
            with content_lock:
                self._inspect_file(task, path, state, verify_gallery=True)
            if (task.status=='done' and task.platform in ('douyin','other')
                    and path.suffix.lower()=='.mp4' and checks.broken_video(task, path, state)):
                self._archive_issue(task,'integrity','旧版保存的 MP4 不完整，点击重试可重新下载')
                task.index_pending = True
        except FileNotFoundError:
            self._archive_issue(task,'missing_file','文件已移动或丢失，请重新下载')
        except OSError:
            return False  # Offline storage and access errors do not establish corruption.
        return task.status=='done'

    def _reanchor_file(self, task):
        if not task.file or not self._dest_root: return
        if task.relative_file:
            candidate = (Path(self._dest_root)/task.relative_file).resolve()
        else:
            candidate = Path(task.file).resolve()
            if candidate.is_relative_to(self._library.root):
                return candidate
            # Legacy layout, including libraries moved to a new drive.
            candidate = (self._library.root/task.id/Path(task.file).name).resolve()
        if not candidate.is_relative_to(self._library.root):
            task.status, task.error = 'error', '历史文件路径超出下载目录'
            return
        task.file = str(candidate)
        return candidate
