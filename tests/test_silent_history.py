"""Silent startup must not bypass archive checks, write gates or genuine warnings."""
import asyncio
import hashlib
import json
import os
import threading

import httpx
import pytest

from backend import restore_cache
from backend.avatars import avatars_for
from backend.history import HistoryBusyError
from backend.library import cached_metadata, file_change_token, metadata_path
from backend.scanner import ScanJob
from backend.tasks import Task, TaskManager


def queue(home, *, deferred=False):
    return TaskManager(None, persist_path=home/'data/history.json', data_dir=home/'data',
                       dest_root=home/'downloads', defer_history=deferred)


def write_rows(home, tasks):
    path = home/'data/history.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'tasks': [t.to_dict() for t in tasks]}), encoding='utf8')
    return path


def video(home, i=1):
    folder = home/'downloads'/'test'
    folder.mkdir(parents=True, exist_ok=True)
    key = str(7111111111111111100+i)
    path = folder/(key+'.mp4')
    raw = b'\0\0\0\x09moov1\0\0\0\x09mdat2'
    path.write_bytes(raw)
    state = path.stat()
    task = Task(f'{i:08x}', 'https://www.douyin.com/video/'+key, 'douyin',
                media_id=key, status='done', file=str(path), relative_file='test/'+path.name,
                file_sha256=hashlib.sha256(raw).hexdigest(), size=state.st_size,
                file_change_token=file_change_token(path, state),
                file_mtime_ns=state.st_mtime_ns, file_ctime_ns=state.st_ctime_ns,
                author_id='77', author_sec_uid='user', author_avatar='/api/avatars/douyin-77')
    cache = metadata_path(home/'data', task.url)
    cache.parent.mkdir(parents=True, exist_ok=True)
    content = {'aweme': {'aweme_id': key, 'images': None, 'unused': [1234] * 100,
                         'author': {'uid': 77, 'sec_uid': 'user', 'nickname': '测试',
                                    'avatar_thumb': {'url_list': ['https://a.douyinpic.com/'+key]}}}}
    cache.write_text(json.dumps(content), encoding='utf8')
    return task, path, cache


@pytest.mark.asyncio
async def test_first_read_silent_wait_nonblocking_and_protected(tmp_path, monkeypatch):
    from backend import main
    file = write_rows(tmp_path, [Task('00000001', 'https://example.org/a', 'other', status='paused')])
    original = file.read_bytes()
    tm = queue(tmp_path, deferred=True)
    monkeypatch.setattr(main, 'tm', tm)
    unblock = threading.Event()
    read = tm._read_history

    def blocked():
        assert unblock.wait(5)
        return read()

    monkeypatch.setattr(tm, '_read_history', blocked)
    worker = asyncio.create_task(tm.maintain_library())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
            waiting = asyncio.create_task(client.get('/api/tasks?wait_history=1'))
            cancelled = asyncio.create_task(tm.wait_for_initial_history())
            await tm.wait_for_initial_history(.01)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert not waiting.done() and not tm._first_restore.is_set()
            snapshot = (await client.get('/api/tasks')).json()
            assert snapshot['history_pending'] and not snapshot['tasks'] and snapshot['history_notice']==''
            assert (await client.get('/api/tasks?since='+snapshot['revision'])).status_code == 204
            denied = await client.get('/api/tasks/00000001')
            assert denied.status_code == 423 and denied.json()['detail']
            assert file.read_bytes() == original
            unblock.set()
            ready = (await waiting).json()
            assert not ready.get('history_pending') and not ready['history_notice']
            assert [x['id'] for x in ready['tasks']] == ['00000001']
            assert (await client.get('/api/tasks?since='+ready['revision'])).status_code == 204
    finally:
        unblock.set()
        tm.stop_maintenance()
        await worker


