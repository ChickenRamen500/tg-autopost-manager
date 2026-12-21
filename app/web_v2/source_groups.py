"""Канонический ключ источника поста (копия логики app/utils/source_groups.py,
v0.4.85 — та же alias-карта, чтобы группировка в v2 совпадала со старым UI
построчно: «gelbooru.com» и «gelbooru» = одна группа, «xcom» и «x.com» = одна).
"""
from __future__ import annotations

_SOURCE_ALIASES: dict[str, str] = {
    "x.com": "x.com",
    "xcom": "x.com",
    "twitter.com": "x.com",
    "twitter": "x.com",
    "mobile.twitter.com": "x.com",
    "m.x.com": "x.com",
    "gelbooru.com": "gelbooru",
    "gelbooru": "gelbooru",
    "danbooru.com": "danbooru",
    "danbooru.donmai.us": "danbooru",
    "danbooru": "danbooru",
    "safebooru.donmai.us": "danbooru",
    "safebooru.org": "safebooru",
    "pikabu.ru": "pikabu",
    "pikabu": "pikabu",
    "pixiv.net": "pixiv",
    "pixiv": "pixiv",
    "t.me": "telegram",
    "telegram.me": "telegram",
    "telegram": "telegram",
}


def canonical_source_key(source_channel: str | None, source_type: str | None) -> str:
    raw = (source_channel or "").strip() or (source_type or "").strip()
    if not raw:
        return "—"
    s = raw.lower()
    if "://" in s:
        s = s.split("://", 1)[1]
    if not s.startswith("@"):
        for sep in ("/", "?", "#"):
            s = s.split(sep, 1)[0]
    if s.startswith("www."):
        s = s[4:]
    return _SOURCE_ALIASES.get(s, s)


def sqlite_source_group_key(source_channel, source_type) -> str:  # noqa: ANN001
    ch = source_channel if isinstance(source_channel, str) else (
        source_channel.decode("utf-8", "replace") if isinstance(source_channel, bytes) else None
    )
    st = source_type if isinstance(source_type, str) else (
        source_type.decode("utf-8", "replace") if isinstance(source_type, bytes) else None
    )
    return canonical_source_key(ch, st)
