import csv
from pathlib import Path

import pytest
from backend.creator_removal import CreatorRemoval, RemovalChanged
from backend.preferences import UiPreferences
from backend.tasks import Task, TaskManager


@pytest.fixture
def library(tmp_path):
    root=tmp_path/'downloads'
    root.mkdir()
    data=tmp_path/'data'
    tm=TaskManager(lambda _:None,persist_path=data/'history.json',dest_root=root,data_dir=data)
    prefs=UiPreferences(data/'ui-preferences.json')
    bin_dir=tmp_path/'recycle'
    bin_dir.mkdir()
    def recycle(path):
        assert path.is_file() and path.is_relative_to(tmp_path)
        path.rename(bin_dir/(str(len(list(bin_dir.iterdir())))+'-'+path.name))
    service=CreatorRemoval(tm,prefs,recycle)
    def add(tid,author_id,filename=None,**kwargs):
        status=kwargs.pop('status','done')
        t=Task(tid,'https://example.org/'+tid,'douyin',author_id=author_id,author='同名',status=status,media_id=tid,**kwargs)
        if filename:
            p=root/filename
            p.parent.mkdir(exist_ok=True,parents=True)
            p.write_bytes(b'media')
            t.file,t.relative_file,t.size=str(p),filename,p.stat().st_size
        tm._tasks[tid]=t
        return t
    return service,add,bin_dir


@pytest.mark.parametrize('records,files',[(False,False),(True,False),(False,True),(True,True)])
def test_four_scopes_preserve_other_creator_and_restart(library,records,files):
    service,add,bin_dir=library
    m=service.manager;key='douyin:a'
    a=add('a1111111','a','作者/a.webm')
    other=add('b2222222','b','作者/b.webm')
    temp=m._library.work/a.id
    temp.mkdir(parents=True)
    pending=temp/(a.media_id+'.mp4.part')
    pending.write_bytes(b'partial')
    note=temp/'笔记.txt';note.write_text('keep')
    unrelated=m._library.root/'作者/保留.mp4';unrelated.write_bytes(b'keep')
    m._library.write_indexes([a.to_dict(),other.to_dict()])
    m._save()
    service.preferences.update(pinned_creators=[key,'douyin:b'])
    plan=service.preview('douyin',key)
    assert (plan['tasks'],plan['archives'],plan['temporary'])==(1,1,1)
    result=service.apply('douyin',key,plan['token'],records,files)
    assert result['removed']==int(records) and result['recycled']==2*int(files)
    assert (m._library.root/'作者/a.webm').exists()!=files
    assert pending.exists()!=files
    assert note.is_file() and unrelated.is_file() and Path(other.file).is_file()
    assert len(list(bin_dir.iterdir()))==2*int(files)
    assert (a.id in m._tasks)!=records and other.id in m._tasks
    if files and not records:
        assert a.status=='cancelled' and a.error_kind=='recycled_file' and not a.file
    prefs=UiPreferences(service.preferences.path).get()
    assert prefs['pinned_creators']==['douyin:b'] and key in prefs['removed_creators']
    with (m._library.root/'作者/作品清单.csv').open(encoding='utf-8-sig',newline='') as f:
        names=[r['文件名'] for r in csv.DictReader(f)]
    assert ('a.webm' in names)==(not files and not records) and 'b.webm' in names
    restored=TaskManager(lambda _:None,persist_path=m._persist_path,dest_root=m._library.root,data_dir=m._library.data)
    assert (restored.get(a.id) is None)==records and restored.get(other.id)


def test_changed_membership_active_queue_and_shared_file(library):
    s,add,bin_dir=library
    a=add('a1111111','a','两人/shared.webm')
    add('b1111111','b','两人/shared.webm')
    p=s.preview('douyin','douyin:a')
    assert p['files']==0 and p['protected']==1
    add('c1111111','a',status='downloading')
    with pytest.raises(RemovalChanged): s.apply('douyin','douyin:a',p['token'],True,True)
    p=s.preview('douyin','douyin:a')
    with pytest.raises(RemovalChanged): s.apply('douyin','douyin:a',p['token'],True,False)
    assert s.apply('douyin','douyin:a',p['token'],False,False)['ok']
    assert Path(a.file).exists() and not list(bin_dir.iterdir())


def test_changed_file_or_unowned_path_cannot_be_recycled(library,tmp_path):
    s,add,bin_dir=library
    a=add('a1111111','a','作者/a.webm')
    outside=tmp_path/'外部.mp4';outside.write_bytes(b'keep')
    t=add('a2222222','a');t.file=str(outside);t.relative_file='../外部.mp4'
    p=s.preview('douyin','douyin:a')
    assert p['files']==1
    Path(a.file).write_bytes(b'replacement')
    with pytest.raises(RemovalChanged): s.apply('douyin','douyin:a',p['token'],False,True)
    p=s.preview('douyin','douyin:a')
    assert p['files']==0 and outside.read_bytes()==b'keep' and not list(bin_dir.iterdir())


