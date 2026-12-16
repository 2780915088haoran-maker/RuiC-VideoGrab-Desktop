import csv
import hashlib
import json
from pathlib import Path

import pytest

from backend.history import load_rows
from backend.tasks import Task, TaskManager


def test_both_missing_snapshots_recover_existing_indexed_files(tmp_path):
    downloads = tmp_path/'downloads'
    folder = downloads/'作者（抖音）'
    folder.mkdir(parents=True)
    (folder/'甲.mp4').write_bytes(b'stored')
    media_id = '7600111125330000411'
    with (folder/'作品清单.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['文件名','作品标题','原链接','作品ID','博主','博主ID','博主备用ID'])
        for name in ('甲.mp4', '已移走.mp4'):
            writer.writerow([name,'甲','https://www.douyin.com/video/'+media_id,"'"+media_id,'作者','123','sec-id'])
    history = tmp_path/'history.json'
    rows, notice = load_rows(history, downloads)
    assert len(rows) == 1 and '1' in notice
    assert (rows[0]['author_id'], rows[0]['author_sec_uid'], rows[0]['media_id']) == ('123','sec-id',media_id)
    assert Path(rows[0]['file']).samefile(folder/'甲.mp4')
    history.write_text(json.dumps({'tasks':[]}), encoding='utf-8')
    assert load_rows(history, downloads) == ([], '')


@pytest.mark.parametrize('mode', ['original', 'substitute', 'broken-container'])
def test_only_original_valid_content_can_end_a_retry_locally(tmp_path, mode):
    root = tmp_path/'downloads'
    folder = root/'作者'
    folder.mkdir(parents=True)
    path = folder/'file.mp4'
    good = b'\x00\x00\x00\x0cmoovabcd\x00\x00\x00\x0cmdat1234'
    saved = b'x'*len(good) if mode == 'broken-container' else good
    path.write_bytes(good[:-1]+b'X' if mode == 'substitute' else saved)
    task = Task('a1b2c3d4', 'https://example.org/clip.mp4', 'other', file=str(path),
                relative_file=path.relative_to(root).as_posix(), size=len(saved),
                file_sha256=hashlib.sha256(saved).hexdigest())
    tm = TaskManager(lambda _: None, dest_root=root, data_dir=tmp_path/'data')
    assert (tm._verify_returned_file(task) is not None) == (mode == 'original')


def test_cancelled_task_reuses_checkpoint_and_keeps_gallery_requirement(tmp_path, monkeypatch):
    tm = TaskManager(lambda _: None, dest_root=tmp_path/'downloads', data_dir=tmp_path/'data')
    monkeypatch.setattr(tm, '_enqueue', lambda _: None)
    url = 'https://www.douyin.com/note/7600111125330000430'
    task = tm.submit([url], {url:{'kind':'images','image_count':20}})[0]
    assert tm.cancel(task.id)
    retried = tm.submit([url], {url:{'kind':'images','image_count':1}})[0]
    assert retried is task and retried.expected_images == 20
    assert len(tm.list_tasks()) == 1
