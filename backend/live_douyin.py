"""Read the actual Douyin room, not recommendations or unrelated player URLs."""
import asyncio
import json
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx

from .douyin_session import douyin_context, load_cookies
from .live_vendor.streamget.platforms.douyin.live_stream import DouyinLiveStream


class RoomLookupError(ValueError):
    """Only fixed, user-facing diagnostics. Never propagate a provider URL or cookie."""


_ENDPOINT = 'https://live.douyin.com/webcast/room/web/enter/'
_PUSH = re.compile(r'(?:__pace_f|__rsc_f)\.push\((.*?)\)\s*;?\s*</script>', re.S)
_LEVELS = (('origin', 'ORIGIN'), ('uhd', 'FULL_HD1'), ('hd', 'HD1'), ('sd', 'SD1'), ('ld', 'SD2'))


def _session_header(data_dir):
    if not data_dir:
        return ''
    cfg = SimpleNamespace(data_dir=data_dir, cookie_file=Path(data_dir) / 'cookies.txt')
    jar = httpx.Cookies()
    try:
        cookies = load_cookies(cfg)
    except (OSError, ValueError, TypeError, AttributeError):
        return ''
    for c in cookies:
        domain = str(c.get('domain', '')).lower()
        if domain not in ('.douyin.com', '.live.douyin.com', 'live.douyin.com'):
            continue
        name, value = c.get('name'), c.get('value')
        if not (isinstance(name, str) and name and isinstance(value, str) and isinstance(c.get('path'), str)):
            continue
        if not re.fullmatch(r'[!-~]+', name+value) or ';' in name+value or '=' in name:
            continue
        jar.set(name, value, domain=domain, path=c['path'])
    return httpx.Request('GET', _ENDPOINT, cookies=jar).headers.get('cookie', '')


def profile_user(url, data_dir):
    """Use the same profile response as the work scanner, without changing its session."""
    from playwright.sync_api import sync_playwright
    expected = urlsplit(url).path.rsplit('/', 1)[-1]
    cfg = SimpleNamespace(data_dir=data_dir, cookie_file=Path(data_dir) / 'cookies.txt')
    def own_profile(response):
        parsed = urlsplit(response.url)
        return (parsed.hostname == 'www.douyin.com' and '/user/profile/other/' in parsed.path
                and parse_qs(parsed.query).get('sec_user_id') == [expected])
    with sync_playwright() as pw:
        with douyin_context(pw, cfg, persist=False) as ctx:
            page = ctx.new_page()
            with page.expect_response(own_profile, timeout=12000) as found:
                page.goto(url, wait_until='commit', timeout=10000)
            user = _mapping(found.value.json().get('user'))
            if user.get('sec_uid') != expected:
                raise RoomLookupError('无法确认主播身份，请添加直播间直链')
            return user


