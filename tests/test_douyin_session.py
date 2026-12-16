from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.cookie_config import save_config
from backend.douyin_session import douyin_context, save_session


def test_imported_nameless_cookie_keeps_its_value(tmp_path):
    cookie_file = tmp_path / 'cookies.txt'
    save_config(cookie_file, (
        '# Netscape HTTP Cookie File\n'
        '.douyin.com\tTRUE\t/\tTRUE\t\t\topaque\n'
        '.douyin.com\tTRUE\t/\tTRUE\t\tnamed\tvalue\n'
        '.douyin.com\tTRUE\t/\tTRUE\t\tempty\t\n'
    ))
    config = SimpleNamespace(data_dir=tmp_path, cookie_file=str(cookie_file))
    playwright = Mock()
    context = playwright.chromium.launch.return_value.new_context.return_value
    context.cookies.return_value = []

    with douyin_context(playwright, config) as opened:
        assert opened is context

    cookies, = context.add_cookies.call_args.args
    assert {cookie['name']: cookie['value'] for cookie in cookies} == {
        '': 'opaque', 'named': 'value', 'empty': '',
    }


def test_failed_cookie_loading_preserves_saved_browser_session(tmp_path):
    config = SimpleNamespace(data_dir=tmp_path, cookie_file=None)
    save_session(config, [{
        'domain': '.douyin.com', 'path': '/', 'name': 'signed_in',
        'value': 'example', 'expires': -1,
    }])
    session = tmp_path / 'douyin-session.json'
    previous = session.read_bytes()
    playwright = Mock()
    browser = playwright.chromium.launch.return_value
    context = browser.new_context.return_value
    context.add_cookies.side_effect = RuntimeError('cookies rejected')
    context.cookies.return_value = []

    with pytest.raises(RuntimeError, match='cookies rejected'):
        with douyin_context(playwright, config):
            pytest.fail('browser context should fail before navigation')

    assert session.read_bytes() == previous
    context.close.assert_called_once()
    browser.close.assert_called_once()
