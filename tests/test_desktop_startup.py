import asyncio
from contextlib import asynccontextmanager
import json

from fastapi import FastAPI
import httpx
import pytest

from backend import desktop_http
from backend.ui_assets import UI_FONTS, UI_FONT_FILES


@pytest.mark.asyncio
@pytest.mark.parametrize('preload', [False, True])
async def test_ui_can_start_before_recovery_but_api_waits(tmp_path, monkeypatch, preload):
    profile = tmp_path / 'data' / 'ui-preferences.json'
    profile.parent.mkdir()
    profile.write_text(json.dumps({'theme': 'dark'}), encoding='utf8')
    site = desktop_http.DesktopHTTP(8123, tmp_path)
    entered, recovered = asyncio.Event(), asyncio.Event()
    calls = []

    @asynccontextmanager
    async def recovery(app):
        entered.set()
        await recovered.wait()
        calls.append('startup')
        yield
        calls.append('shutdown')

    api = FastAPI(lifespan=recovery)

    @api.post('/action')
    async def action():
        calls.append('action')
        return {'ok': True}

    @api.get('/api/health')
    async def health():
        return {'ok': True}

    imports = []
    def load():
        imports.append(True)
        return api
    monkeypatch.setattr(desktop_http, 'load_api', load)
    if preload:
        site.preload()
        pending = site._assets
        site.preload()
        assert pending is not None and pending is site._assets
        assert site.api is None and not site.ready.is_set() and not imports
    transport = httpx.ASGITransport(app=site.router)
    async with site.lifespan(None), httpx.AsyncClient(transport=transport, base_url=site.origin) as client:
        await asyncio.wait_for(entered.wait(), 3)
        try:
            action_request = asyncio.create_task(client.post('/action', headers={'Origin': site.origin}))
            health_request = asyncio.create_task(client.get('/api/health'))
            for path in ('/', '/api/health', '/desktop/live.js'):
                assert (await client.get(path, headers={'Origin': 'https://example.invalid'})).status_code == 403
                assert (await client.get(path, headers={'Host': 'example.invalid'})).status_code == 403
            page = await client.get('/')
            assert 'data-theme-mode="dark"' in page.text
            assert page.headers['cache-control'] == 'no-store'
            for path in ('/workspace.css', '/desktop/extensions.css', '/desktop/live.js'):
                result = await client.get(path)
                assert result.status_code == 200 and result.content
            for name in UI_FONT_FILES:
                font = await client.get('/fonts/' + name, headers={'Range': 'bytes=0-63'})
                assert font.status_code == 206
                with (UI_FONTS / name).open('rb') as f:
                    assert font.content == f.read(64)
            for path in ('/fonts/../desktop.py', '/desktop/private.js', '/data/history.json'):
                assert await site.early_response(path) is None
            assert not calls and not action_request.done() and not health_request.done()
        finally:
            recovered.set()
        response, health_response = await asyncio.wait_for(asyncio.gather(action_request, health_request), 3)
        assert response.json()['ok'] and health_response.json()['ok']
        assert (await client.post('/action', headers={'Origin': 'null'})).status_code == 403
        assert (await client.post('/action', headers={'Host': 'localhost:8123'})).status_code == 403
    assert imports == [True]
    assert calls == ['startup', 'action', 'shutdown']


@pytest.mark.asyncio
@pytest.mark.parametrize('preload', [False, True])
async def test_failed_service_releases_requests_without_reporting_ready(tmp_path, monkeypatch, preload):
    site = desktop_http.DesktopHTTP(8123, tmp_path)

    def failed():
        raise RuntimeError('test startup failure')

    monkeypatch.setattr(desktop_http, 'load_api', failed)
    if preload:
        site.preload()
    async with site.lifespan(None), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=site.router), base_url=site.origin
    ) as client:
        response = await asyncio.wait_for(client.get('/api/health'), 3)
        assert response.status_code == 503
        assert 'test startup failure' not in response.text
        assert site.api is None and isinstance(site.error, RuntimeError)


@pytest.mark.asyncio
async def test_preloaded_desktop_fonts_match_disk_and_preserve_origin_and_ranges(tmp_path, monkeypatch):
    from starlette.responses import Response
    from backend.ui_assets import read_bundled_assets
    site = desktop_http.DesktopHTTP(8123, tmp_path)
    # The API has no font route. Full GETs must work before and after startup.
    monkeypatch.setattr(desktop_http, 'load_api', FastAPI)
    site.preload()
    assets = await asyncio.wrap_future(site._assets)
    assert set(assets) == {'/fonts/' + n for n in UI_FONT_FILES if n.endswith('.ttf')} | {
        '/workspace.css', '/desktop/extensions.css', '/desktop/live.js'}
    assert all(type(asset) is Response for asset in assets.values())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.router), base_url=site.origin) as client:
        for url, asset in assets.items():
            folder = UI_FONTS if url.startswith('/fonts/') else UI_FONTS.parent.parent
            expected = (folder / url.rsplit('/', 1)[1]).read_bytes()
            response = await client.get(url)
            assert response.content == expected == asset.body
            if url.startswith('/fonts/'):
                assert response.headers['cache-control'] == 'private, max-age=3600'
                assert response.headers['content-type'] == 'font/ttf'
            else:
                assert response.headers['cache-control'] == ('no-cache' if url=='/workspace.css' else 'no-store')
                assert response.headers['content-type'].startswith('text/css' if url.endswith('css') else 'text/javascript')
            partial = await client.get(url, headers={'Range': 'bytes=13-62'})
            assert partial.status_code == 206 and partial.content == expected[13:63]
            for name in ['etag', 'last-modified', 'accept-ranges', 'content-type', 'cache-control']:
                assert partial.headers[name] == response.headers[name]
            assert (await client.get(url, headers={'Origin':'null'})).status_code == 403
            assert (await client.get(url, headers={'Host':'example.org'})).status_code == 403
        async with site.lifespan(None):
            await asyncio.wait_for(site.ready.wait(), 3)
            assert (await client.get(url)).content == expected
    from backend import ui_assets
    monkeypatch.setattr(ui_assets, 'UI_FONTS', tmp_path)
    assert set(read_bundled_assets()) == {'/workspace.css', '/desktop/extensions.css', '/desktop/live.js'}
    monkeypatch.setattr(ui_assets, 'FRONTEND', tmp_path/'index.html')
    assert not read_bundled_assets()


@pytest.mark.asyncio
async def test_optional_font_cache_does_not_block_startup_or_change_fallback(tmp_path):
    from concurrent.futures import Future
    site = desktop_http.DesktopHTTP(8123, tmp_path)
    site._assets = Future()
    name = next(n for n in UI_FONT_FILES if n.endswith('.ttf'))
    expected = (UI_FONTS / name).read_bytes()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.router), base_url=site.origin) as client:
        for failed in (False, True):
            if failed:
                site._assets.set_exception(OSError('cache unavailable'))
            response = await asyncio.wait_for(client.get('/fonts/'+name), 5)
            assert response.content == expected
