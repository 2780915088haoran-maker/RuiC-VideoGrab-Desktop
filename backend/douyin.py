"""DouyinEngine：Playwright 真浏览器过风控 + aweme_detail 提取 + 直链下载。

无 cookie 可用（真 Chromium 内核过抖音风控）。fallback 说明见 download 错误文案。
"""
from __future__ import annotations

import asyncio
import os
import time
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from .avatars import avatars_for
import re
from typing import Optional
from urllib.parse import urlsplit

import httpx

from .engine import DownloadError, DownloadResult, Engine, EngineConfig, ProgressCallback, _clean_filename
from .douyin_session import cache_aweme, cached_aweme, douyin_context
from .library import aweme_metadata
from .control import DownloadPaused, control_for
from .transfer import download_http
from .media_validation import image_extension, validate_tracks, validate_video
from .identity import identity_metadata, resolve_douyin_share
from .rendered_gallery import rendered_gallery, RESTRICTED_NOTE


# ---------------------------------------------------------------- 提取纯函数

@dataclass(frozen=True)
class MediaAddress:
    urls: tuple[str, ...]
    size: Optional[int] = None


def _address(value, *, video=False):
    value = value or {}
    try:
        size = int(value.get('data_size') or 0)
    except (TypeError, ValueError):
        size = 0
    urls = []
    for url in value.get('url_list') or ():
        if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
            continue
        # Preserve the source rendition (and its signed query) when the platform
        # supplies its byte length. Retain legacy quality selection for old play URLs.
        if video and size <= 0 and '/playwm/' in urlsplit(url).path:
            url = url.replace('/playwm/', '/play/').replace('&ratio=720p', '&ratio=1080p')
        if url not in urls:
            urls.append(url)
    return MediaAddress(tuple(urls), size if size > 0 else None)


@dataclass
class MediaSpec:
    kind: str
    title: str
    cover: Optional[str]
    video: MediaAddress
    images: list[MediaAddress]
    motion: dict[int, MediaAddress]

    @property
    def video_url(self):
        return next(iter(self.video.urls), None)

    @property
    def image_urls(self):
        return [image.urls[0] for image in self.images]


def extract_media(aweme_detail: dict) -> MediaSpec:
    """从 aweme_detail 提媒体信息。失败抛 DownloadError。"""
    video = aweme_detail.get("video") or {}
    movie = _address(video.get('play_addr'), video=True)
    images = []
    motion = {}
    for index, photo in enumerate(aweme_detail.get('images') or (), 1):
        if not isinstance(photo, dict) or not (still := _address(photo)).urls:
            raise DownloadError(f'图集第 {index} 张缺少原图地址，请重新解析', category='unavailable')
        images.append(still)
        clip = _address((photo.get('video') or {}).get('play_addr'), video=True)
        if clip.urls:
            motion[index] = clip
    cover = (video.get("cover") or {}).get("url_list") or [None]
    title = (aweme_detail.get("desc") or "").strip() or "抖音视频"
    if not movie.urls and not images:
        raise DownloadError("抖音返回了数据，但没有可下载的视频/图片（可能被风控，请稍后重试）")
    return MediaSpec('images' if images else 'video', title, cover[0], movie, images, motion)


# ---------------------------------------------------------------- 引擎

