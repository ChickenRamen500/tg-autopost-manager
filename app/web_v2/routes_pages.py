"""HTML-страницы v2 (чтение — из БД напрямую, живые данные — через прокси).
"""
from __future__ import annotations

import json
import math
import os
from typing import Any
from urllib.parse import quote as _urlquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool as rt
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.web_v2 import config, helpers, queries
from app.web_v2.auth import verify_user
from app.web_v2.helpers import base_ctx, filters_qs, post_decor
from app.web_v2.proxy import UpstreamError, request_json

router = APIRouter(dependencies=[Depends(verify_user)])

templates = Jinja2Templates(directory=str(config.BASE_DIR / "app" / "web_v2" / "templates"))
templates.env.globals.update(helpers.TEMPLATE_GLOBALS)

PAGE_SIZE = config.PAGE_SIZE

# --- Вкладки страницы «Посты» (объединение старых /posts + /inbox + /sent) ---
POST_TABS = (
    ("all", "Все"),
    ("inbox", "Входящие"),
    ("queued", "В очередях"),
    ("sent", "Отправленные"),
    ("errors", "Ошибки"),
    ("dups", "Дубликаты"),
)
_TAB_DEFAULTS: dict[str, list[str]] = {
    "sent": ["sent"], "errors": ["failed"], "dups": ["duplicate", "possible_duplicate"],
}
GROUP_FULL = (("queue", "по очереди"), ("source", "по источнику"), ("type", "по типу"))
GROUP_NO_QUEUE = (("source", "по источнику"), ("type", "по типу"))
SORT_BOTH = (("created", "по дате добавления"), ("sent", "по дате отправки"))
SORT_CREATED = (("created", "по дате добавления"),)


def _msg(request: Request) -> tuple[str, str]:
    """(flash-сообщение, тип ok|err) из query-string."""
    return (
        request.query_params.get("msg", ""),
        request.query_params.get("err", ""),
    )


def _build_url(base: str, fqs: str, extra: str = "") -> str:
    parts = [p for p in (fqs, extra) if p]
    return base + ("?" + "&".join(parts) if parts else "")


def _pagination_urls(page: int, pages: int, base: str, fqs: str) -> list[dict[str, Any]]:
    if pages <= 1:
        return []
    window = {1, 2, pages - 1, pages, page - 2, page - 1, page, page + 1, page + 2}
    seq = sorted(p for p in window if 1 <= p <= pages)
    out: list[dict[str, Any]] = []
    prev = 0
    for p in seq:
        if p - prev > 1:
            out.append({"ellipsis": True})
        out.append({
            "page": p,
            "href": _build_url(base, fqs, f"page={p}" if p > 1 else ""),
            "current": p == page,
        })
        prev = p
    return out


# ---------------------------------------------------------------------------
# Дашборд
# ---------------------------------------------------------------------------

@router.get("/")
async def dashboard(request: Request):
    stats = await rt(queries.posts_stats)
    queues = await rt(queries.queues_list)
    tq = await rt(queries.task_queue_counts)
    inbox = await rt(queries.inbox_recent, 8)
    sent = await rt(queries.sent_recent, 8)
    post_decor(inbox)
    post_decor(sent)

    worker: dict[str, Any] = {"status": "unknown"}
    try:
        worker = await request_json("GET", "/health/worker")
    except UpstreamError:
        worker = {"status": "unreachable"}

    msg, err = _msg(request)
    ctx = {
        **base_ctx(request, "dashboard", "Обзор"),
        "stats": stats,
        "queues": queues,
        "queues_by_id": {q["id"]: q for q in queues},
        "task_queue": tq,
        "inbox": inbox,
        "sent": sent,
        "worker": worker,
        "msg": msg,
        "err": err,
    }
    return templates.TemplateResponse(request, "pages/dashboard.html", ctx)


# ---------------------------------------------------------------------------
# Посты (объединённая библиотека)
# ---------------------------------------------------------------------------

