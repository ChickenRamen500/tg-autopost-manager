"""Общие помощники v2: форматирование, контекст шаблонов, query-string фильтров.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from markupsafe import Markup

from app.web_v2 import config, queries
from app.web_v2.svgicons import icon

_TZ = None


def _tz():
    global _TZ
    if _TZ is None:
        try:
            from zoneinfo import ZoneInfo

            _TZ = ZoneInfo(config.TIMEZONE)
        except Exception:  # noqa: BLE001 — битая TZ -> показываем UTC
            _TZ = timezone.utc
    return _TZ


def fmt_dt(value: str | None, with_year: bool = False) -> str:
    """SQLite CURRENT_TIMESTAMP (UTC) -> локальная дата-время «дд.ММ ЧЧ:ММ»."""
    if not value:
        return "—"
    s = str(value).strip()
    try:
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        local = dt.astimezone(_tz())
        return local.strftime("%d.%m.%y %H:%M" if with_year else "%d.%m %H:%M")
    except ValueError:
        return s


def fmt_size(size: int | None) -> str:
    if not size:
        return ""
    n = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ГБ"


def plural(n: int, one: str, few: str, many: str) -> str:
    """Русская плюрализация: plural(5, 'пост', 'поста', 'постов')."""
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    d = n % 10
    if d == 1:
        return one
    if 2 <= d <= 4:
        return few
    return many


_MEDIA_URL_RE = re.compile(
    r"\.(jpe?g|png|webp|bmp|gif|avif|mp4|webm|mkv|mov|m4v)(\?|#|$)", re.IGNORECASE
)
_VIDEO_URL_RE = re.compile(r"\.(mp4|webm|mkv|mov|m3u8)(\?|#|$)", re.IGNORECASE)
_VIDEO_FILE_TYPES = {"video", "animation", "gif"}


def preview_entry(post: dict[str, Any]) -> dict[str, Any] | None:
    """Превью поста (как старый _preview_entry): файл на диске или прямая ссылка.
    URL — через собственный прокси v2 (/px/posts/{id}/preview)."""
    pid = post.get("id")
    if not pid:
        return None
    ft = (post.get("file_type") or "photo").lower()
    if post.get("file_path"):
        return {"url": f"/px/posts/{pid}/preview", "video": ft in _VIDEO_FILE_TYPES}
    src = (post.get("source_url") or "").strip()
    if src.startswith("http") and _MEDIA_URL_RE.search(src):
        return {"url": f"/px/posts/{pid}/preview", "video": bool(_VIDEO_URL_RE.search(src))}
    return None


def attach_previews(posts: list[dict[str, Any]], per_group: int = 4) -> None:
    for p in posts:
        p["preview"] = preview_entry(p)


def is_retryable(post: dict[str, Any]) -> bool:
    return (
        not post.get("file_path")
        and bool((post.get("source_url") or "").strip().startswith("http"))
    )


def is_send_retryable(post: dict[str, Any]) -> bool:
    if post.get("status") != "failed":
        return False
    if not (post.get("file_path") or post.get("tg_file_id")):
        return False
    return bool(post.get("queue_id"))


def post_decor(posts: list[dict[str, Any]]) -> None:
    """Декорирует посты для таблиц (флаги действий + превью + bulk-цель)."""
    queries.duplicate_refs(posts)
    for p in posts:
        p["preview"] = preview_entry(p)
        p["retryable"] = is_retryable(p)
        p["send_retryable"] = is_send_retryable(p)
        # Цель массовых действий: пост из альбома двигается ВЕСЬ альбом
        # (та же семантика, что у assign в старом интерфейсе)
        p["bulk_target"] = (
            f"group:{p['media_group_id']}" if p.get("media_group_id") else f"post:{p['id']}"
        )


def group_label(key: str, group_by: str, queues_by_id: dict[int, Any]) -> str:
    if group_by == "queue":
        if key == "none":
            return "Входящие (без очереди)"
        q = queues_by_id.get(int(key)) if key.isdigit() else None
        return q["name"] if q else f"Очередь #{key}"
    if group_by == "source":
        return key
    if group_by == "type":
        return queries.FILE_TYPE_LABELS.get(key, key or "—")
    return ""


def filters_qs(
    *,
    tab: str = "",
    statuses: list[str] | None = None,
    q: str = "",
    group: str = "",
    grp: list[str] | None = None,
    sort: str = "",
    sdir: str = "",
    page: int = 0,
    sub_id: int | None = None,
    per_page: int | None = None,
) -> str:
    """Query-string с текущими фильтрами (для ссылок пагинации/действий)."""
    pairs: list[tuple[str, str]] = []
    if tab:
        pairs.append(("tab", tab))
    for s in statuses or []:
        pairs.append(("status", s))
    if q:
        pairs.append(("q", q))
    if group:
        pairs.append(("group", group))
    for g in grp or []:
        pairs.append(("grp", g))
    if sort:
        pairs.append(("sort", sort))
    if sdir:
        pairs.append(("dir", sdir))
    if page and page > 1:
        pairs.append(("page", str(page)))
    if sub_id:
        pairs.append(("sub_id", str(sub_id)))
    if per_page:
        pairs.append(("per_page", str(per_page)))
    return urlencode(pairs)


def base_ctx(request, active: str, title: str) -> dict[str, Any]:
    """Общий контекст шаблона: активный пункт, счётчик ошибок для топбара."""
    failed = 0
    stats: dict[str, Any] = {}
    try:
        stats = queries.posts_stats()
        failed = stats.get("counts", {}).get("failed", 0)
    except Exception:  # noqa: BLE001 — БД недоступна: топбар без счётчика
        pass
    return {
        "request": request,
        "active_page": active,
        "page_title": title,
        "failed_count": failed,
        "stats": stats,
        "cfg": config,
    }


TEMPLATE_GLOBALS: dict[str, Any] = {
    "icon": lambda name: Markup(icon(name)),
    "fmt_dt": fmt_dt,
    "fmt_size": fmt_size,
    "plural": plural,
    "status_label": lambda s: queries.STATUS_LABELS.get(s, s),
    "ft_label": lambda s: queries.FILE_TYPE_LABELS.get(s, s),
    "app_name": config.APP_NAME,
    "app_version": config.APP_VERSION,
}
