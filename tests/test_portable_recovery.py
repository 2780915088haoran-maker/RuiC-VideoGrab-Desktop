import csv
import hashlib
from pathlib import Path
import zipfile

import pytest

from backend.archive_csv import GALLERY_COUNT_FIELD
from backend.history import HistoryBusyError, load_rows
from backend.library import MediaLibrary, gallery_originals
from backend.tasks import TaskManager


ID = '7600111125330000910'
URL = 'https://www.douyin.com/note/' + ID


def write_gallery(path, count):
    with zipfile.ZipFile(path, 'w') as archive:
        for n in range(1, count + 1):
            archive.writestr(f'{n:03}.png', f'Archive test picture {n}'.encode())


def test_locked_index_delays_recovery_of_damaged_history(tmp_path, monkeypatch):
    downloads = tmp_path/'downloads'
    folder = downloads/'测试博主'
    folder.mkdir(parents=True)
    media = folder/'图集.zip'
    write_gallery(media, 1)
    index = (folder/'作品清单.csv').resolve()
    with index.open('w',encoding='utf-8-sig',newline='') as stream:
        csv.writer(stream).writerows([['文件名','原链接','作品ID'],[media.name,URL,ID]])
    history = tmp_path/'history.json'
    damaged = b'{"tasks":["unfinished'
    history.write_bytes(damaged)
    open_path = Path.open

    def held(path, *args, **kwargs):
        if path==index:
            raise PermissionError('index open in another program')
        return open_path(path,*args,**kwargs)

    with monkeypatch.context() as lock:
        lock.setattr(Path, 'open', held)
        for _ in range(2):
            with pytest.raises(HistoryBusyError, match='博主清单'):
                load_rows(history,downloads)
        assert history.read_bytes()==damaged and not list(tmp_path.glob('history.damaged-*.json'))

    for _ in range(2):
        rows, notice = load_rows(history,downloads)
        assert len(rows)==1 and rows[0]['media_id']==ID and '原历史文件已保留' in notice
    original, = tmp_path.glob('history.damaged-*.json')
    assert original.read_bytes()==history.read_bytes()==damaged


def test_restore_from_index_detects_short_gallery_and_keeps_count(tmp_path):
    downloads = tmp_path/'downloads'
    library = MediaLibrary(downloads, tmp_path/'data')
    folder = library.author_folder({'platform':'douyin','author':'示例博主','author_id':'account-1'})
    path = folder/'图集.zip'
    write_gallery(path, 3)
    record = {'status':'done','platform':'douyin','title':'测试图集','file':str(path),
              'relative_file':path.relative_to(downloads).as_posix(),'url':URL,'media_id':ID,
              'expected_images':3,'wants_gallery':True}
    library.write_indexes([record])
    with (folder/'作品清单.csv').open(encoding='utf-8-sig', newline='') as stream:
        assert next(csv.DictReader(stream))[GALLERY_COUNT_FIELD]=='3'
    write_gallery(path, 2)
    original_bytes = path.read_bytes()
    manager = TaskManager(lambda _:None,dest_root=downloads,
                          data_dir=tmp_path/'data',persist_path=tmp_path/'data/history.json')
    task, = manager.list_tasks()
    assert task.status=='error' and task.error_kind=='incomplete_gallery'
    assert task.expected_images==3 and '仅有 2 张' in task.error
    assert path.read_bytes()==original_bytes
    rows, _ = load_rows(tmp_path/'no-history.json', downloads)
    assert len(rows)==1 and rows[0]['expected_images']==3


def test_legacy_index_without_total_still_validates_zip_payload(tmp_path):
    downloads = tmp_path/'downloads'
    folder = downloads/'作者（抖音）'
    folder.mkdir(parents=True)
    path = folder/'图集.zip'
    write_gallery(path, 2)
    raw = path.read_bytes()
    path.write_bytes(raw.replace(b'Archive test picture 1',b'Archive test picture X',1))
    assert gallery_originals(path)==2 and gallery_originals(path,verify_contents=True)==0
    with (folder/'作品清单.csv').open('w',encoding='utf-8-sig',newline='') as f:
        csv.writer(f).writerows([['文件名','原链接','作品ID'],[path.name,URL,ID]])
    manager = TaskManager(lambda _:None,dest_root=downloads,
                          data_dir=tmp_path/'data',persist_path=tmp_path/'data/history.json')
    task, = manager.list_tasks()
    assert task.wants_gallery and task.expected_images==0
    assert task.status=='error' and task.error_kind=='incomplete_gallery'
    assert Path(task.file).samefile(path)


def test_existing_invalid_zip_from_older_history_gets_rechecked(tmp_path):
    downloads = tmp_path/'downloads'
    folder = downloads/'博主'
    folder.mkdir(parents=True)
    path = folder/'图集.zip'
    broken = b'Old incomplete gallery'
    path.write_bytes(broken)
    row = dict(id='12345189',url=URL,platform='douyin',status='done',file=str(path),
               relative_file=path.relative_to(downloads).as_posix(),size=len(broken),
               file_sha256=hashlib.sha256(broken).hexdigest())
    manager = TaskManager(lambda _:None,dest_root=downloads,
                          data_dir=tmp_path/'data',persist_path=tmp_path/'data/history.json')
    manager._load_history(([row], ''))
    task, = manager.list_tasks()
    assert task.status=='error' and task.error_kind=='incomplete_gallery' and task.wants_gallery


@pytest.mark.parametrize(('platform','url'), [
    ('douyin','https://www.douyin.com/video/'+ID),
    ('youtube','https://www.youtube.com/watch?v=abcdefghijk'),
])
def test_downloads_only_restores_known_author_with_single_id(tmp_path,platform,url):
    media = tmp_path/'downloads'
    folder = media/'原账号文件夹'
    folder.mkdir(parents=True)
    path = folder/'video.webm'
    path.write_bytes(b'local media')
    with (folder/'作品清单.csv').open('w',encoding='utf-8-sig',newline='') as f:
        csv.writer(f).writerows([['作品标题','博主','博主ID','文件名','原链接'],
                                ['旧作','同一名称','known-account',path.name,url]])
    manager = TaskManager(lambda _:None,dest_root=media,
                          data_dir=tmp_path/'data',persist_path=tmp_path/'data/history.json')
    assert len(manager.list_tasks())==1
    same = {'platform':platform,'author':'同一名称','author_id':'known-account'}
    if platform=='douyin':
        same['author_sec_uid']='additional-account-id'
    assert manager._library.author_folder(same)==folder
    different = {'platform':platform,'author':'同一名称','author_id':'another-account'}
    assert manager._library.author_folder(different)!=folder
