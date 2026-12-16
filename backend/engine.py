"""下载引擎深接口：调用方只需要知道一个 download 方法。

Interface:
    async download(url, dest_dir, progress_cb) -> DownloadResult
    - progress_cb(percent: float|None, speed: str|None, eta: float|None)
    - 失败抛 DownloadError（携带可展示给用户的中文原因）

实现侧适配器：
    YtDlpEngine —— yt-dlp 通用引擎，覆盖 1000+ 站点
    XhsEngine   —— 小红书专用（直连笔记页 JSON，视频/图集，可选登录 cookie）
路由在 build_engine。
"""
from __future__ import annotations

import asyncio
import errno
import http.cookiejar
import json
import os
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

import httpx
import yt_dlp

from .control import DownloadPaused, DuplicateDownload, control_for


class DownloadError(Exception):
    """下载失败，message 为可直接展示给用户的中文原因。"""

    def __init__(self, message: str, *, category=None, retryable=None):
        super().__init__(message)
        self.category = category or "unknown"
        self.retryable = bool(retryable)


def _error_kind(exc: Exception) -> tuple[str, bool]:
    """Only positively identified transient transport failures are retryable."""
    raw = (_strip_ansi(str(exc)) or str(exc)).lower()
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in {
            errno.ENOSPC, errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT}:
        return "filesystem", False
    if any(word in raw for word in ("no space left", "disk full", "permission denied",
                                     "磁盘空间不足", "拒绝访问", "ffmpeg not found")):
        return "filesystem", False
    if any(word in raw for word in ("captcha", "verify you", "verification required",
                                     "验证码", "人机验证", "precondition failed")):
        return "verification", False
    if any(word in raw for word in ("sign in", "log in", "login", "confirm your age",
                                     "authentication", "cookies are required", "需要登录")):
        return "authentication", False
    status = re.search(r"(?:http(?:error| error)?(?:\s+status)?[\s:]*)\b([45]\d\d)\b", raw)
    code = int(status.group(1)) if status else None
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
    if code in (401, 403, 418, 461):
        return "authentication", False
    if code == 412:
        return "verification", False
    if code in (404, 410):
        return "unavailable", False
    if code == 429:
        return "rate_limit", False
    if code == 408 or code is not None and 500 <= code <= 599:
        return "network", True
    if isinstance(exc, httpx.TransportError) or any(word in raw for word in (
            "timed out", "timeout", "connection reset", "connection aborted",
            "connection refused", "remote disconnected", "remote end closed",
            "network is unreachable", "network unreachable", "name resolution",
            "getaddrinfo failed", "failed to resolve", "temporary failure in",
            "incomplete read", "incompleteread", "connection closed")):
        return "network", True
    if any(word in raw for word in ("unavailable", "not available", "private video",
                                     "not found", "copyright", "已删除", "不可用")):
        return "unavailable", False
    return "unknown", False


@dataclass
class DownloadResult:
    title: str
    thumbnail: Optional[str]
    file_path: str
    size_bytes: Optional[int]
    author: Optional[str] = None
    author_id: Optional[str] = None
    media_id: Optional[str] = None
    published_at: Optional[float | str] = None
    author_sec_uid: Optional[str] = None
    author_avatar: Optional[str] = None


ProgressCallback = Callable[[Optional[float], Optional[str], Optional[float]], None]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _clean_filename(name: str, limit: int = 80) -> str:
    name = _ANSI_RE.sub("", name)
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" ._")
    return name[:limit] or "video"


def _strip_ansi(text: Optional[str]) -> Optional[str]:
    return _ANSI_RE.sub("", text) if text else None


@dataclass
class EngineConfig:
    downloads_root: str = "downloads"
    cookie_file: Optional[str] = None  # 用户登录 cookies（Netscape），存在才启用
    data_dir: str = "data"             # 自举缓存目录（如 B站 buvid）


class Engine:
    """抽象深接口：适配器必须实现的唯一方法。"""

    async def download(self, url: str, dest_dir: str,
                       progress_cb: ProgressCallback) -> DownloadResult:
        raise NotImplementedError


# ---------------------------------------------------------------- YtDlpEngine

