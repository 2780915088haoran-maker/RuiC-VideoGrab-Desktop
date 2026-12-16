"""Small, local-only portrait cache shared by scans, archived tasks and the UI."""
import asyncio
import hashlib
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

WEEK = 7 * 86400
MAX_BYTES = 3 * 1024 * 1024
KEY = re.compile(r'(?:douyin|youtube)-[A-Za-z0-9_-]{1,128}\Z')
CDNS = {'douyin': ('douyinpic.com', 'douyinstatic.com', 'douyincdn.com', 'byteimg.com',
                   'pstatp.com', 'bytedance.com', 'amemv.com', 'snssdk.com'),
        'youtube': ('ggpht.com', 'googleusercontent.com', 'ytimg.com')}


def trusted_url(platform, url):
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        return bool(parts and parts.scheme == 'https' and not parts.username and not parts.password
                    and parts.port in (None, 443) and parts.hostname and any(
                        parts.hostname == host or parts.hostname.endswith('.' + host) for host in CDNS.get(platform, ())))
    except ValueError:
        return False


def image_type(data):
    if data.startswith(b'\xff\xd8\xff'): return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'): return 'image/png'
    if data.startswith((b'GIF87a', b'GIF89a')): return 'image/gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP': return 'image/webp'
    if data[4:8] == b'ftyp' and data[8:12] in (b'avif', b'avis'): return 'image/avif'
    return None


def fetch_image(platform, url):
    from .network import youtube_proxy
    proxy = youtube_proxy() if platform == 'youtube' else None
    deadline = time.monotonic() + 6
    with httpx.Client(proxy=proxy or None, trust_env=platform!='youtube', timeout=3,
                      headers={'User-Agent':'Mozilla/5.0', 'Accept':'image/*'}) as client:
        for _ in range(4):
            if not trusted_url(platform, url) or time.monotonic() > deadline: return
            with client.stream('GET', url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get('location', ''))
                    continue
                if response.status_code != 200: return
                data = bytearray()
                for part in response.iter_bytes(65536):
                    if len(data) + len(part) > MAX_BYTES or time.monotonic() > deadline: return
                    data.extend(part)
                if image_type(data): return data


class AvatarCache:
    def __init__(self, data_dir):
        self.folder = Path(data_dir) / 'avatars'
        self.sources, self.pending, self.retry_at = {}, {}, {}
        self.lock = threading.RLock()
        self.pool = None

    def remember(self, platform, author_id, name, url, *, prefetch=True):
        if not trusted_url(platform, url) or not (author_id or name): return None
        identity = str(author_id or '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identity):
            identity = hashlib.sha256(str(author_id or name).encode('utf-8')).hexdigest()
        key = platform + '-' + identity
        with self.lock:
            self.sources[key] = (platform, url)
            if prefetch: self._schedule(key)
        return '/api/avatars/' + key

    def _schedule(self, key):
        if key in self.pending: return self.pending[key]
        if key not in self.sources or time.time() < self.retry_at.get(key, 0): return
        try:
            expires = (self.folder / key).stat().st_mtime + WEEK
            if expires > time.time():
                self.retry_at[key] = expires
                return
        except OSError:
            pass
        try:
            if self.pool is None:
                self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='avatar')
            future = self.pool.submit(self._download, key, *self.sources[key])
        except (RuntimeError, OSError):
            self.retry_at[key] = time.time() + 60
            return
        self.pending[key] = future
        return future

    def _download(self, key, platform, url):
        delay = 60
        try:
            data = fetch_image(platform, url)
            if not data: return
            self.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.folder, delete=False) as temp:
                path = Path(temp.name)
            try:
                path.write_bytes(data)
                os.replace(path, self.folder / key)
            finally:
                path.unlink(missing_ok=True)
            delay = WEEK
        except Exception:
            # Optional metadata must never interrupt a scan, download or startup.
            pass
        finally:
            with self.lock:
                self.pending.pop(key, None)
                self.retry_at[key] = time.time() + delay

    def _read_local(self, key):
        path = self.folder / key
        try:
            with path.open('rb') as f:
                data = f.read(MAX_BYTES + 1)
                age = int(time.time() - os.fstat(f.fileno()).st_mtime)
            mime = image_type(data)
            if mime and len(data) <= MAX_BYTES: return data, mime, max(0, min(WEEK, WEEK-age))
        except OSError:
            return

    async def read(self, key):
        if not KEY.fullmatch(key): return
        with self.lock: future = self._schedule(key)
        cached = await asyncio.to_thread(self._read_local, key)
        if cached or not future: return cached
        # Waiting for the CDN must not occupy an executor thread used by real downloads.
        try: await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), timeout=7)
        except (TimeoutError, RuntimeError): return
        return await asyncio.to_thread(self._read_local, key)

    def close(self):
        with self.lock:
            if self.pool:
                self.pool.shutdown(wait=False, cancel_futures=True)
                self.pool = None
                self.pending = {key:f for key,f in self.pending.items() if not f.cancelled()}


@lru_cache(maxsize=16)
def avatars_for(data_dir):
    return AvatarCache(data_dir)
