"""Author library. Link or copy/verify first; remove staging only after history commits."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import threading
from typing import Any
import zipfile
import zlib

from typing_extensions import TypedDict

from .douyin_session import _atomic_json
from .avatars import avatars_for
from .archive_csv import CSV_VERSION, GALLERY_COUNT_FIELD, VERSION_FIELD, encode_cell
from .history import preserve_damaged

PLATFORM_NAMES = {'douyin':'抖音','youtube':'YouTube','bilibili':'B站','tiktok':'TikTok',
                  'xhs':'小红书','instagram':'Instagram','twitter':'X','weibo':'微博','kuaishou':'快手',
                  'huya':'虎牙','douyu':'斗鱼','other':'其他平台'}


class ArchiveBusyError(PermissionError):
    def __init__(self):
        super().__init__('归档文件暂时无法读取，可能正被其他程序占用。请关闭占用程序或检查读取权限后再试')


def safe_name(value, limit=60):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', str(value or ''))
    value = re.sub(r'\s+', ' ', value).strip(' .')[:limit].rstrip(' .') or '未命名'
    if re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', value, re.I):
        value = '_' + value
    return value


def file_digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def gallery_originals(path, *, verify_contents=False):
    """Count consecutive originals, optionally checking the ZIP entries' contents."""
    try:
        with zipfile.ZipFile(path) as archive:
            indices = [int(match[1]) for item in archive.infolist() if item.file_size
                       and (match := re.fullmatch(r'(\d{1,8})\.(?:jpe?g|png|webp|gif|bmp|heic|heif|avif)',
                                                  item.filename, re.IGNORECASE))]
            if verify_contents and archive.testzip() is not None:
                return 0
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error):
        return 0
    return len(indices) if sorted(indices) == list(range(1, len(indices) + 1)) else 0


def _author_keys(meta):
    platform = meta.get('platform') or 'other'
    ids = [meta.get('author_id')]
    if platform == 'douyin':
        ids.append(meta.get('author_sec_uid'))
    return list(dict.fromkeys(f'{platform}:{uid}' for uid in ids if uid))


if os.name == 'nt':
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [('creation', ctypes.c_int64), ('access', ctypes.c_int64),
                    ('write', ctypes.c_int64), ('change', ctypes.c_int64),
                    ('attributes', wintypes.DWORD)]

    _file_info = ctypes.WinDLL('kernel32').GetFileInformationByHandleEx
    _file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _file_info.restype = wintypes.BOOL


def file_change_token(path, state):
    """NTFS change time survives restoring mtime. Unsupported volumes use a digest."""
    if os.name != 'nt':
        return state.st_ctime_ns
    info = _FileBasicInfo()
    try:
        with Path(path).open('rb') as stream:
            if _file_info(msvcrt.get_osfhandle(stream.fileno()), 0, ctypes.byref(info), ctypes.sizeof(info)):
                return info.change or None
    except OSError:
        pass
    return None


def publication_date(value):
    if isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        try:
            return datetime.strptime(value, '%Y-%m-%d').strftime('%Y-%m-%d')
        except ValueError:
            return '日期未知'
    try:
        number = float(value)
        if number > 100_000_000_000: number /= 1000
        if number <= 0: return '日期未知'
        return datetime.fromtimestamp(number, timezone(timedelta(hours=8))).strftime('%Y-%m-%d')
    except (TypeError, ValueError, OverflowError, OSError):
        return '日期未知'


def aweme_metadata(aweme, avatars=None, *, prefetch=True):
    author = aweme.get('author') or {}
    meta = {'author':author.get('nickname') or '',
            'author_id':str(author.get('uid') or author.get('sec_uid') or ''),
            'author_sec_uid':str(author.get('sec_uid') or ''),
            'media_id':str(aweme.get('aweme_id') or ''), 'published_at':aweme.get('create_time')}
    if avatars:
        for field in ('avatar_thumb', 'avatar_medium'):
            image = author.get(field)
            urls = image.get('url_list') if isinstance(image, dict) else None
            if not isinstance(urls, list) or not urls: continue
            local = avatars.remember('douyin', meta['author_id'], meta['author'], urls[0], prefetch=prefetch)
            if local:
                meta['author_avatar'] = local
                break
    return meta


