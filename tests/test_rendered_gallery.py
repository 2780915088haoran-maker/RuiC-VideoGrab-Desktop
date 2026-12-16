import json

import pytest

from backend.rendered_gallery import gallery_from_packets
from backend.scanner import ScanJob, aweme_to_item


ID = '7600111125330000123'
URL = 'https://www.douyin.com/note/'+ID


def packet(detail, *, key='detail'):
    fields = [None, {'aweme':{key:detail}}]
    line = '1a:'+json.dumps(fields)
    return 'self.__pace_f.push('+json.dumps([1,line])+');'


def detail(permission):
    return {'awemeId':ID, 'desc':'图文作品', 'createTime':1770000000,
            'authorInfo':{'uid':'1122','secUid':'fixture','nickname':'博主'},
            'download':{'allowDownload':permission},
            'images':[{'urlList':['https://example.org/display.png'],
                       'downloadUrlList':['https://example.org/original.png']}],
            'video':{'playAddr':[{'src':'https://example.org/score.m4a'}]}}


def test_permitted_originals_and_audio():
    out=gallery_from_packets([packet(detail(True))], ID)
    assert out['images']==[{'url_list':['https://example.org/original.png']}]
    assert out['video']['play_addr']['url_list']==['https://example.org/score.m4a']
    assert out['author']['sec_uid']=='fixture'


def test_restricted_note_exposes_only_metadata():
    work=gallery_from_packets([packet(detail(False))], ID)
    assert 'images' not in work and 'video' not in work
    preview=aweme_to_item(work, URL)
    assert preview['availability']=='restricted' and preview['image_count']==1 and preview['title']=='图文作品'
    job=ScanJob('test')
    job.add({'id':ID,'platform':'douyin','url':URL,'kind':'video','title':ID}, 2)
    job.add(preview,2)
    assert job.snapshot()['items'][0]['availability']=='restricted' and job.snapshot()['count']==1


@pytest.mark.parametrize('change',[{'download':{}},{'awemeId':'7600111125330000999'},
                                  {'isPrivate':True},{'isFriendLimit':True},{'pcNeedLogin':True},
                                  {'images':[{'urlList':['https://example.org/display.png']}]},
                                  {'images':[]}])
def test_incomplete_gated_or_other_works_are_ignored(change):
    assert gallery_from_packets([packet({**detail(True),**change})], ID) is None


def test_recommendations_and_invalid_script_are_ignored():
    assert gallery_from_packets([packet(detail(True),key='recommend'), 'self.__pace_f.push(notJSON);'], ID) is None
