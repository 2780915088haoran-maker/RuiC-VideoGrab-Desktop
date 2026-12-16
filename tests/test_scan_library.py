"""Regression coverage for normal pasted sources and manual selection after restart."""
import asyncio
import json
from threading import Event
from unittest.mock import Mock

import pytest

from backend import main
from backend.scanner import ScanJob, Scanner
from backend.selection_preview import creator_previews, read_preview, save_preview
from backend.tasks import SOURCE_STATES, TaskManager

PROFILE = 'https://www.douyin.com/user/example-owner'
SHORT = 'https://v.douyin.com/local-fixture/'
OTHER = 'https://www.douyin.com/user/another-owner'


def work(number, source=PROFILE):
    identity = str(7600111125330000000 + number)
    return dict(id=identity, url='https://www.douyin.com/video/'+identity, platform='douyin',
                source=source, title='样本 '+str(number), author='样本', author_id='42',
                author_sec_uid='example-owner', kind='video', private_field='never saved')


def job(raw=PROFILE, *, source=PROFILE, numbers=(1,2,3), complete=True, stamp=100):
    return ScanJob(str(stamp), status='done', complete=complete, created_at=stamp,
                   items=[work(n, source) for n in numbers],
                   sources=[dict(kind='profile', input_url=raw, url=source,
                                 platform='douyin', complete=complete, count=len(numbers))])


def manager(data):
    return TaskManager(Mock(), persist_path=str(data/'history.json'))


@pytest.fixture
def library(tmp_path, monkeypatch):
    tasks = manager(tmp_path)
    monkeypatch.setattr(main, 'DATA', tmp_path)
    monkeypatch.setattr(main, 'tm', tasks)
    monkeypatch.setattr(main, 'scanner', Scanner(config=None))
    return tasks


@pytest.mark.asyncio
async def test_new_source_partial_submit_restart_and_reopen(library, tmp_path, monkeypatch):
    first = job()
    main.scanner._register(first)
    queued = []
    monkeypatch.setattr(library, '_enqueue', lambda task: queued.append(task.id))
    results = await asyncio.gather(*[main.scan_snapshot(first) for _ in range(3)])
    parent, = library.list_tasks()
    assert parent.status == 'awaiting_selection' and not queued
    assert all(r['selection_task_id']==parent.id for r in results)
    assert len(list((tmp_path/'selection-previews').glob('*.json'))) == 1
    assert 'private_field' not in read_preview(tmp_path,parent)['items'][0]
    response = await main.download_selection(first.id,main.SelectionBody(keys=['douyin:'+work(1)['id']]))
    await asyncio.sleep(0)
    assert len(queued)==len(response['tasks'])==1
    assert parent.status == 'selection_submitted'
    restarted = manager(tmp_path)
    monkeypatch.setattr(main,'tm',restarted)
    monkeypatch.setattr(main,'scanner',Scanner(config=None))
    monkeypatch.setattr(main.scanner,'start',Mock(side_effect=AssertionError('must reopen offline')))
    opened = await main.start_scan(main.ScanBody(text=PROFILE,selection_task_id=parent.id))
    rows = json.loads(opened.body)['items']
    assert [x['id'] for x in rows]==[work(n)['id'] for n in (1,2,3)]
    assert {t.media_id for t in restarted.list_tasks() if t.status not in SOURCE_STATES}=={work(1)['id']}
    assert not restarted._queue.qsize()
    saved, = creator_previews(tmp_path,restarted.list_tasks())[parent.id]
    assert saved['complete'] and saved['checked_at']==100


@pytest.mark.asyncio
async def test_finish_without_final_poll_still_saves(library,tmp_path,monkeypatch):
    release = Event()
    def read_page(current, url, kind, limit, interactive):
        assert release.wait(3)
        current.add(work(7),limit)
        return True
    monkeypatch.setattr(main.scanner,'_douyin',read_page)
    initial = await main.start_scan(main.ScanBody(text=PROFILE))
    assert json.loads(initial.body)['status']=='scanning'
    release.set()
    for _ in range(100):
        if library.list_tasks(): break
        await asyncio.sleep(.02)
    parent,=library.list_tasks()
    assert read_preview(tmp_path,parent)['items'][0]['id']==work(7)['id']
    assert not library._queue.qsize()