@pytest.mark.asyncio
async def test_occupied_history_still_warns_and_success_clears_it(tmp_path, monkeypatch):
    file = write_rows(tmp_path, [])
    original = file.read_bytes()
    tm = queue(tmp_path, deferred=True)
    def locked():
        raise HistoryBusyError('历史文件被占用')
    with monkeypatch.context() as patch:
        patch.setattr(tm, '_read_history', locked)
        await asyncio.to_thread(tm._restore_pending_history)
        await asyncio.wait_for(tm.wait_for_initial_history(), .3)
        error = tm.task_updates()
        assert error['history_pending'] and '占用' in error['history_notice']
        with pytest.raises(HistoryBusyError):
            tm.submit(['https://example.org/b'])
        assert file.read_bytes() == original
    await asyncio.to_thread(tm._restore_pending_history)
    ready = tm.task_updates(error['revision'])
    assert not ready['history_notice'] and not ready.get('history_pending')


@pytest.mark.asyncio
async def test_early_profile_result_is_retained_once_without_a_false_error(tmp_path, monkeypatch):
    from backend import main
    write_rows(tmp_path, [])
    tm = queue(tmp_path, deferred=True)
    monkeypatch.setattr(main, 'tm', tm)
    monkeypatch.setattr(main, 'DATA', tmp_path/'data')
    source = 'https://www.douyin.com/user/MS4wLjABAAAAxyz'
    item = {'source': source, 'url': 'https://www.douyin.com/video/7111111111111111111',
            'platform': 'douyin', 'id': '7111111111111111111', 'author': '甲', 'kind': 'video'}
    job = ScanJob('test', status='done', items=[item],
                  sources=[{'kind': 'profile', 'input_url': source, 'url': source, 'platform': 'douyin'}])
    job._on_finished = main.retain_scan
    monkeypatch.setattr(main.scanner, 'jobs', {job.id: job})
    before = await main.scan_snapshot(job)
    assert before['items'] and not before['errors'] and not job._selection_saved
    assert not tm.list_tasks()
    worker = asyncio.create_task(tm.maintain_library(main._retain_early_scans))
    try:
        await tm.wait_for_initial_history()
        for _ in range(100):
            if job._selection_saved:
                break
            await asyncio.sleep(.01)
        assert job._selection_saved
        after = await main.scan_snapshot(job)
        assert after['selection_saved'] and not after['errors']
        [retained] = tm.list_tasks()
        assert retained.id == job.selection_task_id and retained.status=='awaiting_selection'
        assert main.read_preview(main.DATA, retained)['items'][0]['id']==item['id']
    finally:
        tm.stop_maintenance()
        await worker


def test_cached_replay_preserves_rows_and_latest_portrait(tmp_path, monkeypatch):
    jobs = [video(tmp_path, i)[0] for i in (1, 2, 3)]
    write_rows(tmp_path, jobs)
    before = queue(tmp_path).task_updates()['tasks']
    assert all(t['status']=='done' for t in before)
    cache = tmp_path/'data/restore-checks-v1.json'
    raw = cache.read_bytes()
    assert len(json.loads(raw)) == 6 and b'http' not in raw and b'user' not in raw
    avatars = avatars_for(tmp_path/'data')
    avatars.sources.clear()
    reads = []
    def record(data, url):
        reads.append(url)
        return cached_metadata(data, url)
    monkeypatch.setattr(restore_cache, 'cached_metadata', record)
    monkeypatch.setattr(restore_cache, 'mp4_has_payload', lambda *_: pytest.fail('walked unchanged MP4'))
    monkeypatch.setattr(restore_cache, 'write_snapshot', lambda *_: pytest.fail('rewrote unchanged cache'))
    assert queue(tmp_path).task_updates()['tasks'] == before
    assert reads == [jobs[-1].url]
    assert avatars.sources['douyin-77'][1].endswith(jobs[-1].media_id)
    assert not avatars.pending


