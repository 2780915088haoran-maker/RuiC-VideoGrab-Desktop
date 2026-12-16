import base64
import os
import time
from threading import Event
from unittest.mock import patch

import httpx
import pytest

from backend import avatars
from backend.engine import EngineConfig
from backend.preferences import UiPreferences
from backend.scanner import Scanner, ScanJob, aweme_to_item, entry_cover
from backend.tasks import Task, TaskManager

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0AAAAABJRU5ErkJggg==')
DY = 'https://p3-pc.douyinpic.com/avatar/original'
YT = 'https://yt3.ggpht.com/channel'
SOURCE = 'https://www.douyin.com/user/first'
PUBLIC = '/api/avatars/douyin-7'


def test_feed_tracks_live_progress_removal_order_history_and_two_windows():
    queue = TaskManager(None)
    a = Task('a','x','other',created_at='2026-01-01')
    b = Task('b','y','other',created_at='2026-01-02')
    queue._tasks = {'a':a,'b':b}
    first = queue.task_updates()
    assert [t['id'] for t in first['tasks']] == ['b','a']
    v1 = first['revision']
    assert queue.task_updates(v1) is None
    b.progress = 40
    patch1 = queue.task_updates(v1)
    assert [r['progress'] for r in patch1['changed']] == [40] and 'order' not in patch1
    assert queue.task_updates(v1) == patch1 and first['tasks'][0]['progress'] != 40
    del queue._tasks['a']
    next_patch = queue.task_updates(patch1['revision'])
    assert next_patch['removed']==['a'] and next_patch['order']==['b']
    assert len(queue.task_updates(v1)['tasks'])==1
    queue.history_notice='locked';queue.history_pending=True
    locked=queue.task_updates(next_patch['revision'])
    assert locked['history_pending'] and locked['history_notice']=='locked' and not locked['changed']
    assert 'tasks' in queue.task_updates('other-process')


@pytest.mark.asyncio
async def test_douyin_local_cache_dedup_ttl_and_reopened_job(tmp_path, monkeypatch):
    cache=avatars.AvatarCache(tmp_path)
    started, release=Event(), Event()
    calls=[]
    def download(platform,url):
        calls.append(url);started.set();release.wait(2)
        return PNG
    monkeypatch.setattr(avatars,'fetch_image',download)
    data={'aweme_id':'7100000000000000001','author':{'uid':'7','nickname':'小甲','avatar_medium':{'url_list':[DY]}}}
    item=aweme_to_item(data,SOURCE,cache)
    assert started.wait(1) and item['author_avatar']==PUBLIC
    data['author']['avatar_thumb']={'url_list':[DY+'2']}
    assert aweme_to_item(data,SOURCE,cache)['author_avatar']==PUBLIC
    release.set()
    assert (await cache.read('douyin-7'))[:2]==(PNG,'image/png') and len(calls)==1
    warm=avatars.AvatarCache(tmp_path)
    warm.remember('douyin','7','小甲',DY)
    assert (await warm.read('douyin-7'))[0]==PNG and len(calls)==1
    old=time.time()-avatars.WEEK-60
    os.utime(cache.folder/'douyin-7',(old,old))
    stale=avatars.AvatarCache(tmp_path)
    stale.remember('douyin','7','小甲',DY+'2')
    if f:=stale.pending.get('douyin-7'): f.result(3)
    assert len(calls)==2 and (await stale.read('douyin-7'))[2]>0
    assert await cache.read('../history.json') is None
    assert not cache.remember('douyin','7','小甲','https://unrelated.invalid/avatar')
    row={'id':item['id'],'platform':'douyin','title':item['id']}
    job=ScanJob('restored',items=[row])
    job.add(item,1)
    assert len(job.items)==1 and row['author_avatar']==PUBLIC and not job.truncated
    job.add({**row,'platform':'youtube'},1)
    assert job.truncated
    for instance in (cache,warm,stale):instance.close()


