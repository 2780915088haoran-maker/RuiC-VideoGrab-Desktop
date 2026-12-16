"""Regression checks for the native startup, history and archive hot paths."""
import json
from pathlib import Path
import threading

import pytest

from backend import history
from backend.library import MediaLibrary
from backend.tasks import Task, TaskManager


@pytest.mark.parametrize('fail_on', ['primary', 'backup', 'stage_backup'])
def test_failed_history_commit_keeps_a_recoverable_copy(tmp_path, monkeypatch, caplog, fail_on):
    path = tmp_path / 'history.json'
    backup = tmp_path / 'history.json.bak'
    history.write_history(path, b'old')
    replace = history.os.replace
    stage = history._stage_snapshot
    order = []

    def interrupted_replace(src, dest):
        order.append(Path(dest))
        if (dest == path and fail_on == 'primary') or (dest == backup and fail_on == 'backup'):
            raise PermissionError('occupied')
        replace(src, dest)

    def interrupted_stage(dest, raw):
        if dest == backup and fail_on == 'stage_backup':
            raise OSError('disk full')
        return stage(dest, raw)

    monkeypatch.setattr(history.os, 'replace', interrupted_replace)
    monkeypatch.setattr(history, '_stage_snapshot', interrupted_stage)
    if fail_on == 'primary':
        with pytest.raises(PermissionError):
            history.write_history(path, b'new')
        assert path.read_bytes() == b'old'
        assert order == [path]
    else:
        history.write_history(path, b'new')
        assert path.read_bytes() == b'new'
        assert order[0] == path
        assert 'Unable to refresh history backup' in caplog.text
    assert backup.read_bytes() == b'old'
    assert not list(tmp_path.glob('*.tmp'))


def test_history_roundtrip_includes_optional_values_and_unicode(tmp_path):
    path = tmp_path / 'history.json'
    manager = TaskManager(None, persist_path=path)
    task = Task('aa123456', 'https://example.org/a', 'other', status='paused',
                title='字幕 “长标题” 🎬', progress=68.5, author='博主')
    manager._tasks[task.id] = task
    manager._save()
    raw = path.read_bytes()
    assert json.loads(raw) == {'tasks': [task.to_dict()]}
    assert raw == (tmp_path / 'history.json.bak').read_bytes()
    path.write_bytes(b'bad')
    rows, notice = history.load_rows(path, None)
    assert rows == [task.to_dict()]
    assert '备份' in notice


def test_recover_author_folders_once_per_snapshot(tmp_path, monkeypatch):
    lib = MediaLibrary(tmp_path / 'downloads', tmp_path / 'data')
    for folder in ('同名作者', '新目录'):
        (lib.root / folder).mkdir(parents=True)
    calls = []
    read, write = lib._read_author_folders, lib._write_author_folders

    def read_once():
        calls.append('read')
        return read()

    def commit(mapping):
        calls.append('write')
        write(mapping)

    monkeypatch.setattr(lib, '_read_author_folders', read_once)
    monkeypatch.setattr(lib, '_write_author_folders', commit)
    rows = [dict(platform='douyin', author_id='12', relative_file='同名作者/1.mp4')] * 60
    rows.extend([
        dict(platform='douyin', author_id='12', author_sec_uid='s', relative_file='新目录/2.mp4'),
        dict(platform='other', author_id='12', relative_file='新目录/3.mp4'),
        dict(platform='other', author_id='escape', relative_file='../4.mp4'),
        dict(platform='other', author_id='missing', relative_file='无此目录/5.mp4'),
    ])
    lib.remember_authors(rows)
    assert calls == ['read', 'write']
    assert read() == {'douyin:12': '同名作者', 'douyin:s': '同名作者', 'other:12': '新目录'}
    lib.remember_authors(rows)
    assert calls == ['read', 'write', 'read']


def test_reanchor_refuses_outside_file(tmp_path):
    manager = TaskManager(None, dest_root=tmp_path / 'downloads')
    task = Task('dd123456', 'https://example.org/file', 'other', status='done',
                file='old.mp4', relative_file='../other.mp4')
    manager._reanchor_file(task)
    assert task.status == 'error'
    assert task.file == 'old.mp4'


