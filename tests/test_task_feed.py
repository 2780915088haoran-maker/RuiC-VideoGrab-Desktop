"""The incremental task feed must publish the same contents as a full snapshot."""
import json
import threading
from unittest.mock import patch

import pytest

from backend.tasks import Task, TaskManager


def entry(key, **data):
    return Task(key, 'https://example.test/video/' + key, 'douyin', **data)


def test_progress_does_not_scan_idle_tasks_and_does_not_leak_into_history(tmp_path):
    manager = TaskManager(None, persist_path=tmp_path / 'history.json')
    for i in range(160):
        manager._tasks[str(i)] = entry(str(i), status='paused')
    current = manager._tasks['10']
    current.status = 'downloading'
    first = manager.task_updates()
    progress = manager._progress_for(current)
    with patch.object(manager._tasks, 'values', side_effect=AssertionError('rescanned all tasks')):
        assert manager.task_updates(first['revision']) is None
        progress(42.5, '2 MiB/s', 18)
        revision = manager.task_updates(first['revision'])
        assert revision['changed'] == [current.to_dict()]
        assert 'order' not in revision
        assert manager.task_updates(first['revision']) == revision
        progress(42.5, '2 MiB/s', 18)
        assert manager.task_updates(revision['revision']) is None
    assert next(t for t in first['tasks'] if t['id'] == '10')['progress'] == 0
    manager._save()
    saved = json.loads((tmp_path / 'history.json').read_bytes())['tasks']
    assert saved[10] == current.to_dict()
    assert set(saved[10]) == set(Task.__dataclass_fields__)
    assert Task.from_dict(saved[10]).to_dict() == current.to_dict()
    assert Task.from_dict(dict(id='old', url='url', platform='douyin', extra='legacy')).status == 'queued'


def test_reorder_same_id_replacement_rollback_and_bulk_updates():
    manager = TaskManager(None)
    a, b = entry('a', created_at='1'), entry('b', created_at='2')
    manager._tasks.update(a=a, b=b)
    first = manager.task_updates()
    a.created_at = '3'
    patch = manager.task_updates(first['revision'])
    assert patch['order'] == ['a', 'b']
    assert patch['changed'] == [a.to_dict()]
    replacement = entry('a', created_at='3', title='新标题')
    manager._tasks['a'] = replacement
    patch = manager.task_updates(patch['revision'])
    assert patch['changed'] == [replacement.to_dict()] and 'order' not in patch
    a.title = '旧对象'
    with pytest.raises(RuntimeError):
        with manager._change_tasks(persist=False) as previous:
            previous['a'] = replacement.to_dict()
            replacement.status = 'error'
            raise RuntimeError
    assert manager.task_updates(patch['revision']) is None
    replacement.apply_snapshot({'status': 'done', 'size': 77})
    del manager._tasks['b']
    patch = manager.task_updates(patch['revision'])
    assert patch['changed'] == [replacement.to_dict()] and patch['removed'] == ['b']
    manager._tasks.clear()
    patch = manager.task_updates(patch['revision'])
    assert patch['removed'] == ['a'] and patch['order'] == []
    manager._tasks['b'] = b
    assert manager.task_updates(patch['revision'])['order'] == ['b']


def test_undo_ownership_change_is_visible_even_without_a_task_write():
    manager = TaskManager(None)
    task = entry('t', status='paused')
    manager._tasks['t'] = task
    manager._generation['t'] = 1
    v = manager.task_updates()['revision']
    manager._undo_pending['t'] = (task, 1)
    patch = manager.task_updates(v)
    assert patch['changed'] == [dict(task.to_dict(), undo_pending=True)]
    manager._generation['t'] = 2
    patch = manager.task_updates(patch['revision'])
    assert patch['changed'] == [task.to_dict()]
    assert manager.task_updates(patch['revision']) is None


def test_progress_arriving_during_snapshot_is_visible_on_the_next_read(monkeypatch):
    manager = TaskManager(None)
    task = entry('t', status='downloading')
    manager._tasks['t'] = task
    v = manager.task_updates()['revision']
    original = manager._feed._publish
    def race(*args):
        original(*args)
        manager._progress_for(task)(88, '4 MB/s', 1)
    monkeypatch.setattr(manager._feed, '_publish', race)
    task.progress = 77
    one = manager.task_updates(v)
    assert one['changed'][0]['progress'] == 77
    two = manager.task_updates(one['revision'])
    assert two['changed'][0]['progress'] == 88
    assert one['changed'][0]['progress'] == 77


@pytest.mark.asyncio
async def test_task_response_encoded_off_loop_and_old_runtime_fallback(monkeypatch):
    from backend import main
    manager = TaskManager(None)
    task = entry('a', title='中文 🖥️ "测试"', file_ctime_ns=1797385770123456789)
    manager._tasks['a'] = task
    monkeypatch.setattr(main, 'tm', manager)
    loop_thread = threading.get_ident()
    ids = []
    encode = main._encode_payload
    def traced(data, **options):
        ids.append(threading.get_ident())
        return encode(data, **options) if encode else json.dumps(data).encode()
    monkeypatch.setattr(main, '_encode_payload', traced)
    response = await main.list_tasks()
    result = json.loads(response.body)
    assert ids and loop_thread not in ids
    assert result['tasks'] == [task.to_dict()]
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['content-type'] == 'application/json'
    unchanged = await main.list_tasks(since=result['revision'])
    assert unchanged.status_code == 204 and not unchanged.body and len(ids) == 1
    monkeypatch.setattr(main, '_encode_payload', None)
    assert json.loads((await main.list_tasks()).body) == result



