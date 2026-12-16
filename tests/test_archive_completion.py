import asyncio
from hashlib import sha256
import json

import pytest

from backend.history import HistoryBusyError
from backend.library import file_change_token
from backend.tasks import Task, TaskManager


@pytest.mark.asyncio
@pytest.mark.parametrize('restart,removed', [(False, False), (True, False), (True, True)])
async def test_completion_waits_for_durable_history(tmp_path, monkeypatch, restart, removed):
    async def unused_download():
        pytest.fail('A verified archive must not start another download')

    def manager():
        return TaskManager(lambda _: unused_download, persist_path=history,
                           dest_root=downloads, data_dir=history.parent)

    downloads = tmp_path/'downloads'
    history = tmp_path/'data/history.json'
    tm = manager()
    task = Task('1234abcd', 'https://example.org/clip.mp4', 'other', status='downloading', attempts=1)
    tm._tasks[task.id] = task
    tm._save()
    before = history.read_bytes()
    media = b'\x00\x00\x00\x0cmoovabcd\x00\x00\x00\x0cmdat1234'
    target = downloads/'Author/clip.mp4'
    target.parent.mkdir(parents=True)
    target.write_bytes(media)
    source = tm._library.work/task.id/target.name
    source.parent.mkdir(parents=True)
    source.write_bytes(media)
    task.file, task.size = str(target), len(media)
    task.relative_file = target.relative_to(downloads).as_posix()
    task.file_sha256 = sha256(media).hexdigest()
    state = target.stat()
    task.file_mtime_ns, task.file_ctime_ns = state.st_mtime_ns, state.st_ctime_ns
    task.file_change_token = file_change_token(target, state)

    def busy():
        raise HistoryBusyError('history is in use')

    with monkeypatch.context() as patch:
        patch.setattr(tm, '_save', busy)
        assert not tm._mark_done(task, str(source))
        assert tm.get(task.id).status == 'finalizing'
        assert tm.get(task.id).error is None
        await tm._flush_completions()
        assert history.read_bytes() == before
        assert history.with_suffix('.json.bak').read_bytes() == before
        assert source.is_file()
    receipt = tm._completion_receipt(task.id)
    assert receipt.is_file()
    if removed:
        target.unlink()
    if restart:
        tm = manager()
        assert tm.get(task.id).status == 'finalizing'
        assert not tm.resume(task.id)
    await asyncio.wait_for(tm._flush_completions(), 5)
    saved, = json.loads(history.read_bytes())['tasks']
    expected = 'error' if removed else 'done'
    assert tm.get(task.id).status == saved['status'] == expected
    assert saved['error_kind'] == ('missing_file' if removed else None)
    assert saved['id'] == task.id and saved['attempts'] == 1 and not receipt.exists()
    if removed:
        assert source.read_bytes() == media
    else:
        assert target.read_bytes() == media and not source.exists()
