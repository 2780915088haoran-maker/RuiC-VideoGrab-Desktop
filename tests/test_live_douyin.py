import asyncio
import json

import httpx
import pytest

from backend import live_douyin as dy
from backend.live import LiveRooms, Room
from backend.live_sources import Broadcast, resolve_room

URL = 'https://live.douyin.com/123456'
PROFILE = 'https://www.douyin.com/user/anchor-id'
FLV = 'https://media.example/live.flv?test=1&x=2'
HLS = 'https://media.example/playlist.m3u8'
USER = dict(id_str='99', sec_uid='anchor-id', nickname='测试主播')


def test_first_party_session_scoped_to_live_endpoint(tmp_path):
    base = dict(domain='.douyin.com',path='/',expires=-1,secure=True)
    records = [
        dict(base,name='ttwid',value='example'),
        dict(base,name='bad',value={'oops':1}),
        dict(base,name='clip',value='data',path='/video/'),
        dict(base,name='other',value='data',domain='www.douyin.com'),
        dict(base,name='bad2',value='not;valid'),
        dict(base,name='past',value='data',expires=1),
        dict(base,name='ios',value='data',domain='.iesdouyin.com'),
    ]
    session = tmp_path/'douyin-session.json'
    session.write_text(json.dumps(records),'utf-8')
    assert dy._session_header(tmp_path)=='ttwid=example'
    session.write_text('broken','utf-8')
    assert not dy._session_header(tmp_path)


def frame(s):
    return '<script nonce="test">self.__pace_f.push('+json.dumps([1,s])+')</script>'


def state(rid='123456', status=2, owner=USER):
    info = dict(web_rid=rid,roomId='20',anchor=USER,room=dict(id_str='20',status=status,
                owner=owner,stream_url=dict(flv_pull_url={'HD1':'https://media.example/hd.flv'})),
                web_stream_url=dict(live_core_sdk_data=dict(pull_data=dict(stream_data='$14'))))
    return frame('d:'+json.dumps(['$', '$L12',None,dict(state=dict(roomStore=dict(roomInfo=info)))]))


def page():
    data = dict(data=dict(origin=dict(main=dict(flv=FLV,hls=HLS,sdk_params='{"VCodec":"h264"}'))))
    return state('9999')+frame('14:Taa,')+frame(json.dumps(data))+state()


def test_room_state_ignores_recommendations_and_matches_id():
    assert not dy._page_room(state('9999'),'123456')
    assert not dy._page_room(state(owner=dict(USER,sec_uid='someone-else')),'123456')
    assert not dy._page_room(state(status=0),'123456')
    raw = dy._page_room(page(),'123456')
    assert raw['anchor_name']==USER['nickname']
    assert dy.stream_pair(raw,'OD')==(FLV,HLS)
    assert dy.stream_pair(raw,'HD')==('https://media.example/hd.flv',None)
    assert dy._page_room(state(status=4),'123456')['status']==4


def test_sparse_qualities_are_paired_by_name():
    raw = dict(stream_url=dict(flv_pull_url={'SD2':FLV,'HD1':'https://media.example/hd.flv'},
                               hls_pull_url_map={'FULL_HD1':HLS,'SD2':'https://media.example/ld.m3u8'}))
    assert dy.stream_pair(raw,'UHD')==(None,HLS)
    assert dy.stream_pair(raw,'LD')==(FLV,'https://media.example/ld.m3u8')
    raw['_qualities']={'origin':dict(main=dict(flv=FLV,hls=HLS,sdk_params={'VCodec':'h265'}))}
    assert dy.stream_pair(raw,'OD')==(HLS,FLV)
    with pytest.raises(dy.RoomLookupError):
        dy.stream_pair({},'HD')


@pytest.mark.asyncio
async def test_empty_metadata_uses_real_page_without_forwarding_session(monkeypatch,tmp_path):
    called=[]
    monkeypatch.setattr(dy,'_session_header',lambda _: 'ttwid=test')
    async def get(self,url,**kwargs):
        called.append(str(url).split('?')[0])
        assert kwargs['follow_redirects'] is False
        if str(url).startswith(dy._ENDPOINT):
            assert kwargs['headers']['cookie']=='ttwid=test'
            return httpx.Response(200,content=b'',request=httpx.Request('GET',url))
        assert url==URL and not self.cookies and not self.headers.get('cookie')
        return httpx.Response(200,text=page(),request=httpx.Request('GET',URL))
    monkeypatch.setattr(httpx.AsyncClient,'get',get)
    b = await resolve_room(Room(URL,'douyin','sample'),data_dir=tmp_path)
    assert (b.author,b.url,b.fallback,b.sec_uid)==('测试主播',FLV,HLS,'anchor-id')
    assert called==[dy._ENDPOINT,URL]