async def _posts_page(
    request: Request,
    *,
    scope: str | tuple,
    tab: str,
    default_statuses: list[str] | None,
    grouped: bool,
    group_options: tuple,
    active: str,
    title: str,
    template: str,
    extra: dict[str, Any] | None = None,
):
    statuses = [s for s in request.query_params.getlist("status") if s in queries.POST_STATUSES]
    eff_statuses = statuses or default_statuses or []
    q = (request.query_params.get("q") or "").strip()
    group = request.query_params.get("group") or ""
    if group not in dict(group_options):
        group = ""
    grp = request.query_params.getlist("grp")
    sort = request.query_params.get("sort") or ""
    sort_opts = SORT_CREATED if tab == "inbox" else SORT_BOTH
    if sort not in dict(sort_opts):
        sort = "sent" if (tab == "sent" and "sent" in dict(sort_opts)) else "created"
    sdir = request.query_params.get("dir") or "desc"
    if sdir not in ("asc", "desc"):
        sdir = "desc"
    page = max(1, int(request.query_params.get("page") or 1))

    if grouped:
        groups, total = await rt(
            queries.posts_inbox_grouped,
            statuses=eff_statuses or None,
            q=q,
            group_by=group or None,
            group_filter=grp or None,
            sort_dir=sdir,
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
        )
        for g in groups:
            post_decor(g["posts"])
            g["retryable"] = any(p["retryable"] for p in g["posts"])
            g["bulk_target"] = (
                f"group:{g['media_group_id']}" if g["media_group_id"] else f"post:{g['first']['id']}"
            )
        items: list[dict[str, Any]] = groups
    else:
        posts, total = await rt(
            queries.posts_list,
            scope=scope,
            statuses=eff_statuses or None,
            q=q,
            group_by=group or None,
            group_filter=grp or None,
            sort_by=sort,
            sort_dir=sdir,
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
        )
        post_decor(posts)
        items = posts

    queues = await rt(queries.queues_list)
    queues_by_id = {q_["id"]: q_ for q_ in queues}

    # Секции группировки
    sections: list[dict[str, Any]] = [{"label": "", "items": items, "posts": _flat(items, grouped)}]
    if group:
        sections = _sections(items, group, grouped, queues_by_id)

    group_filter_items: list[dict[str, Any]] = []
    if group:
        counts = await rt(
            queries.posts_group_counts,
            scope=scope,
            statuses=eff_statuses or None,
            q=q,
            group_by=group,
        )
        group_filter_items = [
            {
                "value": k,
                "label": helpers.group_label(k, group, queues_by_id),
                "count": c,
                "checked": k in grp,
            }
            for k, c in counts
        ]
        group_filter_items.sort(key=lambda it: (-it["count"], it["label"].lower()))

    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = max(1, min(page, pages))

    fqs = filters_qs(
        tab=tab, statuses=statuses, q=q, group=group, grp=grp or None,
        sort=sort if sort != "created" else "", sdir=sdir if sdir != "desc" else "",
    )
    base_path = request.url.path
    if not (base_path.startswith("/queues/") or base_path == "/posts"):
        base_path = "/posts"

    # Чипы статусов (ссылки-переключатели формируются как чекбоксы в форме фильтров)
    chips_statuses = queries.POST_STATUSES if tab != "inbox" else tuple(
        s for s in queries.POST_STATUSES if s != "sent"
    )
    msg, err = _msg(request)
    stats = await rt(queries.posts_stats)
    status_chips = [
        {
            "value": s,
            "label": queries.STATUS_LABELS[s],
            "count": stats.get("counts", {}).get(s, 0),
            "active": s in eff_statuses,
        }
        for s in chips_statuses
    ]
    ctx = {
        **base_ctx(request, active, title),
        "items": items,
        "sections": sections,
        "grouped": grouped,
        "queues": queues,
        "queues_by_id": queues_by_id,
        "tabs": POST_TABS,
        "tab": tab,
        "statuses": statuses,
        "eff_statuses": eff_statuses,
        "q": q,
        "group": group,
        "group_options": group_options,
        "group_filter_items": group_filter_items,
        "grp": grp,
        "sort_options": sort_opts,
        "sort": sort,
        "sdir": sdir,
        "total": total,
        "page": page,
        "pages": pages,
        "pagination": _pagination_urls(page, pages, base_path, fqs),
        "fqs": fqs,
        "status_chips": status_chips,
        "defaults_active": bool(default_statuses and not statuses),
        "tab_counts": {
            "all": stats.get("total", 0),
            "inbox": stats.get("inbox_total", 0),
            "queued": stats.get("queued_total", 0),
            "sent": stats.get("counts", {}).get("sent", 0),
            "errors": stats.get("counts", {}).get("failed", 0),
            "dups": stats.get("counts", {}).get("duplicate", 0)
            + stats.get("counts", {}).get("possible_duplicate", 0),
        },
        "back_url": request.url.path + (("?" + request.url.query) if request.url.query else ""),
        "page_size": PAGE_SIZE,
        "msg": msg,
        "err": err,
        "stats_counts": stats.get("counts", {}),
        "scope_label": extra.pop("scope_label", "") if extra else "",
        **(extra or {}),
    }
    return templates.TemplateResponse(request, template, ctx)


