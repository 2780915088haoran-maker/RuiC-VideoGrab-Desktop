import asyncio
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from backend.engine import EngineConfig
from backend.scanner import ScanJob, Scanner
from backend.selection_preview import read_preview, save_preview
from backend.tasks import Task


URL = 'https://www.douyin.com/user/test-picked'
TASK = Task(id='aa188000', url=URL, platform='douyin', source_kind='profile',
            status='selection_submitted')


def item(n, title='待选'):
    work_id = str(7600111125330000200+n)
    return dict(id=work_id,url='https://www.douyin.com/video/'+work_id,platform='douyin',
                kind='video',title=title,source=URL)


def snapshot(*items, status='done', complete=True):
    return dict(status=status,complete=complete,items=list(items),truncated=False,sources=[
        dict(input_url=URL,url=URL,kind='profile',count=len(items),complete=complete)])


def test_partial_and_stopped_scans_keep_existing_works(tmp_path):
    first, second, third = (item(n) for n in range(3))
    assert save_preview(tmp_path,TASK,snapshot(first,second))
    updated = dict(first,title='新标题')
    assert save_preview(tmp_path,TASK,snapshot(updated,complete=False))
    assert read_preview(tmp_path,TASK)['items']==[updated,second]
    assert save_preview(tmp_path,TASK,snapshot(third,status='cancelled',complete=False))
    saved=read_preview(tmp_path,TASK)
    assert saved['status']=='done' and not saved['complete']
    assert saved['items']==[third,updated,second] and saved['sources'][0]['count']==3
    assert not save_preview(tmp_path,TASK,snapshot(status='cancelled',complete=False))
    assert read_preview(tmp_path,TASK)==saved
    assert save_preview(tmp_path,TASK,snapshot(third))
    assert read_preview(tmp_path,TASK)['items']==[third]


@pytest.mark.asyncio
async def test_refresh_reads_source_and_cancelled_result_can_reopen(tmp_path,monkeypatch):
    from backend import main as routes
    old, fresh = item(0), item(1)
    assert save_preview(tmp_path,TASK,snapshot(old))
    scan_manager=Scanner(config=None)
    collecting=Event()
    async def wait_for_terminal(job_id, client):
        for _ in range(100):
            response=await client.get('/api/scans/'+job_id)
            if response.json()['status']=='cancelled':
                return response.json()
            await asyncio.sleep(.02)
        raise AssertionError('Scan never stopped')

    def run(job,urls,limit,interactive):
        assert urls==[URL] and limit==20 and not interactive
        job.sources.extend(snapshot(fresh,complete=False)['sources'])
        job.add(fresh,limit)
        collecting.set()
        assert job._cancel.wait(4)
        job.complete=False
        job.status='cancelled'

    monkeypatch.setattr(scan_manager,'_run',run)
    monkeypatch.setattr(routes,'scanner',scan_manager)
    monkeypatch.setattr(routes,'DATA',tmp_path)
    monkeypatch.setattr(routes,'tm',SimpleNamespace(get=lambda ident:TASK if ident==TASK.id else None,
                                                    selection_states=lambda items:{}))
    args={'text':URL,'selection_task_id':TASK.id,'max_items':20}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=routes.app),base_url='http://testserver') as http:
        first=(await http.post('/api/scans',json=args)).json()
        assert first['items']==[old] and not collecting.is_set()
        refreshed=(await http.post('/api/scans',json={**args,'refresh_selection':True})).json()
        assert refreshed['status']=='scanning' and refreshed['id']!=first['id']
        assert await asyncio.to_thread(collecting.wait,2)
        assert (await http.post(f"/api/scans/{refreshed['id']}/cancel")).json()=={'ok':True}
        assert (await wait_for_terminal(refreshed['id'],http))['items']==[fresh]
        later=(await http.post('/api/scans',json=args)).json()
        assert later['status']=='done' and later['items']==[fresh,old]


@pytest.mark.asyncio
async def test_unreadable_saved_work_list_reports_retryable_error(monkeypatch):
    from backend import main as routes
    def busy(*args):
        raise PermissionError('模拟文件被占用')
    monkeypatch.setattr(routes,'read_preview',busy)
    monkeypatch.setattr(routes,'tm',SimpleNamespace(get=lambda task_id:TASK))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=routes.app),base_url='http://testserver') as http:
        response=await http.post('/api/scans',json={'text':URL,'selection_task_id':TASK.id})
        assert response.status_code==423 and '作品清单暂时无法读取' in response.json()['detail']


@pytest.mark.parametrize('reported,login,complete', [(7, False, False), ('7', False, False),
                                                   (None, True, False), (2, False, True)])
