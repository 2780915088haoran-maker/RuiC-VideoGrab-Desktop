"""Validate settings before replacing the downloader's active cookie file."""
import http.cookiejar
import os
from pathlib import Path
import re
import tempfile
import uuid

from yt_dlp.cookies import YoutubeDLCookieJar


def _validate(path):
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    if not lines or not http.cookiejar.NETSCAPE_MAGIC_RGX.search(lines[0]):
        raise ValueError('invalid cookie file header')
    rows = 0
    for line in lines[1:]:
        line = line.removeprefix('#HttpOnly_')
        if not line.strip() or line.startswith(('#', '$')):
            continue
        fields = line.split('\t')
        if len(fields) != 7:
            raise ValueError('invalid cookie row')
        domain, subdomains, scope, secure, expiry, name, value = fields
        if (not domain or any(c.isspace() for c in domain) or '\0' in line
                or subdomains not in ('TRUE', 'FALSE') or secure not in ('TRUE', 'FALSE')
                or domain.startswith('.') != (subdomains == 'TRUE')
                or (expiry and not re.fullmatch(r'[0-9]{1,15}(?:\.[0-9]+)?', expiry))):
            raise ValueError('invalid cookie fields')
        rows += 1
    if not rows:
        raise ValueError('empty cookie file')
    jar = YoutubeDLCookieJar(str(path))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (http.cookiejar.LoadError, AssertionError, OverflowError) as exc:
        raise ValueError('invalid cookie file') from exc
    if not len(jar):
        raise ValueError('empty cookie jar')


def save_config(path, content):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_text(content.strip('\r\n \ufeff')+'\n', encoding='utf-8')
        _validate(temp)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def check_legacy_config(path):
    if path.is_file():
        try:
            _validate(path)
        except ValueError:
            path.rename(path.with_name(f'cookies.invalid-{uuid.uuid4().hex}.txt'))
            return '旧登录配置格式无效，原件已保留。请重新粘贴浏览器导出的 Netscape 格式文件。'
    return ''