def _flat(items: list[dict[str, Any]], grouped: bool) -> list[dict[str, Any]]:
    if not grouped:
        return items
    out: list[dict[str, Any]] = []
    for g in items:
        out.extend(g["posts"])
    return out


def _sections(
    items: list[dict[str, Any]], group_by: str, grouped: bool,
    queues_by_id: dict[int, Any],
) -> list[dict[str, Any]]:
    def key_of(it: dict[str, Any]) -> str:
        first = it["first"] if grouped else it
        if group_by == "queue":
            return "none" if not first.get("queue_id") else str(first["queue_id"])
        if group_by == "source":
            return first.get("source_key") or "—"
        return first.get("file_type") or "—"

    out: list[dict[str, Any]] = []
    cur = None
    for it in items:
        k = key_of(it)
        if k != cur:
            cur = k
            out.append({
                "label": helpers.group_label(k, group_by, queues_by_id),
                "items": [],
                "posts": _flat([it], grouped),
            })
        out[-1]["items"].append(it)
        out[-1]["posts"] = _flat(out[-1]["items"], grouped)
    return out


@router.get("/posts")
async def posts_page(request: Request):
    tab = request.query_params.get("tab") or "all"
    if tab not in dict(POST_TABS):
        tab = "all"
    defaults = _TAB_DEFAULTS.get(tab)
    grouped = tab == "inbox"
    scope = "inbox" if tab == "inbox" else ("queued" if tab == "queued" else "all")
    group_options = GROUP_NO_QUEUE if tab == "inbox" else GROUP_FULL
    return await _posts_page(
        request, scope=scope, tab=tab, default_statuses=defaults, grouped=grouped,
        group_options=group_options, active="posts", title="Посты",
        template="pages/posts.html",
    )


# ---------------------------------------------------------------------------
# Очереди
# ---------------------------------------------------------------------------

@router.get("/queues")
async def queues_page(request: Request):
    queues = await rt(queries.queues_list)
    channels = await rt(queries.channels_list)
    msg, err = _msg(request)
    ctx = {
        **base_ctx(request, "queues", "Очереди"),
        "queues": queues,
        "channels": channels,
        "msg": msg,
        "err": err,
    }
    return templates.TemplateResponse(request, "pages/queues.html", ctx)


@router.get("/queues/{queue_id}")
async def queue_detail_page(request: Request, queue_id: int):
    q = await rt(queries.queue_get, queue_id)
    if q is None:
        raise HTTPException(status_code=404, detail=f"Очередь #{queue_id} не найдена")
    queues = await rt(queries.queues_list)
    row = next((r for r in queues if r["id"] == queue_id), {})
    channels = await rt(queries.channels_list)
    return await _posts_page(
        request,
        scope=("queue", queue_id),
        tab="",
        default_statuses=None,
        grouped=False,
        group_options=GROUP_NO_QUEUE,
        active="queues",
        title=q["name"],
        template="pages/queue_detail.html",
        extra={
            "queue": q,
            "queue_stats": row,
            "all_queues": queues,
            "channels": channels,
            "scope_label": "Очередь",
        },
    )


# ---------------------------------------------------------------------------
# Обработка видео
# ---------------------------------------------------------------------------

@router.get("/processing")
async def processing_page(request: Request):
    waiting, done = await rt(queries.processing_posts)
    for p in waiting + done:
        p["preview"] = helpers.preview_entry(p)
    msg, err = _msg(request)
    ctx = {
        **base_ctx(request, "processing", "Обработка"),
        "waiting": waiting,
        "done": done,
        "counts": {
            "waiting": len(waiting),
            "processing_now": sum(1 for p in waiting if p.get("processing_status") == "processing"),
            "done": len(done),
        },
        "queues": await rt(queries.queues_list),
        "msg": msg,
        "err": err,
    }
    return templates.TemplateResponse(request, "pages/processing.html", ctx)


