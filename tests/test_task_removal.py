"""按任务移除：只在临时目录里跑，不碰真实数据。"""
import asyncio
import csv
from pathlib import Path

import pytest
from backend.creator_removal import CreatorRemoval
from backend.engine import DownloadResult
from backend.preferences import UiPreferences
from backend.task_removal import TaskRemoval
from backend.tasks import Task, TaskManager


class FakeEngine:
    """写一点临时文件，然后一直“下载”，直到被暂停；放行后立刻完成。"""
    release = set()

    def __init__(self, url):
        self.tid = url.rsplit('/', 1)[-1]

    async def download(self, url, *, dest_dir, progress_cb):
        folder = Path(dest_dir)
        folder.mkdir(parents=True, exist_ok=True)
        part = folder / (self.tid + '.mp4.part')
        part.write_bytes(b'partial')
        while self.tid not in self.release:
            progress_cb(10, '1 MB/s', 5)
            await asyncio.sleep(.01)
        final = folder / (self.tid + '.mp4')
        part.rename(final)
        return DownloadResult(title=self.tid, thumbnail=None, file_path=str(final), size_bytes=7, author='作者', media_id=self.tid)


@pytest.fixture
def library(tmp_path):
    root = tmp_path / 'downloads'
    root.mkdir()
    data = tmp_path / 'data'
    tm = TaskManager(FakeEngine, persist_path=data / 'history.json', dest_root=root, data_dir=data)
    FakeEngine.release = set()
    bin_dir = tmp_path / 'recycle'
    bin_dir.mkdir()

    def recycle(path):
        assert path.is_file() and path.is_relative_to(tmp_path)
        path.rename(bin_dir / (str(len(list(bin_dir.iterdir()))) + '-' + path.name))
    creators = CreatorRemoval(tm, UiPreferences(data / 'ui-preferences.json'), recycle)
    service = TaskRemoval(tm, recycle)
    service.creators = creators

    def add(tid, filename=None, *, partial=(), **kwargs):
        status = kwargs.pop('status', 'done' if filename else 'paused')
        t = Task(tid, 'https://example.org/' + tid, 'douyin', author_id='a', author='作者', status=status, media_id=tid, **kwargs)
        if filename:
            p = root / filename
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_bytes(b'media')
            t.file, t.relative_file, t.size = str(p), filename, p.stat().st_size
        for name in partial:
            p = tm._library.work / tid / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'partial')
        tm._tasks[tid] = t
        return t
    return service, add, bin_dir


def restart(service):
    m = service.manager
    return TaskManager(lambda _: None, persist_path=m._persist_path, dest_root=m._library.root, data_dir=m._library.data)


async def until(check, seconds=5):
    for _ in range(int(seconds * 100)):
        if check():
            return
        await asyncio.sleep(.01)
    pytest.fail('等太久了')


def test_paused_tasks_leave_with_their_temporary_files(library):
    s, add, bin_dir = library
    m = s.manager
    one = add('a1111111', partial=['a1111111.mp4.part', 'a1111111.mp4.ranges/00000001.chunk'])
    two = add('a2222222', partial=['a2222222.mp4.part'])
    stay = add('a3333333', partial=['a3333333.mp4.part'])
    note = m._library.work / two.id / '笔记.txt'
    note.write_text('keep')
    m._save()
    assert s.remove([one.id, two.id]) == dict(ok=True, removed=2, recycled=0, kept=[])
    assert not list(bin_dir.iterdir())                       # 临时文件不进回收站
    assert not (m._library.work / one.id).exists()           # 空文件夹收掉
    assert note.read_text() == 'keep'                        # 不认识的文件不碰
    assert (m._library.work / stay.id / 'a3333333.mp4.part').is_file() and m.get(stay.id)
    again = restart(s)
    assert not again.get(one.id) and not again.get(two.id) and again.get(stay.id)


