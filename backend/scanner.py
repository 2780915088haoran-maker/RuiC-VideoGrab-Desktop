"""Expand profile/collection URLs into selectable works before downloading."""
from __future__ import annotations

from contextlib import ExitStack
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, urlparse
import uuid

import httpx
import yt_dlp

from .engine import EngineConfig, DownloadError
from .platforms import detect_platform, extract_urls
from .douyin_session import cache_aweme, douyin_context
from .library import aweme_metadata
from .avatars import avatars_for
from .identity import identity_metadata, resolve_douyin_share
from .rendered_gallery import RESTRICTED_NOTE


DIRECT_MEDIA = re.compile(r'\.(?:mp4|webm|mkv|mov|mp3|m4a)$', re.I)


def check_direct_media(url):
    """Read at most a small media prefix. A server may ignore Range or reject it."""
    try:
        for ranged in (True, False):
            headers = {'Accept-Encoding': 'identity', 'User-Agent': 'Mozilla/5.0'}
            if ranged:
                headers['Range'] = 'bytes=0-511'
            with httpx.stream('GET', url, headers=headers, follow_redirects=True, timeout=6) as response:
                code = response.status_code
                if ranged and code in (400, 416):
                    continue
                if code in (401, 403):
                    return False  # The actual downloader can use the user's own login settings.
                if code not in (200, 206):
                    raise DownloadError(f'媒体直链无法访问（HTTP {code}），请检查或重新复制链接')
                prefix = next(response.iter_bytes(chunk_size=512), b'')
                media_type = response.headers.get('content-type', '').partition(';')[0].strip().lower()
                stripped = prefix.lstrip().lower()
                if not stripped or media_type.startswith('text/') or media_type == 'application/json' or stripped.startswith((b'<', b'{', b'[')):
                    raise DownloadError('直链返回了空内容或网页，未取得可下载的媒体')
                recognizable = (prefix[4:8] == b'ftyp' or prefix.startswith((b'\x1aE\xdf\xa3', b'ID3', b'OggS', b'RIFF'))
                                or prefix[:2] in (b'\xff\xfb', b'\xff\xf3', b'\xff\xf2'))
                return recognizable or media_type.startswith(('video/', 'audio/'))
    except httpx.HTTPError:
        raise DownloadError('媒体直链连接失败，请检查网络或重新复制链接') from None


def classify_url(url):
    parsed = urlparse(url)
    platform = identity_metadata(url)['platform']
    path = parsed.path.rstrip('/')
    query = parse_qs(parsed.query, keep_blank_values=True)
    if platform == 'douyin':
        if 'modal_id' in query:
            return 'single'
        if re.search(r'/(?:share/)?user/[^/]+', path):
            return 'profile'
        if re.search(r'/(?:collection|mix|series)/\d+', path):
            return 'collection'
        if re.search(r'/(?:share/)?(?:video|note|gallery)/\d+', path):
            return 'single'
        return 'unknown'
    if platform == 'youtube':
        return 'collection' if query.get('list') or re.search(r'^/(?:@|channel/|c/|user/|playlist)', path) else 'single'
    if platform == 'tiktok':
        return 'single' if re.search(r'/(?:video|photo)/\d+', path) else 'profile'
    if platform == 'bilibili':
        return 'profile' if (parsed.hostname or '').startswith('space.') else 'single'
    if platform == 'xhs' and '/user/profile/' in path:
        return 'profile'
    if DIRECT_MEDIA.search(path):
        return 'single'
    return 'unknown'


def resolve_source(url, *, timeout=20):
    host = (urlparse(url).hostname or '').lower()
    if host in {'v.douyin.com','v.iesdouyin.com'}:
        url = resolve_douyin_share(url, timeout)
    elif host in {'b23.tv','vm.tiktok.com','vt.tiktok.com','xhslink.com'}:
        # Only the final URL is needed. Leave the actual page/media to its extractor.
        with httpx.stream('GET', url, follow_redirects=True, timeout=timeout,
                          headers={'User-Agent':'Mozilla/5.0'}) as response:
            url = str(response.url)
    metadata = identity_metadata(url)
    if metadata['platform'] == 'douyin':
        parsed = urlparse(url)
        kind = classify_url(url)
        if kind == 'profile':
            identity = re.search(r'/user/([^/?]+)', parsed.path).group(1)
            url = 'https://www.douyin.com/user/' + identity
        elif kind == 'single':
            identity = metadata.get('media_id', '')
            if not re.fullmatch(r'[0-9]{15,22}', identity):
                raise DownloadError('作品编号缺失或冲突，请重新复制单条作品链接', category='invalid_link')
            prefix = 'note' if '/note/' in parsed.path or '/gallery/' in parsed.path else 'video'
            url = f'https://www.douyin.com/{prefix}/{identity}'
    return url, classify_url(url)


