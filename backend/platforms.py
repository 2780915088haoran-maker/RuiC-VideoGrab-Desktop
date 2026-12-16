"""平台识别：URL -> 平台名。纯函数、无 IO，供引擎路由与前端展示使用。"""
from __future__ import annotations

import re

from .identity import detect_platform as detect_platform

_URL_RE = re.compile(r"https?://[^\s<>\"'，。；、！？【】“”‘’\u200b\ufeff]+", re.IGNORECASE)


def _links(line):
    for token in _URL_RE.findall(line):
        # Split adjacent pasted links only before a query or fragment. A signed
        # query may contain a comma followed by another (nested) URL.
        prefix, separator, suffix = re.match(r'([^?#]*)([?#]?)(.*)', token).groups()
        parts = re.split(r'[,;](?=https?://)', prefix, flags=re.IGNORECASE)
        parts[-1] += separator + suffix
        for part in parts:
            yield part, token == line


def extract_urls(text: str) -> list[str]:
    """从粘贴的多行文本里提出所有 http(s) 链接，保持出现顺序，去重。"""
    seen: set[str] = set()
    urls: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        for url, standalone in _links(line):
            # An address on its own line can end with punctuation in its signed query.
            if not standalone or "?" not in url.partition("#")[0]:
                url = url.rstrip(".,;:!?)]}>\"'")
                while url.endswith('）') and url.count('）') > url.count('（'):
                    url = url[:-1]
            scheme, separator, rest = url.partition(":")
            url = scheme.lower() + separator + rest
            if url not in seen:
                seen.add(url)
                urls.append(url)
    return urls
