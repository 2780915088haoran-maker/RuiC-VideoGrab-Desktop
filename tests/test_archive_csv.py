import csv

import pytest

from backend.archive_csv import CSV_VERSION, VERSION_FIELD, decode_cell, encode_cell
from backend.history import load_rows
from backend.library import MediaLibrary


@pytest.mark.parametrize('text', ['@朋友 这是字幕', "'@朋友 这是原文", "''双引号原文", '普通作品', '7600111125330000123'])
def test_archive_text_round_trips_with_current_csv_version(text):
    assert decode_cell(encode_cell(text), CSV_VERSION) == text


def test_archive_index_preserves_title_and_author_when_reading_downloads_only(tmp_path):
    library = MediaLibrary(tmp_path/'downloads', tmp_path/'data')
    title, author = "'@保留原文", "'@作者名"
    key = '7600111125330000123'
    url = 'https://www.douyin.com/video/' + key
    folder = library.root/'作者（抖音）'
    folder.mkdir(parents=True)
    file = folder/'视频.mp4'
    file.write_bytes(b'downloaded')
    library.write_indexes([dict(status='done', title=title, author=author, platform='douyin',
                                file=str(file), relative_file=file.relative_to(library.root).as_posix(),
                                media_id=key, url=url)])
    with (folder/'作品清单.csv').open(encoding='utf-8-sig', newline='') as stream:
        record, = csv.DictReader(stream)
    assert record['作品标题'] == "'" + title and record['博主'] == "'" + author
    assert record[VERSION_FIELD] == CSV_VERSION
    (restored,), _ = load_rows(tmp_path/'data/history.json', library.root)
    assert (restored['title'], restored['author'], restored['media_id']) == (title, author, key)


def test_legacy_archive_uses_original_names_to_preserve_literal_quotes(tmp_path):
    root = tmp_path/'downloads'
    title, author = '@老标题', '@老作者'
    for index, quoted in enumerate((False, True)):
        quote = "'" if quoted else ''
        folder = root/(quote+author+'（抖音）')
        folder.mkdir(parents=True)
        media_id = str(7600111125330000123 + index)
        name = f'2026-09-01_{quote}{title}_[{media_id}].mp4'
        (folder/name).write_bytes(b'old file')
        with (folder/'作品清单.csv').open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(['作品标题','博主','文件名','原链接','作品ID'])
            # The old format wrote exactly the same cell for these two titles.
            writer.writerow(["'"+title,"'"+author,name,'https://www.douyin.com/video/'+media_id,"'"+media_id])
    rows, _ = load_rows(tmp_path/'history.json', root)
    assert {(row['title'], row['author']) for row in rows} == {(title, author), ("'"+title, "'"+author)}
