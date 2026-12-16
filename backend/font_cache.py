"""Optional local read-through cache for the three original, bundled fonts.

Only immutable, digest-checked font bytes and their license can be cached.
Responses always retain the original bundle's metadata. A miss or corrupt
entry falls through to the bundle, with repairs deferred until shutdown.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

_DIGESTS = {
    'LICENSE.txt': 'b2ffec0e6269ee41c3b5fc0345ab37600b46d66ebea6c9c58ff37f517bdfa164',
    'HarmonyOS_Sans_SC_Regular.ttf': '297b088424be212207df2ce8b98e335468b782aa6b96832af0b8b773d711e2b1',
    'HarmonyOS_Sans_SC_Medium.ttf': '6ed1553edccddc48eb27ff25d134a4a715cf54211238d4840b3038576cba1944',
    'HarmonyOS_Sans_SC_Bold.ttf': '43a424b85e47fb53a17b3b32026a71801f86f8e022ca6798d186b47d39fa5f01',
}
_MAX_SIZE = 12 * 1024 * 1024


def _plain(path, *, folder=False):
    st = path.lstat()
    if getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if folder:
        return stat.S_ISDIR(st.st_mode)
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= _MAX_SIZE


def _directory(source):
    local = os.environ.get('LOCALAPPDATA')
    if not local or sys.platform != 'win32' or not getattr(sys, 'frozen', False):
        return None
    root = Path(local)
    if (not root.is_absolute() or len(root.drive) != 2 or root.drive.lower() == source.drive.lower()
            or not _plain(root, folder=True)):
        return None
    for part in ('RuiC-VideoGrab', 'Cache', 'HarmonyOS-Sans-SC'):
        root = root / part
        if os.path.lexists(root) and not _plain(root, folder=True):
            return None
    return root


def _valid(name, blob):
    return name in _DIGESTS and hashlib.sha256(blob).hexdigest() == _DIGESTS[name]


class FontCache:
    def __init__(self, source):
        self.source = source
        self.pending = {}
        try:
            self.folder = _directory(source)
        except (OSError, RuntimeError):
            self.folder = None

    def read(self, path, size):
        if (self.folder is None or path.parent != self.source or path.name not in _DIGESTS
                or not 0 < size <= _MAX_SIZE):
            return None
        try:
            cached = self.folder / path.name
            if _plain(cached):
                with cached.open('rb') as stream:
                    blob = stream.read(size + 1)
                if len(blob) == size and _valid(path.name, blob):
                    return blob
        except (OSError, MemoryError):
            pass
        return None

    def remember(self, path, blob):
        if self.folder is not None and path.parent == self.source and path.name in _DIGESTS:
            self.pending[path.name] = blob

    def _publish(self, name, data):
        if not _valid(name, data):
            return False
        target = self.folder / name
        if os.path.lexists(target) and not _plain(target):
            return False
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.folder, prefix='.incoming-', delete=False) as f:
                temp = Path(f.name)
                f.write(data)
            os.replace(temp, target)
            temp = None
            return True
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def flush(self):
        if not self.pending or self.folder is None:
            return
        try:
            if self.folder != _directory(self.source):
                return
            self.folder.mkdir(parents=True, exist_ok=True)
            if (self.folder != _directory(self.source)
                    or shutil.disk_usage(self.folder).free < 512 * 1024 * 1024):
                return
            with (self.source / 'LICENSE.txt').open('rb') as stream:
                license_data = stream.read(1024 * 1024)
            if not self._publish('LICENSE.txt', license_data):
                return
            for name, blob in self.pending.items():
                self._publish(name, blob)
        except (OSError, RuntimeError, MemoryError):
            pass
        finally:
            self.pending.clear()
