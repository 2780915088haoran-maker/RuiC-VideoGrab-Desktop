"""Local StreamCap / StreamGet bridge. Only public room identifiers are retained."""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, parse_qs

import httpx

from .live_douyin import RoomLookupError, profile_room, stream_pair, web_room

from .live_vendor.streamget.platforms.douyin.live_stream import DouyinLiveStream
from .live_vendor.streamget.platforms.bilibili.live_stream import BilibiliLiveStream
from .live_vendor.streamget.platforms.kuaishou.live_stream import KwaiLiveStream
from .live_vendor.streamget.platforms.rednote.live_stream import RedNoteLiveStream
from .live_vendor.streamget.platforms.huya.live_stream import HuyaLiveStream
from .live_vendor.streamget.platforms.douyu.live_stream import DouyuLiveStream
from .live_vendor.streamget.platforms.tiktok.live_stream import TikTokLiveStream

ADAPTERS = dict(douyin=DouyinLiveStream, bilibili=BilibiliLiveStream, kuaishou=KwaiLiveStream,
                xhs=RedNoteLiveStream, huya=HuyaLiveStream, douyu=DouyuLiveStream, tiktok=TikTokLiveStream)
QUALITY = ('OD','UHD','HD','SD','LD')
ROOM_ROUTES = {
    'live.douyin.com': ('douyin', r'/[\w.-]+'),
    'www.douyin.com': ('douyin', r'/user/[\w.-]+'),
    'v.douyin.com': ('douyin', r'/[\w-]+'),
    'live.bilibili.com': ('bilibili', r'/[0-9]+'),
    'live.kuaishou.com': ('kuaishou', r'/u/[\w.-]+'),
    'www.huya.com': ('huya', r'/[\w.-]+'),
    'www.douyu.com': ('douyu', r'/[0-9]+'),
    'www.tiktok.com': ('tiktok', r'/@[\w.-]+/live'),
    'www.xiaohongshu.com': ('xhs', r'/user/profile/[\w-]+'),
    'xhslink.com': ('xhs', r'/(?:[a-z]/)?[\w-]+'),
}

def room_url(value):
    if not isinstance(value, str) or len(value)>1024 or re.search(r'[\s\\\x00-\x1f]',value):
        raise ValueError('直播间地址无效')
    p = urlsplit(value)
    host = (p.hostname or '').lower()
    if p.scheme not in ('https','http') or host not in ROOM_ROUTES or p.netloc.lower()!=host:
        raise ValueError('请使用支持的直播间地址或抖音博主主页')
    platform, pattern = ROOM_ROUTES[host]
    path = p.path.rstrip('/')
    if (not re.fullmatch(pattern,path,re.ASCII) or path.rsplit('/',1)[-1] in ('.','..')
            or 'modal_id' in parse_qs(p.query)):
        raise ValueError('请粘贴直播间链接，单条作品请到「新建下载」解析')
    if host == 'v.douyin.com': path += '/'
    return platform, 'https://'+host+path

@dataclass(frozen=True)
class Broadcast:
    author: str
    title: str = ''
    url: str = ''
    fallback: str = ''
    author_id: str = ''
    sec_uid: str = ''

def _http(value):
    if not isinstance(value,str) or re.search(r'[\s\\\x00-\x1f]',value):
        return ''
    p=urlsplit(value)
    return value if p.scheme in ('http','https') and p.hostname and not p.username and not p.password else ''

async def _douyin_share(url):
    # Some shares redirect straight to a normal web room or creator profile.
    # Keep the existing app adapter for mobile reflow links.
    async with httpx.AsyncClient(timeout=5) as client:
        response = await client.get(url, follow_redirects=False)
    location = response.headers.get('location') if response.is_redirect else ''
    if location:
        dest=urlsplit(location)
        if dest.hostname in ('www.douyin.com','live.douyin.com'):
            platform, target=room_url(location)
            if platform=='douyin':
                return target
        if dest.hostname=='www.iesdouyin.com':
            profile=re.fullmatch(r'/share/user/([\w.-]+)/?',dest.path,re.ASCII)
            if profile:
                return room_url('https://www.douyin.com/user/'+profile[1])[1]
    return url

async def resolve_room(room, *, data_dir=None):
    # StreamCap platform_handlers/handlers.py and stream_manager.py, adapted.
    platform, url = room_url(room.url)
    if url.startswith('https://v.douyin.com/'):
        try:
            url = await _douyin_share(url)
        except httpx.HTTPError:
            pass
        except ValueError as exc:
            raise RoomLookupError('请粘贴抖音直播间或主播主页链接，作品链接不能用于录制') from exc
    if platform=='douyin' and not url.startswith('https://v.douyin.com/'):
        raw = (await profile_room(room, url, data_dir) if url.startswith('https://www.douyin.com/user/')
               else await web_room(url, data_dir))
        owner = raw['owner']
        uid = str(owner.get('id_str') or owner.get('id') or owner.get('uid') or '')
        sec = str(owner.get('sec_uid') or '')
        name = str(raw['anchor_name'])[:100]
        if raw['status']==4:
            return Broadcast(name,author_id=uid,sec_uid=sec)
        primary, alternate = map(_http, stream_pair(raw,room.quality))
        if not (primary or alternate):
            raise RoomLookupError('平台没有返回可用的直播流，请检查播放权限')
        return Broadcast(name,str(raw.get('title') or '')[:180],primary or alternate,
                         alternate if primary and primary!=alternate else '',uid,sec)
    api = ADAPTERS[platform](cookies='')
    app_url = platform in ('xhs','huya') or (platform=='douyin' and not url.startswith('https://live.'))
    read = api.fetch_app_stream_data if app_url else api.fetch_web_stream_data
    raw = await read(url)
    if not isinstance(raw,dict) or not raw:
        raise ValueError('没有读取到直播间')
    info = await api.fetch_stream_url(raw,room.quality)
    if not info or (not info.is_live and not info.anchor_name and not raw.get('anchor_name')):
        raise ValueError('未确认直播间状态')
    owner = raw.get('owner') if isinstance(raw.get('owner'),dict) else {}
    sec = owner.get('sec_uid') if platform=='douyin' else ''
    uid = str(owner.get('id_str') or owner.get('id') or '') if platform=='douyin' else ''
    name = str(info.anchor_name or raw.get('anchor_name') or room.name or urlsplit(url).path.strip('/'))[:100]
    if not info.is_live:
        return Broadcast(name,author_id=uid,sec_uid=sec or '')
    flv, hls = _http(info.flv_url), _http(info.m3u8_url)
    prefer_flv = platform in ('douyin','tiktok') and parse_qs(urlsplit(flv).query).get('codec')!=['h265']
    choices = [flv if prefer_flv else '',_http(info.record_url),hls,flv]
    links = list(dict.fromkeys(x for x in choices if x))
    if not links:
        raise ValueError('平台未提供可用的直播流')
    return Broadcast(name,str(info.title or '')[:180],links[0],links[1] if len(links)>1 else '',uid,sec or '')
