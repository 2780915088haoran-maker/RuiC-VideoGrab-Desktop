"""Read the selected work from the data rendered on a public Douyin note page."""
import json
from urllib.parse import urlsplit

from .identity import identity_metadata


RESTRICTED_NOTE = '当前抖音作品页未开放下载，可在抖音查看图集'


def _urls(values):
    if not isinstance(values, list):
        return []
    urls = [v.get('src') if isinstance(v, dict) else v for v in values]
    return [v for v in urls if isinstance(v, str) and v.startswith(('https://', 'http://'))]


def _public_detail(detail, identity):
    if not isinstance(detail, dict) or str(detail.get('awemeId')) != identity:
        return None
    photos = detail.get('images')
    if not isinstance(photos, list) or not photos:
        return None
    if any(detail.get(k) is True for k in ('isPrivate','isFriendLimit','pcNeedLogin')):
        return None
    download = detail.get('download') or {}
    permission = download.get('allowDownload') if isinstance(download, dict) else None
    author = detail.get('authorInfo') or {}
    if not isinstance(author, dict): author = {}
    aweme = dict(aweme_id=identity, desc=detail.get('desc') or detail.get('itemTitle') or '',
                 create_time=detail.get('createTime'), author=dict(nickname=author.get('nickname') or '',
                 uid=author.get('uid'), sec_uid=author.get('secUid')))
    if permission is False:
        # Only retain the public description. No preview media is a download source.
        return {**aweme, '_download_restricted':True, '_visible_image_count':len(photos)}
    if permission is not True:
        return None
    images = []
    for image in photos:
        if not isinstance(image, dict) or not (addresses := _urls(image.get('downloadUrlList'))):
            return None
        entry = {'url_list':addresses}
        clip = image.get('video')
        if isinstance(clip, dict) and clip:
            media = _urls(clip.get('playAddr'))
            if not media: return None
            entry['video'] = {'play_addr':{'url_list':media}}
        images.append(entry)
    aweme['images'] = images
    movie = detail.get('video') or {}
    if not isinstance(movie, dict): return None
    aweme['video'] = {'play_addr':{'url_list':_urls(movie.get('playAddr'))},
                      'cover':{'url_list':_urls(movie.get('coverUrlList'))}}
    return aweme


def gallery_from_packets(packets, identity):
    prefix = 'self.__pace_f.push('
    for source in packets:
        source = source.strip().removesuffix(';')
        if not source.startswith(prefix) or not source.endswith(')'):
            continue
        try:
            batch = json.loads(source[len(prefix):-1])
        except (ValueError, RecursionError):
            continue
        if not (isinstance(batch, list) and len(batch)==2 and isinstance(batch[1], str)):
            continue
        for line in batch[1].splitlines():
            _, separator, content = line.partition(':')
            if not separator or identity not in content or not content.startswith(('[','{')):
                continue
            try:
                rows = json.loads(content)
            except (ValueError, RecursionError):
                continue
            for row in rows if isinstance(rows,list) else [rows]:
                if not isinstance(row,dict) or not isinstance(row.get('aweme'), dict):
                    continue
                found = _public_detail(row['aweme'].get('detail'), identity)
                if found: return found
    return None


def rendered_gallery(page, identity):
    url = page.url
    if urlsplit(url).hostname != 'www.douyin.com' or identity_metadata(url).get('media_id') != identity:
        return None
    packets = page.evaluate("""id => {
        if (!document.querySelector('[data-e2e="note-detail"]')) return [];
        return Array.from(document.scripts).filter(s => !s.src).map(s => s.textContent || '')
            .filter(s => s.trimStart().startsWith('self.__pace_f.push(') && s.includes(id)
                && s.includes('awemeId') && s.includes('allowDownload') && s.includes('images'));
    }""", identity)
    return gallery_from_packets(packets, identity)
