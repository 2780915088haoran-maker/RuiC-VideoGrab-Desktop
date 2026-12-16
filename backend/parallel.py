"""Bounded, validated HTTP ranges. Only complete hashed blocks survive retries.

The caller supplies a single proxy-pinned httpx client and extractor-owned media
identity. No alternate nodes, reduced quality, or unvalidated byte concatenation.
"""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading

import httpx

from .engine import DownloadError
from .throughput import Throughput
from .transfer import (_digest, _http_error, _length, _matching_validator, _publish,
                       _save_state, _state, _validator)


class _Fallback(Exception):
    pass


class _Stopped(Exception):
    pass


def _read(path):
    try:
        if path.stat().st_size > 65536:
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _same_media(old, new):
    # URL changes are accepted ONLY with an extractor-issued identity AND fresh
    # matching trusted validators/length. Never equate URLs by stripping queries.
    identity = (old.get('url') == new['url'] or
                bool(new.get('media_key') and old.get('media_key') == new['media_key']))
    return (old.get('version') == 1 and identity and old.get('total') == new['total']
            and _validator(new) and _matching_validator(old, new))


def cleanup_ranges(target):
    """Prune only recognized checkpoints after a verified file is published."""
    root = Path(str(target) + '.ranges')
    try:
        if not root.is_dir() or root.resolve() != root.absolute() or root.is_symlink():
            return
        state = _read(root / 'state.json')
        total, chunk = state.get('total'), state.get('chunk_size')
        if (state.get('version') != 1 or not re.fullmatch('[0-9a-f]{64}', str(state.get('generation')))
                or type(total) is not int or total <= 0 or type(chunk) is not int or chunk <= 0):
            return
        count = (total + chunk - 1) // chunk
        for path in root.iterdir():
            match = re.fullmatch(r'([0-9]{8})\.(chunk|json|part|json\.tmp)', path.name)
            owned = path.name in ('state.json', 'state.json.tmp') or (match and int(match[1]) < count)
            if owned and path.is_file() and not path.is_symlink() and path.resolve() == path.absolute():
                path.unlink()
        if not any(root.iterdir()):
            root.rmdir()
    except OSError:
        logging.warning('Completed media retained; range checkpoint cleanup deferred')


