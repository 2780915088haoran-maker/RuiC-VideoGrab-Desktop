from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from backend.engine import YtDlpEngine
from backend.identity import identity_metadata
from backend.platforms import detect_platform, extract_urls


@pytest.mark.parametrize('url,platform', [
    ('https://cdn.example.org/backup/douyin.com/video.mp4', 'other'),
    ('https://www.douyin.com/video/7600111125330000100?ref=https://www.youtube.com/', 'douyin'),
    ('HTTPS://B23.TV:443/example', 'bilibili'),
])
def test_engine_route_agrees_with_url_identity(url, platform):
    assert detect_platform(url)==identity_metadata(url)['platform']==platform


def test_standalone_signed_queries_and_pasted_share_text():
    signed = 'https://cdn.example.org/clip.mp4?part=2&signature=AbC.!'
    upper = 'HTTPS:' + signed.split(':',1)[1]
    wrapped = '看这个（https://v.douyin.com/sample/）。'
    assert extract_urls(f'  {upper}  \n{wrapped}\n{signed}') == [
        signed, 'https://v.douyin.com/sample/',
    ]


def test_b23_redirect_probes_only_real_short_links(monkeypatch):
    calls = []
    short = 'https://B23.TV:443/sample'
    target = 'https://www.bilibili.com/video/BV1bK411W797?p=2'

    @contextmanager
    def stream(method, url, **options):
        assert method=='GET' and options['follow_redirects']
        calls.append(url)
        yield SimpleNamespace(url=target)

    def read_body(*args, **kwargs):
        pytest.fail('redirect detection must not download a response body')

    monkeypatch.setattr(httpx,'stream',stream)
    monkeypatch.setattr(httpx,'get',read_body)
    mirror = 'https://cdn.example.org/mirror/b23.tv/file.mp4'
    assert YtDlpEngine._resolve_short_link(mirror)==mirror and not calls
    assert YtDlpEngine._resolve_short_link(short)==target and calls==[short]


def test_adjacent_links_curly_quotes_and_signed_nested_url():
    a = 'https://v.douyin.com/test/'
    b = 'https://b23.tv/sample'
    c = 'https://cdn.example.org/item.mp4?next=a,https://example.org&sig=x.!'
    assert extract_urls(f'{a},{b};{c}\n复制“{b}”打开\u200b{a}\ufeff') == [a, b, c]
    assert extract_urls(f'“{b}”打开，\u200b{a}\ufeff') == [b, a]
    assert extract_urls(f'{a}#ref,https://example.org') == [a+'#ref,https://example.org']


@pytest.mark.parametrize('host', ['b23.tv','vm.tiktok.com','vt.tiktok.com','xhslink.com'])
def test_scanner_uses_only_short_link_destination(monkeypatch, host):
    from backend.scanner import resolve_source
    target = 'https://www.bilibili.com/video/BV1bK411W797?p=2'
    visited = []

    @contextmanager
    def stream(method, url, **kwargs):
        assert method == 'GET' and kwargs['follow_redirects']
        yield SimpleNamespace(url=target)
        visited.append(url)

    monkeypatch.setattr(httpx, 'get', lambda *args, **kwargs: pytest.fail('must not fetch body'))
    monkeypatch.setattr(httpx, 'stream', stream)
    url = f'https://{host}/s'
    assert resolve_source(url) == (target, 'single')
    assert visited == [url]
