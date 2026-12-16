import shutil
import sys
from types import SimpleNamespace
from zipfile import ZipFile, ZIP_DEFLATED

import pytest

from backend import graphics_cache
from backend.graphics_cache import GraphicsCache


KEY = 'A' * 32
DB = b'SQLite format 3\0\x10\x00'.ljust(4096, b'\0')
WAL = bytes.fromhex('377f0682 002de218 00001000').ljust(32 + 24 + 4096, b'\0')


def prepare(cache):
    folder = cache.profile / 'EBWebView/GPUPersistentCache/DawnGraphiteCache' / KEY
    folder.mkdir(parents=True)
    (folder / 'cache.db').write_bytes(DB)
    return folder


def test_private_cleanup_roundtrip(tmp_path, monkeypatch):
    cache = GraphicsCache(tmp_path)
    assert not cache.restore()
    root = prepare(cache)
    (root / 'cache.db-wal').write_bytes(WAL)
    (root / 'cache.db-shm').write_bytes(b'session-only')
    (root.parent / 'unknown').mkdir()
    (root.parent / 'unknown/cache.db').write_bytes(DB)
    cookies = cache.profile / 'EBWebView/Default/Network/Cookies'
    cookies.parent.mkdir(parents=True)
    cookies.write_bytes(b'private')
    original = shutil.rmtree
    edge = SimpleNamespace(shutil=shutil, EdgeChrome=SimpleNamespace(clear_user_data=lambda: None))
    monkeypatch.setitem(sys.modules, 'webview.platforms.edgechromium', edge)
    cache.attach()
    try:
        assert shutil.rmtree is original and edge.shutil.copy is shutil.copy
        other = tmp_path / 'other'
        other.mkdir()
        edge.shutil.rmtree(other)
        assert not other.exists() and not cache.path.exists()
        edge.shutil.rmtree(str(cache.profile))
    finally:
        cache.detach()
    assert edge.shutil is shutil and not cache.profile.exists()
    with ZipFile(cache.path) as archive:
        assert archive.namelist() == [f'{KEY}/cache.db', f'{KEY}/cache.db-wal']
    assert cache.restore()
    assert {p: p.read_bytes() for p in cache.profile.rglob('*') if p.is_file()} == {
        root / 'cache.db': DB, root / 'cache.db-wal': WAL}
    (root / 'cache.db').write_bytes(b'in use')
    assert not cache.restore()
    assert (root / 'cache.db').read_bytes() == b'in use'


def test_unknown_backend_keeps_original_cleanup(tmp_path, monkeypatch):
    edge = SimpleNamespace(shutil=shutil)
    monkeypatch.setitem(sys.modules, 'webview.platforms.edgechromium', edge)
    GraphicsCache(tmp_path).attach()
    assert edge.shutil is shutil


@pytest.mark.parametrize('key,name,value', [
    ('..', 'cache.db', DB), ('a' * 32, 'cache.db', DB), (KEY, '../cache.db', DB),
    (KEY, 'cache.db', DB[:-1]), (KEY, 'Cookies', DB), (KEY, 'cache.db', bytes(4096)),
])
def test_invalid_cache_leaves_no_profile(tmp_path, key, name, value):
    cache = GraphicsCache(tmp_path)
    with ZipFile(cache.path, 'w') as archive:
        archive.writestr(f'{key}/{name}', value)
    assert not cache.restore()
    assert list(tmp_path.iterdir()) == [cache.path]


