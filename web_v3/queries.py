"""Запросы данных для web_v3 («Обзор»/«Посты»/«Очереди»/«Gelbooru»/«Настройки»).

Архитектура — как у app/web_v2/queries.py: read-only SQL к общей БД (соединение
держит web_v3.core.ensure_db через singleton app.db.database), поверх штатных
app.repositories где функции уже есть.

Появился в v0.4.87-фикс: web_v3/app.py вызывал несуществующие функции
(app.repositories.posts.get_dashboard_stats / list_posts,
app.repositories.gelbooru_subs.list_subs / list_seen_posts,
app.services.runtime_settings.get_all) и страницы падали 500.
"""
from __future__ import annotations

import json
from typing import Any

from app.db import get_db
from app.repositories import posts as posts_repo
from app.repositories import queues as queues_repo


# ============================================================================
# Дашборд («Обзор»)
# ============================================================================
async def dashboard_stats() -> dict[str, Any]:
    """Сводка для страницы «Обзор»: статусы, отправлено сегодня, дубли.

    pending — ждут отправки (new + downloading + pending, все очереди и inbox);
    sent_today — отправлено сегодня (sent_at >= date('now')); failed — ошибки;
    duplicates — duplicate + possible_duplicate. counts/total — сырое
    распределение по статусам (как posts_stats() в web_v2/queries.py).
    """
    db = get_db()
    cur = await db.execute("SELECT status, COUNT(*) AS c FROM posts GROUP BY status")
    rows = await cur.fetchall()
    await cur.close()
    counts = {r["status"]: int(r["c"]) for r in rows}

    cur = await db.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE status = 'sent' AND sent_at >= date('now')"
    )
    row = await cur.fetchone()
    await cur.close()

    return {
        "counts": counts,
        "total": sum(counts.values()),
        "pending": counts.get("new", 0) + counts.get("downloading", 0) + counts.get("pending", 0),
        "sent_today": int(row["c"]) if row else 0,
        "failed": counts.get("failed", 0),
        "duplicates": counts.get("duplicate", 0) + counts.get("possible_duplicate", 0),
    }


