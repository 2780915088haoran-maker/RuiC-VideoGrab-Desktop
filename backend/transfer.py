"""Validated HTTP transfers: retain checkpoints, never publish incomplete media."""
from __future__ import annotations

import json
import hashlib
import os
import re
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from .control import DownloadControl, control_for
from .engine import DownloadError
from .throughput import Throughput


def _length(value):
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]+", str(value)):
        raise DownloadError('服务器返回的媒体长度无效', category='integrity', retryable=False)
    return int(value)


def _validator(metadata):
    etag = str(metadata.get('etag') or '')
    if etag:
        # If-Range requires a strong entity tag. An available weak ETag must
        # not be silently substituted with a date validator.
        return ('etag', etag) if re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag) else None
    modified = str(metadata.get('last_modified') or '')
    try:
        date = parsedate_to_datetime(str(metadata.get('date') or ''))
        modified_date = parsedate_to_datetime(modified)
        # Date-only validators are implicitly weak. Keep a conservative clock
        # margin before trusting Last-Modified for byte-range concatenation.
        if (date.tzinfo and modified_date.tzinfo
                and (date - modified_date).total_seconds() >= 60):
            return 'last_modified', modified
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _state(headers, url, total):
    return {'version': 1, 'url': url, 'etag': headers.get('etag'),
            'last_modified': headers.get('last-modified'), 'date': headers.get('date'), 'total': total}