@router.get("/processing/{post_id}")
async def processing_editor_page(request: Request, post_id: int):
    p = await rt(queries.post_get, post_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"Пост #{post_id} не найден")
    if not p.get("needs_processing"):
        return RedirectResponse(
            f"/processing?err={_urlquote(f'Пост #{post_id} не требует обработки')}",
            status_code=303,
        )
    config_json: dict[str, Any] = {}
    if p.get("processing_config"):
        try:
            config_json = json.loads(p["processing_config"])
        except (ValueError, TypeError):
            config_json = {}
    q = None
    if p.get("queue_id"):
        q = await rt(queries.queue_get, p["queue_id"])
    is_image = p.get("file_type") == "photo"
    if not is_image and p.get("file_path"):
        ext = os.path.splitext(str(p["file_path"]))[1].lower()
        is_image = ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".avif")
    msg, err = _msg(request)
    ctx = {
        **base_ctx(request, "processing", "Обработка видео"),
        "post": p,
        "queue": q,
        "config": config_json,
        "is_image": is_image,
        "msg": msg,
        "err": err,
    }
    return templates.TemplateResponse(request, "pages/processing_editor.html", ctx)


# ---------------------------------------------------------------------------
# Gelbooru
# ---------------------------------------------------------------------------

@router.get("/gelbooru")
async def gelbooru_page(
    request: Request,
    tab: str = "new",
    page: int = 1,
    sub_id: int | None = None,
    per_page: int = 50,
    msg: str = "",
):
    if tab not in ("new", "subs", "blacklist"):
        tab = "new"
    if per_page not in config.GELBOORU_PP:
        per_page = 50

    seen: list[dict[str, Any]] = []
    seen_total = 0
    pages = 1
    if tab == "new":
        seen, seen_total = await rt(
            queries.gelbooru_new_posts,
            limit=per_page,
            offset=(max(1, page) - 1) * per_page,
            sub_id=sub_id,
        )
        pages = max(1, math.ceil(seen_total / per_page))
        page = max(1, min(page, pages))
        if len(seen) != min(per_page, seen_total - (page - 1) * per_page) and page > 1:
            # страница клампилась (?page=999) — перечитываем данные
            seen, _ = await rt(
                queries.gelbooru_new_posts,
                limit=per_page,
                offset=(page - 1) * per_page,
                sub_id=sub_id,
            )

    new_total, sent_total = await rt(queries.gelbooru_totals)
    subs = await rt(queries.gelbooru_subs) if tab == "subs" else []
    active_subs = await rt(queries.gelbooru_subs) if tab == "new" else []
    active_subs = [s for s in active_subs if s.get("is_active")]
    blacklist = await rt(queries.gelbooru_blacklist) if tab == "blacklist" else []
    queues = await rt(queries.queues_list)
    queues_active = [q_ for q_ in queues if q_.get("is_active")]

    ctx = {
        **base_ctx(request, "gelbooru", "Gelbooru"),
        "tab": tab,
        "msg": msg or request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
        "sub_id": sub_id,
        "new_total": new_total,
        "sent_total": sent_total,
        "seen": seen,
        "seen_total": seen_total,
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "per_page_choices": config.GELBOORU_PP,
        "subs": subs,
        "active_subs": active_subs,
        "blacklist": blacklist,
        "queues": queues_active,
        "pagination": _pagination_urls(
            page, pages, "/gelbooru",
            filters_qs(sub_id=sub_id, per_page=per_page if per_page != 50 else None),
        ),
    }
    return templates.TemplateResponse(request, "pages/gelbooru.html", ctx)


# ---------------------------------------------------------------------------
# Локальные файлы (браузер — целиком через прокси к старому приложению)
# ---------------------------------------------------------------------------

@router.get("/files")
async def files_page(request: Request):
    queues = await rt(queries.queues_list)
    ctx = {
        **base_ctx(request, "files", "Локальные файлы"),
        "queues": queues,
        "msg": request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
    }
    return templates.TemplateResponse(request, "pages/files.html", ctx)