def test_partial_recycle_keeps_failed_record_and_can_retry(library):
    s,add,_=library
    one=add('a1111111','a','作者/1.webm');two=add('a2222222','a','作者/2.webm')
    recycle=s.recycle
    def fail_one(p):
        if p.name=='2.webm': raise PermissionError('模拟文件被占用')
        recycle(p)
    s.recycle=fail_one
    plan=s.preview('douyin','douyin:a')
    result=s.apply('douyin','douyin:a',plan['token'],True,True)
    assert not result['ok'] and result['recycled']==1 and result['removed']==0
    assert s.manager.get(one.id).error_kind=='recycled_file'
    assert s.manager.get(two.id).status=='done' and Path(two.file).exists()
    assert 'douyin:a' not in s.preferences.get()['removed_creators']
    s.recycle=recycle
    plan=s.preview('douyin','douyin:a')
    assert plan['files']==1 and s.apply('douyin','douyin:a',plan['token'],True,True)['removed']==2


def test_mixed_source_preserved_and_legacy_unique_name(library,monkeypatch):
    s,add,_=library
    a=add('a1111111','a')
    old=add('a2222222',None)
    mixed=add('c1111111',None,status='awaiting_selection')
    monkeypatch.setattr('backend.creator_removal.creator_previews',lambda data,tasks:{mixed.id:[{'name':'同名','id':'a'},{'name':'另一个','id':'b'}]})
    p=s.preview('douyin','douyin:a');assert p['tasks']==2
    assert s.apply('douyin','douyin:a',p['token'],True,False)['ok']
    assert not s.manager.get(a.id) and not s.manager.get(old.id) and s.manager.get(mixed.id)


def restart_removal(service):
    m = service.manager
    fresh = TaskManager(lambda _:None, persist_path=m._persist_path, dest_root=m._library.root, data_dir=m._library.data)
    def never_recycle(path):
        pytest.fail(f'Recovery attempted a second recycle of {path.name}')
    recovered = CreatorRemoval(fresh, UiPreferences(service.preferences.path), never_recycle)
    recovered.recover_pending()
    return recovered


@pytest.mark.parametrize('restart,remove_tasks', [(False,False),(True,False),(True,True),(False,True)])
def test_recycle_survives_history_commit_failure(library, monkeypatch, restart, remove_tasks):
    service, add, bin_dir = library
    m, key = service.manager, 'douyin:a'
    one = add('a1111111','a','作者/1.webm')
    two = add('b1111111','b','作者/2.webm')
    m.write_current_index(Path(one.file).parent)
    m._save()
    real_save = m._save
    calls = 0
    def fail_final_commit():
        nonlocal calls
        calls += 1
        if calls >= 2: raise PermissionError('history locked after Shell acknowledged')
        real_save()
    with monkeypatch.context() as patch:
        patch.setattr(m, '_save', fail_final_commit)
        result = service.apply('douyin',key,service.preview('douyin',key)['token'],remove_tasks,True)
        assert result['pending'] and result['recycled'] == 1
        assert one.status == 'cancelled' and one.note == '已回收，记录待同步'
        assert '记录待同步' in m.task_updates()['history_notice']
        assert len(list(bin_dir.iterdir())) == 1
    if restart:
        service = restart_removal(service)
    else:
        service.recover_pending()
    service.recover_pending()
    record = service.manager.get(one.id)
    if remove_tasks: assert record is None
    else: assert (record.status,record.error_kind,record.file) == ('cancelled','recycled_file',None) and '待同步' not in record.note
    assert Path(two.file).is_file() and len(list(bin_dir.iterdir())) == 1
    assert key in service.preferences.get()['removed_creators'] and not service.manager.removal_notice
    assert not list(service.journal.folder.iterdir())
    with (Path(two.file).parent/'作品清单.csv').open(encoding='utf-8-sig',newline='') as stream:
        assert [row['文件名'] for row in csv.DictReader(stream)] == ['2.webm']


@pytest.mark.parametrize('stage', ['index','preferences'])
def test_metadata_retry_after_durable_history(library, monkeypatch, stage):
    service, add, bin_dir = library
    one = add('a1111111','a','A/1.webm')
    m = service.manager
    m.write_current_index(Path(one.file).parent)
    m._save()
    def deny(*args): raise PermissionError('locked')
    with monkeypatch.context() as patch:
        if stage == 'index': patch.setattr(m, 'write_current_index', deny)
        else: patch.setattr(service.preferences, 'remove_creator', deny)
        result = service.apply('douyin','douyin:a',service.preview('douyin','douyin:a')['token'],True,True)
        assert result['pending'] and m.get(one.id) is None
    recovered = restart_removal(service)
    assert recovered.manager.get(one.id) is None and len(list(bin_dir.iterdir())) == 1
    assert 'douyin:a' in recovered.preferences.get()['removed_creators']
    assert not list(recovered.journal.folder.iterdir())


