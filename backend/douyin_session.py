"""App-owned Douyin cookies and short-lived media cache shared by scans/downloads."""
from contextlib import contextmanager
import http.cookiejar
import json
import os
from pathlib import Path
import re
import tempfile
import time


def _domain_allowed(domain):
    host = str(domain).lstrip('.').lower()
    return host == 'douyin.com' or host.endswith('.douyin.com') or host == 'iesdouyin.com' or host.endswith('.iesdouyin.com')


def _atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(data, out, ensure_ascii=False)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load_cookies(config):
    merged = {}
    session = Path(config.data_dir) / 'douyin-session.json'
    try:
        for cookie in json.loads(session.read_text(encoding='utf-8')):
            if _domain_allowed(cookie.get('domain')) and (cookie.get('expires', -1) <= 0 or cookie['expires'] > time.time()):
                merged[(cookie['domain'], cookie['path'], cookie['name'])] = cookie
    except (OSError, ValueError, KeyError, TypeError):
        pass
    # Explicit user settings take precedence over the app's captured session.
    if config.cookie_file and Path(config.cookie_file).exists():
        jar = http.cookiejar.MozillaCookieJar(config.cookie_file)
        try:
            jar.load(ignore_discard=True, ignore_expires=False)
            for c in jar:
                if _domain_allowed(c.domain):
                    # MozillaCookieJar puts a nameless cookie's value in its name field.
                    name, value = c.name, c.value
                    if value is None:
                        name, value = '', name
                    item = {'name':name, 'value':value, 'domain':c.domain,
                            'path':c.path or '/', 'secure':bool(c.secure), 'expires':c.expires or -1}
                    merged[(item['domain'], item['path'], item['name'])] = item
        except (OSError, http.cookiejar.LoadError):
            pass
    return list(merged.values())


def save_session(config, cookies):
    _atomic_json(Path(config.data_dir) / 'douyin-session.json',
                 [c for c in cookies if _domain_allowed(c.get('domain'))])


def cache_aweme(config, aweme):
    identity = str(aweme.get('aweme_id', ''))
    if re.fullmatch(r'\d{15,22}', identity):
        _atomic_json(Path(config.data_dir) / 'media-cache' / (identity + '.json'),
                     {'saved_at':time.time(), 'aweme':aweme})


def cached_aweme(config, identity):
    if not re.fullmatch(r'\d{15,22}', str(identity)):
        return None
    try:
        value = json.loads((Path(config.data_dir) / 'media-cache' / (str(identity) + '.json')).read_text(encoding='utf-8'))
        if time.time() - value['saved_at'] < 1800:
            return value['aweme']
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return None


def launch_douyin_browser(playwright, interactive=False):
    # Use the current Windows Edge UA/engine, without a stale hardcoded Mac UA.
    try:
        browser = playwright.chromium.launch(channel='msedge', headless=not interactive)
    except Exception:
        if interactive:
            raise RuntimeError('验证窗口需要 Microsoft Edge，请安装 Edge 或在设置中粘贴 Cookies')
        browser = playwright.chromium.launch(headless=True,
                    executable_path=os.environ.get('VIDEOGRAB_BROWSER') or None)
    return browser


@contextmanager
def douyin_context(playwright, config, interactive=False, *, persist=True, browser=None):
    owned = browser is None
    if owned:
        browser = launch_douyin_browser(playwright, interactive)
    context = None
    try:
        context = browser.new_context(locale='zh-CN', viewport={'width':1360,'height':900})
        cookies = load_cookies(config)
        if cookies:
            context.add_cookies(cookies)
        try:
            yield context
        finally:
            if persist:
                try:
                    save_session(config, context.cookies())
                except Exception:
                    pass
    finally:
        try:
            if context:
                context.close()
        finally:
            if owned:
                browser.close()