def test_last_page_must_cover_visible_profile(tmp_path, monkeypatch, reported, login, complete):
    from backend import scanner as scan_module
    from playwright import sync_api

    page = Mock()
    page.title.return_value = '抖音博主'
    page.is_closed.return_value = False
    banner = page.get_by_text.return_value.first
    banner.count.return_value = int(login)
    banner.is_visible.return_value = login
    source_id = URL.rsplit('/', 1)[1]
    found = [item(0), item(1)]

    def serve_profile(*args, **kwargs):
        receive = page.on.call_args.args[1]
        if reported is not None:
            receive(SimpleNamespace(
                url='https://www.douyin.com/aweme/v1/web/user/profile/other/?sec_user_id='+source_id,
                json=lambda: {'user': {'aweme_count':reported}},
            ))
        receive(SimpleNamespace(
            url='https://www.douyin.com/aweme/v1/web/aweme/post/?sec_user_id='+source_id,
            json=lambda: {'aweme_list': [{'aweme_id': i['id']} for i in found], 'has_more':0},
        ))

    @contextmanager
    def browser(*args, **kwargs):
        yield SimpleNamespace(new_page=lambda:page)

    page.goto.side_effect = serve_profile
    monkeypatch.setattr(sync_api, 'sync_playwright', browser)
    monkeypatch.setattr(scan_module, 'douyin_context', browser)
    manager = Scanner(EngineConfig(data_dir=str(tmp_path)))
    previous = item(2)
    assert save_preview(tmp_path, TASK, snapshot(previous))
    job = ScanJob('partial-profile')
    manager._run(job, [URL], 500, False)
    assert job.status == 'done' and len(job.items) == 2
    assert job.complete == job.sources[0]['complete'] == complete
    assert job.snapshot()['browser_retry'] is login
    assert save_preview(tmp_path, TASK, job.snapshot())
    saved = read_preview(tmp_path, TASK)
    assert saved.get('browser_retry', False) is login
    assert {row['id'] for row in saved['items']} == {row['id'] for row in (
        found if complete else [*found, previous])}


@pytest.mark.asyncio
async def test_saved_selection_opens_even_when_verification_option_is_checked(tmp_path, monkeypatch):
    from backend import main as routes

    assert save_preview(tmp_path, TASK, snapshot(item(0)))
    manager = Scanner(config=None)
    starts = []

    def start(text, limit, interactive):
        starts.append((text, interactive))
        return ScanJob('refresh')

    monkeypatch.setattr(manager, 'start', start)
    monkeypatch.setattr(routes, 'scanner', manager)
    monkeypatch.setattr(routes, 'DATA', tmp_path)
    monkeypatch.setattr(routes, 'tm', SimpleNamespace(get=lambda ident:TASK, selection_states=lambda items:{}))
    args = {'text':URL, 'selection_task_id':TASK.id, 'interactive':True}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=routes.app), base_url='http://testserver') as http:
        opened = await http.post('/api/scans', json=args)
        assert opened.status_code == 200 and opened.json()['items'] == [item(0)]
        assert not starts
        refreshed = await http.post('/api/scans', json={**args, 'refresh_selection':True})
        assert refreshed.status_code == 200 and refreshed.json()['status'] == 'scanning'
        assert starts == [(URL, True)]


@pytest.mark.asyncio
async def test_late_poll_cannot_replace_a_newer_retained_list(tmp_path, monkeypatch):
    from backend import main as routes

    jobs = {}
    for identity, started, work in [('old', 10, item(0)), ('new', 20, item(1))]:
        jobs[identity] = ScanJob(identity, **snapshot(work), created_at=started, selection_task_id=TASK.id)
    monkeypatch.setattr(routes, 'scanner', SimpleNamespace(jobs=jobs))
    monkeypatch.setattr(routes, 'DATA', tmp_path)
    monkeypatch.setattr(routes, 'tm', SimpleNamespace(get=lambda ident:TASK, selection_states=lambda items:{}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=routes.app), base_url='http://testserver') as http:
        fresh = await http.get('/api/scans/new')
        assert fresh.status_code == 200 and read_preview(tmp_path, TASK)['items'] == [item(1)]
        late = await http.get('/api/scans/old')
        assert late.status_code == 200 and late.json()['items'] == [item(0)]
        assert read_preview(tmp_path, TASK)['items'] == [item(1)]


@pytest.mark.asyncio
async def test_creator_directory_summarizes_retained_ids_without_scanning(tmp_path, monkeypatch):
    from backend import main as routes
    works = [dict(item(n), author='作者甲', author_id='a') for n in range(3)]
    works[1]['availability'] = 'restricted'
    works[2].update(author='作者乙', author_id='b')
    assert save_preview(tmp_path, TASK, snapshot(*works, complete=False))
    monkeypatch.setattr(routes, 'DATA', tmp_path)
    monkeypatch.setattr(routes, 'tm', SimpleNamespace(list_tasks=lambda: [TASK]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=routes.app), base_url='http://testserver') as client:
        response = await client.get('/api/creator-previews')
    assert response.status_code == 200
    assert response.json() == {'sources': {TASK.id: [
        {'name': '作者甲', 'id': 'a', 'works': [works[0]['id']], 'restricted': [works[1]['id']], 'complete': False},
        {'name': '作者乙', 'id': 'b', 'works': [works[2]['id']], 'restricted': [], 'complete': False},
    ]}}