@pytest.mark.asyncio
async def test_offline_is_not_an_error_or_a_recording(monkeypatch,tmp_path):
    monkeypatch.setattr(dy,'_session_header',lambda _: 'ttwid=test')
    async def read(self,url,process_data):
        assert not process_data
        return {'data':{'user':USER,'data':[dict(status=4)]}}
    monkeypatch.setattr(dy.DouyinLiveStream,'fetch_web_stream_data',read)
    live=LiveRooms(None,tmp_path)
    live.add(URL,auto=False)
    r,=live.rooms.values()
    await r.worker
    assert r.state=='paused' and r.name=='测试主播' and r.note=='主播尚未开播'
    assert not r.last and r.size==0
    await live.close()


@pytest.mark.asyncio
async def test_profile_verifies_owner_and_reuses_room_number(monkeypatch,tmp_path):
    user=dict(USER,live_status=1,room_data=json.dumps({'owner':{'web_rid':'123456'},'status':2,
              'stream_url':{'flv_pull_url':{'HD1':FLV}}}))
    monkeypatch.setattr(dy,'profile_user',lambda *_:user)
    r=Room(PROFILE,'douyin','name')
    b=await resolve_room(r,data_dir=tmp_path)
    assert b.url==FLV and b.sec_uid=='anchor-id' and r.web_rid=='123456'
    assert 'web_rid' not in r.settings() and 'media.example' not in json.dumps(r.view())
    async def room(url, data_dir):
        assert url==URL
        return dy._page_room(page(),'123456')
    monkeypatch.setattr(dy,'web_room',room)
    monkeypatch.setattr(dy,'profile_user',lambda *_:None)
    assert (await resolve_room(r,data_dir=tmp_path)).fallback==HLS
    monkeypatch.setattr(dy,'profile_user',lambda *_:dict(user,sec_uid='other'))
    with pytest.raises(dy.RoomLookupError):
        await resolve_room(Room(PROFILE,'douyin','name'),data_dir=tmp_path)
    monkeypatch.setattr(dy,'profile_user',lambda *_:dict(USER,live_status=0))
    assert not (await resolve_room(Room(PROFILE,'douyin','name'),data_dir=tmp_path)).url


@pytest.mark.asyncio
async def test_live_share_and_unrelated_works(monkeypatch,tmp_path):
    short='https://v.douyin.com/abc/'
    target=URL+'?share=ignored'
    async def get(self,url,**kwargs):
        if url==short:
            return httpx.Response(302,headers={'Location':target})
        assert url==URL
        return httpx.Response(200,text=page(),request=httpx.Request('GET',URL))
    monkeypatch.setattr(httpx.AsyncClient,'get',get)
    assert (await resolve_room(Room(short,'douyin','name'),data_dir=tmp_path)).url==FLV
    target='https://www.douyin.com/video/123456'
    with pytest.raises(dy.RoomLookupError):
        await resolve_room(Room(short,'douyin','name'),data_dir=tmp_path)


@pytest.mark.asyncio
async def test_stop_before_stream_arrives_and_safe_diagnostics(tmp_path):
    async def online(room):
        return Broadcast('测试主播',url=FLV)
    def slow(room,stream,stop,tm):
        assert room.state=='starting' and room.size==0
        assert stop.wait(3)
        return '',False
    a=LiveRooms(None,tmp_path,online,slow)
    a.add(URL)
    r,=a.rooms.values()
    for _ in range(60):
        if r.state=='starting': break
        await asyncio.sleep(.01)
    assert r.state=='starting' and a.busy()
    a.command(r.id,'stop')
    await r.worker
    assert not r.auto and not r.last and r.state=='paused'
    async def fail(room):
        raise ValueError('do not expose stream '+FLV)
    a.resolve=fail
    a.command(r.id,'once')
    await r.worker
    assert r.state=='error' and FLV not in r.note
    await a.close()