class YtDlpEngine(Engine):
    """通用适配器：覆盖 yt-dlp 支持的 1000+ 站点（YouTube/B站/抖音/TikTok/Ins/X/微博…）。"""

    def __init__(self, config: EngineConfig):
        self.config = config

    async def download(self, url: str, dest_dir: str,
                       progress_cb: ProgressCallback) -> DownloadResult:
        return await asyncio.to_thread(self._download_sync, url, dest_dir, progress_cb)

    def _download_sync(self, url: str, dest_dir: str,
                       progress_cb: ProgressCallback) -> DownloadResult:
        from .platforms import detect_platform

        control = control_for(progress_cb)
        control.checkpoint()
        is_youtube = detect_platform(url) == 'youtube'
        os.makedirs(dest_dir, exist_ok=True)
        finished: list[str] = []
        postprocessed: list[str] = []
        metadata: dict = {}
        identified: set[tuple[str, str]] = set()
        interrupted: list[Exception] = []
        merge_started = False
        before = self._media_snapshot(dest_dir)

        def checkpoint():
            control.checkpoint()
            if interrupted:
                raise interrupted[0]

        def identify(info: dict, *, incomplete=False):
            checkpoint()
            if incomplete:
                return None
            metadata.update(info)
            platform = detect_platform(info.get("webpage_url") or info.get("original_url") or url)
            media_id = str(info.get("id") or "")
            # Unknown sites may share local numeric IDs; do not merge them into
            # one fictitious "other" platform. URL-level dedup remains available.
            key = (platform, media_id)
            if platform != "other" and media_id and key not in identified:
                try:
                    control.identify(platform, media_id)
                except (DownloadPaused, DuplicateDownload) as exc:
                    interrupted.append(exc)
                    raise
                identified.add(key)
            return None

        def hook(d: dict) -> None:
            checkpoint()
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                pct = d.get("downloaded_bytes", 0) / total * 100 if total else None
                progress_cb(pct, _strip_ansi(d.get("_speed_str")), d.get("eta"))
            elif d.get("status") == "finished":
                path = d.get("filename") or d.get("filepath")
                if path:
                    finished.append(path)

        def post_hook(d: dict) -> None:
            nonlocal merge_started
            checkpoint()
            data = d.get("info_dict") or {}
            metadata.update(data)
            if d.get("status") == "started" and "merger" in str(d.get("postprocessor", "")).lower():
                merge_started = True
                control.note("正在合并音视频；如暂停，将在当前合并结束后停止")
            if d.get("status") == "finished" and data.get("filepath"):
                postprocessed.append(data["filepath"])

        class Logger:
            def debug(self, message):
                checkpoint()
                if "unable to resume" in message.lower():
                    control.note("此媒体服务器不支持断点续传，正在重新下载当前文件")

            info = debug
            warning = debug
            error = debug

        class ResumableYoutubeDL(yt_dlp.YoutubeDL):
            """Keep extractor/fragment handling, replace only plain HTTP files.

            yt-dlp's stock HttpFD resumes without an entity validator and treats
            some inexact HTTP 416 lengths as complete. The shared transport uses
            If-Range, exact lengths and a completion hash instead. This override
            is per downloader instance, never a process-wide monkeypatch.
            """

            def dl(self, name, info, subtitle=False, test=False):
                from yt_dlp.downloader import get_suitable_downloader
                from yt_dlp.downloader.http import HttpFD

                checkpoint()
                if test or subtitle or not isinstance(name, str) or name == "-":
                    return super().dl(name, info, subtitle=subtitle, test=test)
                downloader = get_suitable_downloader(info, self.params)
                if downloader is not HttpFD or info.get("fragments"):
                    return super().dl(name, info, subtitle=subtitle, test=test)
                protocol = info.get("protocol") or ""
                headers = dict(info.get("http_headers") or self._calc_headers(info))
                native_required = (protocol not in ("http", "https")
                                   or info.get("impersonate") or info.get("is_live")
                                   or any(str(key).lower() == "range" for key in headers))
                if native_required:
                    # TLS impersonation, explicit byte sections and other special
                    # requests must stay in yt-dlp. Never append an unverifiable
                    # old partial through its permissive HTTP resume path.
                    control.note("此格式需要原生下载且无法验证断点，恢复时将安全地重新下载当前文件")
                    previous = self.params
                    self.params = {**self.params, "continuedl": False}
                    try:
                        return super().dl(name, info, subtitle=subtitle, test=test)
                    finally:
                        self.params = previous
                from .transfer import download_http

                # Use yt-dlp's scoped jar, not an unscoped Cookie header. Custom
                # Referer/User-Agent/Authorization from the extractor are retained.
                headers = {key: value for key, value in headers.items()
                           if str(key).lower() != "cookie"}
                transfer_options = {}
                client_options = {}
                if is_youtube:
                    from .network import YOUTUBE_CHUNK, YOUTUBE_CONNECTIONS
                    # Pin media to the route already chosen for extraction;
                    # httpx otherwise ignores Windows registry proxy settings.
                    client_options = {'proxy':self.params.get('proxy') or None, 'trust_env':False}
                    suggested = info.get('downloader_options', {}).get('http_chunk_size')
                    transfer_options['chunk_size'] = min(suggested, YOUTUBE_CHUNK) if type(suggested) is int and suggested > 0 else YOUTUBE_CHUNK
                    transfer_options['connections'] = YOUTUBE_CONNECTIONS
                    if info.get('id') and info.get('format_id'):
                        transfer_options['media_key'] = f"youtube:{info['id']}:{info['format_id']}:{info.get('ext', '')}"
                    track = '音频' if info.get('vcodec') == 'none' else '视频'
                    control.note(f'YouTube {track}：使用当前线路，分块传输并校验')
                with httpx.Client(cookies=self.cookiejar, follow_redirects=True, **client_options) as client:
                    download_http(info["url"], name, progress_cb, control=control,
                                  headers=headers, client=client, **transfer_options)
                checkpoint()
                size = os.path.getsize(name)
                for callback in self._progress_hooks:
                    callback({"status": "finished", "filename": name,
                              "total_bytes": size, "downloaded_bytes": size,
                              "info_dict": info})
                return True, True

        opts = {
            # The staging directory is stable for the same task. A title may
            # change between attempts, whereas the media ID is stable.
            "outtmpl": os.path.join(dest_dir, "%(id)s.%(ext)s"),
            "noplaylist": True,
            "merge_output_format": "mp4",
            "progress_hooks": [hook],
            "postprocessor_hooks": [post_hook],
            "match_filter": identify,
            "logger": Logger(),
            "continuedl": True,
            "nopart": False,
            "overwrites": False,
            # Queue-level bounded retries classify network/login failures.
            "retries": 0,
            "fragment_retries": 0,
            "extractor_retries": 0,
            "socket_timeout": 20,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            # YouTube JS 挑战需要远端求解组件（deno），从 GitHub 拉取
            "remote_components": ["ejs:github"],
        }
        if is_youtube:
            from .network import youtube_options, proxy_label
            opts.update(youtube_options())
            control.note('YouTube 线路：' + proxy_label(opts['proxy']))
        if os.environ.get("VIDEOGRAB_FFMPEG"):
            opts["ffmpeg_location"] = os.environ["VIDEOGRAB_FFMPEG"]
        if os.environ.get("VIDEOGRAB_NODE"):
            opts["js_runtimes"] = {"node": {"path": os.environ["VIDEOGRAB_NODE"]}}
        cookie_file = self._cookie_file_for(url)
        if cookie_file:
            opts["cookiefile"] = cookie_file
        checkpoint()
        url = self._resolve_short_link(url)
        checkpoint()

        info: dict = {}
        for attempt in range(3):
            try:
                with ResumableYoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True) or {}
                checkpoint()
                break
            except Exception as exc:
                # yt-dlp may wrap exceptions raised by a hook. Restore control
                # signals before trying any fallback or classifying a failure.
                checkpoint()
                if isinstance(exc, (DownloadPaused, DuplicateDownload)):
                    raise
                if isinstance(exc, DownloadError):
                    raise
                # Only accept the known missing-intermediate cleanup race when
                # this attempt demonstrably produced its expected merged file.
                candidate = self._proven_output(dest_dir, postprocessed, metadata, before,
                                               allow_changed=False)
                missing = getattr(exc, "filename", None)
                if (isinstance(exc, FileNotFoundError) and merge_started and missing
                        and self._is_intermediate(str(missing)) and candidate
                        and self._changed(candidate, before)):
                    info = metadata
                    break
                # B站 412 风控间歇发作：刷新自举 cookie 重试
                if (attempt < 2 and detect_platform(url) == "bilibili"
                        and self._is_risk_control(str(exc))
                        and not any(word in str(exc).lower() for word in
                                    ("captcha", "login", "sign in", "验证码", "登录"))):
                    self._refresh_bootstrap()
                    control.event.wait(1.5 * (attempt + 1))
                    checkpoint()
                    continue
                category, retryable = _error_kind(exc)
                raise DownloadError(self._friendly_error(str(exc)), category=category,
                                    retryable=retryable) from exc

        checkpoint()
        info = {**metadata, **info}
        path = self._proven_output(dest_dir, finished + postprocessed, info, before)
        if not path:
            raise DownloadError("下载完成但未找到产出文件（可能只有直播流/不可下载内容）")

        if detect_platform(url) == 'other' and re.search(r'\.(?:mp4|webm|mkv|mov|flv|m4a|mp3)$', url.split('?',1)[0].split('#',1)[0], re.I):
            from .media_validation import validate_tracks
            suffix = os.path.splitext(path)[1].lower()
            try:
                validate_tracks(path, audio_only=suffix in ('.m4a','.mp3'), strict_mp4=suffix in ('.mp4','.mov','.m4a'))
            except DownloadError as exc:
                if exc.category == 'integrity':
                    # This is an app-owned staging file. An existing invalid output
                    # otherwise makes yt-dlp skip the transfer on the next attempt.
                    os.remove(path)
                    Path(path + '.complete.json').unlink(missing_ok=True)
                raise

        return DownloadResult(
            title=info.get("title") or os.path.basename(path),
            thumbnail=info.get("thumbnail"),
            file_path=path,
            size_bytes=os.path.getsize(path),
            author=info.get('uploader') or info.get('channel') or info.get('creator'),
            author_id=str(info.get('channel_id') or info.get('uploader_id') or ''),
            media_id=str(info.get('id') or ''),
            published_at=info.get('timestamp') or info.get('release_timestamp') or (f"{info['upload_date'][:4]}-{info['upload_date'][4:6]}-{info['upload_date'][6:]}" if info.get('upload_date') else None),
        )

    @staticmethod
    def _media_snapshot(dest_dir: str) -> dict[str, tuple[int, int]]:
        result = {}
        for entry in os.scandir(dest_dir):
            if entry.is_file():
                stat = entry.stat()
                result[os.path.abspath(entry.path)] = (stat.st_size, stat.st_mtime_ns)
        return result

    @staticmethod
    def _changed(path, before):
        stat = os.stat(path)
        return before.get(os.path.abspath(path)) != (stat.st_size, stat.st_mtime_ns)

    @classmethod
    def _proven_output(cls, dest_dir, finished, info, before, *, allow_changed=True):
        """Accept this invocation's outputs, never a random leftover media file."""
        root = os.path.realpath(dest_dir)
        candidates = list(finished)
        candidates.extend(info.get(key) for key in ("filepath", "_filename"))
        # A successful downloader without hooks may still have produced a file.
        if allow_changed:
            for candidate in cls._media_snapshot(dest_dir):
                if cls._changed(candidate, before):
                    candidates.append(candidate)
        for candidate in reversed(candidates):
            if not candidate:
                continue
            path = os.path.realpath(candidate)
            try:
                inside = os.path.commonpath([root, path]) == root
            except ValueError:
                inside = False
            if (inside and os.path.isfile(path) and os.path.getsize(path) > 0
                    and not cls._is_intermediate(path)
                    and path.lower().endswith((".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4a", ".mp3"))):
                return path
        return None

    def _refresh_bootstrap(self) -> None:
        from .bilibili import ensure_bootstrap
        try:
            ensure_bootstrap(self.config.data_dir, max_age_seconds=0)
        except Exception:
            pass

    @staticmethod
    def _is_risk_control(msg: str) -> bool:
        lowered = msg.lower()
        return "412" in msg or "precondition failed" in lowered

    @staticmethod
    def _is_intermediate(name: str) -> bool:
        return bool(re.search(r"\.(?:f[^.\\/]+|temp)\.[a-z0-9]{2,5}$", name.lower())) or \
            name.lower().endswith((".part", ".ytdl", ".temp"))

    @classmethod
    def _pick_final_path(cls, dest_dir: str, finished: list[str]) -> Optional[str]:
        """从引擎记录的 finished 文件里挑真正存在的成品，跳过已删除的中转分片。"""
        for path in reversed(finished):
            if os.path.exists(path) and not cls._is_intermediate(path):
                return path
        return cls._find_media(dest_dir)

    @staticmethod
    def _extract_meta_only(url: str) -> dict:
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True,
                                   "skip_download": True, "noplaylist": True}) as ydl:
                return ydl.extract_info(url, download=False) or {}
        except Exception:
            return {}

    def _cookie_file_for(self, url: str) -> Optional[str]:
        """用户登录 cookie 优先；B站无登录时用 buvid 自举绕过 412 风控。"""
        if self.config.cookie_file and os.path.exists(self.config.cookie_file):
            return self.config.cookie_file
        from .platforms import detect_platform
        if detect_platform(url) == "bilibili":
            from .bilibili import ensure_bootstrap
            return ensure_bootstrap(self.config.data_dir)
        return None

    @staticmethod
    def _resolve_short_link(url: str) -> str:
        """b23.tv 短链解析为 bilibili.com 规范链接，避免落到 generic 提取器被风控。"""
        try:
            host = (urlsplit(url).hostname or "").rstrip(".")
            if host not in ("b23.tv", "www.b23.tv"):
                return url
            with httpx.stream("GET", url, headers={"User-Agent": _XHS_HEADERS["User-Agent"]},
                              follow_redirects=True, timeout=15) as response:
                final = str(response.url)
            host = (urlsplit(final).hostname or "").rstrip(".")
            if host == "bilibili.com" or host.endswith(".bilibili.com"):
                return final
        except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL):
            pass
        return url

    @classmethod
    def _find_media(cls, dest_dir: str) -> Optional[str]:
        exts = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4a", ".mp3",
                ".jpg", ".jpeg", ".png", ".webp", ".gif", ".zip")
        candidates = [os.path.join(dest_dir, f) for f in os.listdir(dest_dir)
                      if f.lower().endswith(exts)
                      and not cls._is_intermediate(f)]
        return max(candidates, key=os.path.getmtime) if candidates else None

    @staticmethod
    def _friendly_error(raw: str) -> str:
        msg = _strip_ansi(raw) or raw
        msg = msg.splitlines()[0] if msg.splitlines() else msg
        msg = msg.strip()
        lowered = msg.lower()
        if "private video" in lowered:
            return "视频是私密的，无法下载"
        if "sign in to confirm" in lowered or "confirm your age" in lowered:
            return "需要登录才能下载：请到「设置」配置 cookies 后重试"
        if re.search(r"http(?:error| error)?[\s:]+429\b", lowered) or "too many requests" in lowered:
            return "平台请求过于频繁（HTTP 429），请稍后手动重试"
        if any(word in lowered for word in ("captcha", "verification required", "验证码", "人机验证")):
            return "平台要求登录或验证码，请完成手动验证后重试"
        if any(word in lowered for word in ("sign in", "log in", "login", "authentication")):
            return "需要登录才能下载：请到「设置」配置 cookies 后重试"
        if "unavailable" in lowered or "not available" in lowered:
            return "视频不可用（可能已删除或地区受限）"
        if "requested format" in lowered:
            return "暂无可用画质/格式"
        if "copyright" in lowered:
            return "内容受版权保护，无法下载"
        return f"下载失败：{msg[:200]}"


