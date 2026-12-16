"""Plan a creator removal from library records, then apply only the reviewed scope."""
from collections import defaultdict
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time

from .history import HistoryBusyError
from .library import file_digest
from .recycle import recycle_file
from .removal_journal import RemovalJournal, file_stamp, plain_under, task_identity
from .selection_preview import creator_previews
from .tasks import SOURCE_STATES, STATUS_ACTIVE, Task

_MEDIA = {'.mp4','.m4v','.mkv','.webm','.mov','.flv','.avi','.ts','.mp3','.m4a','.aac',
          '.wav','.opus','.ogg','.flac','.zip','.jpg','.jpeg','.webp','.png','.gif'}

class RemovalChanged(ValueError):
    pass


class CreatorRemoval:
    def __init__(self, manager, preferences, recycle=recycle_file):
        self.manager = manager
        self.preferences = preferences
        self.library = manager._library
        self.recycle = recycle
        self.secret = secrets.token_bytes(32)
        self.journal = RemovalJournal(self.library)
        self._pending = {}
        self._held = {}
        self._busy = set()
        self._scan_receipts = True
        self._unreadable = False
        self._recovery_lock = threading.Lock()
        self.manager.recover_removals = self.recover_pending

    def _members(self, platform, key, all_tasks, previews):
        tasks = [t for t in all_tasks if t.platform == platform]
        identities = defaultdict(set)
        for t in tasks:
            identity = t.author_id or t.author_sec_uid
            if t.author and identity:
                identities[t.author].add(identity)
        def owner(name, identity):
            known = identities[name]
            return platform + ':' + (identity or (next(iter(known)) if len(known)==1 else name))
        selected, profiles = [], set()
        for t in tasks:
            if t.id in previews:
                # Keep a mixed-author selection source available to its other authors.
                owners = {owner(a['name'],a['id']) for a in previews[t.id]}
            else:
                parts = re.split(r'[\\/]',t.relative_file or '')
                name = t.author or (re.sub(r'（[^）]+）$','',parts[0]) if len(parts)>1 else '')
                identity = t.author_id or t.author_sec_uid
                if not name and not identity and t.status in SOURCE_STATES:
                    identity = t.url or t.id
                owners = {owner(name,identity)}
            if owners == {key}:
                selected.append(t)
                if t.source_kind=='profile': profiles.add(t.url)
                if t.author_sec_uid and platform=='douyin':
                    profiles.add('https://www.douyin.com/user/'+t.author_sec_uid)
        return selected,profiles

    def _path(self, task):
        root = self.library.root
        relative = Path(task.relative_file) if task.relative_file else None
        linked = Path(task.file) if task.file else None
        if relative and (relative.anchor or '..' in relative.parts): return None
        p = root/relative if relative else linked
        if not p: return None
        if not p.is_absolute(): p = root/p
        if not plain_under(p,root): return None
        if linked and (linked if linked.is_absolute() else root/linked)!=p: return None
        if p.suffix.lower() not in _MEDIA: return None
        return p

    def _temporary(self, task):
        if not re.fullmatch(r'[0-9a-fA-F]{8}',task.id): return
        root=self.library.work
        folder=root/task.id
        if not plain_under(folder,root) or not folder.is_dir(): return
        stems=[]
        if task.media_id and re.fullmatch(r'[A-Za-z0-9_-]{1,160}',task.media_id):
            stems.append(re.escape(task.media_id)+r'(?:\.f[A-Za-z0-9_-]{1,64}|\.temp)?')
        if task.wants_gallery:
            stems.extend([r'\d{2,6}', r'(?:\d{2,6}-)?motion', 'soundtrack'])
        if not stems: return
        base='(?:'+'|'.join(stems)+r')\.(?:mp4|m4v|mkv|webm|mov|flv|m4a|mp3|aac|ogg|opus|wav|flac|zip|jpe?g|webp|png|avif|heic|gif)'
        file_pattern=re.compile(base+r'(?:\.part(?:-Frag\d+(?:\.part)?)?|\.ytdl|\.tmp|\.(?:part|complete)\.json(?:\.tmp)?)?\Z')
        ranges=re.compile(base+r'\.ranges\Z')
        for child in folder.iterdir():
            if not plain_under(child,root): continue
            if file_pattern.fullmatch(child.name) and child.is_file():
                yield child
            elif ranges.fullmatch(child.name) and child.is_dir():
                for piece in child.iterdir():
                    if re.fullmatch(r'(?:\d{8}\.(?:chunk|part)|state\.json(?:\.tmp)?)',piece.name) and plain_under(piece,root) and piece.is_file():
                        yield piece

    @staticmethod
    def _task_state(task):
        return (task.id, *task_identity(task), task.status, task.file, task.relative_file, task.size,
                task.file_sha256, task.author_id, task.author_sec_uid, task.media_id, task.wants_gallery)

    def _foreign_links(self, tasks, selected, paths):
        """Find competing owners using the recorded names only. Do not stat an unrelated archive."""
        if not paths:
            return set()
        root = str(self.library.root)
        by_name = {os.path.normcase(str(p)): p for p in paths}
        shared = set()
        for task in tasks:
            if task.id in selected:
                continue
            for raw in (task.relative_file, task.file):
                if raw:
                    name = os.path.normcase(os.path.normpath(os.path.join(root, raw)))
                    if name in by_name:
                        shared.add(by_name[name])
        return shared

    def _plan(self, platform, key):
        manager = self.manager
        with manager._lock:
            if manager.history_pending:
                raise HistoryBusyError(manager.history_notice)
            tasks = [Task(**vars(t)) for t in manager._tasks.values()]
            running = set(manager._running) | set(manager._pending_completions)
        previews = creator_previews(self.library.data, [t for t in tasks if t.platform == platform and t.status in SOURCE_STATES])
        chosen, profiles = self._members(platform, key, tasks, previews)
        ids = {t.id for t in chosen}
        links = defaultdict(list)
        for task in chosen:
            if task.file or task.relative_file:
                path = self._path(task)
                if path:
                    links[path].append(task)
        shared = self._foreign_links(tasks, ids, links)
        files, folders = {}, set()
        protected = len(shared)
        for path, owners in links.items():
            if path.parent != self.library.root:
                folders.add(path.parent)
            if path in shared:
                continue
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(info.st_mode) or not any(t.status == 'done' for t in owners)
                    or any(t.size is not None and t.size != info.st_size for t in owners)):
                protected += 1
                continue
            files[path] = (file_stamp(path), owners, False)
        active = sum(t.status in STATUS_ACTIVE or t.id in running for t in chosen)
        archives = len(files)
        if not active:
            for task in chosen:
                for path in self._temporary(task):
                    files[path] = (file_stamp(path), [task], True)
        snapshot = [platform, key, sorted(self._task_state(t) for t in chosen),
                    sorted((str(p), stamp, sorted(t.id for t in owners)) for p,(stamp,owners,_) in files.items())]
        token = hmac.digest(self.secret, json.dumps(snapshot, ensure_ascii=False).encode(), 'sha256').hex()
        pins = {key} | {p['key'] for p in self.preferences.get()['pinned_creators'] if isinstance(p, dict)
                        and p.get('platform') == platform and p.get('profile_url') in profiles}
        plan = dict(token=token, tasks=len(chosen), files=len(files), archives=archives,
                    temporary=len(files)-archives, active=active, protected=protected)
        return plan, chosen, files, folders, pins, previews

    def preview(self, platform, key):
        with self.manager._lock:
            if key in self._busy or key in self._pending:
                raise HistoryBusyError('该博主的清理记录正在同步，请稍后再试')
        return self._plan(platform, key)[0]

    def _record(self, key, tasks, files, folders, pins, remove_tasks):
        items = []
        for path, (stamp, owners, temporary) in files.items():
            root = self.library.work if temporary else self.library.root
            items.append(dict(relative=path.relative_to(root).as_posix(), temporary=temporary,
                              owners=[t.id for t in owners], stamp=list(stamp), state='waiting'))
        return dict(version=1, operation=secrets.token_hex(16), key=key, time=int(time.time()*1000), tasks={t.id:task_identity(t) for t in tasks},
                    remove_tasks=remove_tasks, files=items, pins=sorted(pins),
                    folders=sorted(p.relative_to(self.library.root).as_posix() for p in folders))

    def _reserve(self, record, scope=None):
        key, manager = record['key'], self.manager
        if key in self._held:
            return
        ids = set(record['tasks'])
        paths = {self.journal.location(item)[1] for item in record['files'] if not item['temporary']}
        with manager._lock:
            if manager.history_pending:
                raise HistoryBusyError(manager.history_notice)
            if scope:
                platform, chosen, previews = scope
                live, _ = self._members(platform, key, manager._tasks.values(), previews)
                if sorted(map(self._task_state, live)) != sorted(map(self._task_state, chosen)):
                    raise RemovalChanged('任务或文件已变化，请重新核对。')
            if (ids & (manager._removal_tasks | manager._running.keys() | manager._pending_completions.keys())
                    or any(t.id in ids and t.status in STATUS_ACTIVE for t in manager._tasks.values())):
                raise RemovalChanged('该博主有运行中或正在清理的任务，请稍后再试。')
            manager._removal_tasks.update(ids)
        try:
            with self.library._lock:
                if self.library.removal_paths & paths:
                    raise RemovalChanged('文件正在清理，请稍后再试。')
                self.library.removal_paths.update(paths)
        except BaseException:
            with manager._lock:
                manager._removal_tasks.difference_update(ids)
            raise
        self._held[key] = ids, paths
        if scope:
            with manager._lock:
                if self._foreign_links(manager._tasks.values(), ids, paths):
                    raise RemovalChanged('文件已有其他博主引用，请重新核对。')

    def _release(self, key):
        held = self._held.pop(key, None)
        if held:
            ids, paths = held
            with self.library._lock:
                self.library.removal_paths.difference_update(paths)
            with self.manager._lock:
                self.manager._removal_tasks.difference_update(ids)

    def _move_files(self, record, files):
        for index, item in enumerate(record['files']):
            root, path = self.journal.location(item)
            stamp, owners, temporary = files[path]
            try:
                if not plain_under(path, root) or file_stamp(path) != stamp:
                    raise OSError('文件已变化')
                digests = {t.file_sha256 for t in owners if not temporary and t.file_sha256
                           and (t.file_mtime_ns,t.file_ctime_ns) != stamp[-2:]}
                if digests and digests != {file_digest(path)}:
                    raise OSError('文件内容已变化')
            except OSError:
                self.journal.mark(record, index, 'failed')
                continue
            self.journal.mark(record, index, 'started')
            try:
                if not plain_under(path, root) or file_stamp(path) != stamp:
                    raise OSError('文件已变化')
                self.recycle(path)
            except OSError:
                state = 'failed' if self.journal.source_state(item) == 'same' else 'review'
            else:
                state = 'recycled'
            self.journal.mark(record, index, state)

    def _finish(self, record):
        manager = self.manager
        key = record['key']
        self.journal.reconcile(record)
        record['sealed'] = True
        self.journal.save(record)
        recycled = sum(item['state'] == 'recycled' for item in record['files'])
        problems = [item for item in record['files'] if item['state'] != 'recycled']
        with manager._lock:
            if manager.history_pending:
                raise HistoryBusyError(manager.history_notice)
            changed = any(tid in manager._tasks and task_identity(manager._tasks[tid]) != identity
                          for tid, identity in record['tasks'].items())
            self.journal.reflect(record, manager._tasks)
            removed = {}
            if record['remove_tasks'] and not problems and not changed:
                for tid in record['tasks']:
                    if tid in manager._tasks:
                        removed[tid] = manager._tasks.pop(tid)
            try:
                manager._save()
            except (OSError, ValueError):
                # Keep confirmed outcomes visible even if the metadata commit fails.
                manager._tasks.update(removed)
                raise
        self.journal.write_indexes(manager, record)
        if problems or changed:
            review = sum(item['state'] == 'review' for item in problems)
            notes = [f'已回收 {recycled} 个文件']
            if len(problems) > review:
                notes.append(f'{len(problems)-review} 个文件未回收，请重新核对')
            if review:
                notes.append(f'{review} 个文件的回收结果待核对，请查看回收站和原位置')
            if changed:
                notes.append('任务已变化，请重新核对')
            result = dict(ok=False, recycled=recycled, removed=0, message='。'.join(notes)+'。任务记录已保留。')
        else:
            prefs = self.preferences.remove_creator(key, record['pins'], record['time'])
            result = dict(ok=True, recycled=recycled, removed=len(record['tasks']) if record['remove_tasks'] else 0,
                          preferences=prefs)
            with manager._lock:
                manager.creator_revision += 1
        self.journal.clear(record)
        return result

    def _update_notice(self):
        if self._unreadable:
            self.manager.removal_notice = '有清理记录暂时无法读取，请检查数据目录，软件将重试。'
        elif self._pending:
            recycled = sum(item['state'] == 'recycled' for record in self._pending.values() for item in record['files'])
            self.manager.removal_notice = (f'已回收 {recycled} 个文件，记录待同步。' if recycled else '博主清理记录待同步。') + '软件将自动重试。'
        else:
            self.manager.removal_notice = ''

    def _defer(self, record):
        with self.manager._lock:
            self._pending[record['key']] = record
            self.journal.reflect(record, self.manager._tasks)
            for tid, identity in record['tasks'].items():
                task = self.manager._tasks.get(tid)
                if task and task_identity(task) == identity and task.error_kind == 'recycled_file':
                    task.note = '已回收，记录待同步'
            self._update_notice()
        recycled = sum(item['state'] == 'recycled' for item in record['files'])
        return dict(ok=False, pending=True, recycled=recycled, removed=0,
                    message=(f'已回收 {recycled} 个文件，记录待同步。' if recycled else '清理记录待同步。')+'软件会自动重试。')

    def apply(self, platform, key, token, remove_tasks, remove_files):
        manager = self.manager
        with manager._lock:
            if key in self._busy or key in self._pending:
                raise HistoryBusyError('该博主的清理记录正在同步，请稍后再试')
            self._busy.add(key)
        try:
            if self.journal.path(key).exists():
                raise HistoryBusyError('上一次清理记录正在等待核对')
            plan, chosen, files, folders, pins, previews = self._plan(platform, key)
            if not hmac.compare_digest(plan['token'], token):
                raise RemovalChanged('任务或文件已变化，请核对更新后的数量再确认。')
            if (remove_tasks or remove_files) and plan['active']:
                raise RemovalChanged('该博主有运行中的任务，请先暂停再清理任务或文件。')
            if not ((remove_tasks and chosen) or (remove_files and files)):
                prefs = self.preferences.remove_creator(key, pins, int(time.time()*1000))
                with manager._lock:
                    manager.creator_revision += 1
                return dict(ok=True, recycled=0, removed=0, preferences=prefs)
            record = self._record(key, chosen, files if remove_files else {}, folders, pins, remove_tasks)
            self._reserve(record, (platform, chosen, previews))
            manager._save()
            self.journal.save(record)
            try:
                self._move_files(record, files)
                return self._finish(record)
            except (OSError, ValueError):
                logging.warning('Creator cleanup is waiting for metadata sync', exc_info=True)
                return self._defer(record)
        finally:
            if key not in self._pending:
                self._release(key)
            with manager._lock:
                self._busy.discard(key)

    def recover_pending(self):
        """Replay metadata only, before the first API request and after transient write failures."""
        if self.manager.history_pending or not self._recovery_lock.acquire(blocking=False):
            return
        try:
            if self._scan_receipts:
                errors = False
                try:
                    paths = list(self.journal.folder.glob('*.json'))
                    for path in paths:
                        try:
                            record = self.journal.read(path)
                        except (OSError, ValueError, TypeError, KeyError):
                            errors = True
                            continue
                        with self.manager._lock:
                            if record['key'] not in self._busy:
                                self._pending.setdefault(record['key'], record)
                except OSError:
                    errors = True
                with self.manager._lock:
                    self._scan_receipts = self._unreadable = errors
                    self._update_notice()
            with self.manager._lock:
                pending = list(self._pending.items())
            for key, record in pending:
                with self.manager._lock:
                    if key in self._busy:
                        continue
                    self._busy.add(key)
                try:
                    self._reserve(record)
                    self._finish(record)
                except (OSError, ValueError):
                    if key in self._held:
                        self._defer(record)
                else:
                    self._release(key)
                    with self.manager._lock:
                        self._pending.pop(key, None)
                        self._update_notice()
                finally:
                    with self.manager._lock:
                        self._busy.discard(key)
        finally:
            self._recovery_lock.release()
