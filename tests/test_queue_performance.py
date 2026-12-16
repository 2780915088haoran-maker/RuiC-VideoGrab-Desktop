import asyncio
import json
import threading

import pytest

from backend.engine import DownloadError, DownloadResult
from backend.history import HistoryBusyError
from backend.tasks import Task, TaskManager


@pytest.mark.asyncio
async def test_concurrent_workers_commit_together_and_poll_during_write(tmp_path, monkeypatch):
    calls = []
    ready = threading.Event()
    release = threading.Event()
    file = tmp_path/'history.json'
    loop_thread = threading.get_ident()

    class Engine:
        async def download(self, url, **kwargs):
            assert len(calls) == 2  # Submission and all claims committed before any I/O.
            return DownloadResult(url, None, 'sample.webm', 100)

    manager = TaskManager(lambda _: Engine(), concurrency=4, persist_path=file)
    save = manager._save

    def observe():
        calls.append(threading.get_ident())
        if len(calls) == 2:
            ready.set()
            assert release.wait(4)
        save()

    monkeypatch.setattr(manager, '_save', observe)
    try:
        revision = manager.task_updates()['revision']
        urls = [f'https://example.org/video/{i}' for i in range(4)]
        submitted = await asyncio.to_thread(manager.submit, urls, loop=asyncio.get_running_loop())
        assert all(item.status == 'queued' for item in submitted)
        assert await asyncio.to_thread(ready.wait, 2)
        # A current client never reads the partially committed batch or blocks the server.
        assert await asyncio.wait_for(asyncio.to_thread(manager.task_updates, revision), 1) is None
        release.set()
        await asyncio.wait_for(manager._queue.join(), 4)
        assert len(calls) == 3 and loop_thread not in calls
        assert file.read_bytes() == file.with_suffix('.json.bak').read_bytes()
        saved = json.loads(file.read_bytes())['tasks']
        assert {item['id'] for item in saved} == {item.id for item in submitted}
        assert all(item['status'] == 'done' and item['attempts'] == 1 for item in saved)
        assert len(manager.task_updates(revision)['changed']) == 4
    finally:
        release.set()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_pause_between_commit_and_dispatch_invalidates_work(tmp_path):
    callbacks = []

    class Loop:
        def call_soon_threadsafe(self, fn, *args):
            callbacks.append((fn, args))

    manager = TaskManager(lambda _: None, persist_path=tmp_path/'history.json')
    row, = manager.submit(['https://example.org/video'], loop=Loop())
    assert manager.pause(row.id)
    dispatch, args = callbacks.pop()
    dispatch(*args)
    assert manager._queue.empty()
    assert manager.get(row.id).status == 'paused'
    assert not manager._workers


@pytest.mark.asyncio
async def test_failed_batch_recovers_each_verified_file_independently(tmp_path, monkeypatch):
    manager = TaskManager(lambda _: None, persist_path=tmp_path/'history.json')
    first, second, album = [Task(f'{i:08x}', f'https://example.org/{i}', 'other',
                                 status='finalizing') for i in range(3)]
    album.wants_gallery, album.expected_images = True, 8
    manager._tasks = {t.id:t for t in (first, second, album)}
    manager._save()

    def locked():
        raise HistoryBusyError('file locked')

    with monkeypatch.context() as changes:
        changes.setattr(manager, '_save', locked)
        result = manager._finish_attempts([(first, '1.webm', None), (second, '2.webm', None),
                                           (album, 'photos.zip', 7)])
        assert not result[first.id] and not result[second.id]
        assert isinstance(result[album.id], DownloadError)
        assert set(manager._pending_completions) == {first.id, second.id}
        assert first.status == second.status == 'finalizing'
    await manager._flush_completions()
    assert first.status == second.status == 'done'
    assert album.status != 'done' and not manager._pending_completions


@pytest.mark.asyncio
async def test_pause_while_final_identity_is_waiting_does_not_archive(tmp_path, monkeypatch):
    verifying = threading.Event()
    release = threading.Event()

    class Engine:
        async def download(self, url, **kwargs):
            return DownloadResult('sample', None, 'sample.webm', 100, media_id='resolved-id')

    manager = TaskManager(lambda _: Engine(), persist_path=tmp_path/'history.json')
    original = manager._claim

    def claim(task, platform, media_id, **kwargs):
        if media_id == 'resolved-id':
            verifying.set()
            assert release.wait(4)
        original(task, platform, media_id, **kwargs)

    monkeypatch.setattr(manager, '_claim', claim)
    try:
        task, = manager.submit(['https://example.org/video'])
        assert await asyncio.to_thread(verifying.wait, 2)
        assert manager.pause(task.id)
        release.set()
        await asyncio.wait_for(manager._queue.join(), 3)
        assert task.status == 'paused' and task.file is None
    finally:
        release.set()
        await manager.shutdown()
