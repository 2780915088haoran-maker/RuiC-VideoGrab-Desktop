import asyncio
import json
from pathlib import Path

import pytest

from backend.control import DownloadControl
from backend.engine import DownloadError, DownloadResult
from backend.history import HistoryBusyError
from backend.library import ArchiveBusyError
from backend.tasks import Task, TaskManager


def make_manager(tmp_path):
    return TaskManager(lambda _: None, dest_root=tmp_path/'downloads', data_dir=tmp_path/'data',
                       persist_path=tmp_path/'data/history.json')


def deny(*args, **kwargs):
    raise PermissionError('history held by another program')


@pytest.mark.asyncio
async def test_failed_pause_preserves_workers_timers_and_queue_generation(tmp_path, monkeypatch):
    manager=make_manager(tmp_path)
    active=Task('1234abcd','https://example.org/a.mp4','other',status='downloading')
    waiting=Task('abcd1234','https://example.org/b.mp4','other',status='retrying',retry_at=444)
    manager._tasks.update({t.id:t for t in (active,waiting)})
    manager._generation.update({active.id:3,waiting.id:8})
    control=DownloadControl()
    manager._running[active.id]=control
    timer=asyncio.create_task(asyncio.sleep(60))
    manager._retry_timers[waiting.id]=timer
    manager._save()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(manager,'_save',deny)
            with pytest.raises(PermissionError):manager.pause_all()
            with pytest.raises(PermissionError):manager.cancel(waiting.id)
        assert not control.event.is_set() and manager._retry_timers[waiting.id] is timer and not timer.cancelling()
        assert manager._generation == {active.id:3,waiting.id:8}
        assert (active.status,waiting.status,waiting.retry_at)==('downloading','retrying',444)
        assert manager.pause_all()==2 and control.event.is_set() and timer.cancelling()
    finally:
        timer.cancel()
        await asyncio.gather(timer,return_exceptions=True)


def test_readable_owned_file_is_required_for_claiming_an_unhashed_archive(tmp_path, monkeypatch):
    manager=make_manager(tmp_path)
    file=manager._library.root/'prior.mp4'; file.parent.mkdir(exist_ok=True)
    file.write_bytes(b'archived')
    done=Task('1234abcd','https://example.org/f.mp4','other',status='done',file=str(file),size=8)
    manager._tasks[done.id]=done
    original=Path.open
    def open_file(path,*args,**kw):
        if path==file: raise PermissionError('file is in use')
        return original(path,*args,**kw)
    monkeypatch.setattr(Path,'open',open_file)
    busy=set()
    with pytest.raises(ArchiveBusyError):manager.check_archive(done,verify_content=True)
    assert manager.submit([done.url],busy=busy)==[] and busy=={done.url} and done.status=='done'


def test_duplicate_retry_rollback_keeps_the_original_error(tmp_path, monkeypatch):
    manager=make_manager(tmp_path)
    url='https://example.org/one.mp4'
    owner=Task('abcde111',url,'other',status='paused')
    failed=Task('abcde222',url,'other',status='error',error='transport interrupted')
    manager._tasks.update({t.id:t for t in (owner,failed)})
    snapshot=failed.to_dict()
    monkeypatch.setattr(manager,'_save',deny)
    with pytest.raises(PermissionError):manager.retry(failed.id)
    assert failed.to_dict()==snapshot and manager._queue.empty()


@pytest.mark.asyncio
async def test_closing_while_original_history_is_unreadable_preserves_both_snapshots(tmp_path, monkeypatch):
    root=tmp_path/'data'; root.mkdir()
    primary=root/'history.json'; backup=root/'history.json.bak'
    primary.write_bytes(b'primary snapshot'); backup.write_bytes(b'older backup')
    with monkeypatch.context() as patch:
        patch.setattr(TaskManager,'_read_history',deny)
        manager=make_manager(tmp_path)
        assert manager.history_pending and not manager.list_tasks()
        with pytest.raises(HistoryBusyError):manager.submit(['https://example.org/item.mp4'])
        assert await manager.shutdown()
    assert primary.read_bytes()==b'primary snapshot' and backup.read_bytes()==b'older backup'


@pytest.mark.asyncio
@pytest.mark.parametrize('wait_for,action', [('queued','pause'), ('retrying','cancel')])
async def test_user_action_stops_a_waiting_history_transition(tmp_path, monkeypatch, wait_for, action):
    from backend import tasks as queue_module

    requests = []
    media = b'\x00\x00\x00\x0cmoovabcd\x00\x00\x00\x0cmdat1234'

    class Engine:
        async def download(self, url, dest_dir, progress_cb):
            requests.append(url)
            if wait_for == 'retrying' and len(requests) == 1:
                raise DownloadError('temporary transfer failure', category='network', retryable=True)
            folder = Path(dest_dir)
            folder.mkdir(parents=True, exist_ok=True)
            saved = folder/'sample.mp4'
            saved.write_bytes(media)
            return DownloadResult('sample', None, str(saved), len(media))

    history = tmp_path/'data/history.json'
    manager = TaskManager(lambda _: Engine(), persist_path=history, dest_root=tmp_path/'downloads',
                          data_dir=history.parent, retry_delays=(.01,))
    monkeypatch.setattr(queue_module, 'HISTORY_RETRY_SECONDS', .01)
    original_save = manager._save
    locked = True

    def commit():
        for task in manager.list_tasks():
            if locked and (wait_for=='queued' and task.status=='downloading'
                           or wait_for=='retrying' and task.status=='queued' and task.attempts==1):
                raise HistoryBusyError('fixture: history is in use')
        original_save()

    async def wait(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(.01)

    monkeypatch.setattr(manager, '_save', commit)
    task, = manager.submit(['https://example.org/sample.mp4'])
    try:
        await wait(lambda:task.note==queue_module.HISTORY_WAIT_NOTE)
        attempts = int(wait_for=='retrying')
        saved, = json.loads(history.read_bytes())['tasks']
        assert task.status==saved['status']==wait_for and task.attempts==saved['attempts']==attempts
        assert len(requests)==attempts
        assert getattr(manager, action)(task.id)
        locked = False
        await asyncio.wait_for(manager._queue.join(), 3)
        assert task.status==('paused' if action=='pause' else 'cancelled')
        assert len(requests)==attempts and not manager._retry_timers
        resume = manager.resume if action=='pause' else manager.retry
        assert resume(task.id)
        await asyncio.wait_for(manager._queue.join(), 3)
        assert task.status=='done' and task.attempts==len(requests)==attempts+1
        assert Path(task.file).read_bytes()==media
    finally:
        locked = False
        await manager.shutdown()
