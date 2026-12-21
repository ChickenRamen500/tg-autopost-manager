"""Общие помощники v3: конфиг, auth, read-only БД, декораторы строк, фильтры."""
from __future__ import annotations

import logging
import math
import os
import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import aiosqlite
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config.settings import settings
from app.db import database as core_db
from app.utils.source_groups import canonical_source_key, sqlite_source_group_key

log = logging.getLogger("web_v3")

# Адрес старого интерфейса (контейнер bot в docker-сети). Все POST-действия и
# «тяжёлые» JSON/медиа-эндпоинты проксируются туда — единый писатель БД.
V1_BASE_URL = os.getenv("V1_BASE_URL", "http://bot:8000").rstrip("/")

POST_STATUSES = ("new", "downloading", "pending", "sent", "failed", "duplicate", "possible_duplicate")
STATUS_LABELS = {
    "new": "Новый", "downloading": "Скачивается", "pending": "В очереди",
    "sent": "Отправлен", "failed": "Ошибка", "duplicate": "Дубликат",
    "possible_duplicate": "Возможный дубль",
}
PAGE_SIZE = 50

_VIDEO_FILE_TYPES = {"video", "animation", "gif"}
_VIDEO_URL_RE = re.compile(r"\.(mp4|webm|mkv|mov|m3u8)(\?|#|$)", re.IGNORECASE)
_MEDIA_URL_RE = re.compile(r"\.(jpe?g|png|webp|bmp|gif|avif|mp4|webm|mkv|mov|m4v)(\?|#|$)", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Auth — HTTP Basic, пароль = SECRET_TOKEN (логин любой).
# ---------------------------------------------------------------------------
_security = HTTPBasic(auto_error=False)


async def verify_user(credentials: HTTPBasicCredentials | None = Depends(_security)) -> str:
    if not settings.secret_token:
        return "dev"
    if credentials is None or not secrets.compare_digest(credentials.password, settings.secret_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": 'Basic realm="TG Media Queue v3"'},
        )
    return credentials.username


# ---------------------------------------------------------------------------
# Read-only подключение к общей БД (схема/миграции — забота основного бота).
# ---------------------------------------------------------------------------
async def ensure_db() -> bool:
    """Подключает read-only соединение к data/bot.db (singleton app.db.database).

    Возвращает False, если БД ещё не создана (бот не запускался) — страницы
    показывают дружелюбную заглушку вместо падения.
    """
    if core_db._db is not None:
        return True
    if not settings.db_path.exists():
        return False
    try:
        conn = await aiosqlite.connect(f"file:{settings.db_path}?mode=ro", uri=True)
        conn.row_factory = aiosqlite.Row
        await conn.create_function("source_group_key", 2, sqlite_source_group_key)
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA query_only=ON")
        core_db._db = conn
        log.info("v3: read-only подключение к БД %s", settings.db_path)
        return True
    except aiosqlite.Error as e:
        log.warning("v3: не удалось открыть БД read-only: %s", e)
        return False


async def close_db() -> None:
    if core_db._db is not None:
        try:
            await core_db._db.close()
        finally:
            core_db._db = None


# ---------------------------------------------------------------------------
# Декораторы строк постов (превью/ретраи/дубликаты) — логика старого UI.
# ---------------------------------------------------------------------------
def preview_entry(post: dict[str, Any]) -> dict[str, Any] | None:
    pid = post.get("id")
    if not pid:
        return None
    ft = (post.get("file_type") or "photo").lower()
    if post.get("file_path"):
        return {"url": f"/web/posts/{pid}/preview", "video": ft in _VIDEO_FILE_TYPES}
    src = (post.get("source_url") or "").strip()
    if src.startswith("http") and _MEDIA_URL_RE.search(src):
        return {"url": f"/web/posts/{pid}/preview", "video": bool(_VIDEO_URL_RE.search(src))}
    return None


def is_retryable(post: dict[str, Any]) -> bool:
    return not post.get("file_path") and (post.get("source_url") or "").strip().startswith("http")


def is_send_retryable(post: dict[str, Any]) -> bool:
    if post.get("status") != "failed":
        return False
    if not (post.get("file_path") or post.get("tg_file_id")):
        return False
    return bool(post.get("queue_id"))


def source_label(post: dict[str, Any]) -> str:
    return canonical_source_key(post.get("source_channel"), post.get("source_type"))


def duplicate_ref_url(ref: dict[str, Any]) -> str:
    if ref.get("status") == "sent":
        return f"/posts?scope=sent#post-{ref['id']}"
    if ref.get("queue_id"):
        return f"/queues/{ref['queue_id']}#post-{ref['id']}"
    return f"/posts?scope=inbox#post-{ref['id']}"


async def attach_duplicate_refs(posts: list[dict[str, Any]]) -> None:
    from app.repositories import posts as posts_repo

    ref_ids = sorted({p["duplicate_of_id"] for p in posts if p.get("duplicate_of_id")})
    if not ref_ids:
        return
    originals = await posts_repo.get_posts_by_ids(ref_ids)
    for p in posts:
        ref_id = p.get("duplicate_of_id")
        if not ref_id:
            continue
        ref = originals.get(ref_id)
        p["duplicate_of"] = ref
        if ref:
            p["duplicate_of_url"] = duplicate_ref_url(ref)


def decorate_post(p: dict[str, Any], queues_by_id: dict[int, Any]) -> None:
    p["preview"] = preview_entry(p)
    p["retryable"] = is_retryable(p)
    p["send_retryable"] = is_send_retryable(p)
    p["source_label"] = source_label(p)
    p["queue_obj"] = queues_by_id.get(p["queue_id"]) if p.get("queue_id") else None


# ---------------------------------------------------------------------------
# Фильтры/группировка/секции — компактная версия логики v1.
# ---------------------------------------------------------------------------
def clean_statuses(values: list[str] | None) -> list[str]:
    return [v for v in (values or []) if v in POST_STATUSES]


def clean_group_filter(group_by: str, values: list[str] | None) -> list[str]:
    vals = [str(v).strip() for v in (values or []) if str(v).strip()]
    if group_by != "queue":
        return vals
    out: list[str] = []
    for v in vals:
        if v == "none":
            out.append(v)
        else:
            try:
                out.append(str(int(v)))
            except ValueError:
                continue
    return out


def filters_qs(statuses: list[str], group: str, sort: str, sdir: str,
               default_sort: str, default_dir: str, group_filter: list[str] | None,
               extra: dict[str, str] | None = None) -> str:
    pairs: list[tuple[str, str]] = list((extra or {}).items())
    pairs += [("status", s) for s in statuses]
    if group:
        pairs.append(("group", group))
    for g in group_filter or []:
        pairs.append(("grp", g))
    if sort and sort != default_sort:
        pairs.append(("sort", sort))
    if sdir and sdir != default_dir:
        pairs.append(("dir", sdir))
    return urlencode(pairs) + "&" if pairs else ""


def _group_key(post: dict[str, Any], group_by: str) -> tuple:
    if group_by == "queue":
        return ("queue", post.get("queue_id"))
    if group_by == "source":
        return ("source", canonical_source_key(post.get("source_channel"), post.get("source_type")))
    if group_by == "type":
        return ("type", post.get("file_type"))
    return ("", None)


def _group_label(post: dict[str, Any], group_by: str, queues_by_id: dict[int, Any]) -> str:
    if group_by == "queue":
        q = queues_by_id.get(post.get("queue_id")) if post.get("queue_id") else None
        return q["name"] if q else "Входящие (без очереди)"
    if group_by == "source":
        return canonical_source_key(post.get("source_channel"), post.get("source_type"))
    if group_by == "type":
        return post.get("file_type") or "—"
    return ""


def sections_flat(posts: list[dict[str, Any]], group_by: str, queues_by_id: dict[int, Any]) -> list[dict]:
    if not group_by:
        return [{"label": "", "items": posts}]
    sections: list[dict] = []
    cur = None
    for p in posts:
        key = _group_key(p, group_by)
        if key != cur:
            cur = key
            sections.append({"label": _group_label(p, group_by, queues_by_id), "items": []})
        sections[-1]["items"].append(p)
    return sections


def sections_groups(groups: list[dict[str, Any]], group_by: str, queues_by_id: dict[int, Any]) -> list[dict]:
    if not group_by:
        return [{"label": "", "items": groups}]
    buckets: dict[tuple, dict] = {}
    for g in groups:
        key = _group_key(g["first"], group_by)
        if key not in buckets:
            buckets[key] = {"label": _group_label(g["first"], group_by, queues_by_id), "items": []}
        buckets[key]["items"].append(g)
    return [buckets[k] for k in sorted(buckets, key=lambda k: tuple(str(x) for x in k))]


async def group_filter_items(group_by: str, current: list[str], queues_by_id: dict[int, Any], *,
                             queue_id: int | None = None, inbox_only: bool = False,
                             sent_default: bool = False, statuses: list[str] | None = None) -> list[dict]:
    from app.repositories import posts as posts_repo

    counts = await posts_repo.list_group_counts(
        group_by, queue_id=queue_id, inbox_only=inbox_only,
        statuses=statuses, sent_default=sent_default,
    )
    items: list[dict] = []
    for key, count in counts:
        if group_by == "queue":
            if key == "none":
                label = "Входящие (без очереди)"
            else:
                try:
                    q = queues_by_id.get(int(key))
                    label = q["name"] if q else f"Очередь #{key}"
                except ValueError:
                    label = f"Очередь #{key}"
        else:
            label = key
        items.append({"value": key, "label": label, "count": count, "checked": key in current})
    if group_by == "queue":
        items.sort(key=lambda it: it["label"].lower())
    else:
        items.sort(key=lambda it: (-it["count"], it["label"].lower()))
    return items


def paginate(total: int, page: int, page_size: int = PAGE_SIZE) -> tuple[int, int, int]:
    pages = max(1, math.ceil(total / page_size))
    page = max(1, min(page, pages))
    return page, pages, (page - 1) * page_size


def old_ui_url(request: Request) -> str:
    host = request.url.hostname or "192.168.0.103"
    return f"http://{host}:8000/"


def flash(request: Request) -> dict[str, str]:
    return {"msg": request.query_params.get("msg", ""), "level": request.query_params.get("level", "ok")}
