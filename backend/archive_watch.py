"""Use local Windows directory notifications to gate archive maintenance scans."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat
import threading
import time


_WAIT_SIGNALED = 0
_WAIT_TIMEOUT = 258
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_DRIVE_FIXED = 3
_DIRECTORY_NAME = 0x0002
# Last-access updates can be caused by a scan itself.
_ARCHIVE_CHANGES = 0x015F
_SCAN_INTERVAL = 60.0


class _WindowsNotifications:
    def __init__(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.drive_type = kernel.GetDriveTypeW
        self.drive_type.argtypes = [wintypes.LPCWSTR]
        self.drive_type.restype = wintypes.UINT
        self._open = kernel.FindFirstChangeNotificationW
        self._open.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
        self._open.restype = wintypes.HANDLE
        self.rearm = kernel.FindNextChangeNotification
        self.rearm.argtypes = [wintypes.HANDLE]
        self.rearm.restype = wintypes.BOOL
        self._wait = kernel.WaitForSingleObject
        self._wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._wait.restype = wintypes.DWORD
        self.close = kernel.FindCloseChangeNotification
        self.close.argtypes = [wintypes.HANDLE]
        self.close.restype = wintypes.BOOL

    def open(self, path, *, subtree, mask):
        handle = self._open(str(path), subtree, mask)
        if handle is None or handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def poll(self, handle):
        return self._wait(handle, 0)


class ArchiveWatch:
    """One maintenance worker polls; other threads can invalidate or close."""

    def __init__(self, root):
        self._root = Path(os.path.abspath(root))
        self._lock = threading.Lock()
        self._checking = False
        self._forced = False
        self._closed = False
        self._fallback = os.name != 'nt'
        self._api = None
        self._handle = None
        self._identity = None
        self._checked_at = 0.0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def invalidate(self):
        """Require another full scan, including when a check is in progress."""
        with self._lock:
            self._forced = True

    def need_scan(self):
        with self._lock:
            if self._closed or self._checking:
                return True
            self._checking = True
            forced, self._forced = self._forced, False
        try:
            if self._fallback:
                return True
            try:
                return self._poll(forced)
            except OSError:
                self._fallback = True
                self._close_watch()
                return True
        finally:
            with self._lock:
                self._checking = False
                closed = self._closed
            if closed:
                self._close_watch()

    def _directory_identity(self):
        root = self._root
        if len(root.drive) != 2 or root.drive[1] != ':' or self._api.drive_type(root.anchor) != _DRIVE_FIXED:
            raise OSError('archive directory is outside a fixed local drive')
        # Avoid following mount points or junctions, including in ancestors.
        for path in (*reversed(root.parents), root):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError('archive directory has an unsupported filesystem path')
        if not info.st_dev or not info.st_ino:
            raise OSError('archive directory identity is unavailable')
        return info.st_dev, info.st_ino

    def _start_watch(self):
        self._api = _WindowsNotifications()
        identity = self._directory_identity()
        parent = None
        try:
            if self._root.parent != self._root:
                # Detect a rename out and back while the root subscription opens.
                parent = self._api.open(self._root.parent, subtree=False, mask=_DIRECTORY_NAME)
            self._handle = self._api.open(self._root, subtree=True, mask=_ARCHIVE_CHANGES)
            if self._directory_identity() != identity or (
                    parent is not None and self._api.poll(parent) != _WAIT_TIMEOUT):
                raise OSError('archive directory changed during subscription')
            self._identity = identity
        finally:
            if parent is not None:
                self._api.close(parent)

    def _poll(self, forced):
        if self._handle is None:
            self._start_watch()
        else:
            if self._directory_identity() != self._identity:
                raise OSError('archive directory has been replaced')
            state = self._api.poll(self._handle)
            if state == _WAIT_TIMEOUT:
                if not forced and time.monotonic() - self._checked_at < _SCAN_INTERVAL:
                    return False
            elif state != _WAIT_SIGNALED or not self._api.rearm(self._handle):
                raise OSError('archive directory notification failed')
            # Re-arm before returning to the scan, so changes during it remain
            # visible to the next maintenance pass.
        self._checked_at = time.monotonic()
        return True

    def _close_watch(self):
        with self._lock:
            handle, self._handle = self._handle, None
        if handle is not None:
            self._api.close(handle)

    def close(self):
        """Release the subscription, or let its in-flight owner release it."""
        with self._lock:
            self._closed = True
            if self._checking:
                return
        self._close_watch()
