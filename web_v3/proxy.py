"""Проксирование действий и «тяжёлых» эндпоинтов в старый интерфейс (bot:8000).

Зачем: старый контейнер — единственный писатель SQLite и владелец scheduler/
worker/ffmpeg. v3 читает БД напрямую (read-only), а любые изменения выполняет
через проверенные эндпоинты v1 — поведение полностью совпадает, ничего не
ломается, старая вкладка продолжает работать как раньше.
"""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import aiohttp
from fastapi import Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse

from app.config.settings import settings
from web_v3.core import V1_BASE_URL

log = logging.getLogger("web_v3.proxy")

_TIMEOUT = aiohttp.ClientTimeout(total=600, connect=10)
_HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-encoding", "content-length"}


def _auth_headers() -> dict[str, str]:
    h: dict[str, str] = {}
    if settings.secret_token:
        import base64
        cred = base64.b64encode(f"v3:{settings.secret_token}".encode()).decode()
        h["Authorization"] = f"Basic {cred}"
        h["X-Secret-Token"] = settings.secret_token
    return h


def map_v1_location(location: str) -> str:
    """URL редиректа v1 → маршрут v3 (пути страниц почти совпадают)."""
    parts = urlsplit(location)
    path, query = parts.path or "/", parts.query
    pairs = parse_qsl(query, keep_blank_values=True)
    if path == "/channels":
        path = "/queues"
        pairs = [("tab", "channels")] + [(k, v) for k, v in pairs if k != "tab"]
    elif path == "/inbox":
        path = "/posts"
        pairs = [("scope", "inbox")] + [(k, v) for k, v in pairs if k not in ("scope", "page")]
    elif path == "/sent":
        path = "/posts"
        pairs = [("scope", "sent")] + [(k, v) for k, v in pairs if k not in ("scope", "page")]
    return path + ("?" + urlencode(pairs) if pairs else "")


def _back_url(request: Request) -> str:
    ref = request.headers.get("referer", "")
    if ref:
        parts = urlsplit(ref)
        return parts.path + ("?" + parts.query if parts.query else "")
    return "/"


def _with_msg(url: str, msg: str, level: str = "ok") -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}msg={quote(msg)}&level={level}"


async def proxy_action(request: Request, path: str) -> Response:
    """POST-действие (form) → v1; редирект назад с флеш-сообщением v1."""
    ctype = (request.headers.get("content-type") or "").lower()
    headers = _auth_headers()
    headers["Referer"] = request.headers.get("referer", str(request.url))
    back = _back_url(request)
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            if "application/json" in ctype:
                body = await request.body()
                headers["Content-Type"] = "application/json"
                ctx = session.post(V1_BASE_URL + path, data=body, headers=headers, allow_redirects=False)
            else:
                form = await request.form()
                data = aiohttp.FormData()
                for k, v in form.multi_items():
                    if isinstance(v, str):
                        data.add_field(k, v)
                ctx = session.post(V1_BASE_URL + path, data=data, headers=headers, allow_redirects=False)
            async with ctx as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location", "/")
                    return RedirectResponse(map_v1_location(loc), status_code=303)
                if "application/json" in (resp.headers.get("content-type") or ""):
                    payload = await resp.read()
                    return Response(payload, status_code=resp.status, media_type="application/json")
                detail = (await resp.text())[:300]
                return RedirectResponse(_with_msg(back, f"Ошибка ({resp.status}): {detail}", "error"), status_code=303)
    except aiohttp.ClientError as e:
        log.warning("proxy_action %s: %s", path, e)
        return RedirectResponse(
            _with_msg(back, "Основной сервис (bot:8000) недоступен — действие не выполнено", "error"),
            status_code=303,
        )


async def proxy_json(request: Request, path: str, *, method: str = "GET") -> Response:
    """GET/POST JSON-эндпоинт v1 → ответ как есть (status + body)."""
    headers = _auth_headers()
    url = V1_BASE_URL + path
    if request.url.query:
        url += "?" + request.url.query
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            kwargs: dict[str, Any] = {"headers": headers, "allow_redirects": False}
            if method == "POST":
                body = await request.body()
                ct = request.headers.get("content-type")
                if ct:
                    headers["Content-Type"] = ct
                kwargs["data"] = body
            async with session.request(method, url, **kwargs) as resp:
                payload = await resp.read()
                return Response(payload, status_code=resp.status,
                                media_type=resp.headers.get("content-type", "application/json"))
    except aiohttp.ClientError as e:
        log.warning("proxy_json %s: %s", path, e)
        return Response('{"detail":"Основной сервис (bot:8000) недоступен"}',
                        status_code=502, media_type="application/json")


async def proxy_stream(request: Request, path: str) -> Response:
    """Потоковое проксирование медиа (видео/кадры/превью) с поддержкой Range."""
    headers = _auth_headers()
    for h in ("range", "if-none-match", "if-modified-since"):
        if request.headers.get(h):
            headers[h] = request.headers[h]
    url = V1_BASE_URL + path
    if request.url.query:
        url += "?" + request.url.query
    session = aiohttp.ClientSession(timeout=_TIMEOUT)
    try:
        resp = await session.get(url, headers=headers, allow_redirects=False)
    except aiohttp.ClientError as e:
        await session.close()
        log.warning("proxy_stream %s: %s", path, e)
        return Response("Основной сервис недоступен", status_code=502)

    if resp.status in (301, 302, 303, 307, 308):
        loc = resp.headers.get("Location", "/")
        resp.close()
        await session.close()
        return RedirectResponse(loc, status_code=302)

    out_headers = {
        k: v for k, v in resp.headers.items()
        if k.lower() not in _HOP_HEADERS and k.lower() not in ("content-disposition", "set-cookie")
    }

    async def body_iter():
        try:
            async for chunk in resp.content.iter_chunked(1 << 16):
                yield chunk
        finally:
            resp.close()
            await session.close()

    return StreamingResponse(body_iter(), status_code=resp.status,
                             media_type=resp.headers.get("content-type"), headers=out_headers)


async def fetch_v1_json(path: str, *, timeout: float = 8.0) -> dict | None:
    """Серверный GET JSON из v1 (для дашборда/редактора). None при недоступности."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(V1_BASE_URL + path, headers=_auth_headers()) as resp:
                if resp.status == 200 and "json" in (resp.headers.get("content-type") or ""):
                    return await resp.json()
    except (aiohttp.ClientError, TimeoutError) as e:
        log.info("fetch_v1_json %s: %s", path, e)
    return None