@pytest.mark.parametrize("fail", [False, True])
def test_native_start_reselects_http_port_and_closes_rejected_sockets(monkeypatch, fail):
    import desktop
    from types import SimpleNamespace
    ports = iter([1723, 10080, 5061, 14529])
    seen = []

    class LocalSocket:
        def __init__(self, family, kind):
            assert not any(s.closed for s in seen)
            self.port = next(ports)
            self.closed = self.listening = False
            seen.append(self)

        def bind(self, addr):
            assert addr == ('127.0.0.1', 0)

        def getsockname(self):
            return '127.0.0.1', self.port

        def listen(self, backlog):
            assert self.port == 14529
            if fail:
                raise OSError('socket failed')
            self.listening = True

        def close(self):
            assert not self.closed
            self.closed = True

    monkeypatch.setattr(desktop, 'socket', SimpleNamespace(
        socket=LocalSocket, AF_INET=desktop.socket.AF_INET, SOCK_STREAM=desktop.socket.SOCK_STREAM))
    if fail:
        with pytest.raises(OSError, match='socket failed'):
            desktop.LocalServer()
    else:
        server = desktop.LocalServer()
        assert server.url == 'http://127.0.0.1:14529'
        assert server.socket is seen[-1] and server.socket.listening and not server.socket.closed
        assert all(s.closed and not s.listening for s in seen[:-1])
        server.socket.close()
    assert len(seen) == 4 and all(s.closed for s in seen)


def test_native_start_can_stop_before_app_import(monkeypatch):
    from desktop import LocalServer
    instance = LocalServer()
    started = threading.Event()

    def delayed():
        started.set()
        instance._stop.wait(3)

    monkeypatch.setattr(instance, '_run', delayed)
    instance.start(wait=False)
    try:
        assert started.wait(2)
        assert instance.socket.getsockname() == ('127.0.0.1', instance.port)
    finally:
        instance.stop()
    assert not instance.wait_ready()
    assert not instance.thread.is_alive()
    assert instance.socket.fileno() == -1


def test_native_start_reports_failed_worker(monkeypatch):
    from desktop import LocalServer
    instance = LocalServer()
    monkeypatch.setattr(instance, '_run', lambda: None)
    try:
        with pytest.raises(RuntimeError, match='启动失败'):
            instance.start()
    finally:
        instance.stop()


def _archived_samples(tmp_path):
    root = tmp_path / 'downloads'
    root.mkdir()
    manager = TaskManager(None, persist_path=tmp_path / 'history.json', dest_root=root)
    tasks = []
    for i in range(4):
        file = root / f'{i}.webm'
        file.write_bytes(f'media {i}'.encode())
        task = Task(f'{i:08x}', f'https://example.org/{i}', 'other', status='done',
                    file=str(file), size=file.stat().st_size)
        manager._tasks[task.id] = task
        tasks.append(task)
    return manager, tasks


def test_legacy_baseline_skips_edits_and_removed_tasks(tmp_path, monkeypatch):
    from backend import tasks as module
    manager, tasks = _archived_samples(tmp_path)
    digest, save = module.file_digest, manager._save
    writes = []

    def interfere(path):
        result = digest(path)
        if path.name == '1.webm':
            path.write_bytes(b'changed after digest')
        if path.name == '2.webm':
            del manager._tasks[tasks[2].id]
        return result

    def record():
        writes.append(1)
        save()

    monkeypatch.setattr(module, 'file_digest', interfere)
    monkeypatch.setattr(manager, '_save', record)
    manager._check_archive_batch(tasks)
    assert writes == [1]
    assert tasks[0].file_sha256 == digest(tasks[0].file)
    assert tasks[3].file_sha256 == digest(tasks[3].file)
    assert not tasks[1].file_sha256 and not tasks[2].file_sha256
    assert len(json.loads((tmp_path / 'history.json').read_bytes())['tasks']) == 3


def test_legacy_baseline_retries_after_failed_write(tmp_path, monkeypatch):
    manager, tasks = _archived_samples(tmp_path)
    before = [t.to_dict() for t in tasks]

    def unavailable():
        raise PermissionError('occupied')

    with monkeypatch.context() as patched:
        patched.setattr(manager, '_save', unavailable)
        with pytest.raises(PermissionError):
            manager._check_archive_batch(tasks)
    assert [t.to_dict() for t in tasks] == before
    manager._check_archive_batch(tasks)
    assert all(t.file_sha256 for t in tasks)