@pytest.mark.asyncio
async def test_avatar_http_failure_pins_and_download_metadata(tmp_path,monkeypatch):
    from backend import main
    cache=avatars.AvatarCache(tmp_path)
    monkeypatch.setattr(main.scanner,'avatars',cache)
    monkeypatch.setattr(avatars,'fetch_image',lambda *_:None)
    url=cache.remember('douyin','7','小甲',DY)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='http://test') as client:
        for path in (url,'/api/avatars/unknown'):
            result=await client.get(path);assert result.status_code==204 and not result.content
        cache.folder.mkdir(exist_ok=True);(cache.folder/'douyin-7').write_bytes(PNG)
        result=await client.get(url);assert result.content==PNG and result.headers['content-type']=='image/png'
        monkeypatch.setattr(main,'preferences',UiPreferences(tmp_path/'ui.json'))
        pins=[{'key':'douyin:7','name':'小甲','platform':'douyin','author_avatar':url}]
        r=await client.post('/api/preferences',json={'pinned_creators':pins})
        assert r.status_code==200 and (await client.get('/api/preferences')).json()['pinned_creators']==pins
    queue=TaskManager(None,persist_path=str(tmp_path/'history.json'))
    monkeypatch.setattr(queue,'_ensure_workers',lambda:None)
    video='https://www.douyin.com/video/7100000000000000001'
    task=queue.submit([video],{video:{'author_avatar':url}})[0]
    assert task.author_avatar==url and TaskManager(None,persist_path=str(tmp_path/'history.json')).get(task.id).author_avatar==url
    cache.close()


def test_youtube_channels_and_mixed_playlists_do_not_share_owner_portraits(tmp_path,monkeypatch):
    scanner=Scanner(EngineConfig(data_dir=str(tmp_path)))
    monkeypatch.setattr(avatars,'fetch_image',lambda *_: PNG)
    url='https://www.youtube.com/@sample'
    base={'_type':'playlist','channel_id':'UCowner','channel':'小甲','thumbnails':[{'id':'avatar_uncropped','url':YT}],
          'entries':[{'id':'item1','channel_id':'UCowner','channel':'小甲',
                      'thumbnails':[{'url':'https://i.ytimg.com/small'},{'url':'https://i.ytimg.com/cover'}]},
                     {'id':'item2','channel_id':'UCother','channel':'小乙'}]}
    with patch('backend.scanner.yt_dlp.YoutubeDL') as ydl:
        extract=ydl.return_value.__enter__.return_value.extract_info;extract.return_value=base
        job=ScanJob('channel',sources=[{}])
        assert scanner._generic(job,url,20)
        extract.assert_called_once_with(url+'/videos',download=False)
        assert job.sources[0]['author_avatar']==job.items[0]['author_avatar']=='/api/avatars/youtube-UCowner'
        assert job.items[0]['thumbnail']=='https://i.ytimg.com/cover'
        assert 'author_avatar' not in job.items[1]
    scanner.avatars.close()


def test_optional_cover_fields_and_unavailable_avatar_worker(tmp_path):
    assert entry_cover({'thumbnail':YT,'thumbnails':[{'url':DY}]})==YT
    assert entry_cover({'thumbnails':[None, {'url':False}, {'url':'file:///x'}]}) is None
    cache=avatars.AvatarCache(tmp_path)
    with patch('backend.avatars.ThreadPoolExecutor') as pool:
        pool.return_value.submit.side_effect=RuntimeError('worker unavailable')
        data={'aweme_id':'7100000000000000001','author':{'uid':'7','nickname':'小甲','avatar_thumb':{'url_list':[DY]}}}
        item=aweme_to_item(data,SOURCE,cache)
        assert item['author']=='小甲' and item['author_avatar']==PUBLIC and not cache.pending
        assert cache.retry_at['douyin-7']>time.time()
        cache.close()