def _save_state(path, value):
    temporary = Path(str(path) + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _digest(path, control):
    result = hashlib.sha256()
    with Path(path).open('rb') as source:
        while chunk := source.read(1024 * 1024):
            control.checkpoint()
            result.update(chunk)
    return result


def _publish(part, target, sidecar, complete, metadata, digest):
    os.replace(part, target)
    stat = target.stat()
    _save_state(complete, {**metadata, 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
                           'sha256': digest.hexdigest()})
    sidecar.unlink(missing_ok=True)
    if Path(str(target) + '.ranges').exists():
        from .parallel import cleanup_ranges
        cleanup_ranges(target)


def _matching_validator(previous, current):
    identity = _validator(previous)
    return bool(identity and current.get(identity[0]) == identity[1])


def _http_error(status):
    if status == 412:
        return DownloadError('平台要求验证（HTTP 412），请完成手动验证后重试',
                             category='verification', retryable=False)
    if status in (401, 403, 418, 461):
        return DownloadError(f'媒体链接需要登录或验证（HTTP {status}），请重新解析或更新 Cookies',
                             category='authentication', retryable=False)
    if status == 429:
        return DownloadError('平台请求过于频繁（HTTP 429），请稍后手动重试',
                             category='rate_limit', retryable=False)
    if status in (404, 410):
        return DownloadError(f'媒体链接已失效或作品不可用（HTTP {status}），请重新解析',
                             category='unavailable', retryable=False)
    return DownloadError(f'媒体直链下载失败（HTTP {status}）', category='network',
                         retryable=status in (408, 425) or 500 <= status <= 599)


def download_http(url, path, progress_cb=None, *, control=None, headers=None, client=None, chunk_size=0,
                  connections=1, media_key=None):
    """Resume only with a matching validator and exact Content-Range.

    A single clean restart is allowed when the server cannot safely resume. Network
    failures are left to the queue's bounded retry policy. Completed files are
    atomically replaced only after all declared byte counts have been checked.
    """
    control = control or control_for(progress_cb)
    control.checkpoint()
    if type(chunk_size) is not int or not 0 <= chunk_size <= 10 * 1024 * 1024:
        raise ValueError('Invalid HTTP chunk size')
    if type(connections) is not int or not 1 <= connections <= 4:
        raise ValueError('Invalid HTTP connection count')
    target = Path(path)
    part = Path(str(target) + '.part')
    sidecar = Path(str(part) + '.json')
    complete = Path(str(target) + '.complete.json')
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        finished = json.loads(complete.read_text(encoding='utf-8'))
        stat = target.stat()
        if (finished.get('version') == 1 and finished.get('url') == url and stat.st_size > 0
                and stat.st_size == finished.get('size') and stat.st_mtime_ns == finished.get('mtime_ns')
                and _digest(target, control).hexdigest() == finished.get('sha256')):
            control.checkpoint()
            control.note('已校验此任务下载完成的临时成品，继续归档')
            if progress_cb:
                progress_cb(100.0, None, None)
            return
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if connections > 1 and chunk_size and client is not None:
        from .parallel import download_parallel
        if download_parallel(url, target, progress_cb, control=control, headers=headers,
                             client=client, chunk_size=chunk_size, connections=connections,
                             media_key=media_key):
            return
    try:
        saved = json.loads(sidecar.read_text(encoding='utf-8'))
        if not isinstance(saved, dict) or saved.get('version') != 1:
            saved = {}
    except (OSError, ValueError, TypeError):
        saved = {}
    offset = part.stat().st_size if part.exists() else 0
    saved_total = saved.get('total')
    valid_total = saved_total is None or (type(saved_total) is int and saved_total > 0 and offset <= saved_total)
    can_resume = bool(offset and saved.get('url') == url and _validator(saved) and valid_total)
    if offset and not can_resume:
        control.note('已有临时文件，但缺少可信版本信息或链接已更新，本次从头下载以避免文件损坏')
    offset = offset if can_resume else 0
    base_headers = dict(headers or {})
    for key in list(base_headers):
        if key.lower() in ('range', 'if-range', 'accept-encoding'):
            del base_headers[key]
    base_headers['Accept-Encoding'] = 'identity'
    stream_request = client.stream if client is not None else httpx.stream
    restarts = 0
    digest = None
    meter = Throughput(progress_cb)

    def restart_full(message):
        nonlocal restarts, offset, chunk_size, digest
        if restarts:
            raise DownloadError('服务器无法提供可校验的媒体版本，请重新解析',
                                category='integrity', retryable=False)
        restarts += 1
        offset, chunk_size, digest = 0, 0, None
        control.note(message)

    try:
        while True:
            control.checkpoint()
            request_headers = dict(base_headers)
            requested_end = offset + chunk_size - 1 if chunk_size else None
            if offset or chunk_size:
                request_headers['Range'] = f'bytes={offset}-{requested_end if chunk_size else ""}'
            if offset:
                request_headers['If-Range'] = _validator(saved)[1]
            with stream_request('GET', url, headers=request_headers,
                                timeout=httpx.Timeout(15, read=10, write=10, pool=10),
                                follow_redirects=True) as response:
                control.checkpoint()
                response_headers = httpx.Headers(response.headers)
                status = response.status_code
                current = {**_state(response_headers, url, None), 'media_key': media_key}
                if status == 416 and offset:
                    match = re.fullmatch(r'bytes \*/([0-9]+)', response_headers.get('content-range', ''))
                    if (match and int(match[1]) == offset == saved_total
                            and _matching_validator(saved, current)):
                        control.checkpoint()
                        _publish(part, target, sidecar, complete, saved, _digest(part, control))
                        control.note('服务器已确认临时文件完整，无需重复下载')
                        if progress_cb:
                            progress_cb(100.0, None, None)
                        return
                    restart_full('服务器无法确认断点文件，改为从头下载')
                    continue
                if status == 416 and chunk_size:
                    restart_full('服务器不支持分块请求，自动切回完整传输')
                    continue
                if status not in (200, 206):
                    raise _http_error(status)
                content_type = response_headers.get('content-type', '').lower()
                if 'text/html' in content_type or 'application/json' in content_type:
                    raise DownloadError('服务器返回了验证页面而不是媒体文件，请重新解析后下载',
                                        category='authentication', retryable=False)
                encoding = response_headers.get('content-encoding', '').lower()
                if encoding not in ('', 'identity'):
                    raise DownloadError('服务器返回了压缩媒体响应，无法安全校验下载长度',
                                        category='integrity', retryable=False)
                declared = _length(response_headers.get('content-length'))
                total = declared
                append = False
                if status == 206:
                    match = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+)',
                                         response_headers.get('content-range', ''))
                    if not match:
                        raise DownloadError('断点响应 Content-Range 无效，未写入媒体文件',
                                            category='integrity', retryable=False)
                    start, end, total = map(int, match.groups())
                    expected_end = min(requested_end, total - 1) if chunk_size else total - 1
                    if (start != offset or end < start or total <= end or end != expected_end
                            or (declared is not None and declared != end - start + 1)):
                        raise DownloadError('断点响应的范围或长度不匹配，未写入媒体文件',
                                            category='integrity', retryable=False)
                    if offset and (not _matching_validator(saved, current)
                                   or (saved_total is not None and saved_total != total)):
                        restart_full('媒体版本已变化，改为从头下载以避免拼接旧文件')
                        continue
                    if end < total - 1 and not _validator(current):
                        restart_full('服务器未提供可信分块版本，自动切回完整传输')
                        continue
                    append = bool(offset)
                    declared = end - start + 1
                elif offset:
                    control.note('服务器不支持此断点或媒体已更新，本次从头下载')
                    offset = 0
                if status == 200:
                    chunk_size = 0
                    digest = None
                current['total'] = total
                if append:
                    control.note(f'正在断点续传，已保留 {offset / (1024 * 1024):.1f} MiB')
                elif not _validator(current):
                    control.note('服务器未提供可信版本信息；暂停后可继续任务，但此文件需重新下载')
                done = offset
                received = 0
                if digest is None:
                    digest = _digest(part, control) if append else hashlib.sha256()
                # Truncate before publishing new metadata, so a crash cannot pair
                # an old prefix with a new response's validator.
                with part.open('ab' if append else 'wb') as output:
                    _save_state(sidecar, current)
                    for chunk in response.iter_bytes(256 * 1024):
                        control.checkpoint()
                        if not chunk:
                            continue
                        if declared is not None and received + len(chunk) > declared:
                            raise DownloadError('媒体响应超出声明长度，未发布文件',
                                                category='integrity', retryable=False)
                        output.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        received += len(chunk)
                        meter.update(len(chunk), done, total)
                    output.flush()
                    os.fsync(output.fileno())
                control.checkpoint()
                if not done or (declared is not None and received != declared):
                    raise DownloadError('媒体文件没有下载完整，已保留临时文件供重试',
                                        category='network', retryable=True)
                if chunk_size and done < total:
                    offset, saved, saved_total = done, current, total
                    continue
                if total is not None and done != total:
                    raise DownloadError('媒体文件没有下载完整，已保留临时文件供重试',
                                        category='network', retryable=True)
                _publish(part, target, sidecar, complete, current, digest)
                if progress_cb:
                    progress_cb(100.0, None, None)
                return
    except httpx.TransportError as exc:
        control.checkpoint()
        raise DownloadError('网络连接中断或超时，已保留下载进度供重试',
                            category='network', retryable=True) from exc
    except Exception:
        # A pause wins over errors produced by a simultaneously closed browser or
        # broken socket; callers must not automatically retry a paused download.
        control.checkpoint()
        raise
