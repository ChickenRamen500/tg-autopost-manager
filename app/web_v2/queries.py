"""Слой чтения v2: все SELECT-запросы для страниц.

Запросы повторяют логику app/repositories/* (posts/queues/channels/routing/
gelbooru_subs/subscriptions/task_queue/app_settings), но выполняются синхронно
через stdlib sqlite3 — read-only, см. db.py.

Обозначения:
- scope: 'all' | 'inbox' | 'queued' | 'sent' | ('queue', id) — область списка постов;
- statuses: список статусов (None/[] = без фильтра);
- q: текстовый поиск (id / подпись / теги / источник);
- group_by: '' | 'queue' | 'source' | 'type'.
"""
from __future__ import annotations

import json
from typing import Any

from app.web_v2 import db

POST_STATUSES = (
    "new", "downloading", "pending", "sent", "failed", "duplicate", "possible_duplicate",
)

STATUS_LABELS = {
    "new": "Новый",
    "downloading": "Скачивается",
    "pending": "Ожидает отправки",
    "sent": "Отправлен",
    "failed": "Ошибка",
    "duplicate": "Дубликат",
    "possible_duplicate": "Возможный дубликат",
}

FILE_TYPE_LABELS = {
    "photo": "Фото", "video": "Видео", "gif": "GIF",
    "document": "Документ", "audio": "Аудио", "voice": "Голос",
}

_GROUP_EXPRS = {
    "queue": "queue_id",
    "source": "source_group_key(source_channel, source_type)",
    "type": "file_type",
}
_SORT_COLS = {"created": "created_at", "sent": "sent_at"}

_VIDEO_TYPES = {"video", "animation", "gif"}


# ---------------------------------------------------------------------------
# Вспомогательное
# ---------------------------------------------------------------------------

def _parse_post(p: dict[str, Any]) -> dict[str, Any]:
    raw = p.get("tags")
    if raw:
        try:
            p["tags"] = json.loads(raw)
        except (ValueError, TypeError):
            p["tags"] = []
    else:
        p["tags"] = []
    p["is_video"] = (p.get("file_type") or "photo") in _VIDEO_TYPES
    p["source_key"] = _source_key(p)
    return p


def _source_key(p: dict[str, Any]) -> str:
    from app.web_v2.source_groups import canonical_source_key

    return canonical_source_key(p.get("source_channel"), p.get("source_type"))


def _clean_statuses(values: list[str] | None) -> list[str]:
    return [v for v in (values or []) if v in POST_STATUSES]


def _statuses_clause(statuses: list[str] | None) -> tuple[str, list[str]]:
    valid = _clean_statuses(statuses)
    if not valid:
        return "", []
    return f"status IN ({','.join('?' * len(valid))})", valid


def _search_clause(q: str | None) -> tuple[str, list[str]]:
    """Текстовый поиск (новое в v2): id, подпись, теги, источник, URL."""
    q = (q or "").strip()
    if not q:
        return "", []
    like = f"%{q}%"
    conds = [
        "original_caption LIKE ?", "processed_caption LIKE ?", "tags LIKE ?",
        "source_url LIKE ?", "source_channel LIKE ?", "source_id LIKE ?",
    ]
    params = [like] * len(conds)
    if q.isdigit():
        conds.append("id = ?")
        params.append(int(q))
    return "(" + " OR ".join(conds) + ")", params