class _CachedAuthor(TypedDict, total=False):
    nickname: Any
    uid: Any
    sec_uid: Any
    avatar_thumb: Any
    avatar_medium: Any


class _CachedWork(TypedDict, total=False):
    aweme_id: Any
    author: _CachedAuthor | None
    create_time: Any
    images: list | None


class _CachedRecord(TypedDict):
    aweme: _CachedWork


def _metadata_reader():
    # Parse just the fields used by aweme_metadata and gallery validation.
    # Leave the full cached document intact for actual downloads.
    try:
        from pydantic import TypeAdapter
    except ImportError:  # Older source installations with Pydantic 1.
        return json.loads
    return TypeAdapter(_CachedRecord).validate_json


_read_metadata = _metadata_reader()


def metadata_path(data_dir, url):
    match = re.search(r'/(?:video|note|gallery)/(\d{15,22})', url)
    if match:
        return Path(data_dir)/'media-cache'/(match[1]+'.json')


def read_cached_work(path):
    """Read only. Avatar registration has to follow the original history order."""
    if path is None: return
    try:
        aweme = _read_metadata(path.read_bytes())['aweme']
        if str(aweme.get('aweme_id')) == path.stem:
            return aweme
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass


def cached_work_metadata(data_dir, aweme):
    if not aweme: return {}
    try:
        images = aweme.get('images') or []
        meta = aweme_metadata(aweme, avatars_for(Path(data_dir)), prefetch=False)
        return {**meta, 'kind':'images' if images else 'video', 'image_count':len(images)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    return {}


def cached_metadata(data_dir, url):
    return cached_work_metadata(data_dir, read_cached_work(metadata_path(data_dir, url)))


class MediaLibrary:
    def __init__(self, downloads_root, data_dir):
        self.root = Path(downloads_root).resolve()
        self.data = Path(data_dir).resolve()
        self.work = self.data/'download-work'
        self.registry = self.data/'author-folders.json'
        self._last_author_folders = {}
        self._lock = threading.RLock()
        self.removal_paths = set()

    def _within(self, path, root):
        resolved = Path(path).resolve()
        if not resolved.is_relative_to(root.resolve()) or resolved == root.resolve():
            raise ValueError('文件路径不在指定的媒体目录内')
        return resolved

    def _read_author_folders(self):
        try:
            raw = self.registry.read_bytes()
        except FileNotFoundError:
            return {}
        try:
            mapping = json.loads(raw.decode('utf-8'))
            if not isinstance(mapping, dict):
                raise ValueError('博主目录索引损坏')
        except ValueError:
            preserve_damaged(self.registry, raw)
            mapping = self._last_author_folders.copy()
            self._write_author_folders(mapping)
        else:
            self._last_author_folders = mapping.copy()
        return mapping

    def _write_author_folders(self, mapping):
        _atomic_json(self.registry, mapping)
        self._last_author_folders = mapping.copy()

    def author_folder(self, meta):
        with self._lock:
            mapping = self._read_author_folders()
            platform = meta.get('platform') or 'other'
            name = meta.get('author') or '未识别博主'
            aliases = _author_keys(meta) or [f'{platform}:name:{name.casefold()}']
            key = aliases[0]
            folder = next((mapping[k] for k in aliases if k in mapping), None)
            reserved = None
            if folder is None:
                base = f"{safe_name(name,32)}（{PLATFORM_NAMES.get(platform, safe_name(platform,12))}）"
                used = {str(x).casefold() for x in mapping.values()}
                disambiguated = base + '_' + hashlib.sha256(key.encode()).hexdigest()[:8]
                folder = base
                collision = 0
                while True:
                    if folder.casefold() not in used:
                        candidate = self._within(self.root/folder, self.root)
                        try:
                            candidate.mkdir(parents=True, exist_ok=False)
                        except FileExistsError:
                            pass
                        else:
                            reserved = candidate
                            break
                    collision += 1
                    folder = disambiguated if collision == 1 else f'{disambiguated}_{collision}'
            if any(mapping.get(k) != folder for k in aliases):
                mapping.update(dict.fromkeys(aliases, folder))
                try:
                    self._write_author_folders(mapping)
                except OSError:
                    if reserved is not None:
                        try: reserved.rmdir()
                        except OSError: pass
                    raise
            if reserved is not None:
                return reserved
            if not isinstance(folder,str) or Path(folder).name != folder or folder in ('.','..'):
                raise ValueError('非法博主目录')
            target = self._within(self.root/folder, self.root)
            target.mkdir(parents=True, exist_ok=True)
            return target

    def remember_author(self, meta):
        self.remember_authors((meta,))

    def remember_authors(self, records):
        """Recover aliases from one history snapshot, preserving the first known mapping."""
        with self._lock:
            mapping = None
            valid = {}
            dirty = False
            for meta in records:
                folder = Path(meta['relative_file']).parent
                keys = _author_keys(meta)
                if len(folder.parts)!=1 or not keys or folder.anchor or folder.name in ('.','..'):
                    continue
                if mapping is None:
                    mapping = self._read_author_folders()
                canonical = next((mapping[k] for k in keys if k in mapping), folder.name)
                if not isinstance(canonical,str) or not canonical or Path(canonical).name!=canonical or canonical in ('.','..'):
                    continue
                if all(mapping.get(k)==canonical for k in keys):
                    continue
                if folder not in valid:
                    try:
                        valid[folder] = self._within(self.root/folder, self.root).is_dir()
                    except (OSError,ValueError):
                        valid[folder] = False
                if valid[folder]:
                    mapping.update(dict.fromkeys(keys,canonical))
                    dirty = True
            if dirty:
                self._write_author_folders(mapping)

    def place(self, source, meta):
        """Returns verified final path; never overwrites an existing, different file."""
        source = Path(source).resolve()
        if not any(source.is_relative_to(root) and source != root for root in (self.root,self.work)):
            raise ValueError('产出文件不在下载或临时目录内')
        if not source.is_file(): raise FileNotFoundError('下载文件不存在')
        with self._lock:
            folder = self.author_folder(meta)
            media_id = safe_name(meta.get('media_id') or hashlib.sha256(meta['url'].encode()).hexdigest()[:16],32)
            date = publication_date(meta.get('published_at'))
            title = safe_name(meta.get('title'), 60)
            extension = source.suffix.lower()
            if not re.fullmatch(r'\.[a-z0-9]{1,8}', extension): raise ValueError('无法识别文件扩展名')
            def candidate(number):
                suffix = f'_[{media_id}]' + (f'_{number}' if number > 1 else '') + extension
                # Windows counts UTF-16 code units, including the parent path.
                fixed = str(folder / (date + '_' + suffix))
                budget = max(0, 240 * 2 - len(fixed.encode('utf-16-le')))
                part = title.encode('utf-16-le')[:budget].decode('utf-16-le', errors='ignore').rstrip(' .')
                filename = date + ('_' + part if part else '') + suffix
                return self._within(folder / filename, self.root)

            target = candidate(1)
            if target == source and target not in self.removal_paths: return target
            source_hash = None
            number = 1
            while target in self.removal_paths or target.exists():
                if target not in self.removal_paths:
                    if target.is_file() and os.path.samefile(source, target): return target
                    if source_hash is None: source_hash = file_digest(source)
                    if target.is_file() and file_digest(target) == source_hash: return target
                number += 1
                target = candidate(number)
            # Completed app-owned staging files are immutable. A same-volume hard
            # link retains the original until history commits, without copying or
            # re-reading hundreds of MB. os.link never overwrites another file.
            if source.is_relative_to(self.work):
                try:
                    os.link(source, target)
                    return target
                except OSError:
                    pass  # Cross-volume/unsupported filesystem: verified copy.
            if source_hash is None: source_hash = file_digest(source)
            created = False
            try:
                with target.open('xb') as out:
                    created = True
                    with source.open('rb') as incoming: shutil.copyfileobj(incoming, out, 1024*1024)
                    out.flush(); os.fsync(out.fileno())
                shutil.copystat(source, target)
                if file_digest(target) != source_hash: raise OSError('归档文件校验失败，原文件已保留')
            except BaseException:
                if created: target.unlink(missing_ok=True)
                raise
            return target

    def remove_original(self, source, final):
        """Call only after durable history commit; validate byte identity again."""
        source, final = Path(source).resolve(), self._within(final,self.root)
        if source == final or not source.is_file(): return
        if not any(source.is_relative_to(root) and source != root for root in (self.root,self.work)):
            raise ValueError('禁止清理媒体目录外的文件')
        if not os.path.samefile(source, final) and file_digest(source) != file_digest(final):
            raise ValueError('原文件与归档文件不一致，未清理')
        source.unlink()
        parent = source.parent
        if parent.parent in (self.root,self.work) and re.fullmatch(r'[a-f0-9]{8,12}',parent.name):
            try: parent.rmdir()  # Empty only; never recursively remove sidecars/user files.
            except OSError: pass

    def cleanup_completed_work(self, task_id, final_file):
        """Prune recognised engine leftovers after durable done + source removal.

        This is deliberately not a directory wipe. Unknown files and directories
        stay put; legacy downloads/<task> folders are never visited. The caller
        must have committed history and successfully called remove_original.
        Returns names actually removed, making conservative omissions explicit.
        """
        if not isinstance(task_id, str) or not re.fullmatch(r'[a-fA-F0-9]{8}', task_id):
            raise ValueError('非法任务临时目录标识')

        def is_link(path):
            try:
                info = path.lstat()
                return (stat.S_ISLNK(info.st_mode)
                        or bool(getattr(info, 'st_file_attributes', 0)
                                & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)))
            except FileNotFoundError:
                return False

        with self._lock:
            # Reject links at both mutable directory levels, including Windows
            # junctions. Resolving a linked work root must not redefine scope.
            if is_link(self.work):
                raise ValueError('临时目录是链接，禁止自动清理')
            work = self.work.resolve()
            if work != self.work or work == self.root or work.is_relative_to(self.root):
                raise ValueError('临时目录与成品目录重叠，禁止自动清理')
            task_dir = self.work / task_id
            if is_link(task_dir) or task_dir.resolve().parent != work:
                raise ValueError('任务临时目录存在链接或路径逃逸')
            final = self._within(final_file, self.root)
            if final.is_relative_to(work) or not final.is_file() or final.stat().st_size <= 0:
                raise ValueError('归档成品不存在或为空，保留所有临时文件')
            final_info = final.stat()
            if not task_dir.exists():
                return []
            if not task_dir.is_dir():
                raise ValueError('任务临时路径不是目录')

            def plain_child(path):
                try:
                    return (path.parent == task_dir and not is_link(path)
                            and path.resolve().parent == task_dir
                            and stat.S_ISREG(path.lstat().st_mode))
                except OSError:
                    return False

            files = {path.name: path for path in task_dir.iterdir() if plain_child(path)}
            snapshots = {name: path.stat() for name, path in files.items()}
            match = re.search(r'_\[([^\[\]\\/]+)\](?:_\d+)?\.[a-zA-Z0-9]{1,8}$', final.name)
            # IDs used in engine filenames are stricter than display names. If
            # the library truncated/sanitised an unusual ID, retain its files.
            media_id = match[1] if match and re.fullmatch(r'[A-Za-z0-9_-]{1,32}', match[1]) else None
            allowed = set()
            final_hash = None

            def state(name, *, complete=False):
                path = files.get(name)
                if path is None or not plain_child(path) or path.stat().st_size > 65536:
                    return None
                try:
                    value = json.loads(path.read_text(encoding='utf-8'))
                    if (not isinstance(value, dict) or value.get('version') != 1
                            or not isinstance(value.get('url'), str)
                            or not value['url'].startswith(('https://', 'http://'))):
                        return None
                    total = value.get('total')
                    if total is not None and (type(total) is not int or total <= 0):
                        return None
                    if complete and (type(value.get('size')) is not int or value['size'] <= 0
                                     or type(value.get('mtime_ns')) is not int
                                     or not isinstance(value.get('sha256'), str)
                                     or not re.fullmatch(r'[a-f0-9]{64}', value['sha256'])):
                        return None
                    return value
                except (OSError, ValueError, TypeError):
                    return None

            def add_sidecars(base, *, completed=False):
                for suffix in ('.part.json', '.part.json.tmp'):
                    if state(base + suffix):
                        allowed.add(base + suffix)
                if completed:
                    for suffix in ('.complete.json', '.complete.json.tmp'):
                        if state(base + suffix, complete=True):
                            allowed.add(base + suffix)

            # Completed HTTP video state can survive removal of its source.
            # Require the hash to match the actual final file, not just a name.
            if media_id and final.suffix.lower() != '.zip':
                base = media_id + final.suffix.lower()
                completed = state(base + '.complete.json', complete=True)
                if completed and completed['size'] == final_info.st_size:
                    final_hash = file_digest(final)
                    if completed['sha256'] == final_hash:
                        add_sidecars(base, completed=True)
                source = files.get(base)
                if source is not None and source.stat().st_size == final_info.st_size:
                    if final_hash is None:
                        final_hash = file_digest(final)
                    if file_digest(source) == final_hash:
                        allowed.add(base)

            # Douyin/XHS archives contain flat, numbered images. Delete an image
            # only when its authenticated transfer record AND archived content
            # prove that this exact source is safely represented in the ZIP.
            if final.suffix.lower() == '.zip':
                try:
                    with zipfile.ZipFile(final) as archive:
                        entries = archive.infolist()
                        counts = {}
                        for entry in entries:
                            counts[entry.filename] = counts.get(entry.filename, 0) + 1
                        for entry in entries:
                            base = entry.filename
                            if (counts[base] != 1 or entry.is_dir() or entry.file_size <= 0
                                    or not re.fullmatch(r'(?:\d{2,6}\.(?:jpg|png|webp|avif|heic|gif|bmp)|(?:\d{2,6}-)?motion\.mp4|soundtrack\.(?:m4a|mp3|aac|ogg|wav|flac))', base)):
                                continue
                            if base.startswith('soundtrack.'):
                                base = 'motion.mp4'
                            elif base[0].isdigit() and '-motion' not in base and base+'.complete.json' not in files:
                                stem = base.partition('.')[0]
                                candidates = [stem+'.'+ext for ext in ('jpg','png','webp','avif','heic','gif')
                                              if stem+'.'+ext+'.complete.json' in files]
                                if len(candidates)==1: base = candidates[0]
                            completed = state(base + '.complete.json', complete=True)
                            if not completed or completed['size'] != entry.file_size:
                                continue
                            with archive.open(entry) as incoming:
                                archived_hash = hashlib.file_digest(incoming, 'sha256').hexdigest()
                            if archived_hash != completed['sha256']:
                                continue
                            source = files.get(base)
                            if source is not None:
                                info = source.stat()
                                if (info.st_size != completed['size'] or info.st_mtime_ns != completed['mtime_ns']
                                        or file_digest(source) != archived_hash):
                                    continue
                                allowed.add(base)
                            add_sidecars(base, completed=True)
                            if base + '.part' in files:
                                allowed.add(base + '.part')
                except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
                    # A damaged/unsupported ZIP is never a reason to delete the
                    # sources. Keep all numbered-image files for recovery.
                    allowed.clear()  # ZIP entries are the only candidates in this branch.

            if media_id:
                prefix = re.escape(media_id)
                extension = r'(?:mp4|mkv|webm|mov|flv|m4a|mp3|opus|ogg|aac|wav|zip)'
                # These exact forms come from our stable ID output template,
                # yt-dlp format/fragment naming and the two image ZIP builders.
                intermediate = re.compile(
                    rf'{prefix}(?:\.f[A-Za-z0-9_-]{{1,64}}|\.temp)?\.{extension}'
                    rf'(?:\.part(?:-Frag\d+(?:\.part)?)?|\.ytdl|\.tmp)\Z')
                split_media = re.compile(rf'{prefix}(?:\.f[A-Za-z0-9_-]{{1,64}}|\.temp)\.{extension}\Z')
                for name in files:
                    if intermediate.fullmatch(name) or split_media.fullmatch(name):
                        allowed.add(name)
                        base = name.removesuffix('.part')
                        add_sidecars(base)

            removed = []
            for name in sorted(allowed):
                path = files.get(name)
                if path is None or not plain_child(path):
                    continue
                before = snapshots[name]
                current = path.stat()
                if ((current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                        != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
                    continue  # A file changed while validating; it is no longer ours to prune.
                # Re-check mutable boundaries and the committed final before
                # each unlink. Never follow a substituted junction or delete a
                # hard-link alias of the final file reused by another task.
                if is_link(self.work) or is_link(task_dir) or task_dir.resolve().parent != work:
                    raise ValueError('清理期间任务临时目录发生变化')
                current_final = final.stat()
                if ((current_final.st_dev, current_final.st_ino, current_final.st_size, current_final.st_mtime_ns)
                        != (final_info.st_dev, final_info.st_ino, final_info.st_size, final_info.st_mtime_ns)):
                    raise ValueError('清理期间归档成品发生变化')
                if os.path.samefile(path, final):
                    continue
                path.unlink()
                removed.append(name)
            try:
                task_dir.rmdir()  # Empty only; preserve notes/unknown subtrees.
            except OSError:
                pass
            return removed

    def write_indexes(self, tasks, only_folder=None):
        # Serialize writers so concurrent completions cannot share a .csv.tmp.
        with self._lock:
            self._write_indexes(tasks, only_folder)

    def _write_indexes(self, tasks, only_folder):
        only_folder = self._within(only_folder, self.root) if only_folder else None
        groups = {only_folder: []} if only_folder and (only_folder / '作品清单.csv').is_file() else {}
        for task in tasks:
            status = task.get('status')
            if not task.get('relative_file') or status in ('skipped','restricted','awaiting_selection','selection_submitted'):
                continue
            gallery_needs_repair = (status=='error' and task.get('wants_gallery')
                                    and Path(task['relative_file']).suffix.lower()=='.zip'
                                    and task.get('error_kind') in ('integrity','incomplete_gallery'))
            if only_folder and self.root/Path(task['relative_file']).parent != only_folder: continue
            path = self._within(self.root/task['relative_file'],self.root)
            # A missing original's URL stays available in a portable copy, even during a retry.
            missing = not path.exists() and (path.parent/'作品清单.csv').is_file()
            if missing or ((status=='done' or gallery_needs_repair) and path.is_file()):
                groups.setdefault(path.parent,[]).append(task)
        for folder, records in groups.items():
            output = io.StringIO(newline='')
            writer = csv.writer(output)
            writer.writerow(['发布日期','作品标题','文件名','作品ID','博主','平台','原链接','博主ID','博主备用ID',
                             GALLERY_COUNT_FIELD, VERSION_FIELD])
            seen = set()
            for row in sorted(records,key=lambda x:publication_date(x.get('published_at')),reverse=True):
                key = (row.get('identity') or row.get('media_id') or row['url'], os.path.normcase(row['relative_file']))
                if key in seen: continue
                seen.add(key)
                file = Path(row['relative_file'])
                gallery_count = row.get('expected_images') if file.suffix.lower()=='.zip' else None
                values = [publication_date(row.get('published_at')),row.get('title'),file.name,
                          row.get('media_id'),row.get('author'),PLATFORM_NAMES.get(row.get('platform'),'其他平台'),row.get('url'),
                          row.get('author_id'),row.get('author_sec_uid'),gallery_count or None]
                writer.writerow([encode_cell(value) for value in values] + [CSV_VERSION])
            # Generated index is named distinctly; media files are never replaced.
            target = self._within(folder/'作品清单.csv',self.root)
            temp = target.with_suffix('.csv.tmp')
            temp.write_text(output.getvalue(),encoding='utf-8-sig',newline='')
            os.replace(temp,target)
