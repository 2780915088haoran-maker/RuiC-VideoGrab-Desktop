"""Reuse only WebView2's compiled Graphite shaders across private desktop sessions."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
from zipfile import ZipFile, ZIP_STORED

_GRAPHITE = Path("EBWebView/GPUPersistentCache/DawnGraphiteCache")
_VERSION = re.compile(r"[A-Z2-7]{32}")
_LIMIT = 16 * 1024 * 1024
_DB = "cache.db"
_WAL = "cache.db-wal"
_PAGE = 4096  # WebView2's current Graphite cache format.
_TEMP_RESERVE = 512 * 1024 * 1024


def _session_temp(data_dir: Path):
    """Use only the current user's local temp directory on a different drive."""
    local = os.getenv('LOCALAPPDATA')
    if sys.platform != 'win32' or not local:
        return None
    folder = Path(tempfile.gettempdir())
    if (not folder.is_absolute() or len(folder.drive) != 2
            or folder.drive.casefold() == data_dir.drive.casefold()
            or not folder.resolve().is_relative_to(Path(local).resolve())
            or not _plain(folder, folder=True)
            or shutil.disk_usage(folder).free < _TEMP_RESERVE):
        return None
    return folder


def _plain(path: Path, *, folder=False):
    info = path.lstat()
    if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if folder:
        return stat.S_ISDIR(info.st_mode)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= _LIMIT


def _valid(name, data):
    if name == _DB:
        return (len(data) >= _PAGE and len(data) % _PAGE == 0
                and data.startswith(b'SQLite format 3\0') and int.from_bytes(data[16:18], 'big') == _PAGE)
    return (name == _WAL and len(data) >= 32 and (len(data) - 32) % (_PAGE + 24) == 0
            and int.from_bytes(data[:4], 'big') in (0x377F0682, 0x377F0683)
            and int.from_bytes(data[8:12], 'big') == _PAGE)


