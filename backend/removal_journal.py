"""Durable receipts for Windows Recycle Bin operations. Recovery never recycles a file."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .history import write_snapshot


def plain_under(path, root):
    if not path.is_relative_to(root) or path == root:
        return False
    parts = path.relative_to(root).parts
    if '..' in parts or any(':' in part for part in parts):
        return False
    current = root
    for part in ('.', *parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
    return True


def file_stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def task_identity(task):
    return [task.created_at, task.url, task.attempts]


class RemovalJournal:
    def __init__(self, library):
        self.library = library
        self.folder = library.data / 'pending-removals'

    def path(self, key):
        return self.folder / (hashlib.sha256(key.encode('utf-8')).hexdigest() + '.json')

    def save(self, record):
        self.folder.mkdir(parents=True, exist_ok=True)
        write_snapshot(self.path(record['key']), json.dumps(record, ensure_ascii=False).encode('utf-8'))

    def events_path(self, record):
        if not re.fullmatch('[a-f0-9]{32}', record['operation']):
            raise ValueError('清理操作标识无效')
        return self.folder / (record['operation'] + '.events')

    def mark(self, record, index, state):
        # A large gallery can have thousands of fragments. Commit one small event per step.
        record['files'][index]['state'] = state
        with self.events_path(record).open('ab') as stream:
            stream.write(f'{index} {state}\n'.encode('ascii'))
            stream.flush()
            os.fsync(stream.fileno())

    def clear(self, record):
        self.events_path(record).unlink(missing_ok=True)
        self.path(record['key']).unlink(missing_ok=True)

    def read(self, path):
        record = json.loads(path.read_bytes())
        if record['version'] != 1 or self.path(record['key']) != path:
            raise ValueError('无法识别的清理记录')
        if not isinstance(record['tasks'], dict) or not isinstance(record['files'], list):
            raise ValueError('清理记录不完整')
        events = self.events_path(record)
        if not record.get('sealed'):
            try:
                data = events.read_bytes()
            except FileNotFoundError:
                data = b''
            # A torn final append was never acknowledged. Retain the preceding state.
            for line in data.split(b'\n')[:-1]:
                part, state = line.decode('ascii').split()
                index = int(part)
                if not 0 <= index < len(record['files']) or state not in ('started','recycled','failed','review'):
                    raise ValueError('清理进度记录无效')
                record['files'][index]['state'] = state
        for item in record['files']:
            self.location(item)
            if item['state'] not in ('waiting','started','recycled','failed','review') or not set(item['owners']) <= record['tasks'].keys():
                raise ValueError('文件清理记录不完整')
        return record

    def location(self, item):
        root = self.library.work if item['temporary'] else self.library.root
        relative = Path(item['relative'])
        if relative.anchor or relative == Path('.') or '..' in relative.parts or any(':' in part for part in relative.parts):
            raise ValueError('清理记录中的路径无效')
        return root, root / relative

    def source_state(self, item):
        root, path = self.location(item)
        try:
            if not plain_under(path, root):
                return 'changed'
            return 'same' if file_stamp(path) == tuple(item['stamp']) else 'changed'
        except FileNotFoundError:
            return 'absent'
        except OSError:
            return 'unknown'

    def reconcile(self, record):
        for item in record['files']:
            state = item['state']
            if state == 'waiting':
                item['state'] = 'failed'
            elif state == 'started':
                # A missing source does not prove Shell completed a recycle.
                item['state'] = 'failed' if self.source_state(item) == 'same' else 'review'
            elif state == 'recycled' and self.source_state(item) != 'absent':
                item['state'] = 'review'

    def reflect(self, record, tasks):
        """Update known outcomes in memory even when history or CSV is still locked."""
        for item in record['files']:
            if item['state'] != 'recycled':
                continue
            for tid in item['owners']:
                task = tasks.get(tid)
                if not task or task_identity(task) != record['tasks'][tid]:
                    continue
                if item['temporary']:
                    if task.status == 'paused':
                        task.progress, task.error_kind = 0, 'recycled_partial'
                    continue
                task.file = task.relative_file = task.file_sha256 = None
                task.file_mtime_ns = task.file_ctime_ns = task.file_change_token = None
                task.size = task.speed = task.eta = task.retry_at = None
                task.status, task.error_kind, task.error, task.progress = 'cancelled', 'recycled_file', None, 0
                task.note, task.index_pending, task.retryable = '本地作品已移入回收站，可重新下载', False, False
        review = {}
        for item in record['files']:
            if item['state'] != 'review':
                continue
            for tid in item['owners']:
                location = '下载临时目录' if item['temporary'] else '下载目录'
                review.setdefault(tid, []).append(f"{location}/{item['relative']}")
        for tid, locations in review.items():
            task = tasks.get(tid)
            if task and task_identity(task) == record['tasks'][tid]:
                task.status, task.error_kind = 'error', 'recycle_unconfirmed'
                examples = '、'.join(locations[:3])
                if len(locations) > 3: examples += f' 等 {len(locations)} 个文件'
                task.error = f'回收结果待核对，请查看 Windows 回收站与原位置（{examples}）'
                task.retryable, task.index_pending = False, False

    def write_indexes(self, manager, record):
        for relative in record['folders']:
            folder = self.library.root / relative
            if not plain_under(folder, self.library.root):
                continue
            if (folder / '作品清单.csv').is_file():
                manager.write_current_index(folder)
