"""Small, in-process Win32 host for the existing loopback desktop application.

The native DLL owns WebView2 on its STA. Application code never receives COM
objects. Replies are posted back to that thread, including the save dialog result.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
from pathlib import Path
import sys
import threading

_CREATED, _MESSAGE, _CHECK_CLOSE, _LOADED, _EXTERNAL = range(1, 6)
_REPLY, _STOP, _DARK = range(3)

_BRIDGE = r"""
(() => {
    if (window !== window.top || location.href !== $LOCATION) return;
    const transport = window.chrome.webview;
    const pending = new Map();
    let serial = 0;
    function request(op, value) {
        return new Promise((resolve, reject) => {
            const id = ++serial;
            pending.set(id, {resolve, reject});
            try {
                transport.postMessage(JSON.stringify({id, op, value}));
            } catch (error) {
                pending.delete(id);
                reject(error);
            }
        });
    }
    transport.addEventListener('message', ({data}) => {
        const job = pending.get(data.id);
        if (!job) return;
        pending.delete(data.id);
        if (data.error) job.reject(new Error(data.error));
        else job.resolve(data.result);
    });
    const api = {
        get_info: async () => ($INFO),
        set_title_bar_dark: dark => request('dark', !!dark),
        save_file: id => request('save', id),
        open_downloads: () => request('downloads')
    };
    Object.defineProperty(window, 'pywebview', {value: {api}});
    window.addEventListener('DOMContentLoaded', () => {
        window.dispatchEvent(new Event('pywebviewready'));
    }, {once: true});
    $SMOKE
})();
"""

_SMOKE = r"""
    window.addEventListener('load', function check() {
        if (!window.desktopReady || document.readyState !== 'complete') {
            setTimeout(check, 25);
            return;
        }
        transport.postMessage(JSON.stringify({op: 'smoke', value: {
            title: document.title,
            input: !!document.querySelector('#input'),
            bridge: !!window.desktopReady,
            text: document.querySelector('#desktopStatus')?.textContent,
            theme: document.documentElement.dataset.theme,
            themeMode: document.documentElement.dataset.themeMode
        }}));
    }, {once: true});
"""


def _script(address, info, smoke):
    return (_BRIDGE.replace('$SMOKE', _SMOKE if smoke else '')
            .replace('$LOCATION', json.dumps(address)).replace('$INFO', json.dumps(info)))


def _open_url(url):
    from urllib.parse import urlsplit
    if not url or len(url) > 8192 or any(ord(char) < 32 or char in '"\\' for char in url):
        return
    try:
        parts = urlsplit(url)
        if parts.scheme in ('http', 'https') and parts.hostname and not parts.username:
            os.startfile(url)
    except (OSError, ValueError):
        logging.warning("Could not open the external link")


def load_host(resources):
    if sys.platform != 'win32' or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    adapter = resources / 'native' / 'RuiCWindow.dll'
    loader = resources / 'webview/lib/runtimes/win-x64/native/WebView2Loader.dll'
    if not adapter.is_file() or not loader.is_file():
        return None
    try:
        return NativeWindow(ctypes.WinDLL(str(adapter)), ctypes.WinDLL(str(loader)))
    except (AttributeError, OSError):
        logging.warning("Native window unavailable, using the compatibility host", exc_info=True)
        return None


class NativeWindow:
    def __init__(self, dll, loader):
        self.dll = dll
        self.loader = loader
        hwnd, string, number = ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int
        self.listener = ctypes.WINFUNCTYPE(number, hwnd, number, string)
        dll.RuiCRun.argtypes = [hwnd, string, string, string, string, string,
                               ctypes.c_uint32, number, number, number, self.listener]
        dll.RuiCRun.restype = ctypes.c_long
        dll.RuiCPost.argtypes = [hwnd, number, string]
        dll.RuiCPost.restype = number
        dll.RuiCSaveAs.argtypes = [hwnd, string, ctypes.POINTER(ctypes.c_wchar), ctypes.c_uint32]
        dll.RuiCSaveAs.restype = ctypes.c_uint32
        self.handle = None
        self.smoke = False
        self.result = None
        self.finished = threading.Event()
        self.worker = None
        self.loaded = False

    def _save_dialog(self, folder, name):
        selected = ctypes.create_unicode_buffer(name, 32768)
        status = self.dll.RuiCSaveAs(self.handle, str(folder), selected, len(selected))
        if status == 1223:
            return None
        if status:
            raise OSError(status, '无法打开另存为对话框')
        return selected.value

    def _reply(self, ident, result=None, error=None):
        data = json.dumps(dict(id=ident, result=result, error=error))
        self.dll.RuiCPost(self.handle, _REPLY, data)

    def _submit(self, function, *args):
        if self.worker is None:
            from concurrent.futures import ThreadPoolExecutor
            self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='desktop-action')
        self.worker.submit(function, *args)

    def _action(self, ident, method, *args):
        try:
            self._reply(ident, method(*args))
        except Exception:
            logging.exception("Desktop action failed")
            self._reply(ident, error="操作失败")

    def _message(self, text):
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            return
        if not isinstance(message, dict):
            return
        ident, op, value = message.get("id"), message.get("op"), message.get("value")
        if self.smoke and op == "smoke" and isinstance(value, dict) and self.result is None:
            self.result = value
            self.finished.set()
            return
        if type(ident) is not int or not 1 <= ident <= 2 ** 53 - 1:
            return
        if op == "dark" and type(value) is bool:
            self._reply(ident, bool(self.dll.RuiCPost(self.handle, _DARK, "1" if value else "0")))
        elif op == "downloads" and value is None:
            self._submit(self._action, ident, self.bridge.open_downloads)
        elif op == "save" and isinstance(value, str) and 0 < len(value) <= 256:
            self._submit(self._action, ident, self.bridge.save_file, value)
        else:
            self._reply(ident, error="无效的桌面操作")

    def _check(self):
        if not self.verify():
            self.dll.RuiCPost(self.handle, _STOP, "")
        elif self.smoke:
            self.finished.wait(50)
            self.dll.RuiCPost(self.handle, _STOP, "")

    def _event(self, hwnd, event, text):
        try:
            if event == _CREATED:
                self.handle = hwnd
                threading.Thread(target=self._check, name='desktop-ready', daemon=True).start()
            elif event == _LOADED:
                self.loaded = True
                logging.info("Native window loaded: %s", self.address)
            elif event == _CHECK_CLOSE:
                return self.busy()
            elif event == _MESSAGE:
                self._message(text)
            elif event == _EXTERNAL:
                self._submit(_open_url, text)
        except Exception:
            logging.exception("Native window callback failed")
            if event == _CHECK_CLOSE:
                return -1
        return 0

    def run(self, *, profile: Path, url, title, icon, background, size, bridge, verify, busy, smoke):
        self.address = url + '/'
        self.bridge, self.verify, self.busy, self.smoke = bridge, verify, busy, smoke
        code = _script(self.address, bridge.get_info(), smoke)
        color = int.from_bytes(bytes.fromhex(background.lstrip('#')), 'little')
        bridge._native_dialog = self._save_dialog
        try:
            return self.dll.RuiCRun(self.loader._handle, str(profile), self.address, code, title,
                                    str(icon), color, *size, int(smoke), self.listener(self._event))
        finally:
            self.finished.set()
            if self.worker is not None:
                self.worker.shutdown(wait=True)
            bridge._native_dialog = None