@pytest.mark.parametrize('finished', ['recycle', 'forget', 'keep'])
def test_finished_work_is_recycled_forgotten_or_kept(library, finished):
    s, add, bin_dir = library
    m = s.manager
    gone, stay = add('a1111111', '作者/1.mp4'), add('a2222222', '作者/2.mp4')
    m._library.write_indexes([gone.to_dict(), stay.to_dict()])
    m._save()
    result = s.remove([gone.id], finished)
    recycled = finished == 'recycle'
    assert result['ok'] and result['recycled'] == int(recycled) and len(list(bin_dir.iterdir())) == int(recycled)
    assert (m._library.root / '作者/1.mp4').exists() != recycled
    assert bool(m.get(gone.id)) == (finished == 'keep') and m.get(stay.id) and Path(stay.file).is_file()
    if finished == 'keep':
        assert result['kept'] == [gone.id] and '留在“已下载”里' in result['message'] and result['removed'] == 0
    with (m._library.root / '作者/作品清单.csv').open(encoding='utf-8-sig', newline='') as f:
        assert '2.mp4' in [r['文件名'] for r in csv.DictReader(f)]


def test_one_locked_file_only_keeps_that_task(library):
    s, add, bin_dir = library
    tasks = [add('a%d111111' % i, '作者/%d.mp4' % i) for i in (1, 2, 3)]
    recycle = s._recycle

    def locked(path):
        if path.name == '2.mp4':
            raise PermissionError('模拟文件正在播放')
        recycle(path)
    s._recycle = locked
    result = s.remove([t.id for t in tasks], 'recycle')
    assert not result['ok'] and result['removed'] == 2 and result['kept'] == ['a2111111'] and '1 项没有移除' in result['message']
    assert s.manager.get('a2111111').status == 'done' and Path(tasks[1].file).is_file()
    assert not s.manager.get('a1111111') and len(list(bin_dir.iterdir())) == 2
    s._recycle = recycle
    assert s.remove(['a2111111'], 'recycle')['ok'] and not s.manager.get('a2111111')


def test_still_moving_task_stays_and_the_rest_leaves(library):
    s, add, _ = library
    add('a1111111', status='finalizing', partial=['a1111111.mp4.part'])
    add('a2222222', partial=['a2222222.mp4.part'])
    result = s.remove(['a1111111', 'a2222222'])
    assert not result['ok'] and result['removed'] == 1 and result['kept'] == ['a1111111'] and '没停下来' in result['message']
    assert (s.library.work / 'a1111111/a1111111.mp4.part').is_file() and not s.manager.get('a2222222')


def test_shared_or_outside_files_are_never_touched(library, tmp_path):
    s, add, bin_dir = library
    add('a1111111', '作者/shared.mp4')
    add('a2222222', '作者/shared.mp4')
    outside = tmp_path / '外部.mp4'
    outside.write_bytes(b'keep')
    stray = add('a3333333', status='done')
    stray.file, stray.relative_file = str(outside), '../外部.mp4'
    assert s.remove(['a1111111', 'a3333333'], 'recycle')['removed'] == 2
    assert (s.library.root / '作者/shared.mp4').is_file() and outside.read_bytes() == b'keep' and not list(bin_dir.iterdir())


def test_replaced_file_is_left_alone(library):
    s, add, bin_dir = library
    t = add('a1111111', '作者/1.mp4')
    Path(t.file).write_bytes(b'someone replaced this')       # 大小和记录对不上，说明已经不是当初那个文件
    assert s.remove([t.id], 'recycle')['ok']
    assert Path(t.file).read_bytes() == b'someone replaced this' and not list(bin_dir.iterdir())


def test_interrupted_commit_recovers_without_second_recycle(library, monkeypatch):
    s, add, bin_dir = library
    m = s.manager
    add('a1111111', '作者/1.mp4')
    add('a2222222', '作者/2.mp4')
    m._save()
    real, calls = m._save, []

    def fail_second():
        calls.append(1)
        if len(calls) == 2:
            raise OSError('模拟断电')
        return real()
    monkeypatch.setattr(m, '_save', fail_second)
    result = s.remove(['a1111111'], 'recycle')
    assert result['pending'] and len(list(bin_dir.iterdir())) == 1 and m.task_removal_notice
    fresh = restart(s)

    def never(path):
        pytest.fail('恢复时不应该再回收一次文件')
    CreatorRemoval(fresh, UiPreferences(s.creators.preferences.path), never)
    again = TaskRemoval(fresh, never)
    fresh.recover_removals()                                 # 两种清理共用一个恢复入口
    assert not fresh.get('a1111111') and fresh.get('a2222222') and not fresh.task_removal_notice
    assert not list(again.journal.folder.glob('*.json'))


