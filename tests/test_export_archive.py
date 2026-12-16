import hashlib
from pathlib import Path

import pytest

from backend.library import MediaLibrary
from desktop import _export_copy


@pytest.mark.parametrize('existing', [False, True])
def test_export_integrity_failure_keeps_destination(tmp_path, existing):
    source = tmp_path / 'source.mp4'
    source.write_bytes(b'changed during export')
    dest = tmp_path / 'export.mp4'
    if existing:
        dest.write_bytes(b'previous file')
    with pytest.raises(OSError, match='内容已改变'):
        _export_copy(source, dest, hashlib.sha256(b'original').hexdigest())
    assert not list(tmp_path.glob('.ruic-*'))
    assert dest.read_bytes() == b'previous file' if existing else not dest.exists()


def test_export_failure_at_replace_can_retry(tmp_path, monkeypatch):
    import os
    source = tmp_path / 'source.mp4'
    dest = tmp_path / 'export.mp4'
    source.write_bytes(b'new file')
    dest.write_bytes(b'previous file')
    checksum = hashlib.sha256(source.read_bytes()).hexdigest()
    def occupied(staged, target):
        assert Path(staged).parent == dest.parent and Path(target) == dest
        raise PermissionError('目标正被使用')
    with monkeypatch.context() as m:
        m.setattr(os, 'replace', occupied)
        with pytest.raises(PermissionError):
            _export_copy(source, dest, checksum)
    assert dest.read_bytes() == b'previous file'
    assert not list(tmp_path.glob('.ruic-*'))
    _export_copy(source, dest, checksum)
    assert dest.read_bytes() == source.read_bytes()


def test_archive_repeated_collisions_keep_every_original(tmp_path):
    library = MediaLibrary(tmp_path/'downloads', tmp_path/'data')
    meta = dict(platform='douyin', author='同名', author_id='user-2')
    base = '同名（抖音）'
    suffix = hashlib.sha256(b'douyin:user-2').hexdigest()[:8]
    occupied = [base, f'{base}_{suffix}', f'{base}_{suffix}_2']
    for name in occupied:
        path = library.root/name
        path.mkdir(parents=True)
        (path/'作品清单.csv').write_bytes(b'my existing index')
    new = library.author_folder(meta)
    assert new.name not in occupied
    assert MediaLibrary(library.root, library.data).author_folder(meta) == new
    assert all((library.root/name/'作品清单.csv').read_bytes() == b'my existing index' for name in occupied)