@pytest.mark.parametrize('action', ['corrupt', 'delete', 'new_gallery', 'escape'])
def test_cache_does_not_mask_invalid_archives(tmp_path, action):
    task, file, meta = video(tmp_path)
    write_rows(tmp_path, [task])
    assert queue(tmp_path).get(task.id).status=='done'
    if action=='corrupt':
        old = file.stat()
        other = file.with_suffix('.new')
        other.write_bytes(b'0'*old.st_size)
        os.utime(other, ns=(old.st_atime_ns,old.st_mtime_ns))
        other.replace(file)
    elif action=='delete':
        file.unlink()
    elif action=='new_gallery':
        payload = json.loads(meta.read_bytes())
        payload['aweme']['images'] = [{'url_list': []}]*3
        meta.write_text(json.dumps(payload), encoding='utf8')
    else:
        task.relative_file = '../outside.mp4'
        write_rows(tmp_path, [task])
    result = queue(tmp_path).get(task.id)
    assert result.status == 'error'
    if action=='escape':
        assert '超出下载目录' in result.error
    else:
        assert result.error_kind == {'corrupt':'integrity','delete':'missing_file',
                                      'new_gallery':'incomplete_gallery'}[action]


def test_optional_cache_damage_and_write_error_are_not_library_errors(tmp_path,monkeypatch):
    task, _, _ = video(tmp_path)
    write_rows(tmp_path, [task])
    cache = tmp_path/'data/restore-checks-v1.json'
    cache.write_bytes(b'[null,{}]')
    reads = []
    real = restore_cache.mp4_has_payload
    def fail(*_):
        raise PermissionError()
    monkeypatch.setattr(restore_cache,'mp4_has_payload',lambda p:reads.append(p) or real(p))
    monkeypatch.setattr(restore_cache,'write_snapshot',fail)
    for data in (b'{', b'[null,{}]', b' '*(restore_cache._LIMIT+1)):
        cache.write_bytes(data)
        tm = queue(tmp_path)
        assert not tm.history_pending and not tm.history_notice and tm.get(task.id).status=='done'
        assert cache.read_bytes()==data
    assert len(reads)==3


def test_no_stable_token_or_uncertain_box_check_cannot_be_cached(tmp_path, monkeypatch):
    task, path, _ = video(tmp_path)
    checks = restore_cache.RestoreCache(tmp_path/'data')
    with monkeypatch.context() as patch:
        patch.setattr(restore_cache,'file_change_token',lambda *_:None)
        assert not checks.broken_video(task, path, path.stat())
        assert checks.metadata(task)['kind']=='video'
        assert not checks.current
    monkeypatch.setattr(restore_cache,'mp4_has_payload',lambda _:None)
    assert not checks.broken_video(task, path, path.stat()) and not checks.current
    monkeypatch.setattr(restore_cache,'mp4_has_payload',lambda _:False)
    assert checks.broken_video(task, path, path.stat()) and not checks.current


def test_metadata_projection_discards_unrelated_fields_and_falls_back(tmp_path):
    task, _, path = video(tmp_path)
    original = path.read_bytes()
    meta = cached_metadata(tmp_path/'data',task.url)
    assert meta['author_id']=='77' and meta['kind']=='video' and meta['author']=='测试'
    assert 'unused' not in meta and path.read_bytes()==original
    for raw in (b'{',b'{"aweme":null}',b'{"aweme":{"author":[]}}',b'{"aweme":{"aweme_id":"0"}}'):
        path.write_bytes(raw)
        assert not cached_metadata(tmp_path/'data', task.url)


def test_ordered_reads_skip_pool_on_fast_or_short_sequences(monkeypatch):
    owner = threading.get_ident()
    for threshold, size in ((float('inf'), 80), (0, 15)):
        monkeypatch.setattr(restore_cache, '_BATCH_SECONDS', threshold)
        results = list(restore_cache.ordered_reads(range(size), lambda _: threading.get_ident()))
        assert results == [(i, owner) for i in range(size)]


