import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from backend import douyin, scanner
from backend.engine import EngineConfig
from backend.identity import resolve_douyin_share


SHORT = 'https://v.douyin.com/share-key/'
ID = '7600111125330000100'
PAGE = 'https://www.douyin.com/video/' + ID


@pytest.mark.parametrize('path,kind,canonical', [
    ('/share/video/' + ID + '/?tracking=1', 'single', PAGE),
    ('/share/note/' + ID + '/', 'single', 'https://www.douyin.com/note/' + ID),
    ('/share/user/user-key/?from=test', 'profile', 'https://www.douyin.com/user/user-key'),
])
def test_share_stops_before_downloading_the_browser_page(monkeypatch, path, kind, canonical):
    calls = []

    def respond(request):
        calls.append(str(request.url))
        assert len(calls) <= 2
        return httpx.Response(302, headers={'location': '/next/' if len(calls)==1
                                             else 'https://www.iesdouyin.com' + path})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: client)
    assert scanner.resolve_source(SHORT) == (canonical, kind)
    assert calls == [SHORT, 'https://v.douyin.com/next/']


def test_share_rejects_foreign_hop(monkeypatch):
    def respond(request):
        assert str(request.url) == SHORT
        return httpx.Response(302, headers={'location':'https://douyin.com.example.org/video/' + ID})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: client)
    assert resolve_douyin_share(SHORT, 5) == SHORT


@pytest.mark.parametrize('interactive', [False, True])
def test_complete_single_scan_publishes_before_headless_teardown(monkeypatch, tmp_path, interactive):
    from playwright import sync_api
    manager = scanner.Scanner(EngineConfig(data_dir=str(tmp_path)))
    job = scanner.ScanJob('test')
    page = Mock()
    page.is_closed.return_value = False
    page.url = PAGE
    states = []

    @contextmanager
    def fake_context(*args, **kwargs):
        yield SimpleNamespace(new_page=lambda:page)
        states.append(job.snapshot()['status'])

    @contextmanager
    def fake_playwright():
        yield object()

    def receive(*args, **kwargs):
        callback = page.on.call_args.args[1]
        callback(SimpleNamespace(url='https://www.douyin.com/aweme/v1/web/aweme/detail/',
                                 json=lambda: {'aweme_detail':{'aweme_id':ID, 'desc':'sample'}}))

    page.goto.side_effect = receive
    monkeypatch.setattr(sync_api, 'sync_playwright', fake_playwright)
    monkeypatch.setattr(douyin, 'douyin_context', fake_context)
    manager._run(job, [PAGE], 100, interactive)
    assert job.status == 'done' and job.items[0]['id'] == ID
    assert states == [('scanning' if interactive else 'done')]
    assert job.sources[0]['count'] == 1
    assert douyin.cached_aweme(manager.config, ID)['aweme_id'] == ID


@pytest.mark.asyncio
async def test_scan_poll_sees_new_work_and_final_state_without_waiting_for_another_item(monkeypatch):
    from backend import main
    job = scanner.ScanJob('polling')
    monkeypatch.setitem(main.scanner.jobs, job.id, job)
    pending = asyncio.create_task(main.get_scan(job.id, since_count=0))
    await asyncio.sleep(0)
    assert not pending.done()
    job.add({'platform':'douyin', 'id':ID, 'url':PAGE}, 10)
    assert (await asyncio.wait_for(pending, .5)).status_code == 200
    job.status = 'cancelled'
    job.items.clear()
    reply = await asyncio.wait_for(main.get_scan(job.id, since_count=0), .5)
    assert b'"status":"cancelled"' in reply.body
