"""Reusable checks for unchanged local files. No task details or URLs on disk."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import stat
import threading
import time
from collections import deque

from .history import write_snapshot
from .library import (cached_metadata, cached_work_metadata, file_change_token,
                      metadata_path, read_cached_work)
from .media_validation import mp4_has_payload


_LIMIT = 4 * 1024 * 1024
_HASH = re.compile(r'[0-9a-f]{64}')
_READERS = 6
_BATCH_SECONDS = .012


def ordered_reads(items, read):
    """Overlap slow disk reads only. Apply results on the owner thread in order."""
    stream = iter(items)
    # A thread pool costs more than it saves on a warm volume. Keep sampling
    # because a cached prefix can precede an uncached part of the archive.
    elapsed = 0.
    for i, item in enumerate(stream, 1):
        start = time.perf_counter()
        result = read(item)
        elapsed += time.perf_counter() - start
        yield item, result
        if i % 8 == 0:
            if elapsed >= _BATCH_SECONDS and len(items) - i >= 16:
                break
            elapsed = 0.
    else:
        return

    # Bound outstanding file handles and decoded records even for huge queues.
    from concurrent.futures import ThreadPoolExecutor
    pending = deque()
    with ThreadPoolExecutor(max_workers=_READERS, thread_name_prefix='library-read') as pool:
        for item in stream:
            pending.append((item, pool.submit(read, item)))
            if len(pending) == 2 * _READERS:
                oldest, future = pending.popleft()
                yield oldest, future.result()
        for item, future in pending:
            yield item, future.result()


def _stamp(path, purpose, state=None):
    """A timestamp or size alone cannot detect a replacement with restored mtime."""
    try:
        state = state or path.lstat()
        if not stat.S_ISREG(state.st_mode) or not state.st_ino:
            return None
        token = file_change_token(path, state)
        if not token:
            return None
        fields = (purpose, state.st_dev, state.st_ino, state.st_size,
                  state.st_mtime_ns, state.st_ctime_ns, token)
        return hashlib.sha256(repr(fields).encode('utf-8')).hexdigest()
    except (OSError, UnicodeError):
        return None


class RestoreCache:
    def __init__(self, data):
        self.data = data
        self._lock = threading.Lock()
        self.path = data/'restore-checks-v1.json'
        self.previous = set()
        self.current = set()
        self._portraits = {}
        try:
            with self.path.open('rb') as stream:
                raw = stream.read(_LIMIT + 1)
            if len(raw) <= _LIMIT:
                values = json.loads(raw)
                if isinstance(values, list) and all(isinstance(x, str) and _HASH.fullmatch(x) for x in values):
                    self.previous = set(values)
        except (OSError, ValueError, RecursionError):
            pass

    def _read_work(self, task):
        # Only a previously confirmed video with complete author fields can
        # omit the lookup. Never infer the kind of a legacy gallery from MP4.
        key = None
        path = metadata_path(self.data, task.url)
        if (task.author_id and task.author_sec_uid and isinstance(task.author_avatar, str) and task.author_avatar
                and not task.wants_gallery and not task.expected_images and path is not None):
            purpose = ('metadata', path.stem, task.author_avatar)
            key = _stamp(path, purpose)
            if key in self.previous:
                return key, None
        work = read_cached_work(path)
        if key and (not work or work.get('images') or key != _stamp(path, purpose)):
            key = None
        return key, work

    def metadata_rows(self, tasks):
        for task, result in ordered_reads(tasks, self._read_work):
            yield task, self.metadata(task, result)

    def metadata(self, task, result=None):
        key, work = self._read_work(task) if result is None else result
        if key in self.previous:
            self.current.add(key)
            self._portraits[task.author_avatar] = task.url
            return {}
        meta = cached_work_metadata(self.data, work)
        avatar = meta.get('author_avatar')
        if avatar:
            self._portraits.pop(avatar, None)
            if key and avatar == task.author_avatar and meta.get('kind') == 'video':
                self.current.add(key)
        return meta

    def broken_video(self, task, path, state):
        # The caller has already verified containment, size and archive integrity.
        # Only the extra MP4 box walk is reusable, never a negative or uncertain result.
        key = _stamp(path, ('mp4', task.file_sha256), state) if task.file_sha256 else None
        if key in self.previous:
            with self._lock:
                self.current.add(key)
            return False
        valid = mp4_has_payload(path)
        if valid is True and key and key == _stamp(path, ('mp4', task.file_sha256)):
            with self._lock:
                self.current.add(key)
        return valid is False

    def finish(self):
        # Register the same last source per portrait as a full replay would.
        # The signed source only lives in the original cache and process memory.
        for url in self._portraits.values():
            cached_metadata(self.data, url)
        if self.current == self.previous:
            return
        try:
            raw = json.dumps(sorted(self.current), separators=(',', ':')).encode('ascii')
            if len(raw) <= _LIMIT:
                write_snapshot(self.path, raw)
        except OSError:
            logging.debug('Startup checks could not be cached', exc_info=True)