# ---------------------------------------------------------------------------
# Каналы / Маршрутизация / Настройки
# ---------------------------------------------------------------------------

@router.get("/channels")
async def channels_page(request: Request):
    channels = await rt(queries.channels_list)
    ctx = {
        **base_ctx(request, "channels", "Каналы"),
        "channels": channels,
        "msg": request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
    }
    return templates.TemplateResponse(request, "pages/channels.html", ctx)


@router.get("/routing")
async def routing_page(request: Request):
    rules = await rt(queries.routing_rules)
    queues = await rt(queries.queues_list)
    ctx = {
        **base_ctx(request, "routing", "Маршрутизация"),
        "rules": rules,
        "queues": queues,
        "source_types": [
            ("any", "Любой"), ("gelbooru", "Gelbooru"), ("danbooru", "Danbooru"),
            ("pixiv", "Pixiv"), ("pikabu", "Pikabu"), ("xcom", "X.com"),
            ("telegram_channel", "Telegram-канал"),
        ],
        "msg": request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
    }
    return templates.TemplateResponse(request, "pages/routing.html", ctx)


def _env_default(name: str, fallback: str) -> str:
    return (os.environ.get(name) or fallback).strip()


def _clamp_int(raw: str | None, default: int, lo: int, hi: int) -> int:
    try:
        v = int(float(str(raw or "").strip()))
    except (ValueError, TypeError):
        return default
    return max(lo, min(v, hi))


@router.get("/settings")
async def settings_page(request: Request):
    st = await rt(queries.app_settings_all)

    def cur(key: str, env_name: str, env_default: str, lo: int, hi: int, cast=int):
        default_raw = _env_default(env_name, env_default)
        try:
            default_v = cast(default_raw)
        except (ValueError, TypeError):
            default_v = cast(env_default)
        raw = st.get(key, "")
        if raw == "" or raw is None:
            return default_v
        try:
            v = cast(float(raw)) if cast is float else int(float(raw))
        except (ValueError, TypeError):
            return default_v
        v = max(lo, min(int(v) if cast is int else round(v, 2), hi))
        if cast is float and v == int(v):
            return int(v)
        return v

    def cur_bool(key: str, env_default: bool) -> bool:
        raw = st.get(key, "")
        if raw == "":
            return env_default
        return raw not in ("0", "false", "no", "off", "")

    fields = {
        "download_timeout": cur("worker_download_timeout_seconds", "WORKER_DOWNLOAD_TIMEOUT_SECONDS", "120", 5, 3600, int),
        "download_attempts": cur("worker_max_attempts", "WORKER_MAX_ATTEMPTS", "3", 1, 10, int),
        "retry_delay": cur("worker_retry_delay_seconds", "", "30", 0, 3600, int),
        "stale_timeout": cur("worker_stale_timeout_minutes", "WORKER_STALE_TIMEOUT_MINUTES", "30", 1, 1440, int),
        "send_attempts": cur("max_send_attempts", "MAX_SEND_ATTEMPTS", "3", 1, 10, int),
        "send_throttle": cur("send_throttle_seconds", "SEND_THROTTLE_SECONDS", "1.1", 0.3, 120.0, float),
        "uncertain_delay": cur("network_uncertain_retry_delay", "NETWORK_UNCERTAIN_RETRY_DELAY", "30", 1.0, 600.0, float),
        "phash_distance": cur("phash_max_distance", "PHASH_MAX_DISTANCE", "5", 0, 32, int),
    }
    notify_threshold = st.get("notify_threshold", "5")

    ctx = {
        **base_ctx(request, "settings", "Настройки"),
        "f": fields,
        "phash_enabled": cur_bool("phash_enabled", True),
        "ask_video_dm": cur_bool("ask_video_processing_dm", True),
        "auto_delete_files": cur_bool(
            "auto_delete_sent_files",
            _env_default("AUTO_DELETE_SENT_FILES", "1") not in ("0", "false", "no", "off"),
        ),
        "restart_hours": st.get("restart_interval_hours", "0"),
        "notify_threshold": _clamp_int(notify_threshold, 5, 0, 1000),
        "msg": request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
    }
    return templates.TemplateResponse(request, "pages/settings.html", ctx)
