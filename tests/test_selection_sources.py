import json
from pathlib import Path

import pytest
from backend.history import HistoryBusyError
from backend.identity import media_identity
from backend.library import ArchiveBusyError
from backend.tasks import TaskManager


PROFILE = 'https://www.douyin.com/user/creator'
OTHER = 'https://www.douyin.com/user/different'
WORK1 = 'https://www.douyin.com/video/7600000000000000001'
WORK2 = 'https://www.douyin.com/video/7600000000000000002'


def manager(path, monkeypatch):
    tm = TaskManager(lambda:None, persist_path=str(path/'history.json'), dest_root=str(path/'downloads'))
    queue = []
    monkeypatch.setattr(tm,'_enqueue',lambda t:queue.append(t.id))
    return tm, queue


def origins(*works):
    return [('profile',{media_identity(PROFILE)},PROFILE,set(works),'测试作者')]


def test_commit_only_after_selected_works_are_accepted(tmp_path,monkeypatch):
    tm, queued = manager(tmp_path,monkeypatch)
    pending, unrelated = tm.submit([PROFILE,OTHER],metadata={k:{'source_kind':'profile'} for k in (PROFILE,OTHER)})
    assert not queued and pending.status == unrelated.status == 'awaiting_selection'
    assert not tm.submit([PROFILE],metadata={PROFILE:{'source_kind':'profile'}})
    actual = tm._duplicate
    def occupied(key, **kwargs):
        if key==media_identity(WORK2): raise ArchiveBusyError()
        return actual(key,**kwargs)
    busy=set()
    with monkeypatch.context() as m:
        m.setattr(tm,'_duplicate',occupied)
        first=tm.submit([WORK1,WORK2],busy=busy,selections=origins(WORK1,WORK2))
    assert busy=={WORK2} and queued==[first[0].id] and pending.status=='awaiting_selection'
    second=tm.submit([WORK1,WORK2],selections=origins(WORK1,WORK2))
    assert len(second)==1 and queued==[first[0].id,second[0].id]
    assert pending.status=='selection_submitted' and pending.author=='测试作者'
    assert unrelated.status=='awaiting_selection'
    same, _=manager(tmp_path,monkeypatch)
    assert same.get(pending.id).status=='selection_submitted'


def test_selection_and_child_rollback_on_history_error(tmp_path,monkeypatch):
    tm, queue=manager(tmp_path,monkeypatch)
    parent,=tm.submit([PROFILE],metadata={PROFILE:{'source_kind':'profile'}})
    def fail(): raise HistoryBusyError('模拟历史文件占用')
    with monkeypatch.context() as m:
        m.setattr(tm,'_save',fail)
        with pytest.raises(HistoryBusyError):
            tm.submit([WORK1],selections=origins(WORK1))
    assert not queue and tm.list_tasks()==[parent] and parent.status=='awaiting_selection'
    tm.submit([WORK1],selections=origins(WORK1))
    assert len(queue)==1 and parent.status=='selection_submitted'


def test_legacy_duplicate_migration_and_restricted_retry(tmp_path,monkeypatch):
    rows=[dict(id=f'a000000{i}',url=PROFILE,platform='douyin',status='error',source_kind='profile',
               created_at=f'2026-01-0{i}T00:00:00Z',error_kind='selection_required') for i in (1,2,3)]
    rows.append(dict(id='aa000001',url=WORK1,platform='douyin',status='error',error_kind='download_restricted'))
    (tmp_path/'history.json').write_text(json.dumps({'tasks':rows}),encoding='utf8')
    tm, queue=manager(tmp_path,monkeypatch)
    owner=tm.get('a0000003')
    assert owner.status=='awaiting_selection'
    assert all(tm.get(t['id']).duplicate_of==owner.id for t in rows[:2])
    restricted=tm.get('aa000001')
    assert restricted.status=='restricted' and not tm.retry(restricted.id)
    denied=set()
    assert not tm.submit([WORK1],restricted=denied) and denied=={WORK1} and not queue
    assert tm.submit([WORK1],checked_works={WORK1})==[restricted] and queue==[restricted.id]