# ============================================================================
# Посты («Посты»/«Архив»/«Ошибки»/«Дубли»)
# ============================================================================
async def list_posts(
    limit: int = 50,
    offset: int = 0,
    *,
    queue_id: int | None = None,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Посты + total одним вызовом — обёртка над list_all/count_all
    (или list_queue_posts/count_queue_posts, если задан queue_id).

    Фильтры/сортировка — те же, что у обёрнутых функций (v0.4.84/85).
    """
    if queue_id is None:
        items = await posts_repo.list_all(
            limit=limit, offset=offset,
            statuses=statuses, group_by=group_by, group_filter=group_filter,
            sort_by=sort_by, sort_dir=sort_dir,
        )
        total = await posts_repo.count_all(
            statuses=statuses, group_by=group_by, group_filter=group_filter,
        )
    else:
        items = await posts_repo.list_queue_posts(
            queue_id, limit=limit, offset=offset,
            statuses=statuses, group_by=group_by, group_filter=group_filter,
            sort_by=sort_by, sort_dir=sort_dir,
        )
        total = await posts_repo.count_queue_posts(
            queue_id, statuses=statuses, group_by=group_by, group_filter=group_filter,
        )
    return items, total


# ============================================================================
# Очереди (+ каналы/маршруты)
# ============================================================================
async def queues_with_counts() -> list[dict[str, Any]]:
    """Очереди + счётчики постов (pending/failed/sent) — как queues_list()
    в web_v2/queries.py. list_queues() счётчиков не считает, а колонка
    «Постов» без них всегда показывает 0.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT q.*, c.name AS channel_name, c.tg_chat_id, c.username AS channel_username,
               (SELECT COUNT(*) FROM posts p WHERE p.queue_id = q.id AND p.status = 'pending') AS pending_count,
               (SELECT COUNT(*) FROM posts p WHERE p.queue_id = q.id AND p.status = 'failed') AS failed_count,
               (SELECT COUNT(*) FROM posts p WHERE p.queue_id = q.id AND p.status = 'sent') AS sent_count
        FROM queues q LEFT JOIN channels c ON c.id = q.channel_id
        ORDER BY q.created_at ASC
        """
    )
    rows = await cur.fetchall()
    await cur.close()
    return [dict(r) for r in rows]


# ============================================================================
# Gelbooru
# ============================================================================
def _parse_tags(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except (json.JSONDecodeError, TypeError):
        return str(raw).split()


async def gelbooru_subscriptions() -> list[dict[str, Any]]:
    """Все подписки (включая на паузе) для блока «Подписки» на /gelbooru —
    как gelbooru_subs() в web_v2/queries.py.

    tags распарсены в список; queue_name — по default_queue_id;
    interval_hours — alias check_interval_hours (как ждёт шаблон v3);
    new_count/seen_count — счётчики найденных постов для сводки.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM gelbooru_seen_posts g
                 WHERE g.subscription_id = s.id AND g.status = 'new') AS new_count,
               (SELECT COUNT(*) FROM gelbooru_seen_posts g
                 WHERE g.subscription_id = s.id) AS seen_count
        FROM tag_subscriptions s
        ORDER BY s.created_at ASC
        """
    )
    rows = await cur.fetchall()
    await cur.close()
    if not rows:
        return []

    queues_by_id = {q["id"]: q for q in await queues_repo.list_queues()}
    subs: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["tags"] = _parse_tags(d.get("tags"))
        q = queues_by_id.get(d.get("default_queue_id"))
        d["queue_name"] = q["name"] if q else None
        d["interval_hours"] = d.get("check_interval_hours")
        subs.append(d)
    return subs


async def gelbooru_seen_posts(limit: int = 100, status: str = "new") -> list[dict[str, Any]]:
    """Seen-посты всех подписок — блок «Найденные посты» на /gelbooru.

    По умолчанию только status='new' (ждут решения «Отправить/Пропустить»),
    свежие сверху. tags распарсены в список; sub_id — alias поля
    subscription_id (как ждёт шаблон v3).
    """
    db = get_db()
    cur = await db.execute(
        "SELECT * FROM gelbooru_seen_posts WHERE status = ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (status, limit),
    )
    rows = await cur.fetchall()
    await cur.close()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["tags"] = _parse_tags(d.get("tags"))
        d["sub_id"] = d.get("subscription_id")
        out.append(d)
    return out


# ============================================================================
# Настройки
# ============================================================================
async def settings_all() -> dict[str, Any]:
    """Все runtime-настройки одним словарём — форма страницы «Настройки».

    Ключи — как в шаблоне v3 (download_timeout / download_attempts / ...);
    значения читаются штатными геттерами app.services.runtime_settings —
    уже проклампленные и с .env-фолбэком, как их читает бот.
    """
    from app.repositories import app_settings as app_settings_repo
    from app.services import runtime_settings as rt

    return {
        "download_timeout": await rt.worker_download_timeout_seconds(),
        "download_attempts": await rt.worker_max_attempts(),
        "retry_delay": await rt.worker_retry_delay_seconds(),
        "stale_timeout": await rt.worker_stale_timeout_minutes(),
        "send_attempts": await rt.max_send_attempts(),
        "send_throttle": await rt.send_throttle_seconds(),
        "uncertain_delay": await rt.network_uncertain_retry_delay(),
        "notify_threshold": await app_settings_repo.get_notify_threshold(),
        "phash_enabled": await rt.phash_enabled(),
        "phash_distance": await rt.phash_max_distance(),
        "auto_delete_files": await rt.auto_delete_sent_files(),
        "ask_video_dm": await rt.ask_video_processing_dm(),
    }