def entry_cover(entry):
    cover = entry.get('thumbnail')
    if isinstance(cover, str) and cover.startswith(('https://', 'http://')):
        return cover
    # Flat playlist entries often have only the ordered list of work thumbnails.
    thumbnails = entry.get('thumbnails')
    if isinstance(thumbnails, list):
        for image in reversed(thumbnails):
            cover = image.get('url') if isinstance(image, dict) else None
            if isinstance(cover, str) and cover.startswith(('https://', 'http://')):
                return cover
    return None


def aweme_to_item(aweme, source, avatars=None):
    identity = str(aweme.get('aweme_id', ''))
    if not re.fullmatch(r'\d{15,22}', identity):
        return None
    video = aweme.get('video') or {}
    images = aweme.get('images') or []
    count = len(images) or aweme.get('_visible_image_count') or 0
    kind = 'images' if count else 'video'
    cover = (video.get('cover') or {}).get('url_list') or []
    if not cover and images:
        cover = next((img['url_list'] for img in images if isinstance(img, dict) and img.get('url_list')), [])
    author = aweme.get('author') or {}
    timestamp = aweme.get('create_time')
    return {'id':identity, 'url':f"https://www.douyin.com/{'note' if kind == 'images' else 'video'}/{identity}",
            'title':next((s.strip() for s in (aweme.get('desc'),aweme.get('item_title'),aweme.get('preview_title'),
                          (aweme.get('share_info') or {}).get('share_title')) if isinstance(s,str) and s.strip()), identity),
            'platform':'douyin', 'author':author.get('nickname') or '',
            'thumbnail':cover[0] if cover else None, 'kind':kind, 'image_count':count,
            **({'availability':'restricted','download_reason':RESTRICTED_NOTE} if aweme.get('_download_restricted') else {}),
            'has_motion':bool(images and ((video.get('play_addr') or {}).get('url_list') or any(
                ((img.get('video') or {}).get('play_addr') or {}).get('url_list') for img in images if isinstance(img, dict)))),
            'timestamp':timestamp, 'source':source, **aweme_metadata(aweme, avatars)}


@dataclass
class ScanJob:
    id: str
    status: str = 'scanning'
    message: str = '正在识别链接…'
    items: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    truncated: bool = False
    complete: bool = True
    browser_retry: bool = False
    created_at: float = field(default_factory=time.time)
    selection_task_id: str | None = None
    _selection_saved: bool = False
    _selection_input: str | None = None
    _save_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _on_finished: Callable | None = field(default=None, init=False, repr=False)
    _by_key: dict = field(default_factory=dict, init=False, repr=False)
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self):
        for item in self.items:
            self._by_key.setdefault((item['platform'], item['id']), item)

    def snapshot(self):
        with self._lock:
            sources = [dict(x) for x in self.sources]
            if self._selection_input and len(sources) == 1:
                sources[0]['input_url'] = self._selection_input
            return {'id':self.id, 'status':self.status, 'message':self.message,
                    'items':[dict(x) for x in self.items], 'sources':sources,
                    'errors':list(self.errors), 'count':len(self.items),
                     'truncated':self.truncated, 'complete':self.complete, 'created_at':self.created_at,
                     'browser_retry':self.browser_retry}

    def add(self, item, limit):
        if not item:
            return
        with self._lock:
            key = (item['platform'], item['id'])
            row = self._by_key.get(key)
            if row is not None:
                for field in ('title','author','thumbnail','author_id','author_sec_uid','author_avatar'):
                    if item.get(field) and (not row.get(field) or row[field] == row['id']):
                        row[field] = item[field]
                if item.get('availability')=='restricted' or (
                    row.get('availability')!='restricted' and item.get('kind')=='images'
                    and (item.get('image_count') or 0) > (row.get('image_count') or 0)):
                    for field in ('url','kind','image_count','has_motion','availability','download_reason'):
                        if field in item: row[field] = item[field]
                return
            if len(self.items) >= limit:
                self.truncated = True
                self.complete = False
                return
            self._by_key[key] = item
            self.items.append(item)