def test_creator_removal_still_recovers(library):
    s, _, _ = library
    seen = []
    s.manager.recover_removals = lambda: seen.append('creator')
    TaskRemoval(s.manager, lambda p: None)
    s.manager.recover_removals()
    assert seen == ['creator']


def test_eighty_four_tasks_at_once(library):
    s, add, _ = library
    ids = ['%08x' % (0xb0000000 + i) for i in range(84)]
    for tid in ids:
        add(tid, partial=[tid + '.mp4.part'])
    s.manager._save()
    assert s.remove(ids)['removed'] == 84 and not s.manager.list_tasks()


# ---- 下面几条真的在跑下载队列 ----
async def start(s, add, ids):
    for tid in ids:
        s.manager._enqueue(add(tid, status='queued'))
    work = s.library.work
    await until(lambda: sum((work / tid / (tid + '.mp4.part')).is_file() for tid in ids) == min(2, len(ids)))


@pytest.mark.asyncio
async def test_undo_right_away_keeps_downloading(library, monkeypatch):
    s, add, _ = library
    m = s.manager
    ids = ['c%07d' % i for i in range(6)]                    # 同时下 2 个，另外 4 个在排队
    await start(s, add, ids)
    saves = []
    real = m._save
    monkeypatch.setattr(m, '_save', lambda: (saves.append(1), real()))
    assert s.hold(ids) == dict(held=6) and len(saves) == 1   # 一批只存一次盘
    assert not any(m.get(tid).status in ('queued', 'downloading') for tid in ids)
    assert await s.undo(ids) == dict(resumed=6)              # 正停到一半就点撤销，也要接得上
    await until(lambda: sum(m.get(tid).status == 'downloading' for tid in ids) == 2)
    assert await s.undo(ids) == dict(resumed=0)
    await m.shutdown()


@pytest.mark.asyncio
async def test_undo_never_starts_what_was_already_paused(library):
    s, add, _ = library
    add('c1111111')
    s.hold(['c1111111'])
    assert await s.undo(['c1111111']) == dict(resumed=0) and s.manager.get('c1111111').status == 'paused'


@pytest.mark.asyncio
async def test_undo_timeout_resumes_only_after_worker_exits(library, monkeypatch):
    s, add, _ = library
    m = s.manager
    waiting, fast, untouched = 'c1111111', 'c2222222', 'c3333333'
    one = add(waiting, status='downloading')
    add(fast, status='retrying')
    add(untouched)
    m._running[waiting] = type('SlowWorker', (), {'pause': lambda self: None})()
    monkeypatch.setattr('backend.task_removal.STOP_WAIT', 0)
    monkeypatch.setattr(m, '_ensure_workers', lambda: None)
    ids = [waiting, fast, untouched]
    assert s.hold(ids) == {'held': 2}
    assert await s.undo(ids) == {'resumed': 1, 'pending': 1}
    assert await s.undo(ids) == {'resumed': 0}
    feed = m.task_updates()
    assert {row['id'] for row in feed['tasks'] if row.get('undo_pending')} == {waiting}
    assert m.task_updates(feed['revision']) is None
    assert m.get(fast).status == 'queued' and m.get(untouched).status == 'paused'
    one.status = 'paused'
    await asyncio.sleep(.31)
    assert m._queue.qsize() == 1
    m._running.clear()
    await until(lambda: one.status == 'queued')
    assert m._queue.qsize() == 2 and not m._undo_pending and not m._undo_timer
    patch = m.task_updates(feed['revision'])
    assert len(patch['changed']) == 1 and 'undo_pending' not in patch['changed'][0]
    assert m.get(untouched).status == 'paused'
    await m.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('busy', ['read', 'write'])
