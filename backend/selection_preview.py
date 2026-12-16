"""Public work lists retained for manual selection."""
import json
from pathlib import Path
import re
from threading import Lock

from .douyin_session import _atomic_json
from .identity import identity_metadata, media_identity


PUBLIC_FIELDS = ('id', 'platform', 'url', 'source', 'title', 'author', 'kind', 'image_count',
                 'has_motion', 'timestamp', 'media_id', 'author_id', 'author_sec_uid',
                 'published_at', 'availability', 'download_reason', 'author_avatar', 'thumbnail')
MAX_PREVIEW_ITEMS = 5000
_write_lock = Lock()


def _path(data, task):
    if task.platform in {'douyin','youtube','bilibili','tiktok','xhs'} and re.fullmatch(r'[0-9a-f]{8}',task.id):
        return Path(data)/'selection-previews'/(task.id+'.json')


def _snapshot(task, value):
    if not isinstance(value,dict) or value.get('status') not in ('done','cancelled'): return
    sources, items = value.get('sources'), value.get('items')
    if not isinstance(sources,list) or len(sources)!=1 or not isinstance(sources[0],dict): return
    origin = sources[0]
    if origin.get('input_url') != task.url or origin.get('kind') != task.source_kind: return
    canonical = origin.get('url')
    if not isinstance(canonical,str) or identity_metadata(canonical)['platform']!=task.platform: return
    if not isinstance(items,list) or not 0 < len(items) <= MAX_PREVIEW_ITEMS: return
    public = []
    seen = set()
    for item in items:
        if not isinstance(item,dict) or item.get('platform')!=task.platform or item.get('source')!=canonical: return
        url, identity = item.get('url'), item.get('id')
        if not isinstance(url,str) or not isinstance(identity,str) or identity in seen: return
        work = identity_metadata(url)
        if work.get('media_id')!=identity or work['platform']!=task.platform: return
        seen.add(identity)
        public.append({k:item[k] for k in PUBLIC_FIELDS if k in item})
    finished = value['status']=='done'
    truncated = bool(value.get('truncated'))
    source = {'url':canonical,'input_url':task.url,'kind':task.source_kind,'count':len(public),
              'complete':finished and not truncated and bool(origin.get('complete'))}
    source.update({field:origin[field] for field in ('platform','author','author_id','author_avatar') if origin.get(field)})
    saved = {'status':'done','sources':[source],'items':public,
             'complete':source['complete'] and bool(value.get('complete')),'truncated':truncated}
    if not saved['complete'] and value.get('browser_retry') is True:
        saved['browser_retry'] = True
    started = value.get('created_at')
    if type(started) in (int, float) and 0 < started < float('inf'):
        saved['created_at'] = started
    return saved


def save_preview(data, task, snapshot):
    path = _path(data,task)
    saved = _snapshot(task,snapshot) if path else None
    if not saved:
        return False
    with _write_lock:
        previous = read_preview(data,task)
        if previous and media_identity(previous['sources'][0]['url']) != media_identity(saved['sources'][0]['url']):
            return False  # A reused short link must never replace another creator's list.
        started = saved.get('created_at')
        if previous and started is not None and previous.get('created_at', 0) >= started:
            return True  # A late status request must not replace a newer refresh.
        if not saved['complete']:
            origin = saved['sources'][0]
            if previous:
                # An interrupted or limited scan only updates works it actually found.
                fresh_ids = {item['id'] for item in saved['items']}
                merged = saved['items'] + [dict(item,source=origin['url']) for item in previous['items'] if item['id'] not in fresh_ids]
                saved['items'] = merged[:MAX_PREVIEW_ITEMS]
                origin['count'] = len(saved['items'])
                saved['truncated'] |= previous['truncated'] or len(merged)>MAX_PREVIEW_ITEMS
        _atomic_json(path,saved)
    return True


def read_preview(data, task):
    path = _path(data,task)
    if path:
        try: return _snapshot(task,json.loads(path.read_text(encoding='utf-8')))
        except (FileNotFoundError, ValueError): return None

def creator_previews(data, tasks):
    """Index retained public work IDs on directory entry, without starting a scan."""
    result = {}
    for task in tasks:
        if task.status not in ('awaiting_selection', 'selection_submitted'):
            continue
        preview = read_preview(data, task)
        if not preview:
            continue
        authors = {}
        for work in preview['items']:
            name = work.get('author') or task.author
            if not name:
                continue
            identity = work.get('author_id') or work.get('author_sec_uid') or ''
            author = authors.setdefault(identity or name, {
                'name': name, 'id': identity, 'works': [], 'restricted': [],
                'complete': preview['complete'],
            })
            target = 'restricted' if work.get('availability') == 'restricted' else 'works'
            if preview.get('created_at'):
                author['checked_at'] = preview['created_at']
            if work.get('author_avatar'): author.setdefault('author_avatar', work['author_avatar'])
            if work.get('thumbnail'):
                author.setdefault('covers', []).append({'thumbnail':work['thumbnail'],'timestamp':work.get('timestamp')})
            author[target].append(work['id'])
        if authors:
            result[task.id] = list(authors.values())
    return result
