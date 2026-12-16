"""Windows single-instance ownership and bounded activation of its real window."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import errno
import json
import os
from pathlib import Path
import sys
import time


def acquire_instance_lock(home: Path):
    """Return the owned file handle, or None when another process owns it.

    Windows byte-range locks also deny reads: never inspect the first byte
    until after acquiring it. Locking beyond EOF is allowed, including an
    initially empty file. Keep the handle open until all app writers exit.
    """
    import msvcrt
    handle = (home / 'data.lock').open('a+b')
    try:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                handle.close()
                return None
            raise
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b'0')
            handle.flush()
        return handle
    except BaseException:
        handle.close()
        raise


def runtime_owner(home: Path):
    """Reject stale/reused PIDs and other executables before touching a window."""
    import psutil
    try:
        data = json.loads((home / 'data/runtime.json').read_text(encoding='utf-8'))
        pid, started = data['pid'], data['process_started']
        if type(pid) is not int or pid <= 0 or pid == os.getpid():
            return None
        process = psutil.Process(pid)
        if abs(process.create_time() - float(started)) > .01:
            return None
        if os.path.normcase(os.path.realpath(process.exe())) != os.path.normcase(os.path.realpath(sys.executable)):
            return None
        return pid
    except (OSError, ValueError, TypeError, KeyError, psutil.Error):
        return None


def window_api():
    # Explicit pointer-width declarations matter on 64-bit Windows.
    api = ctypes.WinDLL('user32', use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    signatures = {
        'EnumWindows': ([callback, wintypes.LPARAM], wintypes.BOOL),
        'GetWindowThreadProcessId': ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        'GetWindowTextW': ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        'IsWindowVisible': ([wintypes.HWND], wintypes.BOOL),
        'IsIconic': ([wintypes.HWND], wintypes.BOOL),
        'ShowWindowAsync': ([wintypes.HWND, ctypes.c_int], wintypes.BOOL),
        'SetForegroundWindow': ([wintypes.HWND], wintypes.BOOL),
        'GetForegroundWindow': ([], wintypes.HWND),
        'FlashWindow': ([wintypes.HWND, wintypes.BOOL], wintypes.BOOL),
    }
    for name, (args, result) in signatures.items():
        function = getattr(api, name)
        function.argtypes, function.restype = args, result
    return api, callback


def find_window(pid, title, api, callback_type):
    found = []

    @callback_type
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        api.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            text = ctypes.create_unicode_buffer(256)
            api.GetWindowTextW(hwnd, text, len(text))
            if text.value == title and api.IsWindowVisible(hwnd):
                found.append(hwnd)
                return False
        return True

    api.EnumWindows(visit, 0)
    return found[0] if found else None


def restore_existing_window(home: Path, title: str, timeout=6):
    """Wait briefly for first-launch startup, without starting another backend."""
    api, callback = window_api()
    deadline = time.monotonic() + timeout
    while True:
        pid = runtime_owner(home)
        hwnd = find_window(pid, title, api, callback) if pid else None
        if hwnd:
            # Do not unmaximize an already visible, maximized window.
            api.ShowWindowAsync(hwnd, 9 if api.IsIconic(hwnd) else 5)
            for _ in range(10):
                api.SetForegroundWindow(hwnd)
                if not api.IsIconic(hwnd) and api.GetForegroundWindow() == hwnd:
                    return True
                time.sleep(.05)
            if api.IsWindowVisible(hwnd) and not api.IsIconic(hwnd):
                # Windows can reject foreground stealing; keep the restored
                # window and notify via the taskbar instead of forcing focus.
                api.FlashWindow(hwnd, True)
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(.1)
