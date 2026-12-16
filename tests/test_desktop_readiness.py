"""Exercise slow or occupied storage without touching an installed library."""
import asyncio
import importlib
import json
import sys
import threading

import pytest

from backend.history import HistoryBusyError
from backend.tasks import Task, TaskManager


def deferred(home):
    return TaskManager(lambda _: None, persist_path=home/'data/history.json',
                       data_dir=home/'data', dest_root=home/'downloads', defer_history=True)


def seed(home):
    rows = [Task(str(i).zfill(8), f'https://example.org/{i}', 'other',
                 status='downloading' if i == 1 else 'paused').to_dict() for i in range(4)]
    path = home / 'data/history.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'tasks': rows}), encoding='utf8')
    return path


@pytest.mark.asyncio
async def test_history_does_not_block_loop_or_publish_partial_data(tmp_path, monkeypatch):
    file = seed(tmp_path)
    original = file.read_bytes()
    queue = deferred(tmp_path)
    blocked, resume = threading.Event(), threading.Event()
    replayed = []
    queue.recover_removals = lambda: replayed.append(len(queue.list_tasks()))
    original_check = TaskManager._reanchor_file

    def slow_check(self, task):
        if task.id == '00000002':
            blocked.set()
            assert resume.wait(5)
        return original_check(self, task)

    monkeypatch.setattr(TaskManager, '_reanchor_file', slow_check)
    worker = asyncio.create_task(queue.maintain_library())
    try:
        assert await asyncio.to_thread(blocked.wait, 2)
        snapshot = queue.task_updates()
        assert snapshot['history_pending'] and not snapshot['tasks']
        with pytest.raises(HistoryBusyError):
            queue.submit(['https://example.org/new'])
        with pytest.raises(HistoryBusyError):
            queue.get('00000001')
        assert file.read_bytes() == original and not replayed
        resume.set()
        for _ in range(200):
            if not queue.history_pending:
                break
            await asyncio.sleep(.01)
        result = queue.task_updates(snapshot['revision'])
        assert not result.get('history_pending') and len(result['changed']) == 4
        assert replayed == [4]
        assert {t.status for t in queue.list_tasks()} == {'paused'} and not queue._workers
    finally:
        resume.set()
        queue.stop_maintenance()
        await worker
        await queue.shutdown()


@pytest.mark.asyncio
async def test_locked_or_partial_read_cannot_replace_the_history(tmp_path, monkeypatch):
    file = seed(tmp_path)
    original = file.read_bytes()
    queue = deferred(tmp_path)

    def fail_after_one(self, task):
        if task.id == '00000001':
            raise PermissionError('occupied drive')

    with monkeypatch.context() as patch:
        patch.setattr(TaskManager, '_reanchor_file', fail_after_one)
        await asyncio.to_thread(queue._restore_pending_history)
        assert queue.history_pending and not queue.list_tasks()
        assert file.read_bytes() == original
    await asyncio.to_thread(queue._restore_pending_history)
    assert not queue.history_pending and len(queue.list_tasks()) == 4
    assert file.read_bytes() == original


@pytest.mark.asyncio
async def test_shutdown_mid_read_does_not_truncate_or_resume(tmp_path, monkeypatch):
    file = seed(tmp_path)
    original = file.read_bytes()
    queue = deferred(tmp_path)
    read = queue._read_history

    def close_on_read():
        loaded = read()
        queue.stop_maintenance()
        return loaded

    monkeypatch.setattr(queue, '_read_history', close_on_read)
    await queue.maintain_library()
    assert await queue.shutdown()
    assert file.read_bytes() == original and queue.history_pending and not queue._workers


@pytest.mark.asyncio
async def test_read_and_playback_do_not_freeze_other_requests(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEOGRAB_HOME', str(tmp_path))
    sys.modules.pop('backend.main', None)
    main = importlib.import_module('backend.main')
    assert main.DATA.is_relative_to(tmp_path)
    main_thread = threading.get_ident()
    calls = []

    def spy(name, value=None):
        def run(*_):
            calls.append((name, threading.get_ident()))
            return value
        return run

    monkeypatch.setattr(main, 'resolve_task_file', spy('check', str(tmp_path/'sample.mp4')))
    monkeypatch.setattr(main, 'open_with_system_app', spy('open'))
    await main.get_file('00000001')
    await main.open_file('00000001')
    await main.open_author_folder('00000001')
    await main.open_downloads()
    assert [name for name, _ in calls] == ['check', 'check', 'open', 'check', 'open', 'open']
    assert all(t != main_thread for _, t in calls)


@pytest.mark.asyncio
async def test_live_monitor_waits_for_history_and_can_be_stopped(tmp_path):
    from backend.live import LiveRooms
    from backend.live_sources import Broadcast
    queue = deferred(tmp_path)
    seed(tmp_path)
    probes = []

    async def offline(room):
        probes.append(room.id)
        return Broadcast('测试')

    live = LiveRooms(queue, tmp_path/'data', offline)
    try:
        live.add('https://live.douyin.com/1111\nhttps://live.douyin.com/2222')
        first, second = live.rooms
        await asyncio.sleep(.06)
        assert not probes and live.rooms[first].state == 'checking'
        live.command(second, 'stop')
        await asyncio.to_thread(queue._restore_pending_history)
        for _ in range(100):
            if probes:
                break
            await asyncio.sleep(.01)
        assert probes == [first]
        assert live.rooms[second].state == 'paused'
    finally:
        await live.close()
        await queue.shutdown()