@pytest.mark.asyncio
async def test_short_profile_refresh_and_alias_consistency(library,tmp_path,monkeypatch):
    legacy = library.submit([SHORT], metadata={SHORT:{'source_kind':'profile'}})[0]
    legacy.source_url = None
    assert save_preview(tmp_path,legacy,job(SHORT).snapshot())
    args = dict(text=SHORT,selection_task_id=legacy.id,refresh_selection=True)
    refresh = Mock(return_value=job(numbers=(2,4),complete=False,stamp=200))
    monkeypatch.setattr(main.scanner,'start',refresh)
    updated = json.loads((await main.start_scan(main.ScanBody(**args))).body)
    refresh.assert_called_once_with(PROFILE,500,False)
    assert updated['sources'][0]['input_url']==SHORT
    assert [x['id'] for x in read_preview(tmp_path,legacy)['items']]==[work(i)['id'] for i in (2,4,1,3)]
    with pytest.raises(main.HTTPException) as exc:
        await main.start_scan(main.ScanBody(**dict(args,text=OTHER)))
    assert exc.value.status_code==409
    assert not save_preview(tmp_path,legacy,job(SHORT,source=OTHER,stamp=300).snapshot())
    await main.scan_snapshot(job(numbers=(4,5),stamp=400))
    assert library.list_tasks()==[legacy]
    assert read_preview(tmp_path,legacy)['sources'][0]['input_url']==SHORT
    assert [x['id'] for x in read_preview(tmp_path,legacy)['items']]==[work(i)['id'] for i in (4,5)]
    await main.scan_snapshot(job(SHORT,stamp=150))
    assert len(read_preview(tmp_path,legacy)['items'])==2


@pytest.mark.asyncio
async def test_no_unselected_downloads_or_empty_records(library,tmp_path):
    single = job()
    single.sources[0]['kind']='single'
    failed = job()
    failed.status='error'
    bad = job()
    bad.items[0]['url']='https://other.invalid/video/'+bad.items[0]['id']
    for current in [single, failed, job(numbers=()), bad]:
        await main.scan_snapshot(current)
    assert not library.list_tasks()
    assert not list((tmp_path/'selection-previews').glob('*.json'))
    assert not library._queue.qsize()


@pytest.mark.asyncio
async def test_several_profiles_have_independent_lists(library,tmp_path):
    first, second = job(), job(OTHER,source=OTHER,numbers=(4,5))
    first.sources.extend(second.sources)
    first.items.extend(second.items)
    first.status='cancelled'
    await main.scan_snapshot(first)
    lists = {t.url:read_preview(tmp_path,t) for t in library.list_tasks()}
    assert len(lists[PROFILE]['items'])==3 and len(lists[OTHER]['items'])==2
    for url, saved in lists.items():
        assert not saved['complete']
        assert all(x['source']==url for x in saved['items'])


@pytest.mark.asyncio
async def test_retention_failure_is_nonfatal(library, monkeypatch):
    import backend.tasks as tasks
    monkeypatch.setattr(tasks,'save_preview',Mock(side_effect=PermissionError()))
    result=await main.scan_snapshot(job())
    assert len(result['items'])==3 and '保存' in result['errors'][0]
    assert not library.list_tasks() and not library._queue.qsize()


@pytest.mark.asyncio
async def test_youtube_collection_kept_as_collection(library,tmp_path):
    link = 'https://www.youtube.com/@example/videos'
    video = 'Example1234'
    scan = ScanJob('yt',status='done',items=[dict(id=video,platform='youtube',source=link,
        url='https://www.youtube.com/watch?v='+video, author='测试频道')],
        sources=[dict(kind='collection',url=link,input_url=link,complete=True)])
    await main.scan_snapshot(scan)
    parent,=library.list_tasks()
    assert parent.source_kind=='collection'
    assert read_preview(tmp_path,parent)['items'][0]['id']==video