def test_skip_incomplete_and_unexpected_archives(tmp_path, monkeypatch):
    cache = GraphicsCache(tmp_path)
    cache.path.write_bytes(b'truncated')
    assert not cache.restore()
    with ZipFile(cache.path, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr(f'{KEY}/cache.db', DB)
    assert not cache.restore()
    for name, value in [('cache.db-wal', WAL[:-1]), ('History', DB)]:
        with ZipFile(cache.path, 'w') as archive:
            archive.writestr(f'{KEY}/cache.db', DB)
            archive.writestr(f'{KEY}/{name}', value)
        assert not cache.restore() and not cache.profile.exists()
    with ZipFile(cache.path, 'w') as archive:
        archive.writestr(f'{KEY}/cache.db', DB)
    packed = cache.path.read_bytes()
    cache.path.write_bytes(packed.replace(DB, DB[:-1] + b'x'))
    assert not cache.restore() and not cache.profile.exists()
    cache.path.write_bytes(packed)
    monkeypatch.setattr(graphics_cache, '_LIMIT', len(packed) - 1)
    assert not cache.restore() and not cache.profile.exists()


def test_snapshot_failure_never_blocks_private_cleanup(tmp_path, monkeypatch):
    cache = GraphicsCache(tmp_path)
    prepare(cache)
    cache.rmtree(cache.profile)
    first = cache.path.read_bytes()
    assert cache.restore()

    def fail(*args):
        raise PermissionError('locked')

    monkeypatch.setattr(graphics_cache.os, 'replace', fail)
    cache.rmtree(cache.profile)
    assert not cache.profile.exists() and cache.path.read_bytes() == first


def test_no_snapshot_of_linked_files_or_oversized_pairs(tmp_path, monkeypatch):
    cache = GraphicsCache(tmp_path)
    root = prepare(cache)
    outside = tmp_path / 'another-file'
    outside.hardlink_to(root / 'cache.db')
    cache.rmtree(cache.profile)
    assert not cache.path.exists() and outside.read_bytes() == DB
    root = prepare(cache)
    (root / 'cache.db-wal').write_bytes(WAL)
    monkeypatch.setattr(graphics_cache, '_LIMIT', len(WAL) + 100)
    cache.rmtree(cache.profile)
    assert not cache.profile.exists() and not cache.path.exists()


@pytest.mark.parametrize('replace_folder', [False, True])
def test_locked_webview_retry_only_cleans_original_directory(tmp_path, monkeypatch, replace_folder):
    cache = GraphicsCache(tmp_path)
    prepare(cache)
    with monkeypatch.context() as patch:
        def locked(*args, **kwargs):
            raise PermissionError('WebView2 still running')

        patch.setattr(shutil, 'rmtree', locked)
        patch.setattr(cache, '_save', locked)
        cache.rmtree(cache.profile)
    assert cache.profile.exists()
    if replace_folder:
        cache.profile.rename(tmp_path / 'old')
        cache.profile.mkdir()
        (cache.profile / 'keep').write_bytes(b'another session')
    cache.finish_cleanup()
    if replace_folder:
        assert (cache.profile / 'keep').read_bytes() == b'another session'
        assert not cache.path.exists()
    else:
        assert not cache.profile.exists() and cache.restore()
        cache.finish_cleanup()
        assert cache.profile.exists()


def test_temp_session_keeps_only_shaders_in_library(tmp_path, monkeypatch):
    data, local = tmp_path / 'data', tmp_path / 'local'
    data.mkdir()
    local.mkdir()
    monkeypatch.setattr(graphics_cache, '_session_temp', lambda _: local)
    first = GraphicsCache(data)
    assert not first.start_session()
    assert first.profile.parent == local and first.profile.is_dir()
    folder = prepare(first)
    (folder / 'cache.db-wal').write_bytes(WAL)
    (first.profile / 'Cookies').write_bytes(b'private')
    first.rmtree(first.profile)
    first.finish_cleanup()
    assert not list(local.iterdir())
    assert list(data.iterdir()) == [data / 'graphics-cache.zip']

    second = GraphicsCache(data)
    assert second.start_session()
    assert second.profile != first.profile and second.profile.parent == local
    restored = second.profile / folder.relative_to(first.profile)
    assert {f.name: f.read_bytes() for f in second.profile.rglob('*') if f.is_file()} == {
        'cache.db': DB, 'cache.db-wal': WAL}
    assert restored.is_dir()
    # A startup failure before pywebview attaches must also release the session.
    second.finish_cleanup()
    assert not list(local.iterdir())
    assert second.path.is_file()


def test_temp_session_cleanup_preserves_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(graphics_cache, '_session_temp', lambda _: tmp_path)
    cache = GraphicsCache(tmp_path)
    assert not cache.start_session()
    cache.profile.rename(tmp_path / 'previous')
    cache.profile.mkdir()
    marker = cache.profile / 'other'
    marker.write_bytes(b'not ours')
    cache.rmtree(cache.profile)
    cache.finish_cleanup()
    assert marker.read_bytes() == b'not ours'


def test_temp_session_does_not_reuse_interrupted_profile(tmp_path, monkeypatch):
    cache = GraphicsCache(tmp_path)
    monkeypatch.setattr(graphics_cache, '_session_temp', lambda _: tmp_path)
    cache.profile.mkdir()
    keep = cache.profile / 'interrupted'
    keep.write_bytes(b'keep')
    assert not cache.start_session()
    assert cache.profile != keep.parent and not list(cache.profile.iterdir())
    cache.finish_cleanup()
    assert keep.read_bytes() == b'keep'


def test_unwritable_temp_falls_back_to_local_cache(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    data.mkdir()
    cache = GraphicsCache(data)
    prepare(cache)
    cache.rmtree(cache.profile)
    monkeypatch.setattr(graphics_cache, '_session_temp', lambda _: tmp_path / 'missing')
    assert cache.start_session()
    assert cache.profile == data / 'webview'
    assert (cache.profile / 'EBWebView/GPUPersistentCache/DawnGraphiteCache' / KEY / 'cache.db').read_bytes() == DB


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows volumes')
def test_session_temp_accepts_only_local_user_temp_with_space(tmp_path, monkeypatch):
    folder = tmp_path / 'Temp'
    folder.mkdir()
    other = type(folder)('Z:/data' if folder.drive.upper() != 'Z:' else 'Y:/data')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setattr(graphics_cache.tempfile, 'gettempdir', lambda: str(folder))
    monkeypatch.setattr(shutil, 'disk_usage', lambda _: SimpleNamespace(free=1024**3))
    assert graphics_cache._session_temp(other) == folder
    assert graphics_cache._session_temp(tmp_path) is None
    monkeypatch.setattr(shutil, 'disk_usage', lambda _: SimpleNamespace(free=1))
    assert graphics_cache._session_temp(other) is None
    monkeypatch.setattr(shutil, 'disk_usage', lambda _: SimpleNamespace(free=1024**3))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'another-user'))
    assert graphics_cache._session_temp(other) is None