def test_slow_restore_replays_order_and_only_publishes_when_complete(tmp_path, monkeypatch):
    tasks = [video(tmp_path, i)[0] for i in range(1, 42)]
    write_rows(tmp_path, tasks)
    original = queue(tmp_path).task_updates()['tasks']
    manifest = tmp_path/'data/restore-checks-v1.json'
    expected = manifest.read_bytes()
    manifest.unlink()
    avatars = avatars_for(tmp_path/'data')
    avatars.sources.clear()
    manager = queue(tmp_path, deferred=True)
    monkeypatch.setattr(restore_cache, '_BATCH_SECONDS', 0)
    # Deliberately finish reads out of order. No writes, metadata projection or
    # avatar source selection may occur on the disk reader threads.
    owner = threading.get_ident()
    metadata = restore_cache.cached_work_metadata
    def project(data, work):
        assert owner == threading.get_ident()
        return metadata(data, work)
    monkeypatch.setattr(restore_cache, 'cached_work_metadata', project)
    for name in ('read_cached_work', 'mp4_has_payload'):
        def reordered(read, ready):
            def load(path):
                if path.stem == tasks[-2].media_id:
                    assert ready.wait(5)
                if path.stem == tasks[-1].media_id:
                    assert owner != threading.get_ident()
                    assert manager.history_pending and not manager.list_tasks()
                    ready.set()
                return read(path)
            return load
        monkeypatch.setattr(restore_cache, name, reordered(getattr(restore_cache, name), threading.Event()))
    manager._restore_pending_history()
    assert not manager.history_pending
    assert manager.task_updates()['tasks'] == original
    assert manifest.read_bytes() == expected
    assert avatars.sources['douyin-77'][1].endswith(tasks[-1].media_id)
    assert not avatars.pending


def test_slow_video_checks_keep_failures_and_first_duplicate(tmp_path, monkeypatch):
    from dataclasses import replace
    tasks = [video(tmp_path, i)[0] for i in range(1, 36)]
    duplicate = replace(tasks[12], id='00abcdef')
    write_rows(tmp_path, [*tasks, duplicate])
    real = restore_cache.mp4_has_payload
    monkeypatch.setattr(restore_cache, '_BATCH_SECONDS', 0)
    def probe(path):
        if path.stem == tasks[20].media_id:
            raise PermissionError()
        if path.stem == tasks[22].media_id:
            raise FileNotFoundError()
        if path.stem == tasks[25].media_id:
            return False
        return real(path)
    monkeypatch.setattr(restore_cache, 'mp4_has_payload', probe)
    manager = queue(tmp_path)
    assert not manager.history_pending
    assert manager.get(tasks[12].id).status == 'done'
    assert manager.get(duplicate.id).duplicate_of == tasks[12].id
    assert manager.get(tasks[20].id).status == 'done'
    assert manager.get(tasks[22].id).error_kind == 'missing_file'
    assert manager.get(tasks[25].id).error_kind == 'integrity'
    cache = json.loads((tmp_path/'data/restore-checks-v1.json').read_bytes())
    assert len(cache) == 2 * len(tasks) - 3


def test_worker_failure_does_not_publish_partial_queue_and_retries(tmp_path, monkeypatch):
    tasks = [video(tmp_path, i)[0] for i in range(1, 33)]
    write_rows(tmp_path, tasks)
    manager = queue(tmp_path, deferred=True)
    read = restore_cache.read_cached_work
    with monkeypatch.context() as patch:
        patch.setattr(restore_cache, '_BATCH_SECONDS', 0)
        def broken(path):
            if path.stem == tasks[12].media_id:
                raise OSError('disk went offline')
            return read(path)
        patch.setattr(restore_cache, 'read_cached_work', broken)
        manager._restore_pending_history()
    assert manager.history_pending and not manager.list_tasks()
    assert not (tmp_path/'data/restore-checks-v1.json').exists()
    manager._restore_pending_history()
    assert not manager.history_pending and len(manager.list_tasks()) == len(tasks)