class GraphicsCache:
    """One bounded, replaceable snapshot. An unrecognised format is always a cache miss."""

    def __init__(self, data_dir: Path):
        self.profile = data_dir / 'webview'
        self.path = data_dir / 'graphics-cache.zip'
        self._pending_cleanup = None

    def start_session(self, *, fresh=False):
        """Separate short-lived WebView2 I/O from the library and packaged assets."""
        session = None
        try:
            folder = _session_temp(self.path.parent)
            if folder is not None:
                session = Path(tempfile.mkdtemp(prefix='RuiC-WebView-', dir=folder))
        except (OSError, RuntimeError):
            pass
        if session is None:
            if not fresh:
                return self.restore()
            # The direct host owns its private folder even when LOCALAPPDATA
            # is unavailable. Never let it adopt a pre-existing user profile.
            self.path.parent.mkdir(parents=True, exist_ok=True)
            session = Path(tempfile.mkdtemp(prefix='RuiC-WebView-', dir=self.path.parent))
        owner = session.lstat()
        self.profile = session
        # Preserve the directory identity even if WebView2 fails before its
        # normal cleanup hook is installed. Never reuse a prior private profile.
        self._pending_cleanup = owner
        return self._seed(session / 'EBWebView', _GRAPHITE.relative_to('EBWebView'))

    def restore(self):
        """Seed a new session only. Never merge with an existing or interrupted session."""
        return self._seed(self.profile, _GRAPHITE)

    def _seed(self, destination: Path, relative: Path):
        try:
            if os.path.lexists(destination) or not self.path.exists() or not _plain(self.path):
                return False
            with ZipFile(self.path) as archive:
                members = archive.infolist()
                if len(members) not in (1, 2):
                    return False
                key = members[0].filename.split('/')[0]
                if not _VERSION.fullmatch(key):
                    return False
                if sum(m.file_size for m in members) > _LIMIT:
                    return False
                # Stage on the destination volume so the rename remains atomic.
                with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
                    stage = Path(temp) / 'profile'
                    directory = stage / relative / key
                    directory.mkdir(parents=True)
                    for member, name in zip(members, (_DB, _WAL)):
                        if member.filename != f'{key}/{name}' or member.compress_type != ZIP_STORED:
                            return False
                        data = archive.read(member)
                        if not _valid(name, data):
                            return False
                        (directory / name).write_bytes(data)
                    stage.rename(destination)
            return True
        except Exception:
            logging.debug('Skipping unavailable graphics cache', exc_info=True)
            return False

    def _save(self):
        # WebView2 has released its lock. Never read a live database, browser profile
        # files, or arbitrary descendants of the cache folder.
        root = self.profile
        for part in ('', *_GRAPHITE.parts):
            root = root / part
            if not _plain(root, folder=True):
                return
        versions = [p for p in root.iterdir()
                    if _VERSION.fullmatch(p.name) and _plain(p, folder=True) and (p / _DB).exists()]
        if not versions:
            return
        directory = max(versions, key=lambda p: (p / _DB).lstat().st_mtime_ns)
        db, wal = directory / _DB, directory / _WAL
        files = [db]
        if wal.exists() and wal.lstat().st_size:
            files.append(wal)
        if not all(_plain(file) for file in files) or sum(p.lstat().st_size for p in files) > _LIMIT:
            return
        with tempfile.TemporaryDirectory(dir=self.path.parent) as temp:
            pending = Path(temp) / 'shaders.zip'
            with ZipFile(pending, 'w', compression=ZIP_STORED) as archive:
                for file in files:
                    data = file.read_bytes()
                    if not _valid(file.name, data):
                        return
                    archive.writestr(f'{directory.name}/{file.name}', data)
            if pending.stat().st_size <= _LIMIT:
                os.replace(pending, self.path)

    def attach(self):
        # pywebview 6.2 disposes WebView2, waits for the browser to exit and
        # immediately calls its module-local shutil.rmtree. Only that module's
        # reference is adapted. Leave stdlib shutil and other backends alone.
        edge = sys.modules.get('webview.platforms.edgechromium')
        cleanup = getattr(getattr(edge, 'EdgeChrome', None), 'clear_user_data', None)
        if callable(cleanup) and getattr(edge, 'shutil', None) is shutil:
            edge.shutil = self

    def detach(self):
        edge = sys.modules.get('webview.platforms.edgechromium')
        if getattr(edge, 'shutil', None) is self:
            edge.shutil = shutil

    def __getattr__(self, name):
        return getattr(shutil, name)

    def _snapshot(self):
        try:
            self._save()
        except Exception:
            logging.debug('Graphics cache not saved', exc_info=True)

    def rmtree(self, path, *args, **kwargs):
        if self._pending_cleanup is not None and Path(path) == self.profile:
            try:
                if (not os.path.samestat(self._pending_cleanup, self.profile.lstat())
                        or not _plain(self.profile, folder=True)):
                    return
            except FileNotFoundError:
                return
        if args or kwargs or Path(path) != self.profile or not _plain(self.profile, folder=True):
            return shutil.rmtree(path, *args, **kwargs)
        original = self.profile.lstat()
        self._snapshot()
        try:
            return shutil.rmtree(path)
        except PermissionError:
            # pywebview stops waiting after 3s. A busy WebView2 can still hold a
            # BrowserMetrics file. Retry its cleanup after the child processes exit.
            self._pending_cleanup = original

    def finish_cleanup(self):
        original, self._pending_cleanup = self._pending_cleanup, None
        if original is None:
            return
        for delay in (0, 0.05, 0.15, 0.3, 0.6, 1, 1):
            try:
                if delay:
                    time.sleep(delay)
                if not os.path.samestat(original, self.profile.lstat()) or not _plain(self.profile, folder=True):
                    return
                self._snapshot()
                shutil.rmtree(self.profile)
                return
            except FileNotFoundError:
                return
            except OSError:
                continue
        logging.warning('WebView2 private profile is still in use')
