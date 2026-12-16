"""接口层：列表推送里能看到任务消失，默认不动下载好的文件，非本机来源被拒绝。"""
import importlib
import sys

import pytest
from fastapi.testclient import TestClient
from backend.tasks import Task


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEOGRAB_HOME', str(tmp_path / 'home'))
    sys.modules.pop('backend.main', None)
    main = importlib.import_module('backend.main')
    assert main.DATA.is_relative_to(tmp_path) and main.DOWNLOADS.is_relative_to(tmp_path)   # 绝不能是真实数据目录
    trash = tmp_path / 'recycle'
    trash.mkdir()
    main.task_removal._recycle = lambda p: p.rename(trash / p.name)

    def add(tid, status='paused', filename=None):
        t = Task(tid, 'https://example.org/' + tid, 'douyin', author='作者', author_id='a', status=status, media_id=tid, title=tid)
        if filename:
            p = main.DOWNLOADS / filename
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'media')
            t.file, t.relative_file, t.size = str(p), filename, 5
        else:
            p = main.tm._library.work / tid / (tid + '.mp4.part')
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'partial')
        main.tm._tasks[tid] = t
        return t
    return main, add, TestClient(main.app, base_url='http://127.0.0.1'), trash


def test_undo_reports_pending_without_poll_churn_and_accepts_pause(app, monkeypatch):
    main, add, http, _ = app
    tid = 'a1111111'
    add(tid, 'queued')
    monkeypatch.setattr(main.tm, '_ensure_workers', lambda: None)
    with http:
        assert http.post('/api/tasks/removal/hold', json={'ids': [tid]}).json() == {'held': 1}
        before = http.get('/api/tasks').json()
        def locked(*args):
            raise PermissionError('busy')
        with monkeypatch.context() as patch:
            patch.setattr('backend.tasks.write_history', locked)
            assert http.post('/api/tasks/removal/undo', json={'ids': [tid]}).json() == {'resumed': 0, 'pending': 1}
            update = http.get('/api/tasks', params={'since': before['revision']}).json()
            assert update['changed'][0]['undo_pending'] and update['changed'][0]['status'] == 'paused'
            assert http.get('/api/tasks', params={'since': update['revision']}).status_code == 204
            assert http.post(f'/api/tasks/{tid}/pause', json={}).json()['ok']
            cleared = http.get('/api/tasks', params={'since': update['revision']}).json()
            assert 'undo_pending' not in cleared['changed'][0] and cleared['changed'][0]['status'] == 'paused'
        assert not main.tm._undo_timer and main.tm._queue.empty()


def test_remove_two_paused_and_see_it_in_the_feed(app):
    main, add, http, trash = app
    for tid in ('a1111111', 'a2222222', 'a3333333'):
        add(tid)
    first = http.get('/api/tasks').json()
    ids = ['a1111111', 'a2222222']
    assert http.post('/api/tasks/removal/hold', json={'ids': ids}).json() == {'held': 0}
    assert http.post('/api/tasks/removal/confirm', json={'ids': ids}).json() == {'ok': True, 'removed': 2, 'recycled': 0, 'kept': []}
    feed = http.get('/api/tasks', params={'since': first['revision']}).json()
    assert sorted(feed['removed']) == ids and not list(trash.iterdir())


def test_finished_file_only_moves_when_asked(app):
    main, add, http, trash = app
    add('a1111111', 'done', '作者/1.mp4')
    body = {'ids': ['a1111111']}
    kept = http.post('/api/tasks/removal/confirm', json=body).json()          # 不说明就当“留着”
    assert kept['kept'] == ['a1111111'] and not list(trash.iterdir()) and main.tm.get('a1111111')
    done = http.post('/api/tasks/removal/confirm', json={**body, 'finished': 'recycle'}).json()
    assert done == {'ok': True, 'removed': 1, 'recycled': 1, 'kept': []} and [p.name for p in trash.iterdir()] == ['1.mp4']


def test_pause_and_resume_only_the_chosen_ones(app, monkeypatch):
    main, add, http, _ = app
    monkeypatch.setattr(main.tm, '_enqueue', lambda task: None)               # 不真的开始下载
    for tid in ('a1111111', 'a2222222', 'a3333333'):
        add(tid)
    status = lambda: [main.tm.get(tid).status for tid in ('a1111111', 'a2222222', 'a3333333')]
    assert http.post('/api/tasks/resume-all', json={'ids': ['a1111111', 'a2222222']}).json()['count'] == 2
    assert status() == ['queued', 'queued', 'paused']
    assert http.post('/api/tasks/pause-all', json={'ids': ['a1111111']}).json()['count'] == 1
    assert status() == ['paused', 'queued', 'paused']
    assert http.post('/api/tasks/resume-all', json={}).json()['count'] == 2      # 原来的用法不变
    assert http.post('/api/tasks/pause-all').json()['count'] == 3 and status() == ['paused'] * 3


def test_refuses_other_origins_and_bad_input(app):
    main, add, http, _ = app
    add('a1111111')
    body = {'ids': ['a1111111']}
    for step in ('hold', 'undo', 'confirm'):
        assert http.post('/api/tasks/removal/' + step, json=body, headers={'origin': 'https://evil.example'}).status_code == 403
        assert http.post('/api/tasks/removal/' + step, json={'ids': []}).status_code == 422
    assert http.post('/api/tasks/removal/confirm', json={**body, 'finished': 'delete'}).status_code == 422
    assert main.tm.get('a1111111')
    assert http.post('/api/tasks/removal/confirm', json={'ids': ['ffffffff']}).json()['removed'] == 0   # 早就不在了，不算错
