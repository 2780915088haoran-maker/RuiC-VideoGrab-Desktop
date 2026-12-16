"""YouTube uses one existing proxy route for extraction and media delivery.

No system settings, proxy nodes, credentials, or global environment are changed.
"""
import time
import urllib.request
from urllib.parse import urlsplit

import httpx
from yt_dlp.utils.networking import select_proxy

YOUTUBE_PROBE = 'https://www.youtube.com/generate_204'
YOUTUBE_CHUNK = 8 * 1024 * 1024
YOUTUBE_FRAGMENTS = 4
YOUTUBE_CONNECTIONS = 4


def youtube_proxy():
    proxies = urllib.request.getproxies()
    if 'http' in proxies and 'https' not in proxies:
        proxies['https'] = proxies['http']
    proxy = select_proxy(YOUTUBE_PROBE, proxies)
    if not proxy or proxy == '__noproxy__':
        return ''
    return proxy if '://' in proxy else 'http://' + proxy


def proxy_label(proxy):
    if not proxy:
        return '直连（未检测到代理）'
    try:
        parsed = urlsplit(proxy if '://' in proxy else 'http://' + proxy)
        return f'{parsed.scheme}://{parsed.hostname}' + (f':{parsed.port}' if parsed.port else '')
    except ValueError:
        return '已配置代理'


def youtube_options():
    return {'proxy':youtube_proxy(), 'concurrent_fragment_downloads':YOUTUBE_FRAGMENTS}


def network_status():
    return {'route':proxy_label(youtube_proxy()), 'chunk_mib':8, 'fragment_concurrency':4,
            'http_connections':YOUTUBE_CONNECTIONS,
            'note':'仅跟随现有代理，不自动切换节点；新任务生效，不降低画质'}


def check_youtube():
    proxy = youtube_proxy()
    start = time.monotonic()
    result = {'route':proxy_label(proxy), 'ok':False}
    try:
        # This tests only the public connection, never a user's cookies/media.
        with httpx.Client(proxy=proxy or None, trust_env=False, follow_redirects=False,
                          timeout=httpx.Timeout(5)) as client:
            response = client.head(YOUTUBE_PROBE)
        result.update(ok=response.status_code==204, status=response.status_code)
        result['message'] = ('YouTube 连接正常（非下载测速）' if result['ok']
                             else f'连接返回 HTTP {response.status_code}，请检查当前代理或访问条件')
    except Exception as exc:
        # Exception strings may contain authenticated proxy URLs. Expose a safe
        # classification, not the URL, traceback, cookie, or exception text.
        result.update(error_kind=type(exc).__name__, message='YouTube 连接未通过，请检查代理是否运行及所选节点；未自动改用直连')
    result['elapsed_ms'] = round((time.monotonic()-start)*1000)
    return result
