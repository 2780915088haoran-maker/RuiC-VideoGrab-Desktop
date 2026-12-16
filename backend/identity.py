"""Conservative, platform-scoped identities for downloads and share links.

Only an ID on a recognised platform host is extracted from a URL. Unknown
URLs retain their path, query order, signatures and fragment. This module
does not rewrite the URL used by the downloader or fetch page/media bodies.
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, unquote_plus, urljoin, urlsplit, urlunsplit

import httpx


_DOMAINS = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "bilibili": ("bilibili.com", "b23.tv"),
    "tiktok": ("tiktok.com",),
    "instagram": ("instagram.com",),
    "twitter": ("twitter.com", "x.com"),
    "xhs": ("xiaohongshu.com", "xhslink.com"),
    "weibo": ("weibo.com", "weibo.cn"),
    "kuaishou": ("kuaishou.com", "gifshow.com"),
    "wechat": ("channels.weixin.qq.com",),
}
_SHORT_HOSTS = {
    "v.douyin.com", "v.iesdouyin.com", "b23.tv", "www.b23.tv",
    "vm.tiktok.com", "vt.tiktok.com", "xhslink.com", "www.xhslink.com",
    "v.kuaishou.com",
}
# Do not remove broad names such as id, token, source, sign, p or index.
# Filtering applies to recognised platforms only, never to arbitrary hosts.
_TRACKING_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "fbclid", "gclid", "msclkid", "igsh", "igshid",
    "spm_id_from", "vd_source", "share_source", "share_medium",
    "share_link_id", "share_app_id", "share_from_user_hidden", "share_iid",
}
_BILI_ID = re.compile(r"(?i:BV)([A-Za-z0-9]{10})(?:_p([1-9]\d*))?\Z")
_AV_ID = re.compile(r"(?i:av)(\d+)(?:_p([1-9]\d*))?\Z")


def _parsed(url: str):
    try:
        parsed = urlsplit((url or "").strip())
        # Reject malformed ports and embedded credentials, rather than using
        # their apparent host as evidence for a platform ID.
        _ = parsed.port
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        return parsed
    except (ValueError, TypeError, AttributeError):
        return None


def _platform(host: str) -> str:
    host = host.lower().rstrip(".")
    for name, domains in _DOMAINS.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return name
    return "other"


def detect_platform(url: str) -> str:
    """Use the parsed host for both engine routing and work identities."""
    parsed = _parsed(url)
    return _platform(parsed.hostname or "") if parsed else "other"


def _single(query: dict, key: str) -> str | None:
    values = query.get(key, [])
    # Conflicting duplicate parameters are ambiguous across servers.
    return values[0] if values and len(set(values)) == 1 else None


def _part(query: dict, key: str) -> str | None:
    if key not in query:
        return ""
    value = _single(query, key)
    if value and re.fullmatch(r"\d{1,6}", value) and int(value) > 0:
        return str(int(value))
    return None


def _bili_id(value: str, default_part: bool = False) -> str | None:
    match = _BILI_ID.fullmatch(value)
    if match:
        base, part = "BV" + match[1], match[2]
    else:
        match = _AV_ID.fullmatch(value)
        if not match or len(match[1]) > 22:
            return None
        base, part = "av" + str(int(match[1])), match[2]
    return base + ("_p" + (part or "1") if part or default_part else "")


def identity_metadata(url: str) -> dict:
    """Return a host-verified platform and, when unambiguous, a media_id.

    Bilibili's BV payload is case-sensitive; AV/BV conversion is deliberately
    not guessed. Explicit parts remain separate, compatible with yt-dlp's
    ``BV..._p2`` IDs. Instagram/X media selectors also remain separate.
    """
    parsed = _parsed(url)
    if parsed is None:
        return {"platform": "other"}
    platform = _platform(parsed.hostname or "")
    result = {"platform": platform}
    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query, keep_blank_values=True)
    identity = None

    if platform == "douyin":
        match = re.fullmatch(r"/(?:share/)?(?:video|note|gallery)/(\d{1,22})", path)
        candidates = [match[1]] if match else []
        for key in ("modal_id", "aweme_id", "item_id"):
            if key in query:
                value = _single(query, key)
                if not value or not re.fullmatch(r"\d{1,22}", value):
                    return result
                candidates.append(value)
        if candidates and len(set(candidates)) == 1:
            identity = candidates[0]
    elif platform == "youtube":
        if parsed.hostname.lower().rstrip(".") in {"youtu.be", "www.youtu.be"}:
            value = path.lstrip("/")
        elif path == "/watch":
            value = _single(query, "v")
        else:
            match = re.fullmatch(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})", path)
            value = match[1] if match else None
        if value and re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
            identity = value
    elif platform == "bilibili":
        match = re.fullmatch(r"/video/([A-Za-z0-9_]+)", path)
        value = match[1] if match else _single(query, "bvid") if path.startswith("/festival/") else None
        base = _bili_id(value or "")
        part = _part(query, "p")
        # Interactive branch/CID selection is not equivalent to a plain part.
        if base and part is not None and not any(k in query for k in ("cid", "edge_id")):
            if "_p" in base and part and not base.endswith("_p" + part):
                return result
            identity = base if not part or "_p" in base else base + "_p" + part
    elif platform == "tiktok":
        match = re.fullmatch(r"/(?:@[^/]+/)?(?:video|photo)/(\d{1,24})", path)
        identity = match[1] if match else None
    elif platform == "instagram":
        match = re.fullmatch(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", path)
        selected = _part(query, "img_index")
        if match and selected is not None:
            identity = match[1] + ("_item" + selected if selected else "")
    elif platform == "twitter":
        match = re.fullmatch(r"/(?:[^/]+|i/web)/(?:status|statuses)/(\d+)(?:/(video|photo)/(\d+))?", path)
        if match:
            identity = match[1] + ("_" + match[2] + match[3] if match[2] else "")
    elif platform == "xhs":
        match = re.fullmatch(r"/(?:explore|discovery/item)/([A-Fa-f0-9]{24})", path)
        identity = match[1].lower() if match else None
    elif platform == "kuaishou":
        match = re.fullmatch(r"/short-video/([A-Za-z0-9_-]+)", path)
        identity = match[1] if match else None

    if identity:
        result["media_id"] = identity
    return result


def _normalized_url(url: str) -> str:
    parsed = _parsed(url)
    if parsed is None:
        return (url or "").strip()
    host = (parsed.hostname or "").lower().rstrip(".")
    if ":" in host:
        host = "[" + host + "]"
    port = parsed.port
    if port is not None and (parsed.scheme.lower(), port) not in {("http", 80), ("https", 443)}:
        host += ":" + str(port)
    query = parsed.query
    if _platform(parsed.hostname or "") != "other":
        # Keep the original encoding and order of every retained parameter.
        query = "&".join(piece for piece in query.split("&")
                         if unquote_plus(piece.partition("=")[0]).lower() not in _TRACKING_KEYS)
    return urlunsplit((parsed.scheme.lower(), host, parsed.path or "/", query, parsed.fragment))


def media_identity(url: str, platform: str | None = None, media_id: str | None = None) -> str:
    """Return ``platform:id`` or a conservative ``url:...`` fallback key.

    A reliable URL ID takes precedence over an extractor ID so part/selectors
    cannot disappear. For a recognised short link, trusted extractor metadata
    can supply the ID. Unknown hosts never share a global ``other:id`` bucket.
    The download URL itself must be kept unchanged (it may contain a token).
    """
    metadata = identity_metadata(url)
    verified_platform = metadata["platform"]
    # A caller's label must not turn unrelated unknown hosts into one bucket.
    # Known hosts also prevent a stale/wrong saved platform label overriding
    # their actual platform. The optional argument preserves the public API.
    platform = verified_platform
    identity = metadata.get("media_id")
    if not identity and media_id is not None and platform in _DOMAINS:
        candidate = str(media_id).strip()
        # Preserve ambiguous selectors even if an extractor reports a base ID.
        parsed = _parsed(url)
        query = parse_qs(parsed.query, keep_blank_values=True) if parsed else {}
        ambiguous = (
            platform == "bilibili" and any(k in query for k in ("p", "cid", "edge_id"))
            or platform == "instagram" and "img_index" in query
            or platform == "douyin" and any(k in query for k in ("modal_id", "aweme_id", "item_id"))
            or platform == "youtube" and "v" in query
        )
        if candidate and len(candidate) <= 160 and not re.search(r"[\s/?#]", candidate) and not ambiguous:
            identity = candidate
    if identity:
        if platform == "bilibili":
            identity = _bili_id(identity, default_part=True) or identity
        return platform + ":" + identity
    return "url:" + _normalized_url(url)


def _is_short_link(parsed) -> bool:
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in _SHORT_HOSTS or (
        host in {"www.tiktok.com", "tiktok.com"} and parsed.path.startswith("/t/")
    )


def resolve_douyin_share(url: str, timeout: float) -> str:
    """Stop at a known Douyin destination. The browser will load the actual page."""
    parsed = _parsed(url)
    if not parsed or parsed.hostname not in {"v.douyin.com", "v.iesdouyin.com"}:
        return url
    with httpx.Client(timeout=timeout, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for _ in range(5):
            with client.stream("GET", url, follow_redirects=False) as response:
                if not response.next_request:
                    return url
                target = str(response.next_request.url)
            dest = _parsed(target)
            if not dest or _platform(dest.hostname) != "douyin" or target == url:
                return url
            url = target
            if (re.fullmatch(r"/(?:share/)?(?:user/[^/]+|(?:video|note|gallery)/\d+)/?", dest.path)
                    or "modal_id" in parse_qs(dest.query, keep_blank_values=True)):
                return url
    return url


async def resolve_identity_metadata(url: str, timeout: float = 5.0) -> dict:
    """Resolve supported share redirects without reading a response body.

    Ordinary long URLs perform no network I/O. Resolution has a total deadline
    and a five-hop cap, never follows off-platform redirects, and returns the
    original metadata on timeouts/errors so submission remains possible.
    A verified work or Douyin selection source can supply its resolved URL.
    """
    original = identity_metadata(url)
    parsed = _parsed(url)
    if original.get("media_id") or parsed is None or not _is_short_link(parsed) or timeout <= 0:
        return original
    platform = original["platform"]
    current = url
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                         headers={"User-Agent": "Mozilla/5.0"}) as client:
                for _ in range(5):
                    async with client.stream("GET", current) as response:
                        if response.status_code not in {301, 302, 303, 307, 308}:
                            return original
                        location = response.headers.get("location")
                        if not location:
                            return original
                        target = urljoin(current, location)
                    target_parsed = _parsed(target)
                    if target_parsed is None or _platform(target_parsed.hostname or "") != platform:
                        return original
                    found = identity_metadata(target)
                    if found.get("media_id"):
                        return {**found, "resolved_url": target}
                    if platform == 'douyin' and re.fullmatch(r'/(?:share/)?(?:user/[^/]+|(?:collection|mix|series)/\d+)/?', target_parsed.path):
                        return {**found, "resolved_url": target}
                    if not _is_short_link(target_parsed) or target == current:
                        return original
                    current = target
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, TimeoutError):
        pass
    return original