def test_history_reuses_rows_and_matches_the_original_bytes_on_reorder_and_rollback(tmp_path):
    from backend.task_feed import encode_history

    path = tmp_path / 'history.json'
    manager = TaskManager(None, persist_path=path)
    a, b = entry('a', title='多语言 "换行"\n电影🎥'), entry('b', status='paused')
    manager._tasks.update(a=a, b=b)

    def check():
        rows = [task.to_dict() for task in manager._tasks.values()]
        expected = json.dumps({'tasks': rows}, ensure_ascii=False, separators=(',', ':')).encode()
        assert encode_history(manager._tasks.values()) == expected
        manager._save()
        assert path.read_bytes() == path.with_suffix('.json.bak').read_bytes() == expected

    check()
    reordered = dict(reversed(list(a.to_dict().items())))
    assert list(Task.from_dict(reordered).to_dict()) == list(a.to_dict())
    cached = a.history_json()
    b.apply_snapshot({'progress': 38, 'file_ctime_ns': 1797385770123456789})
    manager.task_updates()
    check()
    assert a.history_json() is cached
    with patch('backend.tasks.write_history', side_effect=PermissionError('locked')):
        with pytest.raises(PermissionError):
            with manager._change_tasks() as before:
                before['a'] = a.to_dict()
                a.title = 'discarded'
    assert a.title != 'discarded'
    manager._tasks['a'] = manager._tasks.pop('a')
    check()
    manager._tasks['a'] = entry('a', title='replacement')
    check()
    manager._tasks.clear()
    check()


def test_progress_during_encoding_is_not_overwritten_by_stale_history_bytes(monkeypatch):
    from backend.task_feed import _compact, encode_history

    task = entry('a', status='downloading', progress=14)
    original = _compact.encode
    def advance(row):
        task.apply_snapshot({'progress': 88, 'speed': '2 MB/s'})
        return original(row)

    with monkeypatch.context() as m:
        m.setattr(_compact, 'encode', advance)
        assert json.loads(encode_history([task]))['tasks'][0]['progress'] == 14
    assert json.loads(encode_history([task]))['tasks'][0] == task.to_dict()


def test_failed_publication_and_shallow_copy_do_not_lose_unrelated_edits():
    from copy import copy
    manager = TaskManager(None)
    a, b = entry('a', created_at='1'), entry('b', created_at='2')
    manager._tasks.update(a=a, b=b)
    first = manager.task_updates()['revision']
    manager._tasks.copy().pop('a')
    copy(manager._tasks).clear()
    assert manager.task_updates(first) is None
    a.title = 'must be published'
    b.created_at = 0
    with pytest.raises(TypeError):
        manager.task_updates(first)
    b.created_at = '2'
    assert manager.task_updates(first)['changed'] == [a.to_dict()]


@pytest.mark.asyncio
@pytest.mark.parametrize('method,initial', [('resume_all', 'paused'), ('resume_task', 'paused'),
                                            ('retry_failed', 'error'), ('retry_task', 'error')])
async def test_resume_and_retry_keep_io_off_loop_and_dispatch_only_after_save(method, initial, monkeypatch):
    from backend import main
    import threading

    manager = TaskManager(None)
    task = entry('f1234abc', status=initial, media_id='7800000000000000001')
    manager._tasks[task.id] = task
    result = []
    owner = threading.get_ident()
    monkeypatch.setattr(main, 'tm', manager)
    monkeypatch.setattr(manager, '_save', lambda: result.append(('save', threading.get_ident())))
    monkeypatch.setattr(manager, '_enqueue', lambda t: result.append((t.id, threading.get_ident())))
    response = await getattr(main, method)(*([task.id] if method.endswith('_task') else []))
    assert response.get('ok', response.get('count'))
    assert [step for step, _ in result] == ['save', task.id]
    assert result[0][1] != owner and result[1][1] == owner


def test_replaced_or_paused_row_cannot_start_from_deferred_dispatch(monkeypatch):
    from unittest.mock import Mock
    manager = TaskManager(None)
    a, b = entry('a1234abc', status='paused'), entry('b1234abc', status='paused')
    manager._tasks.update({a.id: a, b.id: b})
    loop, enqueue = Mock(), Mock()
    monkeypatch.setattr(manager, '_enqueue', enqueue)
    assert manager.resume_all(loop=loop) == 2
    callback, *args = loop.call_soon_threadsafe.call_args.args
    manager.pause(a.id)
    manager._tasks[b.id] = Task.from_dict(b.to_dict())
    callback(*args)
    enqueue.assert_not_called()