def test_legacy_baseline_releases_worker_on_shutdown(tmp_path, monkeypatch):
    from backend import tasks as module
    manager, tasks = _archived_samples(tmp_path)
    digest = module.file_digest

    def close(path):
        manager.stop_maintenance()
        return digest(path)

    monkeypatch.setattr(module, 'file_digest', close)
    manager._check_archive_batch(tasks)
    assert tasks[0].file_sha256
    assert all(not t.file_sha256 for t in tasks[1:])


def test_recheck_large_file_allows_queue_reads_and_skips_stale_result(tmp_path, monkeypatch):
    from backend import tasks as module
    manager, rows = _archived_samples(tmp_path)
    entry, other = rows[:2]
    manager._check_archive_batch([entry])
    entry.file_mtime_ns = 0
    started, release = threading.Event(), threading.Event()
    original = module.file_digest

    def hashing(path):
        started.set()
        assert release.wait(5)
        return original(path)

    monkeypatch.setattr(module, 'file_digest', hashing)
    worker = threading.Thread(target=manager._check_archive_batch, args=([entry],))
    worker.start()
    try:
        assert started.wait(3)
        assert manager._lock.acquire(timeout=.4)
        try:
            assert manager.get(other.id) is other
            entry.status = 'paused'
        finally:
            manager._lock.release()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and entry.status=='paused' and entry.file_mtime_ns==0


def test_batch_coalesces_missing_and_changed_and_rechecks_restored_files(tmp_path, monkeypatch):
    from backend import tasks as module
    manager, rows = _archived_samples(tmp_path)
    manager._check_archive_batch(rows)
    missing, restored, changed, same = rows
    Path(missing.file).unlink()
    Path(restored.file).unlink()
    Path(changed.file).write_bytes(b'changed')
    changed.file_mtime_ns = same.file_mtime_ns = 0
    original, commit = module.file_digest, manager._save
    saves = []

    def restore(path):
        if path==Path(changed.file):
            Path(restored.file).write_bytes(b'media 1')
        return original(path)

    def save():
        saves.append(True)
        commit()

    monkeypatch.setattr(module, 'file_digest', restore)
    monkeypatch.setattr(manager, '_save', save)
    manager._check_archive_batch(rows)
    assert len(saves)==1
    assert missing.error_kind=='missing_file' and changed.error_kind=='integrity'
    assert restored.status==same.status=='done' and same.file_mtime_ns
    assert (tmp_path/'history.json').read_bytes()==(tmp_path/'history.json.bak').read_bytes()


def test_index_repair_groups_commits_and_preserves_pending_changes(tmp_path, monkeypatch):
    manager, rows = _archived_samples(tmp_path)
    for i, row in enumerate(rows):
        row.relative_file = f'author{i}/item.mp4'
        row.index_pending = True
    saved = []

    def write(folder):
        if folder.name=='author0':
            raise PermissionError('CSV occupied')
        if folder.name=='author1':
            rows[1].relative_file = 'other/new.mp4'

    monkeypatch.setattr(manager, 'write_current_index', write)
    monkeypatch.setattr(manager, '_save', lambda:saved.append(True))
    manager._repair_pending_indexes()
    assert len(saved)==1
    assert [r.index_pending for r in rows]==[True,True,False,False]
    def locked():
        raise PermissionError('history occupied')
    monkeypatch.setattr(manager, '_save', locked)
    with pytest.raises(PermissionError):
        manager._repair_pending_indexes()
    assert [r.index_pending for r in rows]==[True,True,False,False]


def test_batch_skips_same_size_change_during_digest(tmp_path, monkeypatch):
    from backend import tasks as module
    manager, rows = _archived_samples(tmp_path)
    row=rows[0]
    original=module.file_digest
    token=[10]
    monkeypatch.setattr(module,'file_change_token',lambda path, stat:token[0])

    def concurrent_write(path):
        digest=original(path)
        token[0]+=1
        return digest

    monkeypatch.setattr(module,'file_digest',concurrent_write)
    manager._check_archive_batch([row])
    assert not row.file_sha256
    monkeypatch.setattr(module,'file_digest',original)
    manager._check_archive_batch([row])
    assert row.file_sha256 and row.file_change_token==11