@pytest.mark.parametrize('acknowledged', [False,True])
def test_restart_never_recycles_the_unfinished_remainder(library, monkeypatch, acknowledged):
    service, add, bin_dir = library
    class PowerLoss(BaseException): pass
    one = add('a1111111','a','A/1.webm')
    two = add('a2222222','a','A/2.webm')
    m = service.manager
    m._save()
    base_move, mark = service.recycle, service.journal.mark
    def move(path):
        base_move(path)
        if not acknowledged: raise PowerLoss()
    def committed(rec,index,state):
        mark(rec,index,state)
        if state=='recycled': raise PowerLoss()
    monkeypatch.setattr(service,'recycle',move)
    monkeypatch.setattr(service.journal,'mark',committed)
    with pytest.raises(PowerLoss):
        service.apply('douyin','douyin:a',service.preview('douyin','douyin:a')['token'],True,True)
    s = restart_removal(service)
    first, second = s.manager.get(one.id), s.manager.get(two.id)
    assert first.error_kind == ('recycled_file' if acknowledged else 'recycle_unconfirmed')
    if not acknowledged:
        assert 'A/1.webm' in first.error and s.manager.retry_failed()['count'] == 0
    assert first.status != 'done' and second.status=='done' and Path(second.file).is_file()
    assert 'douyin:a' not in s.preferences.get()['removed_creators']
    assert len(list(bin_dir.iterdir())) == 1 and not list(s.journal.folder.iterdir())
    assert s.preview('douyin','douyin:a')['files'] == 1


def test_unrelated_progress_keeps_flowing_during_recycle(library):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    s, add, _ = library
    one = add('a1111111','a','A/1.webm')
    paused = add('a2222222','a',status='paused')
    live = add('b1111111','b',status='downloading')
    tick = s.manager._progress_for(live)
    entered, release = threading.Event(), threading.Event()
    move = s.recycle
    def slow(path):
        entered.set()
        if not release.wait(7): raise TimeoutError('poll blocked on the removal lock')
        move(path)
    s.recycle = slow
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(s.apply,'douyin','douyin:a',s.preview('douyin','douyin:a')['token'],False,True)
        try:
            assert entered.wait(3)
            assert not s.manager.cancel(paused.id)
            assert not s.manager.check_archive(one)
            for n in range(4):
                tick(20+n,'1 MiB/s',5)
                start = time.perf_counter()
                result = s.manager.task_updates()
                assert time.perf_counter()-start < .1 and not future.done()
                assert next(t for t in result['tasks'] if t['id']==live.id)['progress'] == 20+n
        finally:
            release.set()
        assert future.result(3)['ok']
    assert not s.manager._removal_tasks and not s.library.removal_paths


def test_large_unrelated_library_does_not_add_disk_checks(library,monkeypatch):
    s, add, _ = library
    one = add('a1111111','a','A/one.webm')
    checks = []
    from backend import creator_removal
    real = creator_removal.plain_under
    def observed(path, root):
        checks.append(path)
        return real(path,root)
    monkeypatch.setattr(creator_removal,'plain_under',observed)
    baseline = s.preview('douyin','douyin:a')
    expected_checks = list(checks)
    for i in range(1200):
        tid = f'{i:08x}'
        t = add(tid,'b')
        t.relative_file = f'B/{tid}.webm'
        t.file = str(s.library.root/t.relative_file)
    checks.clear()
    assert s.preview('douyin','douyin:a') == baseline and checks == expected_checks
    shared = add('b9999999','b')
    shared.file = str(Path(one.file).parent/'..'/'A'/'one.webm')
    assert s.preview('douyin','douyin:a')['protected'] == 1


def test_unwritable_intent_never_moves_media(library,monkeypatch):
    s,add,bin_dir = library
    t = add('a1111111','a','A/a.webm')
    path = Path(t.file)
    def deny(record): raise PermissionError('Cannot commit intent')
    monkeypatch.setattr(s.journal, 'save', deny)
    with pytest.raises(PermissionError):
        s.apply('douyin','douyin:a',s.preview('douyin','douyin:a')['token'],True,True)
    assert t.status == 'done' and path.exists() and not list(bin_dir.iterdir())
    assert not s.manager._removal_tasks and not s.library.removal_paths


def test_other_creator_can_finish_cleanup_in_the_same_folder(library):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    s,add,bin_dir=library
    a=add('a1111111','a','两位博主/a.webm')
    b=add('b1111111','b','两位博主/b.webm')
    keep=add('c1111111','c','两位博主/keep.webm')
    folder=Path(a.file).parent
    s.manager.write_current_index(folder)
    entered,release=threading.Event(),threading.Event()
    move=s.recycle
    def recycle(path):
        if path.name=='a.webm':
            entered.set()
            assert release.wait(5)
        move(path)
    s.recycle=recycle
    with ThreadPoolExecutor(1) as pool:
        pending=pool.submit(s.apply,'douyin','douyin:a',s.preview('douyin','douyin:a')['token'],True,True)
        try:
            assert entered.wait(3)
            assert s.apply('douyin','douyin:b',s.preview('douyin','douyin:b')['token'],True,True)['ok']
            assert not pending.done() and s.manager.get(b.id) is None
        finally:
            release.set()
        assert pending.result(3)['ok']
    assert Path(keep.file).exists() and len(list(bin_dir.iterdir()))==2
    with (folder/'作品清单.csv').open(encoding='utf-8-sig',newline='') as f:
        assert [r['文件名'] for r in csv.DictReader(f)]==['keep.webm']