def _mapping(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


async def profile_room(room, url, data_dir):
    expected = url.rsplit('/', 1)[-1]
    # Reuse a verified public room number while the app is running. A different
    # owner must never cause us to record the wrong channel.
    rid = getattr(room, 'web_rid', '')
    if rid:
        try:
            raw = await web_room('https://live.douyin.com/' + rid, data_dir)
            if raw['owner'].get('sec_uid') == expected:
                return raw
        except RoomLookupError:
            pass
        room.web_rid = ''
    try:
        user = await asyncio.to_thread(profile_user, url, data_dir)
    except RoomLookupError:
        raise
    except Exception as exc:
        raise RoomLookupError('无法读取抖音主页，请检查登录状态或改用直播间直链') from exc
    if user.get('sec_uid') != expected or not user.get('nickname'):
        raise RoomLookupError('无法确认主播身份，请添加直播间直链')
    anchor = {k:user.get(k) for k in ('sec_uid', 'nickname', 'uid')}
    details = _mapping(user.get('room_data'))
    owner = _mapping(details.get('owner'))
    if owner.get('sec_uid') and owner['sec_uid'] != expected:
        raise RoomLookupError('主播身份不匹配，请核对直播间地址')
    rid = str(owner.get('web_rid') or '')
    if not re.fullmatch(r'[0-9]{1,24}', rid):
        rid = ''
    if user.get('live_status') in (0, '0') or details.get('status') in (4, '4'):
        return dict(status=4, anchor_name=user['nickname'], owner=anchor)
    raw = _room({'room':details, 'anchor':anchor}, rid)
    if raw and _has_media(raw):
        room.web_rid = rid
        return raw
    if rid:
        raw = await web_room('https://live.douyin.com/' + rid, data_dir)
        if raw['owner'].get('sec_uid') == expected:
            room.web_rid = rid
            return raw
    raise RoomLookupError('主页没有提供可用的直播间信息，请添加直播间直链')


def _room(info, rid, refs=None):
    if info.get('web_rid') and str(info['web_rid']) != rid:
        return None
    room = _mapping(info.get('room'))
    anchor = _mapping(info.get('anchor'))
    owner = _mapping(room.get('owner'))
    if any(anchor.get(key) and owner.get(key) and anchor[key] != owner[key] for key in ('id_str', 'sec_uid')):
        return None
    if info.get('roomId') and room.get('id_str') and str(info['roomId']) != str(room['id_str']):
        return None
    name = anchor.get('nickname') or owner.get('nickname')
    if not name or room.get('status') not in (2, 4, '2', '4'):
        return None
    raw = dict(room, anchor_name=name, owner={**anchor, **owner}, status=int(room['status']))
    # Only use the stream from this room. The page also includes other channels.
    streams = {**_mapping(room.get('stream_url')), **_mapping(info.get('web_stream_url'))}
    pull = _mapping(_mapping(streams.get('live_core_sdk_data')).get('pull_data'))
    data = pull.get('stream_data')
    if isinstance(data, str) and data.startswith('$'):
        data = (refs or {}).get(data[1:])
    raw['stream_url'] = streams
    raw['_qualities'] = _mapping(_mapping(data).get('data'))
    return raw


def _page_room(html, rid):
    # The normal live page transports state and referenced JSON as text chunks.
    # Decode JSON only; never execute page scripts.
    refs = {}
    pending = None
    for match in _PUSH.finditer(html):
        try:
            frame = json.loads(match[1])
            if not isinstance(frame, list) or len(frame) < 2 or frame[0] != 1 or not isinstance(frame[1], str):
                continue
            text = frame[1]
            if pending:
                refs[pending] = text
                pending = None
            tag = re.search(r'([a-f0-9]+):T[a-f0-9]+,$', text)
            if tag:
                pending = tag[1]
            if '"roomStore"' not in text or '"roomInfo"' not in text:
                continue
            node = json.loads(text.partition(':')[2])
            if not isinstance(node, list) or len(node) < 4:
                continue
            state = _mapping(_mapping(node[3]).get('state'))
            store = _mapping(state.get('roomStore'))
            info = _mapping(store.get('roomInfo'))
            if str(info.get('web_rid', '')) != rid:
                continue
            result = _room(info, rid, refs)
            if result:
                return result
        except (ValueError, RecursionError):
            continue
    return None


def _api_room(payload, rid):
    body = _mapping(_mapping(payload).get('data'))
    entries = body.get('data')
    if isinstance(entries, list) and len(entries) == 1:
        return _room({'room': entries[0], 'anchor': body.get('user'), 'web_rid': body.get('web_rid')}, rid)
    return None


def _has_media(raw):
    streams = raw['stream_url']
    return bool(raw['_qualities'] or streams.get('flv_pull_url') or streams.get('hls_pull_url_map')
                or streams.get('hls_pull_url'))


async def web_room(url, data_dir):
    rid = url.rsplit('/', 1)[-1]
    cookie = await asyncio.to_thread(_session_header, data_dir)
    # The session is only for the fixed first-party room endpoint. Neither
    # redirects, media servers, FFmpeg nor any other platform receive it.
    if 'ttwid=' in cookie:
        try:
            api = DouyinLiveStream(cookies=cookie)
            payload = await asyncio.wait_for(api.fetch_web_stream_data(url, process_data=False), 8)
            result = _api_room(payload, rid)
            if result and (result['status'] == 4 or _has_media(result)):
                return result
        except (ValueError, KeyError, TypeError, TimeoutError, httpx.HTTPError, RuntimeError):
            pass
    headers = {'User-Agent': DouyinLiveStream().pc_headers['user-agent'], 'Accept-Language': 'zh-CN,zh;q=0.9'}
    try:
        async with httpx.AsyncClient(timeout=10, headers=headers) as client:
            response = await client.get(url, follow_redirects=False)
            if response.status_code in (401, 403):
                raise RoomLookupError('抖音需要登录或验证，请在设置中检查抖音登录状态')
            response.raise_for_status()
            result = await asyncio.to_thread(_page_room, response.text, rid)
            if result:
                return result
    except httpx.HTTPError as exc:
        raise RoomLookupError('暂时无法连接抖音直播，请检查网络') from exc
    raise RoomLookupError('未能读取该直播间，请确认直播间地址和抖音登录状态')


def stream_pair(raw, quality):
    streams = _mapping(raw.get('stream_url'))
    flv = _mapping(streams.get('flv_pull_url'))
    hls = _mapping(streams.get('hls_pull_url_map'))
    core = _mapping(raw.get('_qualities'))
    _, level = DouyinLiveStream.get_quality_index(quality)
    # Keep both transports at the same quality; maps may be sparse or unordered.
    order = [*_LEVELS[level:], *reversed(_LEVELS[:level])]
    for key, label in order:
        main = _mapping(_mapping(core.get(key)).get('main'))
        video = main.get('flv') or flv.get(label)
        playlist = main.get('hls') or hls.get(label)
        codec = str(_mapping(main.get('sdk_params')).get('VCodec', '')).lower()
        if codec in ('h265', 'hevc') and playlist:
            return playlist, video
        if video or playlist:
            return video, playlist
    if streams.get('hls_pull_url'):
        return '', streams['hls_pull_url']
    raise RoomLookupError('已开播，但平台没有返回可录制的视频流，请检查播放权限')
