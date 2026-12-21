"""JSON-API и медиа-прокси v2.

- /api/* — живые данные для JS (поллинг): статистика, прогресс обработки;
- /px/*  — бинарный контент и JSON файлового браузера из старого приложения
  (ffmpeg-кадры, видео с Range, превью Gelbooru, локальные файлы).

Старое приложение отдаёт файлы со СВОИХ монтирований (включая диски C:/D:/),
поэтому web-v2 не нуждается в медиа-маунтах — только ./data для БД.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse

from app.web_v2 import config, proxy, queries
from app.web_v2.auth import verify_user
from app.web_v2.proxy import UpstreamError, http_error

router = APIRouter(dependencies=[Depends(verify_user)])


# ---------------------------------------------------------------------------
# Здоровье (без auth — для docker healthcheck)
# ---------------------------------------------------------------------------

health_router = APIRouter()


@health_router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Живые данные
# ---------------------------------------------------------------------------

@router.get("/api/stats")
async def api_stats():
    """Сводка для дашборда/топбара (поллинг каждые ~15 сек)."""
    from fastapi.concurrency import run_in_threadpool as rt

    stats = await rt(queries.posts_stats)
    tq = await rt(queries.task_queue_counts)
    worker: dict[str, Any] = {"status": "unknown"}
    try:
        worker = await proxy.request_json("GET", "/health/worker")
    except UpstreamError:
        worker = {"status": "unreachable"}
    return {"stats": stats, "task_queue": tq, "worker": worker}


@router.get("/api/processing/progress")
async def api_processing_progress():
    try:
        return await proxy.request_json("GET", "/web/processing/progress")
    except UpstreamError as e:
        raise http_error(e) from e


@router.get("/api/processing/{post_id}/status")
async def api_processing_status(post_id: int):
    try:
        return await proxy.request_json("GET", f"/web/processing/{post_id}/status")
    except UpstreamError as e:
        raise http_error(e) from e


@router.get("/api/processing/{post_id}/probe")
async def api_processing_probe(post_id: int):
    try:
        return await proxy.request_json("GET", f"/web/processing/{post_id}/probe")
    except UpstreamError as e:
        raise http_error(e) from e


# ---------------------------------------------------------------------------
# Медиа-прокси (бинарный контент)
# ---------------------------------------------------------------------------

async def _stream_response(
    method: str,
    path: str,
    request: Request,
    params: dict[str, Any] | None = None,
) -> Response:
    fwd_headers: dict[str, str] = {}
    if request.headers.get("range"):
        fwd_headers["Range"] = request.headers["range"]
    try:
        status, headers, location, chunks = await proxy.stream(
            method, path, params=params, headers=fwd_headers
        )
    except UpstreamError as e:
        raise http_error(e) from e
    if 300 <= status < 400 and location:
        # Превью без файла на диске: старое приложение редиректит на источник —
        # отдаём редирект браузеру (как в старом интерфейсе).
        return RedirectResponse(location, status_code=302)
    return StreamingResponse(chunks, status_code=status, headers=headers)


@router.get("/px/posts/{post_id}/preview")
async def px_post_preview(request: Request, post_id: int):
    return await _stream_response(
        "GET", f"/web/posts/{post_id}/preview", request
    )


@router.get("/px/processing/{post_id}/frame/{idx}")
async def px_frame(request: Request, post_id: int, idx: int):
    return await _stream_response(
        "GET", f"/web/processing/{post_id}/frame/{idx}", request
    )


@router.get("/px/processing/{post_id}/file")
async def px_processing_file(request: Request, post_id: int):
    """Видео для <video> в редакторе (Range пробрасывается насквозь)."""
    return await _stream_response(
        "GET", f"/web/processing/{post_id}/file", request
    )


@router.get("/px/gelbooru/preview")
async def px_gelbooru_preview(request: Request, seen_id: int):
    return await _stream_response(
        "GET", "/web/gelbooru/preview", request, params={"seen_id": seen_id}
    )


# ---------------------------------------------------------------------------
# Локальные файлы (JSON файлового браузера старого приложения)
# ---------------------------------------------------------------------------

@router.get("/px/files/list")
async def px_files_list(request: Request):
    params = {
        k: v
        for k, v in request.query_params.items()
        if k in ("path", "root", "sort", "page", "per_page", "hide_sent")
    }
    try:
        return await proxy.request_json("GET", "/web/local_files/list" + _qs(params))
    except UpstreamError as e:
        raise http_error(e) from e


def _qs(params: dict[str, Any] | None) -> str:
    if not params:
        return ""
    from urllib.parse import urlencode

    return "?" + urlencode(params)


@router.get("/px/files/preview")
async def px_files_preview(request: Request):
    params = {k: v for k, v in request.query_params.items() if k in ("path", "root")}
    return await _stream_response("GET", "/web/local_files/preview", request, params=params)


@router.get("/px/files/serve")
async def px_files_serve(request: Request):
    params = {k: v for k, v in request.query_params.items() if k in ("path",)}
    return await _stream_response("GET", "/web/local_files/serve", request, params=params)


@router.get("/px/files/roots")
async def px_files_roots():
    try:
        return await proxy.request_json("GET", "/web/local_files/roots")
    except UpstreamError as e:
        raise http_error(e) from e


@router.post("/px/files/add")
async def px_files_add(request: Request):
    payload = await request.json()
    try:
        return await proxy.request_json("POST", "/web/local_files/add", payload)
    except UpstreamError as e:
        raise http_error(e) from e


@router.post("/px/files/mkdir")
async def px_files_mkdir(request: Request):
    payload = await request.json()
    try:
        return await proxy.request_json("POST", "/web/local_files/mkdir", payload)
    except UpstreamError as e:
        raise http_error(e) from e


@router.post("/px/files/move_sent")
async def px_files_move_sent(request: Request):
    payload = await request.json()
    try:
        return await proxy.request_json("POST", "/web/local_files/move_sent", payload)
    except UpstreamError as e:
        raise http_error(e) from e


@router.post("/px/files/roots/resolve")
async def px_files_roots_resolve(request: Request):
    payload = await request.json()
    try:
        return await proxy.request_json("POST", "/web/local_files/roots/resolve", payload)
    except UpstreamError as e:
        raise http_error(e) from e


@router.post("/px/files/roots/add")
async def px_files_roots_add(request: Request):
    payload = await request.json()
    try:
        return await proxy.request_json("POST", "/web/local_files/roots/add", payload)
    except UpstreamError as e:
        raise http_error(e) from e


@router.post("/px/files/roots/remove")
async def px_files_roots_remove(request: Request):
    payload = await request.json()
    try:
        return await proxy.request_json("POST", "/web/local_files/roots/remove", payload)
    except UpstreamError as e:
        raise http_error(e) from e
