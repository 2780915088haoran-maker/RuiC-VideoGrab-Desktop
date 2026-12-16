"""展开博主卡片用的只读接口：读出保存过的主页清单，不联网、不改任何东西。"""
import importlib
import sys
import time

import pytest
from fastapi.testclient import TestClient
from backend.selection_preview import save_preview
from backend.tasks import Task


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEOGRAB_HOME', str(tmp_path / 'home'))
    sys.modules.pop('backend.main', None)
    main = importlib.import_module('backend.main')
    assert main.DATA.is_relative_to(tmp_path) and main.DOWNLOADS.is_relative_to(tmp_path)   # 绝不能是真实数据目录
    return main, TestClient(main.app, base_url='http://127.0.0.1')


def profile(main, tid='a1111111', works=3):
    home = 'https://www.douyin.com/user/MS4wLjABAAAAtest'
    task = Task(tid, home, 'douyin', author='作者', author_id='a', status='awaiting_selection', source_kind='profile', source_url=home)
    main.tm._tasks[tid] = task
    items = [dict(id=str(7300000000000000000 + i), platform='douyin', url='https://www.douyin.com/video/%d' % (7300000000000000000 + i), source=home,
                  title='作品 %d' % i, author='作者', thumbnail='https://example.org/%d.jpg' % i, timestamp=time.time()) for i in range(works)]
    assert save_preview(main.DATA, task, dict(status='done', sources=[dict(url=home, input_url=home, kind='profile', complete=True, platform='douyin', author='作者')],
                                              items=items, complete=True, truncated=False, created_at=time.time()))
    return items


def test_lists_saved_works_without_starting_a_scan(app):
    main, http = app
    items = profile(main)
    result = http.get('/api/creator-previews/a1111111')
    assert result.status_code == 200 and [i['id'] for i in result.json()['items']] == [i['id'] for i in items]
    assert result.json()['items'][0]['title'] == '作品 0' and result.json()['items'][0]['thumbnail'].startswith('https://')
    assert not main.scanner.jobs and main.tm.get('a1111111').status == 'awaiting_selection'


def test_nothing_saved_yet_is_an_empty_list(app):
    main, http = app
    main.tm._tasks['b1111111'] = Task('b1111111', 'https://www.douyin.com/user/x', 'douyin', status='awaiting_selection', source_kind='profile')
    assert http.get('/api/creator-previews/b1111111').json() == {'items': []}


def test_unknown_or_ordinary_tasks_are_refused(app):
    main, http = app
    main.tm._tasks['c1111111'] = Task('c1111111', 'https://www.douyin.com/video/1', 'douyin', status='paused')
    assert http.get('/api/creator-previews/c1111111').status_code == 404
    assert http.get('/api/creator-previews/ffffffff').status_code == 404
    assert http.get('/api/creator-previews').status_code == 200                    # 原来的接口不受影响