def _group_filter_clause(
    group_by: str | None, group_filter: list[str] | None
) -> tuple[str, list[Any]]:
    if not group_by or not group_filter:
        return "", []
    if group_by == "queue":
        ids: list[int] = []
        want_null = False
        for v in group_filter:
            if v == "none":
                want_null = True
            else:
                try:
                    ids.append(int(v))
                except (TypeError, ValueError):
                    continue
        if not ids and not want_null:
            return "", []
        conds, params = [], []
        if ids:
            conds.append(f"queue_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        if want_null:
            conds.append("queue_id IS NULL")
        return f"({' OR '.join(conds)})", params
    expr = _GROUP_EXPRS.get(group_by)
    if not expr:
        return "", []
    values = [v for v in group_filter if v]
    if not values:
        return "", []
    return f"{expr} IN ({','.join('?' * len(values))})", values


def _order_clause(
    group_by: str | None, sort_by: str | None, sort_dir: str | None,
    default_sort: str = "created",
) -> str:
    parts: list[str] = []
    if group_by in _GROUP_EXPRS:
        parts.append(f"{_GROUP_EXPRS[group_by]} ASC")
    col = _SORT_COLS.get(sort_by or "", "") or _SORT_COLS[default_sort]
    direction = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"
    if col == "sent_at":
        parts.append("(sent_at IS NULL) ASC")
    parts.append(f"{col} {direction}")
    parts.append(f"id {direction}")
    return ", ".join(parts)


def _scope_clause(scope: str | int | tuple) -> tuple[str, list[Any], str]:
    """WHERE-условие области + дефолтная сортировка. Возвращает (sql, params, def_sort)."""
    if scope == "all":
        return "", [], "created"
    if scope == "inbox":
        return "queue_id IS NULL AND status != 'sent'", [], "created"
    if scope == "queued":
        return "queue_id IS NOT NULL AND status != 'sent'", [], "created"
    if scope == "sent":
        return "", [], "sent"  # статус задаётся вызывающим (default ['sent'])
    if isinstance(scope, tuple) and scope[0] == "queue":
        return "queue_id = ?", [scope[1]], "created"
    return "", [], "created"


# ---------------------------------------------------------------------------
# Посты: списки
# ---------------------------------------------------------------------------

def posts_list(
    *,
    scope: str | tuple = "all",
    statuses: list[str] | None = None,
    default_statuses: list[str] | None = None,
    q: str | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Плоский список постов + total. Альбомы НЕ группируются (вкладка «Все» и пр.)."""
    scope_sql, scope_params, def_sort = _scope_clause(scope)
    st_sql, st_params = _statuses_clause(statuses or default_statuses or None)
    q_sql, q_params = _search_clause(q)
    g_sql, g_params = _group_filter_clause(group_by, group_filter)

    conds = [c for c in (scope_sql, st_sql, q_sql, g_sql) if c]
    params: list[Any] = [*scope_params, *st_params, *q_params, *g_params]
    where = (" WHERE " + " AND ".join(conds)) if conds else ""

    total = db.fetch_one(f"SELECT COUNT(*) AS c FROM posts{where}", params)["c"]
    order = _order_clause(group_by, sort_by, sort_dir, default_sort=def_sort)
    rows = db.fetch_all(
        f"SELECT * FROM posts{where} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    return [_parse_post(r) for r in rows], int(total)


def posts_inbox_grouped(
    *,
    statuses: list[str] | None = None,
    q: str | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
    sort_dir: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """«Входящие» с группировкой в альбомы (как старый list_inbox_grouped):
    пагинация по ГРУППАМ, альбом не разрывается между страницами."""
    direction = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"
    st_sql, st_params = _statuses_clause(statuses)
    q_sql, q_params = _search_clause(q)
    g_sql, g_params = _group_filter_clause(group_by, group_filter)
    conds = ["queue_id IS NULL", "status != 'sent'"] + [c for c in (st_sql, q_sql, g_sql) if c]
    base = " AND ".join(conds)
    params = [*st_params, *q_params, *g_params]

    anchors = db.fetch_all(
        f"SELECT COALESCE(media_group_id, 's:' || id) AS gkey, MIN(id) AS anchor_id "
        f"FROM posts WHERE {base} GROUP BY gkey ORDER BY anchor_id {direction} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    total = db.fetch_one(
        f"SELECT COUNT(*) AS c FROM (SELECT COALESCE(media_group_id, 's:' || id) AS gkey "
        f"FROM posts WHERE {base} GROUP BY gkey)",
        params,
    )["c"]
    if not anchors:
        return [], int(total)

    mgids = [r["gkey"] for r in anchors if not r["gkey"].startswith("s:")]
    single_ids = [r["anchor_id"] for r in anchors if r["gkey"].startswith("s:")]
    or_conds, or_params = [], []
    if mgids:
        or_conds.append(f"media_group_id IN ({','.join('?' * len(mgids))})")
        or_params.extend(mgids)
    if single_ids:
        or_conds.append(f"id IN ({','.join('?' * len(single_ids))})")
        or_params.extend(single_ids)
    rows = db.fetch_all(
        f"SELECT * FROM posts WHERE {base} AND ({' OR '.join(or_conds)}) "
        f"ORDER BY created_at DESC, id ASC",
        [*params, *or_params],
    )
    posts = [_parse_post(r) for r in rows]

    by_gkey: dict[str, dict[str, Any]] = {}
    for p in posts:
        mgid = p.get("media_group_id")
        gkey = mgid or f"s:{p['id']}"
        if gkey not in by_gkey:
            by_gkey[gkey] = {
                "gkey": gkey,
                "media_group_id": mgid,
                "posts": [],
                "count": 0,
                "first": p,
            }
        by_gkey[gkey]["posts"].append(p)
        by_gkey[gkey]["count"] += 1
    ordered = [by_gkey[r["gkey"]] for r in anchors if r["gkey"] in by_gkey]
    return ordered, int(total)


def posts_group_counts(
    *,
    scope: str | tuple = "all",
    statuses: list[str] | None = None,
    default_statuses: list[str] | None = None,
    q: str | None = None,
    group_by: str = "source",
) -> list[tuple[str, int]]:
    """Список групп + счётчики для фильтра групп (как старый list_group_counts)."""
    expr = _GROUP_EXPRS.get(group_by)
    if not expr:
        return []
    scope_sql, scope_params, _ = _scope_clause(scope)
    st_sql, st_params = _statuses_clause(statuses or default_statuses or None)
    q_sql, q_params = _search_clause(q)
    conds = [c for c in (scope_sql, st_sql, q_sql) if c]
    params: list[Any] = [*scope_params, *st_params, *q_params]
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    if group_by == "queue":
        select_expr = "CASE WHEN queue_id IS NULL THEN 'none' ELSE CAST(queue_id AS TEXT) END"
    else:
        select_expr = expr
    rows = db.fetch_all(
        f"SELECT {select_expr} AS gkey, COUNT(*) AS c FROM posts{where} GROUP BY gkey ORDER BY gkey ASC",
        params,
    )
    return [(str(r["gkey"]), int(r["c"])) for r in rows]


def posts_stats() -> dict[str, Any]:
    """Счётчики по статусам + всего + отправлено сегодня (для дашборда/чипов)."""
    rows = db.fetch_all("SELECT status, COUNT(*) AS c FROM posts GROUP BY status")
    counts = {r["status"]: int(r["c"]) for r in rows}
    total = sum(counts.values())
    sent_today = db.fetch_one(
        "SELECT COUNT(*) AS c FROM posts WHERE status='sent' AND sent_at >= date('now')"
    )["c"]
    inbox_total = db.fetch_one(
        "SELECT COUNT(*) AS c FROM posts WHERE queue_id IS NULL AND status != 'sent'"
    )["c"]
    queued_total = db.fetch_one(
        "SELECT COUNT(*) AS c FROM posts WHERE queue_id IS NOT NULL AND status != 'sent'"
    )["c"]
    return {
        "counts": counts,
        "total": total,
        "sent_today": int(sent_today),
        "inbox_total": int(inbox_total),
        "queued_total": int(queued_total),
    }


def post_get(post_id: int) -> dict[str, Any] | None:
    row = db.fetch_one("SELECT * FROM posts WHERE id = ?", (post_id,))
    return _parse_post(row) if row else None


def posts_by_ids(ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    rows = db.fetch_all(f"SELECT * FROM posts WHERE id IN ({ph})", ids)
    return {r["id"]: _parse_post(r) for r in rows}


def duplicate_refs(posts: list[dict[str, Any]]) -> None:
    """Добавляет к постам duplicate_of (пост-оригинал) — мутация на месте."""
    ref_ids = sorted({p["duplicate_of_id"] for p in posts if p.get("duplicate_of_id")})
    if not ref_ids:
        return
    originals = posts_by_ids(ref_ids)
    for p in posts:
        rid = p.get("duplicate_of_id")
        if rid:
            p["duplicate_of"] = originals.get(rid)


def inbox_recent(limit: int = 8) -> list[dict[str, Any]]:
    rows = db.fetch_all(
        "SELECT * FROM posts WHERE queue_id IS NULL AND status != 'sent' "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (limit,),
    )
    return [_parse_post(r) for r in rows]


def sent_recent(limit: int = 10) -> list[dict[str, Any]]:
    rows = db.fetch_all(
        "SELECT * FROM posts WHERE status = 'sent' ORDER BY sent_at DESC, id DESC LIMIT ?",
        (limit,),
    )
    return [_parse_post(r) for r in rows]


# ---------------------------------------------------------------------------
# Очереди / каналы / маршрутизация
# ---------------------------------------------------------------------------

def queues_list() -> list[dict[str, Any]]:
    rows = db.fetch_all(
        """
        SELECT q.*, c.name AS channel_name, c.tg_chat_id, c.username AS channel_username,
               (SELECT COUNT(*) FROM posts p WHERE p.queue_id = q.id AND p.status = 'pending') AS pending_count,
               (SELECT COUNT(*) FROM posts p WHERE p.queue_id = q.id AND p.status = 'failed') AS failed_count,
               (SELECT COUNT(*) FROM posts p WHERE p.queue_id = q.id AND p.status = 'sent') AS sent_count
        FROM queues q LEFT JOIN channels c ON c.id = q.channel_id
        ORDER BY q.created_at ASC
        """
    )
    return [dict(r) for r in rows]


def queue_get(queue_id: int) -> dict[str, Any] | None:
    return db.fetch_one(
        """
        SELECT q.*, c.name AS channel_name, c.tg_chat_id, c.username AS channel_username
        FROM queues q LEFT JOIN channels c ON c.id = q.channel_id
        WHERE q.id = ?
        """,
        (queue_id,),
    )


def channels_list() -> list[dict[str, Any]]:
    rows = db.fetch_all(
        """
        SELECT c.*,
               (SELECT COUNT(*) FROM queues q WHERE q.channel_id = c.id) AS queues_count,
               (SELECT COUNT(*) FROM posts p JOIN queues q2 ON p.queue_id = q2.id
                 WHERE q2.channel_id = c.id AND p.status = 'pending') AS pending_count
        FROM channels c ORDER BY c.created_at ASC
        """
    )
    return [dict(r) for r in rows]


def routing_rules() -> list[dict[str, Any]]:
    rows = db.fetch_all(
        """
        SELECT r.*, q.name AS target_queue_name, c.name AS target_channel_name
        FROM routing_rules r
        LEFT JOIN queues q ON q.id = r.target_queue_id
        LEFT JOIN channels c ON c.id = q.channel_id
        ORDER BY r.priority DESC, r.created_at ASC
        """
    )
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Worker / task_queue
# ---------------------------------------------------------------------------

def task_queue_counts() -> dict[str, int]:
    rows = db.fetch_all("SELECT status, COUNT(*) AS c FROM task_queue GROUP BY status")
    return {r["status"]: int(r["c"]) for r in rows}


def processing_posts() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Посты со страницы «Обработка»: (ждут, завершённые)."""
    waiting = db.fetch_all(
        "SELECT * FROM posts WHERE needs_processing = 1 AND processing_status "
        "IN ('pending', 'awaiting_decision', 'processing') ORDER BY created_at DESC, id DESC"
    )
    done = db.fetch_all(
        "SELECT * FROM posts WHERE needs_processing = 1 AND processing_status "
        "IN ('processed', 'failed', 'skipped') ORDER BY created_at DESC, id DESC LIMIT 200"
    )
    queues = {q["id"]: q["name"] for q in queues_list()}
    out_w, out_d = [], []
    for p in waiting:
        p = _parse_post(p)
        p["queue_name"] = queues.get(p.get("queue_id"))
        out_w.append(p)
    for p in done:
        p = _parse_post(p)
        p["queue_name"] = queues.get(p.get("queue_id"))
        out_d.append(p)
    return out_w, out_d


# ---------------------------------------------------------------------------
# Gelbooru
# ---------------------------------------------------------------------------

def gelbooru_new_posts(
    *, limit: int = 50, offset: int = 0, sub_id: int | None = None
) -> tuple[list[dict[str, Any]], int]:
    where = "s.status = 'new'"
    params: list[Any] = []
    if sub_id:
        where += " AND s.subscription_id = ?"
        params.append(sub_id)
    total = db.fetch_one(
        f"SELECT COUNT(*) AS c FROM gelbooru_seen_posts s WHERE {where}", params
    )["c"]
    rows = db.fetch_all(
        f"""
        SELECT s.*, sub.tags AS sub_tags FROM gelbooru_seen_posts s
        LEFT JOIN tag_subscriptions sub ON sub.id = s.subscription_id
        WHERE {where} ORDER BY s.post_id DESC LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    )
    return [dict(r) for r in rows], int(total)


def gelbooru_totals() -> tuple[int, int]:
    new = db.fetch_one("SELECT COUNT(*) AS c FROM gelbooru_seen_posts WHERE status='new'")["c"]
    sent = db.fetch_one("SELECT COUNT(*) AS c FROM gelbooru_seen_posts WHERE status='sent'")["c"]
    return int(new), int(sent)


def gelbooru_subs() -> list[dict[str, Any]]:
    rows = db.fetch_all(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM gelbooru_seen_posts g
                 WHERE g.subscription_id = s.id AND g.status = 'new') AS new_count,
               (SELECT COUNT(*) FROM gelbooru_seen_posts g
                 WHERE g.subscription_id = s.id) AS seen_count
        FROM tag_subscriptions s ORDER BY s.created_at ASC
        """
    )
    queues = {q["id"]: q["name"] for q in queues_list()}
    subs = []
    for r in rows:
        s = dict(r)
        raw = s.get("tags")
        try:
            s["tags"] = json.loads(raw) if raw else []
        except (ValueError, TypeError):
            s["tags"] = str(raw or "").split()
        s["queue_name"] = queues.get(s.get("default_queue_id"))
        subs.append(s)
    return subs


def gelbooru_blacklist() -> list[dict[str, Any]]:
    return db.fetch_all(
        "SELECT * FROM gelbooru_blacklist_tags ORDER BY created_at ASC"
    )


# ---------------------------------------------------------------------------
# Настройки (app_settings; .env-дефолты подмешивает вызывающий код)
# ---------------------------------------------------------------------------

def app_settings_all() -> dict[str, str]:
    rows = db.fetch_all("SELECT key, value FROM app_settings")
    return {r["key"]: (r["value"] or "") for r in rows}


def users_count() -> int:
    try:
        return db.fetch_one("SELECT COUNT(*) AS c FROM users")["c"]
    except Exception:  # noqa: BLE001 — таблицы может не быть (старая БД)
        return 0