class DouyinEngine(Engine):
    """抖音适配器：headless Chromium 打开视频页，拦截 aweme/detail 响应。"""

    def __init__(self, config: EngineConfig, *, detail_readers=None):
        self.config = config
        self.detail_readers = detail_readers

    async def download(self, url: str, dest_dir: str,
                       progress_cb: ProgressCallback) -> DownloadResult:
        return await asyncio.to_thread(self._download_sync, url, dest_dir, progress_cb)

    # ---- 同步主流程（跑在线程里）----

    def _download_sync(self, url: str, dest_dir: str,
                       progress_cb: ProgressCallback) -> DownloadResult:
        os.makedirs(dest_dir, exist_ok=True)
        control = control_for(progress_cb)
        control.checkpoint()
        aweme = self._fetch_aweme(url, cancel=control.event, control=control)
        control.checkpoint()
        control.identify('douyin', aweme.get('aweme_id'))
        if aweme.get('_download_restricted'):
            raise DownloadError(RESTRICTED_NOTE, category='download_restricted', retryable=False)
        spec = extract_media(aweme)
        title = _clean_filename(spec.title)
        # A title may change while the application is closed; the stable work ID
        # keeps that same task's checkpoint reachable after the next extraction.
        staging_name = _clean_filename(str(aweme.get('aweme_id') or title))
        try:
            if control.expected_images and len(spec.images) < control.expected_images:
                raise DownloadError(f'预览有 {control.expected_images} 张原图，下载时仅返回 {len(spec.images)} 张，请重新解析',
                                    category='incomplete_gallery')
            if spec.kind == "video":
                path = os.path.join(dest_dir, f"{staging_name}.mp4")
                self._download_asset(spec.video, path, progress_cb, control=control, video=True)
            else:
                path = self._download_images(spec.images, dest_dir, staging_name, progress_cb,
                                             movie=spec.video, motion=spec.motion)
        except DownloadError as exc:
            if exc.category in ('authentication', 'unavailable', 'integrity', 'incomplete_gallery'):
                # Signed URLs can expire before the metadata cache's TTL. Do
                # not automatically retry a gated response, but let the next
                # user retry perform a fresh normal extraction.
                identity = str(aweme.get('aweme_id') or '')
                if re.fullmatch(r'\d{15,22}', identity):
                    try:
                        (Path(self.config.data_dir) / 'media-cache' / f'{identity}.json').unlink(missing_ok=True)
                    except OSError:
                        pass
                control.note('下次重试将重新解析作品并获取媒体地址')
            control.checkpoint()
            raise
        control.checkpoint()
        return DownloadResult(title=spec.title, thumbnail=spec.cover,
                              file_path=path, size_bytes=os.path.getsize(path),
                              **aweme_metadata(aweme, avatars_for(Path(self.config.data_dir))))

    def _fetch_aweme(self, url: str, interactive=False, cancel=None, control=None, cleanup=None) -> dict:
        """Playwright 打开视频页并拦截 aweme/detail 响应；失败给出可操作指引。"""
        if control:
            control.checkpoint()
        try:
            video_id = self._video_id(url)
        finally:
            if control:
                control.checkpoint()
        cached = cached_aweme(self.config, video_id)
        if cached and str(cached.get('aweme_id', '')) == video_id and not interactive:
            return cached
        page_url = f"https://www.douyin.com/{'note' if '/note/' in url else 'video'}/{video_id}"

        def read(shared=None):
            from playwright.sync_api import Error as PageError, sync_playwright
            with ExitStack() as browser:
                p = browser.enter_context(sync_playwright()) if shared is None else None
                ctx = browser.enter_context(douyin_context(p, self.config, interactive=interactive,
                                                           browser=shared))
                page = ctx.new_page()
                result: dict = {}

                def on_response(resp):
                    if "aweme/v1/web/aweme/detail" in resp.url:
                        try:
                            body = resp.json()
                            if str((body.get("aweme_detail") or {}).get('aweme_id')) == video_id:
                                result.setdefault("aweme", body["aweme_detail"])
                        except Exception:
                            pass

                page.on("response", on_response)
                try:
                    page.goto(page_url, wait_until="domcontentloaded", timeout=10000)
                except Exception:
                    if control:
                        control.checkpoint()
                    pass
                deadline = time.monotonic() + (300 if interactive else 18)
                next_render_check = time.monotonic()
                while not result.get('aweme') and time.monotonic() < deadline and not page.is_closed():
                    if control:
                        control.checkpoint()
                    if cancel and cancel.is_set():
                        raise DownloadError('已停止解析')
                    if '/note/' in page.url and time.monotonic() >= next_render_check:
                        next_render_check = time.monotonic() + 1
                        try: note = rendered_gallery(page, video_id)
                        except PageError: note = None
                        if note:
                            result['aweme'] = note
                            break
                    # Deliver matching detail responses promptly. Keep manual
                    # verification and the gallery DOM probe on their old cadence.
                    page.wait_for_timeout(500 if interactive else 80)
                if control:
                    control.checkpoint()
                if result.get("aweme"):
                    if not result['aweme'].get('_download_restricted'):
                        cache_aweme(self.config, result['aweme'])
                    if cleanup is not None:
                        cleanup.callback(browser.pop_all().close)
                    return result["aweme"]
                if page.is_closed():
                    raise DownloadError('验证窗口已关闭；请重新解析')
                if '验证码' in page.title() or '安全验证' in page.title():
                    raise DownloadError("抖音需要验证：请开启“打开浏览器手动验证”重新解析，或在设置中配置 Cookies",
                                        category='authentication', retryable=False)
                raise DownloadError("未取得作品数据，可尝试解析博主主页后勾选此作品，或配置 Cookies 后重试",
                                    category='authentication', retryable=False)

        try:
            # Interactive and retained scans own their browser on the caller's thread.
            if self.detail_readers is not None and control and not interactive and cleanup is None:
                return self.detail_readers.read(read, control)
            return read()
        except DownloadPaused:
            raise
        except DownloadError:
            if control:
                control.checkpoint()
            raise
        except Exception as exc:
            if control:
                control.checkpoint()
            raise DownloadError(
                f"抖音解析失败：{str(exc)[:120]}。可尝试到「设置」配置抖音 cookies 后重试",
                category='extraction', retryable=False) from exc

    @staticmethod
    def _video_id(url: str) -> str:
        if urlsplit(url).hostname in ('v.douyin.com', 'v.iesdouyin.com'):
            try:
                url = resolve_douyin_share(url, 10)
            except httpx.HTTPError:
                raise DownloadError('抖音短链无法访问，请稍后重试', category='network', retryable=True) from None
        meta = identity_metadata(url)
        identity = meta.get('media_id', '')
        if meta['platform'] == 'douyin' and re.fullmatch(r'[0-9]{15,22}', identity):
            return identity
        raise DownloadError("没有识别到单条作品 ID；主页或合集请先点击“解析链接”，再勾选作品下载")

    # ---- 下载助手 ----

    def _download_url(self, url: str, path: str,
                      progress_cb: ProgressCallback, *, control=None) -> None:
        headers = {"User-Agent": "Mozilla/5.0",
                   "Accept-Encoding": "identity",
                   "Referer": "https://www.douyin.com/"}
        download_http(url, path, progress_cb, control=control, headers=headers)

    def _download_asset(self, address, path, progress_cb, *, control, video=False, soundtrack=False):
        for index, url in enumerate(address.urls):
            control.checkpoint()
            if index:
                control.note(f'正在尝试备用地址（{index + 1}/{len(address.urls)}）')
            try:
                self._download_url(url, path, progress_cb, control=control)
                control.checkpoint()
                if soundtrack:
                    return validate_tracks(path, address.size, audio_ok=True)
                if video:
                    validate_video(path, address.size)
                    return '.mp4'
                return image_extension(path, address.size)
            except DownloadError as exc:
                control.checkpoint()
                if exc.category == 'integrity':
                    # An HTTP-level receipt alone must never re-authorize bad media on retry.
                    Path(str(path) + '.complete.json').unlink(missing_ok=True)
                can_switch = exc.category in ('unavailable', 'integrity') or (
                    exc.category == 'network' and exc.retryable)
                if not can_switch or index + 1 == len(address.urls):
                    raise
        raise DownloadError('作品缺少可用媒体地址，请重新解析', category='unavailable')

    def _download_images(self, urls, dest_dir: str, title: str,
                         progress_cb: ProgressCallback, *, movie=None, motion=None) -> str:
        saved = []
        control = control_for(progress_cb)
        assets = []
        for index, entry in enumerate(urls, 1):
            still = entry if isinstance(entry, MediaAddress) else MediaAddress((entry,))
            extension = Path(urlsplit(still.urls[0]).path).suffix.lower()
            if extension not in ('.png', '.webp', '.avif', '.heic', '.gif'):
                extension = '.jpg'
            assets.append((f'{index:02d}{extension}', still, False))
            if motion and index in motion:
                assets.append((f'{index:02d}-motion.mp4', motion[index], True))
        if movie and movie.urls:
            assets.append(('motion.mp4', movie, True))
        for index, (filename, address, is_video) in enumerate(assets, 1):
            control.checkpoint()
            path = os.path.join(dest_dir, filename)
            ext = self._download_asset(address, path, None, control=control, video=is_video, soundtrack=filename == 'motion.mp4')
            member = Path(filename).stem + ext
            if filename == 'motion.mp4' and ext != '.mp4':
                member = 'soundtrack' + ext
            saved.append((path, member))
            if progress_cb:
                progress_cb(index / len(assets) * 99, None, None)
        zip_path = os.path.join(dest_dir, f"{title}.zip")
        control.checkpoint()
        with zipfile.ZipFile(zip_path + '.part', "w", zipfile.ZIP_STORED) as zf:
            for p, member in saved:
                control.checkpoint()
                with open(p, 'rb') as source, zf.open(member, 'w') as output:
                    while chunk := source.read(256 * 1024):
                        control.checkpoint()
                        output.write(chunk)
        control.checkpoint()
        # The archive is published only after every input has been validated and
        # ZipFile has written its complete central directory. Keep the validated
        # images until task cleanup so a pause immediately afterwards can resume.
        os.replace(zip_path + '.part', zip_path)
        if progress_cb:
            progress_cb(100.0, None, None)
        return zip_path
