"""Recover saved tasks without overwriting an unreadable library."""
import csv
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

from .archive_csv import CSV_VERSION, GALLERY_COUNT_FIELD, VERSION_FIELD, decode_cell
from .identity import identity_metadata, media_identity


class HistoryBusyError(PermissionError):
    """The app cannot read or commit its authoritative task history yet."""


def _rows(data):
    payload = json.loads(data)
    rows = payload['tasks']
    if not isinstance(rows, list) or not all(isinstance(row, dict) and all(
            isinstance(row.get(k), str) and row[k] for k in ('id', 'url', 'platform')) for row in rows):
        raise ValueError('历史任务格式无效')
    return rows


def _from_indices(root):
    rows = []
    missing = {}
    present = set()
    if not root or not root.is_dir():
        return rows
    root = root.resolve()
    for index in root.glob('*/作品清单.csv'):
        try:
            if not index.resolve().is_relative_to(root):
                continue
            with index.open(encoding='utf-8-sig', newline='') as f:
                for record in csv.DictReader(f):
                    version = record.get(VERSION_FIELD)
                    name, url = record.get('文件名') or '', record.get('原链接') or ''
                    name = decode_cell(name, version) if version == CSV_VERSION else name.removeprefix("'")
                    file = (index.parent/name).resolve()
                    if file.parent != index.parent or not url.startswith(('http://','https://')):
                        continue
                    try:
                        info = file.stat()
                    except FileNotFoundError:
                        info = None
                    if info is not None and not stat.S_ISREG(info.st_mode):
                        continue
                    # Earlier CSVs used identical text for an escaped @ and a literal '@.
                    # App-generated archive names can still identify the original leading quote.
                    title_has_quote = re.match(r"(?:\d{4}-\d{2}-\d{2}|日期未知)_'", file.name) is not None
                    title = decode_cell(record.get('作品标题'), version, literal_quote=title_has_quote)
                    author = decode_cell(record.get('博主'), version, literal_quote=index.parent.name.startswith("'"))
                    media_id = record.get('作品ID') or ''
                    author_id = record.get('博主ID') or ''
                    secondary_id = record.get('博主备用ID') or ''
                    if version == CSV_VERSION:
                        media_id, author_id, secondary_id = (
                            decode_cell(value, version) for value in (media_id, author_id, secondary_id))
                    else:
                        media_id, author_id, secondary_id = media_id.lstrip("'"), author_id.removeprefix("'"), secondary_id.removeprefix("'")
                    platform = identity_metadata(url)['platform']
                    count = record.get(GALLERY_COUNT_FIELD) or ''
                    expected = int(count) if file.suffix.lower()=='.zip' and re.fullmatch(r'[0-9]{1,8}',count) else 0
                    gallery = file.suffix.lower()=='.zip' and (platform=='douyin' or expected>0)
                    row = dict(id=uuid.uuid4().hex[:8], url=url, platform=platform,
                                     file=str(file), relative_file=file.relative_to(root).as_posix(),
                                     size=info.st_size if info is not None else None,
                                     title=title, author=author, media_id=media_id, author_id=author_id or None,
                                     author_sec_uid=secondary_id or None,
                                     wants_gallery=gallery, expected_images=expected,
                                     published_at=record.get('发布日期'))
                    key = media_identity(url, platform, media_id), gallery
                    if info is None:
                        row.update(status='error', progress=0, error_kind='missing_file',
                                   error='博主清单中记录的文件缺失', note='可在原任务上重试')
                        previous = missing.get(key)
                        if previous is None or expected > previous['expected_images']:
                            missing[key] = row
                    else:
                        row.update(status='done', progress=100)
                        present.add(key)
                        rows.append(row)
        except OSError as exc:
            raise HistoryBusyError('博主清单暂时无法读取。文件可读取后会自动恢复任务列表') from exc
        except (UnicodeError, csv.Error):
            continue
    return rows + [row for key, row in missing.items() if key not in present]


def _index_notice(rows, *, damaged=False):
    if not rows and not damaged:
        return ''
    count = sum(row.get('error_kind') == 'missing_file' for row in rows)
    if count:
        notice = f'已从博主清单恢复 {len(rows)} 条记录，其中 {count} 条文件缺失，可在原任务上重试'
    elif damaged:
        notice = f'已从博主清单恢复 {len(rows)} 条记录'
    else:
        notice = f'已从博主清单恢复 {len(rows)} 条本地作品'
    return notice + ('，原历史文件已保留' if damaged else '')


def load_rows(path, root):
    backup = path.with_suffix(path.suffix+'.bak')
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    errors = (ValueError, KeyError, TypeError, UnicodeError)
    if raw is not None:
        try:
            return _rows(raw), ''
        except errors:
            pass

    def recovered(rows, notice):
        # Preserve damaged bytes only once a recovery result is available.
        if raw is not None:
            preserve_damaged(path,raw)
        return rows, notice

    try:
        saved = backup.read_bytes()
    except FileNotFoundError:
        saved = None
    if saved is not None:
        try:
            return recovered(_rows(saved), '已从历史备份恢复任务记录')
        except errors:
            pass
    if raw:
        for tail in (b'}', b']}', b'}]}'):
            try:
                return recovered(_rows(raw+tail), '已恢复历史任务，损坏文件已另存')
            except errors:
                continue
    rows = _from_indices(root)
    return recovered(rows, _index_notice(rows, damaged=raw is not None))


def _stage_snapshot(path, raw):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name+'.', suffix='.tmp')
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        return Path(temp)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def write_snapshot(path, raw):
    temp = _stage_snapshot(path, raw)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def write_history(path, raw):
    """Stage two independent, durable copies in parallel. Publish only in commit order."""
    backup = path.with_suffix(path.suffix+'.bak')
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='history-copy') as writer:
        pending = writer.submit(_stage_snapshot, backup, raw)
        committed = False
        try:
            write_snapshot(path, raw)
            committed = True
        finally:
            # Never expose a newer backup if replacing the primary failed. Finish the
            # backup before returning to the lock owner, even on a failed commit.
            try:
                temp = pending.result()
                try:
                    if committed:
                        os.replace(temp, backup)
                finally:
                    temp.unlink(missing_ok=True)
            except OSError:
                logging.exception('Unable to refresh history backup')


def preserve_damaged(path, raw):
    digest = hashlib.sha256(raw).hexdigest()[:32]
    damaged = path.with_name(f'{path.stem}.damaged-{digest}{path.suffix}')
    if not damaged.is_file():
        write_snapshot(damaged,raw)
