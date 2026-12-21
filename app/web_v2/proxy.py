"""Прокси-слой v2: все ИЗМЕНЕНИЯ и «живые» данные берутся из старого
приложения (http://bot:8000) через его же HTTP-эндпоинты.

Почему так: единственным писателем SQLite остаётся процесс бота —
scheduler/worker/ffmpeg живут в нём и мгновенно видят изменения
(например, после создания очереди бот сам перерегистрирует APScheduler job).
v2 ничего не пишет в БД (query_only) и не дублирует бизнес-логику.

Auth: Basic (логин любой, пароль = SECRET_TOKEN) — как у старого веба.
"""
from __future__ import annotations

import base64
import json
import logging
from typing import Any, AsyncIterator

import aiohttp
from fastapi import HTTPException

from app.web_v2 import config

log = logging.getLogger("web_v2.proxy")

_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=5)
_TIMEOUT_STREAM = aiohttp.ClientTimeout(total=None, connect=5, sock_read=120)


class UpstreamError(Exception):
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(detail)


def _auth_header() -> str | None:
    if not config.SECRET_TOKEN:
        return None
    raw = base64.b64encode(f"v2:{config.SECRET_TOKEN}".encode()).decode()
    return f"Basic {raw}"


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    h: dict[str, str] = {}
    auth = _auth_header()
    if auth:
        h["Authorization"] = auth
        # /health/* старого приложения авторизуется заголовком X-Secret-Token
        h["X-Secret-Token"] = config.SECRET_TOKEN
    if extra:
        h.update(extra)
    return h


async def _extract_error(resp: aiohttp.ClientResponse) -> str:
    try:
        text = await resp.text()
        try:
            data = json.loads(text)
            detail = data.get("detail")
            if isinstance(detail, str):
                return detail
            if detail is not None:
                return json.dumps(detail, ensure_ascii=False)
        except (ValueError, TypeError):
            pass
        return text[:300] or f"HTTP {resp.status}"
    except Exception:  # noqa: BLE001
        return f"HTTP {resp.status}"


async def post_form(path: str, data: dict[str, Any]) -> dict[str, Any]:
    """POST urlencoded-формы (простые поля) — см. post_form_pairs."""
    return await post_form_pairs(path, list(data.items()))


async def post_form_pairs(path: str, data: list[tuple[str, str]]) -> dict[str, Any]:
    """POST urlencoded-формы в старое приложение (как обычный submit старого UI).
    data — список пар (поддерживаются повторяющиеся ключи: targets[], seen_ids[]…).

    Возвращает {"status": int, "location": str, "ok": bool}.
    303/302 после POST — штатный успех старых action-роутов.
    4xx/5xx — ошибка (UpstreamError с detail старого приложения).
    """
    url = config.upstream_url(path)
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            async with session.post(
                url, data=data, headers=_headers(), allow_redirects=False
            ) as resp:
                if resp.status >= 400:
                    raise UpstreamError(resp.status, await _extract_error(resp))
                return {
                    "status": resp.status,
                    "location": resp.headers.get("Location", ""),
                    "ok": True,
                }
    except aiohttp.ClientError as e:
        log.warning("proxy POST %s: соединение не удалось: %s", path, e)
        raise UpstreamError(502, "Основное приложение недоступно — попробуйте ещё раз") from e


async def request_json(
    method: str, path: str, payload: dict[str, Any] | None = None
) -> Any:
    """JSON-запрос к старому приложению (health/worker, local_files, processing)."""
    url = config.upstream_url(path)
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            kwargs: dict[str, Any] = {"headers": _headers(), "allow_redirects": False}
            if payload is not None:
                kwargs["json"] = payload
            async with session.request(method, url, **kwargs) as resp:
                if resp.status >= 400:
                    raise UpstreamError(resp.status, await _extract_error(resp))
                return await resp.json(content_type=None)
    except aiohttp.ClientError as e:
        log.warning("proxy %s %s: соединение не удалось: %s", method, path, e)
        raise UpstreamError(502, "Основное приложение недоступно") from e


async def stream(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str, AsyncIterator[bytes]]:
    """Стриминг бинарного контента (кадры, видео с Range, превью).

    Возвращает (status, заголовки Content-*, location, async-итератор чанков).
    status 3xx — редирект старого приложения (например, превью поста без файла
    → 302 на source_url): location непустой, итератор пуст — браузеру отдаётся
    RedirectResponse, как в старом интерфейсе.
    """
    url = config.upstream_url(path)
    fwd: dict[str, str] = {}
    if headers:
        if headers.get("Range"):
            fwd["Range"] = headers["Range"]
    session = aiohttp.ClientSession(timeout=_TIMEOUT_STREAM)
    try:
        resp = await session.request(
            method, url, params=params, headers=_headers(fwd), allow_redirects=False
        )
    except aiohttp.ClientError as e:
        await session.close()
        log.warning("proxy stream %s: соединение не удалось: %s", path, e)
        raise UpstreamError(502, "Основное приложение недоступно") from e

    if 300 <= resp.status < 400:
        location = resp.headers.get("Location", "")
        resp.release()
        await session.close()
        return resp.status, {}, location, _empty()

    if resp.status >= 400:
        detail = await _extract_error(resp)
        resp.release()
        await session.close()
        raise UpstreamError(resp.status, detail)

    out_headers: dict[str, str] = {}
    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        if h in resp.headers:
            out_headers[h] = resp.headers[h]

    async def _chunks() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.content.iter_chunked(256 * 1024):
                yield chunk
        finally:
            resp.release()
            await session.close()

    return resp.status, out_headers, "", _chunks()


async def _empty() -> AsyncIterator[bytes]:
    return
    yield b""  # type: ignore[unreachable]  # pragma: no cover


def http_error(e: UpstreamError) -> HTTPException:
    return HTTPException(status_code=e.status if e.status < 500 else 502, detail=e.detail)