class Scanner:
    def __init__(self, config: EngineConfig):
        self.config = config
        self.avatars = avatars_for(Path(config.data_dir)) if config else None
        self.jobs = {}

    def _register(self, job):
        if any(j.status in ('scanning','cancelling') for j in self.jobs.values()):
            raise ValueError('已有解析任务进行中，请等它完成或先停止解析')
        for identity in list(self.jobs)[:-9]:
            self.jobs.pop(identity, None)
        self.jobs[job.id] = job
        return job

    def reopen_selection(self, task_id, saved):
        message = '已载入保存在本机的作品列表，请勾选要下载的作品'
        if not saved['complete']: message += '。列表只包含当时可见的作品'
        return self._register(ScanJob(uuid.uuid4().hex[:12], **saved, message=message,
                                      selection_task_id=task_id, _selection_saved=True))

    def start(self, text, limit=500, interactive=False):
        urls = extract_urls(text)
        if not urls:
            raise ValueError('没有识别到有效链接')
        if len(urls) > 100:
            raise ValueError('每次最多输入 100 个来源链接')
        job = self._register(ScanJob(uuid.uuid4().hex[:12]))
        threading.Thread(target=self._run, args=(job, urls, max(1,min(limit,5000)), interactive), daemon=True).start()
        return job

    def cancel(self, identity):
        job = self.jobs.get(identity)
        if not job or job.status not in ('scanning','cancelling'):
            return False
        job.status = 'cancelling'
        job.message = '正在停止；已解析的作品会保留'
        job._cancel.set()
        return True

    def _run(self, job, urls, limit, interactive):
        cleanup = ExitStack()
        try:
            for index, raw_url in enumerate(urls):
                if job._cancel.is_set():
                    break
                if len(job.items) >= limit:
                    job.truncated = True
                    job.complete = False
                    break
                source = {'input_url':raw_url, 'url':raw_url, 'kind':'unknown', 'count':0, 'complete':False}
                job.sources.append(source)
                before = len(job.items)
                try:
                    url, kind = resolve_source(raw_url)
                    platform = identity_metadata(url)['platform']
                    source.update(url=url, kind=kind, platform=platform)
                    job.message = '正在解析' + {'profile':'博主主页','collection':'合集','single':'作品'}.get(kind,'链接')
                    if platform == 'douyin' and kind in ('profile','collection'):
                        source['complete'] = self._douyin(job, url, kind, limit, interactive)
                    elif platform == 'douyin' and kind == 'single':
                        from .douyin import DouyinEngine
                        if interactive:
                            job.message = '请在弹出的 Edge 中手动完成登录或验证，取得作品后将返回列表'
                        # Only the final headless page may outlive publication. Keep
                        # Playwright teardown on its owning thread and do not stack browsers.
                        defer = not interactive and index == len(urls)-1
                        aweme = DouyinEngine(self.config)._fetch_aweme(
                            url, interactive=interactive, cancel=job._cancel, cleanup=cleanup if defer else None)
                        job.add(aweme_to_item(aweme, url, self.avatars), limit)
                        source['complete'] = True
                    elif kind == 'single':
                        direct = DIRECT_MEDIA.search(urlparse(url).path)
                        verified = check_direct_media(url) if direct else False
                        if job._cancel.is_set():
                            break
                        identity = identity_metadata(url).get('media_id') if platform != 'other' else None
                        item = {'id':identity or url, 'url':url, 'platform':platform,
                                'title':url, 'author':'', 'thumbnail':None, 'kind':'video', 'timestamp':None, 'source':url,
                                'availability':'verified' if verified else 'unverified'}
                        job.add(item, limit)
                        source['complete'] = True
                    else:
                        source['complete'] = self._generic(job, url, limit)
                except Exception as exc:
                    job.errors.append(str(exc))
                    if (not interactive and isinstance(exc, DownloadError)
                            and exc.category in ('authentication', 'verification')
                            and detect_platform(source['url']) == 'douyin'):
                        job.browser_retry = True
                source['count'] = len(job.items) - before
                if not source['complete']:
                    job.complete = False
            if job._cancel.is_set():
                job.status = 'cancelled'
                job.complete = False
                job.message = f'已停止，保留 {len(job.items)} 条作品，可勾选下载'
            elif not job.items:
                job.status = 'error'
                job.complete = False
                job.message = job.errors[0] if job.errors else '未解析到作品，请检查链接或开启浏览器验证后重试'
            else:
                job.message = f'已解析 {len(job.items)} 条作品，请勾选后批量下载'
                pending = sum(item.get('availability') == 'unverified' for item in job.items)
                if pending:
                    job.message = f'已识别 {len(job.items)} 条，其中 {pending} 条待验证，可手动勾选后尝试下载'
                if job.truncated:
                    job.message += '（达到数量上限，未代表全部作品）'
                elif not job.complete:
                    job.message += '（部分结果，平台未确认已到底）'
                job.status = 'done'
        except Exception as exc:
            job.status = 'error'
            job.complete = False
            job.message = str(exc)
        finally:
            # The window may have closed or switched pages before the last poll.
            with job._lock:
                finished = job._on_finished
            if finished:
                try:
                    finished(job, job.snapshot())
                except Exception:
                    logging.exception('Could not retain the completed selection')
            try:
                cleanup.close()
            except Exception:
                logging.warning('Could not close the completed scan browser cleanly')

    def _generic(self, job, url, limit):
        options = {'quiet':True, 'no_warnings':True, 'extract_flat':'in_playlist',
                   'skip_download':True, 'lazy_playlist':True, 'noplaylist':False,
                   'socket_timeout':20, 'retries':1, 'playlistend':limit + 1}
        if detect_platform(url) == 'youtube':
            from .network import youtube_options
            options.update(youtube_options())
        if self.config.cookie_file and Path(self.config.cookie_file).exists():
            options['cookiefile'] = self.config.cookie_file
        target = urlparse(url)
        if detect_platform(url) == 'youtube' and re.fullmatch(r'/(?:@[^/]+|(?:channel|c|user)/[^/]+)/?',target.path):
            target = target._replace(path=target.path.rstrip('/')+'/videos')
        with yt_dlp.YoutubeDL(options) as ydl:
            data = ydl.extract_info(target.geturl(), download=False) or {}
            is_list = data.get('_type') in ('playlist','multi_video')
            entries = data.get('entries') if is_list else [data]
            channel_id = data.get('channel_id') or data.get('uploader_id')
            channel = data.get('channel') or data.get('uploader') or ''
            channel_page = bool(re.match(r'^/(?:@|channel/|c/|user/)', urlparse(url).path))
            portrait = None
            if self.avatars and is_list and detect_platform(url) == 'youtube':
                address = next((t.get('url') for t in (data.get('thumbnails') or [])
                                if isinstance(t, dict) and t.get('id') == 'avatar_uncropped'), None)
                portrait = self.avatars.remember('youtube', channel_id, channel, address)
                if portrait and job.sources:
                    with job._lock:
                        job.sources[-1].update(author_avatar=portrait, author=channel, author_id=channel_id)
            for entry in entries or []:
                if job._cancel.is_set():
                    return False
                if not entry:
                    job.complete = False
                    continue
                if entry.get('_type') in ('playlist','multi_video'):
                    raise DownloadError('这个链接包含多层列表，请使用具体的视频页、频道 /videos 或播放列表链接')
                link = entry.get('webpage_url') or entry.get('url') or ''
                if not link.startswith(('http://','https://')):
                    if detect_platform(url) == 'youtube' and entry.get('id'):
                        link = 'https://www.youtube.com/watch?v=' + entry['id']
                    else:
                        continue
                author_id = entry.get('channel_id') or entry.get('uploader_id')
                author = entry.get('channel') or entry.get('uploader') or ''
                same_owner = (author_id == channel_id if author_id and channel_id else
                              author == channel if author and channel else channel_page)
                job.add({'id':str(entry.get('id') or link), 'url':link,
                         'title':entry.get('title') or link, 'platform':detect_platform(link),
                         'author':author or (channel if same_owner else ''),
                         'author_id':author_id or (channel_id if same_owner else None),
                         **({'author_avatar':portrait} if portrait and same_owner else {}),
                         'thumbnail':entry_cover(entry), 'kind':'video',
                         'timestamp':entry.get('timestamp'), 'source':url}, limit)
                if job.truncated:
                    return False
        return True

    def _douyin(self, job, url, kind, limit, interactive):
        from playwright.sync_api import sync_playwright
        source_id = urlparse(url).path.rstrip('/').split('/')[-1]
        api_suffix = '/aweme/post/' if kind == 'profile' else '/mix/aweme/'
        # Only collect matching list APIs. Recommendation feeds are not the author's works.
        saw_end = False
        api_pages = 0
        expected_count = None
        source_seen = set()
        with sync_playwright() as p:
            with douyin_context(p, self.config, interactive=interactive) as context:
                page = context.new_page()
                def on_response(response):
                    nonlocal saw_end, api_pages, expected_count
                    parsed = urlparse(response.url)
                    if detect_platform(response.url) != 'douyin':
                        return
                    query = parse_qs(parsed.query)
                    if kind == 'profile' and '/user/profile/other/' in parsed.path:
                        try:
                            user = response.json().get('user') or {}
                            profile_id = query.get('sec_user_id', [user.get('sec_uid')])[0]
                            if profile_id == source_id and job.sources:
                                meta = aweme_metadata({'author':user}, self.avatars)
                                with job._lock:
                                    job.sources[-1].update({k:v for k,v in meta.items() if k.startswith('author') and v})
                            count = user.get('aweme_count')
                            if isinstance(count, str) and re.fullmatch(r'[0-9]{1,9}', count):
                                count = int(count)
                            if profile_id == source_id and type(count) is int and count >= 0:
                                expected_count = count
                        except Exception:
                            pass
                    if api_suffix not in parsed.path:
                        return
                    field = 'sec_user_id' if kind == 'profile' else 'mix_id'
                    if query.get(field, [''])[0] != source_id:
                        return
                    try:
                        data = response.json()
                        items = data.get('aweme_list')
                        if not isinstance(items,list):
                            return
                        api_pages += 1
                        for aweme in items:
                            item = aweme_to_item(aweme, url, self.avatars)
                            if item:
                                source_seen.add(item['id'])
                                cache_aweme(self.config, aweme)
                                job.add(item, limit)
                        if data.get('has_more') in (False,0) and data.get('status_code',0) == 0:
                            saw_end = True
                    except Exception:
                        pass
                page.on('response', on_response)
                try:
                    page.goto(url, wait_until='domcontentloaded', timeout=35000)
                except Exception:
                    pass
                deadline = time.monotonic() + (300 if interactive else 120)
                idle = 0
                warmup = 0
                last_count = len(job.items)
                handled_pages = 0
                while time.monotonic() < deadline and not job._cancel.is_set() and not page.is_closed():
                    # Pump browser events while waiting. Advance on a fresh page of works,
                    # but keep the one-second cadence for idle, login and verification.
                    for tick in range(10):
                        page.wait_for_timeout(100)
                        if job._cancel.is_set() or page.is_closed():
                            return False
                        if api_pages != handled_pages and not interactive:
                            if len(job.items) >= limit or (saw_end and expected_count is not None):
                                break
                            if not saw_end and len(job.items) > last_count and tick >= 2:
                                break
                    handled_pages = api_pages
                    title = page.title()
                    if '验证码' in title or '安全验证' in title:
                        if not interactive:
                            job.browser_retry = True
                            job.errors.append('抖音要求完成安全验证后才能继续读取作品。')
                            return False
                        saw_end = False
                        job.message = '请在弹出的 Edge 中手动完成验证或登录，完成后将继续解析'
                        continue
                    expected_more = expected_count is not None and len(source_seen) < expected_count
                    login_gate = page.get_by_text('登录后查看更多作品', exact=False).first
                    needs_login = login_gate.count() and login_gate.is_visible()
                    if len(job.items) >= limit:
                        if not saw_end or expected_more or needs_login:
                            job.truncated = True
                        return saw_end and not job.truncated
                    if needs_login:
                        if not interactive:
                            job.browser_retry = True
                            job.errors.append('抖音提示“登录后查看更多作品”。')
                            return False
                        saw_end = False
                        job.message = f'已找到 {len(job.items)} 条；请在 Edge 中手动登录，登录后将继续读取更多作品'
                        continue
                    if saw_end:
                        if expected_more:
                            job.errors.append(f'抖音主页显示 {expected_count} 条，本次只取得 {len(source_seen)} 条作品')
                        return not expected_more
                    warmup += 1
                    if not api_pages and warmup < 15:
                        continue
                    # The site's list container scrolls independently of the window.
                    page.evaluate("""() => {
                        const nodes = [...document.querySelectorAll('main, [data-e2e="user-post-list"], div')];
                        const scrollers = nodes.filter(n => n.clientHeight > 200 && n.scrollHeight > n.clientHeight + 50 && ['auto','scroll'].includes(getComputedStyle(n).overflowY));
                        for (const n of scrollers) n.scrollTop = n.scrollHeight;
                        window.scrollTo(0, document.body.scrollHeight);
                    }""")
                    page.mouse.wheel(0, 2800)
                    if len(job.items) == last_count:
                        idle += 1
                    else:
                        idle = 0
                        last_count = len(job.items)
                    job.message = f'正在解析主页作品：已找到 {len(job.items)} 条' + (f' / 主页显示 {expected_count} 条' if expected_count else '')
                    if idle >= 12:
                        if interactive:
                            job.message = f'已找到 {len(job.items)} 条，等待更多作品。若浏览器要求登录，请手动完成；也可点击停止保留结果'
                        else:
                            job.browser_retry = True
                            job.errors.append('抖音暂未返回更多作品，可在浏览器中重新解析。')
                            return False
                return False
