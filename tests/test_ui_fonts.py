"""界面字体：字体文件保持原样、只按名单读出、样式和“关于”里都接上了。"""
import hashlib
import importlib
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
FONTS = {
    "HarmonyOS_Sans_SC_Regular.ttf": "297b088424be212207df2ce8b98e335468b782aa6b96832af0b8b773d711e2b1",
    "HarmonyOS_Sans_SC_Medium.ttf": "6ed1553edccddc48eb27ff25d134a4a715cf54211238d4840b3038576cba1944",
    "HarmonyOS_Sans_SC_Bold.ttf": "43a424b85e47fb53a17b3b32026a71801f86f8e022ca6798d186b47d39fa5f01",
    "LICENSE.txt": "b2ffec0e6269ee41c3b5fc0345ab37600b46d66ebea6c9c58ff37f517bdfa164"
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEOGRAB_HOME', str(tmp_path / 'home'))
    sys.modules.pop('backend.main', None)
    main = importlib.import_module('backend.main')
    assert main.DATA.is_relative_to(tmp_path)                 # 绝不能是真实数据目录
    return TestClient(main.app, base_url='http://127.0.0.1')


def test_font_files_are_unmodified():
    # 许可只允许随软件分发“未修改”的字体，所以不能子集化、不能转 woff2
    for name, digest in FONTS.items():
        assert hashlib.sha256((ROOT / 'frontend/fonts/HarmonyOS_Sans_SC' / name).read_bytes()).hexdigest() == digest, name


def test_fonts_are_served(client):
    for name, digest in FONTS.items():
        r = client.get('/fonts/' + name)
        assert r.status_code == 200, name
        assert hashlib.sha256(r.content).hexdigest() == digest
        assert r.headers['content-type'].startswith('text/plain' if name.endswith('.txt') else 'font/ttf')


@pytest.mark.parametrize('name', ['main.py', '..%2Fbackend%2Fmain.py', '..%2F..%2Fdesktop.py', 'HarmonyOS_Sans_SC_Light.ttf', 'harmonyos_sans_sc_regular.ttf'])
def test_only_listed_files(client, name):
    assert client.get('/fonts/' + name).status_code == 404


def test_styles_use_one_font():
    css = (ROOT / 'frontend/workspace.css').read_text(encoding='utf-8')
    html = (ROOT / 'frontend/index.html').read_text(encoding='utf-8')
    for name in list(FONTS)[:3]:
        assert 'url("/fonts/%s")' % name in css and 'href="/fonts/%s"' % name in html
    assert css.count('var(--font-ui)') >= 6
    assert 'Segoe UI Variable' not in css                    # 标题不再单独指定别的字体
    assert '<span class="setting-label">界面字体</span><span class="setting-value">HarmonyOS Sans</span>' in html


def test_type_details():
    css = (ROOT / 'frontend/workspace.css').read_text(encoding='utf-8')
    assert 'letter-spacing:.02em;' in css and 'letter-spacing:inherit;' in css   # 正文字距，控件跟着
    assert '.task-meta { font-size:.8125rem;' in css                               # 行的说明 13 号
    assert '#appShell .archive-group .task-meta { color:var(--archive-secondary); margin-top:0; font-size:13px; }' in css
    assert '.setting-label { flex:1; min-width:0; font-weight:400; }' in css        # 设置项常规
