"""Verify the bundled font fast path without changing other file responses."""
import importlib
import sys

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def fonts(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEOGRAB_HOME', str(tmp_path / 'home'))
    sys.modules.pop('backend.main', None)
    main = importlib.import_module('backend.main')
    assert main.DATA.is_relative_to(tmp_path)
    return TestClient(main.app, base_url='http://127.0.0.1'), main


def test_font_cache_is_private_and_scoped(fonts):
    client, main = fonts
    default_chunk = main.FileResponse.chunk_size
    for name in main.UI_FONT_FILES:
        response = client.get('/fonts/' + name, headers={'Range': 'bytes=0-7'})
        assert response.status_code == 206
        expected = 'private, max-age=3600' if name.endswith('.ttf') else 'no-cache'
        assert response.headers['cache-control'] == expected
    assert main.FileResponse.chunk_size == default_chunk


def test_font_ranges_across_read_boundary_and_at_end(fonts):
    client, main = fonts
    name = 'HarmonyOS_Sans_SC_Regular.ttf'
    path = main.UI_FONTS / name
    length = path.stat().st_size
    boundary = main.FileResponse.chunk_size
    with path.open('rb') as font:
        for value, start, end in [(f'7-{boundary + 24}', 7, boundary + 24), ('-13', length - 13, length - 1)]:
            response = client.get('/fonts/' + name, headers={'Range': 'bytes=' + value})
            assert response.status_code == 206
            assert response.headers['content-range'] == f'bytes {start}-{end}/{length}'
            font.seek(start)
            assert response.content == font.read(end - start + 1)
