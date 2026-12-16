from __future__ import annotations

import hashlib
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from backend import font_cache as fc, ui_assets


def test_cache_pins_exactly_the_bundled_typefaces_and_license():
    files = runpy.run_path(str(Path(__file__).with_name('test_ui_fonts.py')))['FONTS']
    assert files == fc._DIGESTS
    assert set(files) == set(ui_assets.UI_FONT_FILES)


@pytest.fixture()
def cached(tmp_path, monkeypatch):
    folder = tmp_path / 'cache'
    monkeypatch.setattr(fc, '_directory', lambda source: folder)
    monkeypatch.setattr(fc.shutil, 'disk_usage', lambda path: SimpleNamespace(free=1024**3))
    return fc.FontCache(ui_assets.UI_FONTS)


def test_second_launch_uses_only_valid_font_bytes(cached, monkeypatch):
    expected = ui_assets.read_bundled_assets(cached)
    assert not cached.folder.exists()
    assert set(cached.pending) == set(fc._DIGESTS) - {'LICENSE.txt'}
    cached.flush()
    assert not cached.pending
    assert {file.name: hashlib.sha256(file.read_bytes()).hexdigest()
            for file in cached.folder.iterdir()} == fc._DIGESTS
    warm = ui_assets.read_bundled_assets(cached)
    assert not cached.pending
    assert set(warm) == set(expected)
    for url, asset in expected.items():
        assert asset.body == warm[url].body and asset.headers == warm[url].headers
    assert cached.read(ui_assets.FRONTEND, 32) is None
    target = cached.folder / ui_assets.UI_FONT_FILES[0]
    with target.open('r+b') as stream:
        stream.write(b'bad data')
    again = ui_assets.read_bundled_assets(cached)
    assert set(cached.pending) == {target.name}
    assert again['/fonts/' + target.name].body == expected['/fonts/' + target.name].body
    cached.flush()
    assert fc._valid(target.name, target.read_bytes())
    # Missing originals cannot be resurrected from cache.
    monkeypatch.setattr(ui_assets, 'UI_FONTS', cached.folder.parent / 'missing')
    assert all(not url.startswith('/fonts/') for url in ui_assets.read_bundled_assets(cached))


@pytest.mark.parametrize('case', ['unavailable', 'space', 'wrong-digest', 'folder-change', 'io'])
def test_optional_cache_cannot_break_the_ui_or_overwrite_other_files(cached, monkeypatch, case):
    name = ui_assets.UI_FONT_FILES[0]
    file = ui_assets.UI_FONTS / name
    body = file.read_bytes()
    cached.remember(file, body if case != 'wrong-digest' else b'changed')
    if case == 'unavailable':
        cached.folder.write_bytes(b'other')
    elif case == 'space':
        monkeypatch.setattr(fc.shutil, 'disk_usage', lambda path: SimpleNamespace(free=1024))
    elif case == 'folder-change':
        monkeypatch.setattr(fc, '_directory', lambda source: None)
    elif case == 'io':
        def locked(src, dst):
            raise PermissionError()
        monkeypatch.setattr(fc.os, 'replace', locked)
    cached.flush()
    assert not (cached.folder / name).exists()
    assert not list(cached.folder.glob('.incoming-*'))
    if case == 'unavailable':
        assert cached.folder.read_bytes() == b'other'
    assert cached.read(file, len(body)) is None