async def test_undo_survives_history_lock_and_is_session_only(library, monkeypatch, busy):
    s, add, _ = library
    m = s.manager
    t = add('c1111111', status='queued')
    monkeypatch.setattr(m, '_ensure_workers', lambda: None)
    s.hold([t.id])
    with monkeypatch.context() as locked:
        if busy == 'read':
            locked.setattr(m, 'history_pending', True)
        else:
            def deny(*args):
                raise PermissionError('locked')
            locked.setattr('backend.tasks.write_history', deny)
        assert await s.undo([t.id]) == {'resumed': 0, 'pending': 1}
        assert t.status == 'paused' and not m._queue.qsize()
        assert 'undo_pending' not in Path(m._persist_path).read_text('utf-8')
        restored = restart(s)
        assert not restored._undo_pending and restored.get(t.id).status == 'paused'
    await until(lambda: t.status == 'queued')
    assert m._queue.qsize() == 1 and not m._undo_timer
    await m.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('later', ['pause', 'pause-all', 'cancel', 'remove', 'resume-pause',
                                   'exit', 'replaced', 'done', 'confirm'])
async def test_new_action_wins_over_delayed_undo(library, monkeypatch, later):
    s, add, _ = library
    m = s.manager
    t = add('c1111111', status='queued')
    ids = [t.id]
    monkeypatch.setattr(m, '_ensure_workers', lambda: None)
    s.hold(ids)
    m.history_pending = True
    assert (await s.undo(ids))['pending'] == 1
    if later == 'pause':
        assert m.pause(t.id)
    if later == 'pause-all':
        assert m.pause_all() == 1
    m.history_pending = False
    if later == 'cancel':
        assert m.cancel(t.id)
    if later == 'remove':
        assert s.hold(ids) == {'held': 0}
        assert await s.undo(ids) == {'resumed': 0}
    if later == 'confirm':
        assert (await s.confirm(ids))['removed'] == 1
    if later == 'resume-pause':
        assert m.resume(t.id) and m.pause(t.id)
    if later == 'exit':
        await m.shutdown()
    if later == 'replaced':
        add(t.id)
    if later == 'done':
        t.status = 'done'
    await asyncio.sleep(.35)
    assert not m._undo_pending and not m._undo_timer
    assert m._queue.qsize() == int(later == 'resume-pause')
    if later != 'exit':
        await m.shutdown()


@pytest.mark.asyncio
async def test_running_downloads_stop_then_leave(library):
    s, add, bin_dir = library
    ids = ['c%07d' % i for i in range(5)]
    await start(s, add, ids)
    assert await s.confirm(ids) == dict(ok=True, removed=5, recycled=0, kept=[])
    assert not s.manager.list_tasks() and not list(s.library.work.iterdir()) and not list(bin_dir.iterdir())
    await asyncio.sleep(.1)
    assert not list(s.library.work.iterdir())                # 没有线程回头又写出文件
    await s.manager.shutdown()


@pytest.mark.asyncio
async def test_finishing_just_in_time_keeps_the_file(library):
    s, add, bin_dir = library
    await start(s, add, ['c1111111', 'c2222222'])
    FakeEngine.release = {'c1111111'}
    await until(lambda: s.manager.get('c1111111').status == 'done')
    result = await s.confirm(['c1111111', 'c2222222'])
    assert result['ok'] and result['removed'] == 1 and result['kept'] == ['c1111111'] and '刚好下载完' in result['message']
    assert Path(s.manager.get('c1111111').file).is_file() and not list(bin_dir.iterdir())
    await s.manager.shutdown()


@pytest.mark.asyncio
async def test_two_removals_at_the_same_time_keep_their_own_choice(library):
    s, add, bin_dir = library
    add('a1111111', '作者/1.mp4')
    add('a2222222', '作者/2.mp4')
    s.manager._save()
    a, b = await asyncio.gather(s.confirm(['a1111111'], 'forget'), s.confirm(['a2222222'], 'recycle'))
    assert a['ok'] and b['ok'] and not s.manager.list_tasks()
    assert (s.library.root / '作者/1.mp4').is_file() and [p.name for p in bin_dir.iterdir()] == ['0-2.mp4']