def download_parallel(url, target, callback, *, control, headers, client,
                      chunk_size, connections, media_key):
    """Return False to use the sequential downloader, before publishing anything."""
    target = Path(target)
    root = Path(str(target) + '.ranges')
    manifest = root / 'state.json'
    part = Path(str(target) + '.part')
    sidecar = Path(str(part) + '.json')
    complete = Path(str(target) + '.complete.json')
    # Preserve legacy sequential checkpoints. New parallel tasks use .ranges.
    if part.exists() and not manifest.exists():
        return False
    base_headers = {k: v for k, v in (headers or {}).items()
                    if k.lower() not in ('range', 'if-range', 'accept-encoding')}
    base_headers['Accept-Encoding'] = 'identity'
    timeout = httpx.Timeout(15, read=10, write=10, pool=10)
    current = None

    def inspect(response, start, end, expected=None):
        if response.status_code in (200, 416):
            raise _Fallback('服务器未接受分块请求')
        if response.status_code != 206:
            raise _http_error(response.status_code)
        h = httpx.Headers(response.headers)
        if any(t in h.get('content-type', '').lower() for t in ('text/html', 'application/json')):
            raise DownloadError('服务器返回验证页面，已停止分块下载', category='authentication', retryable=False)
        if h.get('content-encoding', '').lower() not in ('', 'identity'):
            raise _Fallback('服务器返回了编码响应')
        match = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+)', h.get('content-range', ''))
        if not match:
            raise _Fallback('服务器返回的分块范围无效')
        first, last, total = map(int, match.groups())
        declared = _length(h.get('content-length'))
        if (first != start or last != end or total <= end or
                (declared is not None and declared != end-start+1)):
            raise _Fallback('服务器返回的分块长度不匹配')
        value = {**_state(h, url, total), 'media_key': media_key}
        if not _validator(value) or (expected and not _same_media(expected, value)):
            raise _Fallback('媒体版本无法确认或已变化')
        return value

    try:
        # A one-byte probe avoids downloading four unchecked large responses.
        with client.stream('GET', url, headers={**base_headers, 'Range': 'bytes=0-0'},
                           timeout=timeout, follow_redirects=True) as response:
            control.checkpoint()
            current = inspect(response, 0, 0)
            probe_size = 0
            for data in response.iter_bytes(1):
                control.checkpoint()
                probe_size += len(data)
                if probe_size > 1:
                    raise _Fallback('探测响应超出范围')
            if probe_size != 1:
                raise _Fallback('探测响应不完整')
        finished = _read(complete)
        if target.is_file() and _same_media(finished, current):
            stat = target.stat()
            if (stat.st_size == current['total'] == finished.get('size')
                    and stat.st_mtime_ns == finished.get('mtime_ns')
                    and _digest(target, control).hexdigest() == finished.get('sha256')):
                control.note('媒体版本及完整文件已校验，跳过重复下载')
                if callback:
                    callback(100.0, None, None)
                return True
        total = current['total']
        if total < chunk_size * 2:
            return False
        # Never follow a redirected filesystem path for mutable checkpoint data.
        if root.resolve() != root.absolute() or root.is_symlink():
            raise DownloadError('分块目录存在路径跳转，已停止写入', category='filesystem', retryable=False)
        root.mkdir(parents=True, exist_ok=True)
        for child in root.iterdir():
            if child.is_symlink() or child.resolve() != child.absolute():
                raise DownloadError('分块文件存在路径跳转，已停止写入', category='filesystem', retryable=False)
        previous = _read(manifest)
        reusable = _same_media(previous, current) and previous.get('chunk_size') == chunk_size
        current['chunk_size'] = chunk_size
        # Each block carries a generation key, so crashes during metadata changes
        # cannot pair old blocks with a new media version.
        generation = hashlib.sha256(json.dumps([media_key or url, _validator(current), total,
                                               chunk_size], sort_keys=True).encode()).hexdigest()
        current['generation'] = generation
        _save_state(manifest, current)
        count = (total + chunk_size - 1) // chunk_size
        done = 0
        pending = []
        hashes = {}
        for index in range(count):
            control.checkpoint()
            block = root / f'{index:08d}.chunk'
            state = _read(root / f'{index:08d}.json')
            expected = min(chunk_size, total - index*chunk_size)
            if (reusable and state.get('generation') == generation and block.is_file()
                    and block.stat().st_size == expected
                    and _digest(block, control).hexdigest() == state.get('sha256')):
                done += expected
                hashes[index] = state['sha256']
            else:
                pending.append(index)
        control.note(f'YouTube 多连接下载：最多 {connections} 路；已校验保留 {done / 1048576:.1f} MiB')
        logging.info('Parallel HTTP enabled: connections=%d bytes=%d retained_blocks=%d',
                     connections, total, len(hashes))
        stop = threading.Event()
        lock = threading.Lock()
        inflight = {}
        meter = Throughput(callback)

        def checkpoint():
            control.checkpoint()
            if stop.is_set():
                raise _Stopped()

        def fetch(index):
            nonlocal done
            start, end = index*chunk_size, min((index+1)*chunk_size, total)-1
            block = root / f'{index:08d}.chunk'
            temporary = root / f'{index:08d}.part'
            for attempt in range(3):
                checkpoint()
                with lock:
                    inflight[index] = 0
                try:
                    request_headers = {**base_headers, 'Range': f'bytes={start}-{end}',
                                       'If-Range': _validator(current)[1]}
                    with client.stream('GET', url, headers=request_headers, timeout=timeout,
                                       follow_redirects=True) as response:
                        checkpoint()
                        inspect(response, start, end, current)
                        digest = hashlib.sha256()
                        received = 0
                        with temporary.open('wb') as output:
                            for data in response.iter_bytes(256*1024):
                                checkpoint()
                                if received + len(data) > end-start+1:
                                    raise _Fallback('分块正文超出声明范围')
                                output.write(data)
                                digest.update(data)
                                received += len(data)
                                with lock:
                                    inflight[index] = received
                                    meter.update(len(data), done + sum(inflight.values()), total)
                            output.flush()
                            os.fsync(output.fileno())
                        if received != end-start+1:
                            raise DownloadError('分块连接提前结束', category='network', retryable=True)
                    checkpoint()
                    os.replace(temporary, block)
                    _save_state(root / f'{index:08d}.json', {'generation': generation,
                                'sha256': digest.hexdigest()})
                    with lock:
                        hashes[index] = digest.hexdigest()
                        done += received
                        inflight.pop(index, None)
                    return
                except (httpx.TransportError, DownloadError) as exc:
                    checkpoint()
                    retryable = isinstance(exc, httpx.TransportError) or exc.retryable
                    if not retryable or attempt == 2:
                        raise
                    # No media/proxy URLs or credentials in diagnostic logs.
                    logging.warning('HTTP block retry: block=%d attempt=%d reason=%s',
                                    index, attempt+1, type(exc).__name__)
                    if stop.wait(.5*(attempt+1)):
                        raise _Stopped()

        iterator = iter(pending)
        with ThreadPoolExecutor(max_workers=connections, thread_name_prefix='media-range') as pool:
            futures = set()
            try:
                for _ in range(min(connections, len(pending))):
                    futures.add(pool.submit(fetch, next(iterator)))
                while futures:
                    control.checkpoint()
                    finished_futures, futures = wait(futures, timeout=.25, return_when=FIRST_COMPLETED)
                    for future in finished_futures:
                        future.result()
                        index = next(iterator, None)
                        if index is not None:
                            futures.add(pool.submit(fetch, index))
                    with lock:
                        meter.update(0, done + sum(inflight.values()), total)
            finally:
                # Wait for every writer before fallback/retry/pause is reported.
                stop.set()
                for future in futures:
                    future.cancel()
        control.checkpoint()
        control.note('分块下载完成，正在校验并组装文件')
        if callback:
            callback(99.9, None, None)
        digest = hashlib.sha256()
        with part.open('wb') as output:
            _save_state(sidecar, current)
            for index in range(count):
                block_hash = hashlib.sha256()
                with (root / f'{index:08d}.chunk').open('rb') as source:
                    while data := source.read(1024*1024):
                        control.checkpoint()
                        output.write(data)
                        block_hash.update(data)
                        digest.update(data)
                if block_hash.hexdigest() != hashes[index]:
                    raise DownloadError('本地分块校验失败，未发布文件', category='integrity', retryable=False)
            output.flush()
            os.fsync(output.fileno())
        control.checkpoint()
        if part.stat().st_size != total:
            raise DownloadError('组装长度不正确，未发布文件', category='integrity', retryable=False)
        _publish(part, target, sidecar, complete, current, digest)
        if callback:
            callback(100.0, None, None)
        return True
    except _Fallback as exc:
        control.checkpoint()
        logging.info('Parallel transfer fell back to validated sequential mode: %s', exc)
        control.note('服务器未通过多连接校验，自动使用安全单连接下载')
        return False
    except httpx.TransportError as exc:
        control.checkpoint()
        raise DownloadError('分块网络连接中断或超时，已完成分块已保留',
                            category='network', retryable=True) from exc
