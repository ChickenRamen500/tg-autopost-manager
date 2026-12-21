"""FastAPI приложение v3 (порт 8003) — новый профессиональный дизайн.

Меню: Обзор, Очереди (+ Каналы/Маршруты), Посты (Все/Входящие/Архив/Ошибки/Дубли),
Обработка, Gelbooru, Файлы, Настройки.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from web_v3 import queries
from web_v3.core import (
    attach_duplicate_refs,
    close_db,
    decorate_post,
    ensure_db,
    flash,
    group_filter_items,
    paginate,
    sections_flat,
    sections_groups,
    verify_user,
)
from web_v3.proxy import proxy_action, proxy_json, proxy_stream

log = logging.getLogger("web_v3")

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("web_v3: запуск")
    await ensure_db()
    yield
    await close_db()
    log.info("web_v3: остановка")


app = FastAPI(title="TG Media Queue v3", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _ctx(request: Request, **extra: Any) -> dict[str, Any]:
    """Базовый контекст для всех страниц."""
    return {"request": request, "flash": flash(request), "current_path": request.url.path, **extra}


# ============================================================================
# ОБЗОР (дашборд)
# ============================================================================
@app.get("/", response_class=HTMLResponse)
async def page_dashboard(request: Request, _user: str = Depends(verify_user)) -> Any:
    db_ok = await ensure_db()
    if not db_ok:
        return templates.TemplateResponse(
            request, "pages/dashboard.html",
            _ctx(request, db_ok=False, stats=None, queues=[], channels=[]),
        )
    from app.repositories import channels as channels_repo
    stats = await queries.dashboard_stats()
    q_list = await queries.queues_with_counts()
    ch_list = await channels_repo.list_channels()
    return templates.TemplateResponse(
        request, "pages/dashboard.html",
        _ctx(request, db_ok=True, stats=stats, queues=q_list, channels=ch_list),
    )


# ============================================================================
# ОЧЕРЕДИ (+ вкладки Каналы/Маршруты)
# ============================================================================
@app.get("/queues", response_class=HTMLResponse)
async def page_queues(request: Request, tab: str = "queues", _user: str = Depends(verify_user)) -> Any:
    db_ok = await ensure_db()
    if not db_ok:
        return templates.TemplateResponse(request, "pages/queues.html", _ctx(request, db_ok=False, tab=tab, queues=[], channels=[], rules=[]))
    from app.repositories import channels as channels_repo, routing as routing_repo
    q_list = await queries.queues_with_counts()
    ch_list = await channels_repo.list_channels() if tab == "channels" else []
    r_list = await routing_repo.list_rules() if tab == "routing" else []
    queues_by_id = {q["id"]: q for q in q_list}
    for r in r_list:
        q = queues_by_id.get(r.get("target_queue_id"))
        r["queue_name"] = q["name"] if q else f"Очередь #{r.get('target_queue_id')}"
    return templates.TemplateResponse(
        request, "pages/queues.html",
        _ctx(request, db_ok=True, tab=tab, queues=q_list, channels=ch_list, rules=r_list),
    )


# ============================================================================
# ПОСТЫ (Все/Входящие/Архив/Ошибки/Дубли)
# ============================================================================
@app.get("/posts", response_class=HTMLResponse)
async def page_posts(
    request: Request,
    scope: str = "all",
    page: int = 1,
    group: str = "",
    grp: list[str] | None = None,
    status: list[str] | None = None,
    sort: str = "",
    dir: str = "desc",
    _user: str = Depends(verify_user),
) -> Any:
    db_ok = await ensure_db()
    if not db_ok:
        return templates.TemplateResponse(request, "pages/posts.html", _ctx(request, db_ok=False, scope=scope, posts=[], total=0))
    from app.repositories import posts as posts_repo, queues as queues_repo
    q_list = await queues_repo.list_queues()
    queues_by_id = {q["id"]: q for q in q_list}
    statuses = [s for s in (status or []) if s]
    group_filter = [g for g in (grp or []) if g]
    if scope == "inbox":
        groups, total = await posts_repo.list_inbox_grouped(50, (page - 1) * 50, statuses=statuses or None, group_by=group or None, group_filter=group_filter or None, sort_dir=dir)
        sections = sections_groups(groups, group, queues_by_id)
    elif scope == "sent":
        posts, total = await queries.list_posts(50, (page - 1) * 50, queue_id=None, statuses=["sent"], group_by=group or None, group_filter=group_filter or None, sort_dir=dir)
        await attach_duplicate_refs(posts)
        for p in posts:
            decorate_post(p, queues_by_id)
        sections = sections_flat(posts, group, queues_by_id)
    elif scope == "errors":
        posts, total = await queries.list_posts(50, (page - 1) * 50, queue_id=None, statuses=["failed"], group_by=group or None, group_filter=group_filter or None, sort_dir=dir)
        for p in posts:
            decorate_post(p, queues_by_id)
        sections = sections_flat(posts, group, queues_by_id)
    elif scope == "duplicates":
        posts, total = await queries.list_posts(50, (page - 1) * 50, queue_id=None, statuses=["duplicate", "possible_duplicate"], group_by=group or None, group_filter=group_filter or None, sort_dir=dir)
        await attach_duplicate_refs(posts)
        for p in posts:
            decorate_post(p, queues_by_id)
        sections = sections_flat(posts, group, queues_by_id)
    else:  # all
        posts, total = await queries.list_posts(50, (page - 1) * 50, queue_id=None, statuses=statuses or None, group_by=group or None, group_filter=group_filter or None, sort_dir=dir)
        await attach_duplicate_refs(posts)
        for p in posts:
            decorate_post(p, queues_by_id)
        sections = sections_flat(posts, group, queues_by_id)
    return templates.TemplateResponse(
        request, "pages/posts.html",
        _ctx(request, db_ok=True, scope=scope, sections=sections, total=total, page=page, queues=q_list),
    )


# ============================================================================
# ОБРАБОТКА (видео с кропом/размытием)
# ============================================================================
@app.get("/processing", response_class=HTMLResponse)
async def page_processing(request: Request, _user: str = Depends(verify_user)) -> Any:
    db_ok = await ensure_db()
    if not db_ok:
        return templates.TemplateResponse(request, "pages/processing.html", _ctx(request, db_ok=False, posts=[]))
    from app.repositories import posts as posts_repo
    posts = await posts_repo.list_processing_posts(limit=200)
    return templates.TemplateResponse(request, "pages/processing.html", _ctx(request, db_ok=True, posts=posts))


# ============================================================================
# GELBOORU
# ============================================================================
@app.get("/gelbooru", response_class=HTMLResponse)
async def page_gelbooru(request: Request, _user: str = Depends(verify_user)) -> Any:
    db_ok = await ensure_db()
    if not db_ok:
        return templates.TemplateResponse(request, "pages/gelbooru.html", _ctx(request, db_ok=False, subs=[], seen=[]))
    subs = await queries.gelbooru_subscriptions()
    seen = await queries.gelbooru_seen_posts(limit=100)
    return templates.TemplateResponse(request, "pages/gelbooru.html", _ctx(request, db_ok=True, subs=subs, seen=seen))


# ============================================================================
# ФАЙЛЫ (локальный браузер)
# ============================================================================
@app.get("/files", response_class=HTMLResponse)
async def page_files(request: Request, _user: str = Depends(verify_user)) -> Any:
    return templates.TemplateResponse(request, "pages/files.html", _ctx(request))


# ============================================================================
# НАСТРОЙКИ
# ============================================================================
@app.get("/settings", response_class=HTMLResponse)
async def page_settings(request: Request, _user: str = Depends(verify_user)) -> Any:
    db_ok = await ensure_db()
    if not db_ok:
        return templates.TemplateResponse(request, "pages/settings.html", _ctx(request, db_ok=False, settings={}))
    s = await queries.settings_all()
    return templates.TemplateResponse(request, "pages/settings.html", _ctx(request, db_ok=True, settings=s))


# ============================================================================
# ПРОКСИ-ЭНДПОИНТЫ (все действия -> bot:8000)
# ============================================================================
@app.post("/web/{path:path}")
async def proxy_web_action(request: Request, path: str):
    if path.startswith("posts/") and path.endswith("/preview"):
        return await proxy_stream(request, f"/web/{path}")
    if path.startswith("processing/") and "/frame/" in path:
        return await proxy_stream(request, f"/web/{path}")
    if path.startswith("processing/") and "/probe" in path:
        return await proxy_json(request, f"/web/{path}")
    if path.startswith("processing/progress"):
        return await proxy_json(request, f"/web/{path}")
    return await proxy_action(request, f"/web/{path}")
