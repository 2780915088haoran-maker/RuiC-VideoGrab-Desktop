"""Coverage for desktop functions shared by both window hosts. No real UI or user files."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

import desktop
from backend import native_window as native
from backend import graphics_cache


def fake_window(monkeypatch):
    outbound = []
    dialog = []
    def post(hwnd, code, payload):
        outbound.append((code, json.loads(payload) if code == native._REPLY else payload))
        return 1
    def save(hwnd, folder, name, size):
        dialog.append((folder, name.value))
        name.value = '另存为.mp4'
        return dll.status
    class Api:
        def __init__(self, func):
            self.func = func

        def __call__(self, *args):
            return self.func(*args)
    dll = SimpleNamespace(RuiCRun=Api(None), RuiCPost=Api(post), RuiCSaveAs=Api(save), status=0)
    monkeypatch.setattr(native.ctypes, 'WINFUNCTYPE', native.ctypes.CFUNCTYPE, raising=False)
    host = native.NativeWindow(dll, SimpleNamespace(_handle=1))
    host.handle = 137
    return host, outbound, dialog


def test_native_bridge_calls_only_desktop_methods(monkeypatch):
    host, reply, _ = fake_window(monkeypatch)
    calls = []
    def save(key):
        calls.append((key, threading.current_thread().name))
        return {'ok': True}
    host.bridge = SimpleNamespace(save_file=save, open_downloads=lambda: {'ok': True})
    for payload in ('junk', 'null', '[]', '{}', '{"op":"smoke","value":{}}',
                    '{"id":false,"op":"downloads"}', '{"id":0,"op":"save","value":"key"}'):
        host._message(payload)
    assert not calls and not reply and not host.finished.is_set()
    for i, (op, value) in enumerate([('other', 0), ('dark', '1'), ('downloads', 'outside'),
                                     ('save', ''), ('save', []), ('save', 'a'*257)], start=1):
        host._message(json.dumps({'id': i, 'op': op, 'value': value}))
        assert reply[-1][1]['error'] and reply[-1][1]['id'] == i
    assert host.worker is None
    host._message('{"id":7,"op":"dark","value":true}')
    assert reply[-2] == (native._DARK, "1") and reply[-1][1]['result']
    host._message('{"id":8,"op":"save","value":"only-task-id"}')
    host._message('{"id":9,"op":"downloads"}')
    host.worker.shutdown(wait=True)
    assert calls == [('only-task-id', 'desktop-action_0')]
    assert [r[1]['id'] for r in reply[-2:]] == [8, 9]
    assert all(r[1]['result']['ok'] for r in reply[-2:])


def test_native_dialog_handles_cancel_and_error(monkeypatch, tmp_path):
    host, _, dialog = fake_window(monkeypatch)
    assert host._save_dialog(tmp_path, '视频.mp4') == '另存为.mp4'
    assert dialog == [(str(tmp_path), '视频.mp4')]
    host.dll.status = 1223
    assert host._save_dialog(tmp_path, 'file') is None
    host.dll.status = 4
    with pytest.raises(OSError):
        host._save_dialog(tmp_path, 'file')


@pytest.mark.parametrize('action', ['cancel', 'save', 'same', 'modified'])
def test_native_export_uses_verified_task_file(action, tmp_path, monkeypatch):
    src, dst = tmp_path / '作品.mp4', tmp_path / '备份.mp4'
    src.write_bytes(b'original')
    dst.write_bytes(b'existing')
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    task = SimpleNamespace(file_sha256=digest)
    def resolve(key):
        assert key == 'abc'
        return src
    monkeypatch.setitem(sys.modules, 'backend.main', SimpleNamespace(
        tm={'abc': task}, resolve_task_file=resolve))
    bridge = desktop.DesktopBridge(tmp_path)
    def dialog(directory, name):
        assert directory == tmp_path / 'downloads' and name == src.name
        if action == 'modified':
            src.write_bytes(b'modified')
        return {'cancel': None, 'same': src}.get(action, dst)
    bridge._native_dialog = dialog
    value = bridge.save_file('abc')
    assert value['ok'] == (action in ('save', 'same'))
    assert bool(value.get('cancelled')) == (action == 'cancel')
    assert dst.read_bytes() == (b'original' if action == 'save' else b'existing')
    assert not list(tmp_path.glob('.ruic-*'))


def test_web_link_boundaries(monkeypatch):
    calls = []
    monkeypatch.setattr(os, 'startfile', calls.append, raising=False)
    for url in ('file:///not-an-app-link', 'https://', 'x:test', '//elsewhere', 'http://user@host',
                'https://[bad', 'https://host\nsecond', 'https://host"arg', r'https://host\x',
                'https://host/' + 'a'*8200, 'https://example.com/作品', 'http://example.test/'):
        native._open_url(url)
    assert calls == ['https://example.com/作品', 'http://example.test/']


def test_compatibility_host_available_if_adapter_missing(tmp_path):
    assert native.load_host(tmp_path) is None
    script = native._script('http://127.0.0.1:8000/', {'downloads': "x'\\路径"}, False)
    assert 'location.href !== "http://127.0.0.1:8000/"' in script
    assert 'window !== window.top' in script
    assert 'desktopReady' not in script
    assert 'desktopReady' in native._script('http://127.0.0.1:8000/', {}, True)


def test_check_close_keeps_original_active_and_live_guards(monkeypatch):
    active = []
    jobs = {}
    server = SimpleNamespace(site=SimpleNamespace(api=object()))
    session = SimpleNamespace(errors=[], server=server)
    status = lambda: desktop.DesktopSession.busy(session)
    live = SimpleNamespace(busy=lambda: False)
    monkeypatch.setitem(sys.modules, 'backend.main', SimpleNamespace(
        tm=SimpleNamespace(list_tasks=lambda: active), scanner=SimpleNamespace(jobs=jobs), live_rooms=live))
    assert status() == 0
    active.append(SimpleNamespace(status='paused'))
    assert status() == 0
    jobs['a'] = SimpleNamespace(status='cancelling')
    assert status() == 1
    jobs.clear()
    active.append(SimpleNamespace(status='downloading'))
    assert status() == 1
    live.busy = lambda: True
    assert status() == 2
    server.site.api = None
    assert status() == 0


@pytest.mark.parametrize('temp', [None, 'unavailable', 'available'])
def test_fresh_profile_never_adopts_an_existing_directory(tmp_path, monkeypatch, temp):
    cache = graphics_cache.GraphicsCache(tmp_path / 'data')
    cache.profile.mkdir(parents=True)
    entry = cache.profile / 'marker'
    entry.write_text('existing')
    def location(_):
        if temp == 'unavailable':
            raise OSError()
        return tmp_path if temp else None
    monkeypatch.setattr(graphics_cache, '_session_temp', location)
    assert not cache.start_session(fresh=True)
    assert cache.profile.is_dir() and cache.profile.name.startswith('RuiC-WebView-')
    assert cache.profile.parent == (tmp_path if temp == 'available' else tmp_path / 'data')
    cache.finish_cleanup()
    assert not cache.profile.exists() and entry.read_text() == 'existing'