# ----------------------------------------------------------------- XhsEngine

_XHS_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36"),
    "Referer": "https://www.xiaohongshu.com/",
}


class XhsEngine(Engine):
    """小红书专用适配器：直连笔记页 JSON，视频/图集均支持，可选登录 cookie。

    无 cookie 时尽力而为；被要求登录（461）时给出清晰指引。
    """

    def __init__(self, config: EngineConfig):
        self.config = config

    async def download(self, url: str, dest_dir: str,
                       progress_cb: ProgressCallback) -> DownloadResult:
        return await asyncio.to_thread(self._download_sync, url, dest_dir, progress_cb)

    def _client(self) -> httpx.Client:
        jar = http.cookiejar.MozillaCookieJar()
        if self.config.cookie_file and os.path.exists(self.config.cookie_file):
            try:
                jar.load(self.config.cookie_file, ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
        return httpx.Client(headers=_XHS_HEADERS, cookies=jar, follow_redirects=True,
                            timeout=httpx.Timeout(15, read=10, write=10, pool=10))

    def _download_sync(self, url: str, dest_dir: str,
                       progress_cb: ProgressCallback) -> DownloadResult:
        control = control_for(progress_cb)
        control.checkpoint()
        os.makedirs(dest_dir, exist_ok=True)
        try:
            with self._client() as client:
                page_url = self._resolve_page_url(client, url)
                control.checkpoint()
                note_id = self._note_id_from_url(page_url)
                if not note_id:
                    raise DownloadError("无法解析小红书笔记 ID，请检查链接是否完整",
                                        category="invalid_link")
                control.identify("xhs", note_id)
                page = client.get(page_url)
                control.checkpoint()
                if page.status_code in (461, 418, 401, 403) or "登录后查看" in page.text:
                    raise DownloadError(
                        "小红书需要登录 cookie：请到「设置」粘贴 cookies.txt 后重试",
                        category="authentication")
                page.raise_for_status()
                note = self._find_note(page.text, note_id)
                if note is None:
                    raise DownloadError("未找到笔记内容：可能已删除、仅粉丝可见，或需要登录 cookie",
                                        category="unavailable")

                title = _clean_filename(note.get("title") or
                                        f"{note.get('user', {}).get('nickname', '笔记')}_{note_id}")
                thumb = self._cover(note)
                # Keep staging names stable when a note's title changes.
                if note.get("type") == "video":
                    path = self._download_video(client, note, dest_dir, note_id, progress_cb)
                else:
                    path = self._download_images(client, note, dest_dir, note_id, progress_cb)
                control.checkpoint()
                return DownloadResult(title=title, thumbnail=thumb, file_path=path,
                                      size_bytes=os.path.getsize(path),
                                      author=(note.get('user') or {}).get('nickname'),
                                      author_id=str((note.get('user') or {}).get('userId') or ''),
                                      media_id=note_id, published_at=note.get('time'))
        except (DownloadPaused, DuplicateDownload):
            raise
        except DownloadError:
            control.checkpoint()
            raise
        except Exception as exc:
            control.checkpoint()
            category, retryable = _error_kind(exc)
            raise DownloadError(YtDlpEngine._friendly_error(str(exc)),
                                category=category, retryable=retryable) from exc

    @staticmethod
    def _resolve_page_url(client: httpx.Client, url: str) -> str:
        """短链跟随重定向；保留 xsec_token 等分享校验参数（去掉会 404/登录墙）。"""
        resp = client.get(url)
        if getattr(resp, "status_code", 200) >= 400:
            if resp.status_code in (461, 418, 401, 403):
                raise DownloadError(
                    "小红书需要登录 cookie：请到「设置」粘贴 cookies.txt 后重试",
                    category="authentication")
            resp.raise_for_status()
        final = str(resp.url)
        return final if "xiaohongshu.com" in final else url

    @staticmethod
    def _note_id_from_url(url: str) -> Optional[str]:
        match = re.search(r"/(?:explore|discovery/item)/([0-9a-f]{24})", url)
        return match.group(1) if match else None

    @staticmethod
    def _find_note(html: str, note_id: str) -> Optional[dict]:
        match = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>",
                          html, re.DOTALL)
        if not match:
            return None
        try:
            # 页面 JSON 含非标准 undefined 值，先规范为 null
            blob = re.sub(r":\s*undefined([,}])", r":null\1", match.group(1))
            state = json.loads(blob)
        except json.JSONDecodeError:
            return None
        note_map = state.get("note", {}).get("noteDetailMap", {})
        note = note_map.get(note_id, {}).get("note")
        if not note:
            # 兼容旧版字段结构：map 键名可能不是 note_id，按 noteId 字段匹配
            for entry in note_map.values():
                if not isinstance(entry, dict):
                    continue
                candidate = entry.get("note")
                if isinstance(candidate, dict) and candidate.get("noteId") == note_id:
                    note = candidate
                    break
        return note if isinstance(note, dict) else None

    @staticmethod
    def _cover(note: dict) -> Optional[str]:
        images = note.get("imageList") or []
        if images:
            return images[0].get("urlDefault") or images[0].get("url")
        return None

    @staticmethod
    def _video_stream(note: dict) -> Optional[str]:
        try:
            streams = note["video"]["media"]["stream"]
            for codec in ("h264", "h265", "av1"):
                items = streams.get(codec) or []
                if items:
                    return items[0].get("masterUrl") or items[0].get("backupUrls", [None])[0]
        except (KeyError, IndexError, TypeError):
            return None
        return None

    def _download_video(self, client: httpx.Client, note: dict, dest_dir: str,
                        title: str, progress_cb: ProgressCallback) -> str:
        stream = self._video_stream(note)
        if not stream:
            raise DownloadError("笔记是视频类型，但未解析到视频流（可能需要登录）")
        path = os.path.join(dest_dir, f"{title}.mp4")
        self._stream_to_file(client, stream, path, progress_cb)
        return path

    def _download_images(self, client: httpx.Client, note: dict, dest_dir: str,
                         title: str, progress_cb: ProgressCallback) -> str:
        control = control_for(progress_cb)
        control.checkpoint()
        images = note.get("imageList") or []
        if not images:
            raise DownloadError("笔记没有可下载的图片或视频")
        saved: list[str] = []
        total = len(images)
        for i, img in enumerate(images):
            control.checkpoint()
            url = img.get("urlDefault") or img.get("url")
            if not url:
                continue
            ext = ".jpg"
            if ".png" in url.split("?")[0].lower():
                ext = ".png"
            elif ".webp" in url.split("?")[0].lower():
                ext = ".webp"
            path = os.path.join(dest_dir, f"{i + 1:02d}{ext}")
            def image_progress(percent, speed, eta, index=i):
                progress_cb((index + (percent or 0) / 100) / total * 100, speed, None)

            image_progress.control = control
            self._stream_to_file(client, url, path, image_progress)
            saved.append(path)
            control.checkpoint()
            progress_cb((i + 1) / total * 100, None, None)
        if not saved:
            raise DownloadError("图片下载失败（链接可能已失效）")
        zip_path = os.path.join(dest_dir, f"{title}.zip")
        temp_zip = zip_path + ".tmp"
        with zipfile.ZipFile(temp_zip, "w", zipfile.ZIP_STORED) as zf:
            for path in saved:
                control.checkpoint()
                zf.write(path, os.path.basename(path))
        control.checkpoint()
        os.replace(temp_zip, zip_path)
        # Keep the authenticated, hash-stamped image downloads until task-level
        # archival succeeds. A pause just after ZIP creation can repack without
        # transferring the images again.
        return zip_path

    @staticmethod
    def _stream_to_file(client: httpx.Client, url: str, path: str,
                        progress_cb: Optional[ProgressCallback]) -> None:
        # Deferred import keeps the common HTTP transport independent of engine
        # routing and preserves this client's authenticated cookie session.
        from .transfer import download_http

        download_http(url, path, progress_cb, control=control_for(progress_cb),
                      headers=_XHS_HEADERS, client=client)


# -------------------------------------------------------------------- factory

def build_engine(url: str, config: Optional[EngineConfig] = None, *, detail_readers=None) -> Engine:
    """按 URL 路由到适配器：小红书 -> XhsEngine，抖音 -> DouyinEngine，其余 -> YtDlpEngine。"""
    from .platforms import detect_platform

    cfg = config or EngineConfig()
    platform = detect_platform(url)
    if platform == "xhs":
        return XhsEngine(cfg)
    if platform == "douyin":
        from .douyin import DouyinEngine
        return DouyinEngine(cfg, detail_readers=detail_readers)
    return YtDlpEngine(cfg)
