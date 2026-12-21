"""POST-действия v2: формы принимаются здесь и 1-в-1 пробрасываются в старое
приложение (те же поля, те же пути /web/...). Единственный писатель БД —
процесс бота; scheduler/worker мгновенно видят изменения.

Каждая форма v2 содержит скрытое поле back= — куда вернуть пользователя
(текущая страница v2 с фильтрами). Результат: redirect back + ?msg=/ ?err=.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from app.web_v2 import proxy
from app.web_v2.auth import verify_user

router = APIRouter(dependencies=[Depends(verify_user)])

# Пути старого приложения, которые существуют и в v2 (старые redirect-ы
# можно отдавать браузеру как есть — это страницы v2).
_V2_PATHS = ("/queues", "/channels", "/settings", "/processing", "/gelbooru", "/routing")


def _safe_back(back: str | None) -> str:
    back = (back or "").strip()
    if back.startswith("/") and not back.startswith("//"):
        return back
    return "/"


def _loc_msg(location: str) -> str | None:
    try:
        qs = parse_qs(urlsplit(location).query)
        vals = qs.get("msg") or qs.get("err")
        return vals[0] if vals else None
    except Exception:  # noqa: BLE001
        return None


def _redirect(back: str, location: str, ok_msg: str, force_to: str | None = None) -> RedirectResponse:
    """Куда вернуть браузер после успешного POST."""
    if force_to:
        return RedirectResponse(force_to, status_code=303)
    if location:
        path = urlsplit(location).path
        if path in ("/", ""):
            msg = _loc_msg(location)
            base = _safe_back(back)
            if msg:
                return RedirectResponse(f"{base}{'&' if '?' in base else '?'}msg={quote(msg)}", status_code=303)
            return RedirectResponse(base, status_code=303)
        if any(path == p or path.startswith(p + "/") for p in _V2_PATHS):
            return RedirectResponse(location, status_code=303)
    base = _safe_back(back)
    if ok_msg:
        return RedirectResponse(f"{base}{'&' if '?' in base else '?'}msg={quote(ok_msg)}", status_code=303)
    return RedirectResponse(base, status_code=303)


def _err(back: str, detail: str) -> RedirectResponse:
    base = _safe_back(back)
    return RedirectResponse(f"{base}{'&' if '?' in base else '?'}err={quote(detail[:400])}", status_code=303)


async def _forward(
    request: Request,
    path: str,
    *,
    ok_msg: str = "Готово",
    force_to: str | None = None,
) -> RedirectResponse:
    form = await request.form()
    back = form.get("back") or ""
    data: list[tuple[str, str]] = [
        (k, str(v)) for k, v in form.multi_items() if k != "back"
    ]
    try:
        r = await proxy.post_form_pairs(path, data)
    except proxy.UpstreamError as e:
        return _err(back, e.detail)
    return _redirect(back, r.get("location", ""), ok_msg, force_to)


# ---------------------------------------------------------------------------
# Посты
# ---------------------------------------------------------------------------

@router.post("/action/posts/{post_id}/assign/{queue_id}")
async def a_assign(request: Request, post_id: int, queue_id: int):
    return await _forward(
        request, f"/web/posts/{post_id}/assign/{queue_id}",
        ok_msg="Назначено",
    )


@router.post("/action/posts/{post_id}/send_now")
async def a_send_now(request: Request, post_id: int):
    return await _forward(
        request, f"/web/posts/{post_id}/send_now",
        ok_msg="Отправка запрошена — статус обновится через несколько секунд",
    )


@router.post("/action/posts/{post_id}/retry-download")
async def a_retry_download(request: Request, post_id: int):
    return await _forward(request, f"/web/posts/{post_id}/retry-download", ok_msg="Повторная загрузка запрошена")


@router.post("/action/posts/{post_id}/delete")
async def a_delete_post(request: Request, post_id: int):
    return await _forward(request, f"/web/posts/{post_id}/delete", ok_msg="Пост удалён")


@router.post("/action/posts/{post_id}/status")
async def a_status(request: Request, post_id: int):
    return await _forward(request, f"/web/posts/{post_id}/status", ok_msg="Статус изменён")


@router.post("/action/posts/bulk-assign")
async def a_bulk_assign(request: Request):
    return await _forward(request, "/web/inbox/bulk-assign", ok_msg="Назначено")


@router.post("/action/posts/bulk-delete")
async def a_bulk_delete(request: Request):
    form = await request.form()
    n = len(form.getlist("targets"))
    return await _forward(request, "/web/inbox/bulk-delete", ok_msg=f"Удалено: {n}")


@router.post("/action/posts/bulk-retry")
async def a_bulk_retry(request: Request):
    return await _forward(request, "/web/inbox/bulk-retry", ok_msg="Повторная загрузка запрошена")


@router.post("/action/posts/bulk-send")
async def a_bulk_send(request: Request):
    """Новое в v2: массовая отправка выбранных постов (старое приложение
    не имело bulk-send — дёргаем send_now по каждому посту последовательно)."""
    form = await request.form()
    back = form.get("back") or ""
    ids: list[str] = []
    for raw in form.getlist("targets"):
        v = str(raw).strip()
        if v.startswith("post:"):
            v = v[5:]
        if v.isdigit():
            ids.append(v)
    if not ids:
        return _err(back, "Ничего не выбрано")
    ok, errors = 0, 0
    for pid in ids[:100]:
        try:
            await proxy.post_form_pairs(f"/web/posts/{pid}/send_now", [])
            ok += 1
        except proxy.UpstreamError:
            errors += 1
    msg = f"Отправка запрошена: {ok}"
    if errors:
        msg += f" (не удалось: {errors})"
    base = _safe_back(back)
    return RedirectResponse(f"{base}{'&' if '?' in base else '?'}msg={quote(msg)}", status_code=303)


# ---------------------------------------------------------------------------
# Очереди
# ---------------------------------------------------------------------------

@router.post("/action/queues/create")
async def a_queue_create(request: Request):
    return await _forward(request, "/web/queues/create", ok_msg="Очередь создана")


@router.post("/action/queues/{queue_id}/edit")
async def a_queue_edit(request: Request, queue_id: int):
    return await _forward(
        request, f"/web/queues/{queue_id}/edit", ok_msg="Очередь сохранена",
        force_to=f"/queues/{queue_id}?msg={quote('Очередь сохранена')}",
    )


@router.post("/action/queues/{queue_id}/toggle")
async def a_queue_toggle(request: Request, queue_id: int):
    return await _forward(request, f"/web/queues/{queue_id}/toggle", ok_msg="Статус очереди изменён")


@router.post("/action/queues/{queue_id}/delete")
async def a_queue_delete(request: Request, queue_id: int):
    return await _forward(
        request, f"/web/queues/{queue_id}/delete", ok_msg="Очередь удалена",
        force_to="/queues?msg=" + quote("Очередь удалена"),
    )


# ---------------------------------------------------------------------------
# Каналы
# ---------------------------------------------------------------------------

@router.post("/action/channels/create")
async def a_channel_create(request: Request):
    return await _forward(
        request, "/web/channels/create", ok_msg="Канал добавлен",
        force_to="/channels?msg=" + quote("Канал добавлен"),
    )


@router.post("/action/channels/{channel_id}/edit")
async def a_channel_edit(request: Request, channel_id: int):
    return await _forward(request, f"/web/channels/{channel_id}/edit", ok_msg="Канал сохранён")


@router.post("/action/channels/{channel_id}/delete")
async def a_channel_delete(request: Request, channel_id: int):
    return await _forward(
        request, f"/web/channels/{channel_id}/delete", ok_msg="Канал удалён",
        force_to="/channels?msg=" + quote("Канал удалён"),
    )


# ---------------------------------------------------------------------------
# Маршрутизация
# ---------------------------------------------------------------------------

@router.post("/action/routing/create")
async def a_rule_create(request: Request):
    return await _forward(request, "/web/routing/create", ok_msg="Правило создано")


@router.post("/action/routing/{rule_id}/delete")
async def a_rule_delete(request: Request, rule_id: int):
    return await _forward(request, f"/web/routing/{rule_id}/delete", ok_msg="Правило удалено")


# ---------------------------------------------------------------------------
# Обработка видео
# ---------------------------------------------------------------------------

@router.post("/action/processing/{post_id}/fetch")
async def a_processing_fetch(request: Request, post_id: int):
    return await _forward(
        request, f"/web/processing/{post_id}/fetch", ok_msg="Файл скачан",
        force_to=f"/processing/{post_id}?msg={quote('Файл скачан из Telegram')}",
    )


@router.post("/action/processing/{post_id}/process")
async def a_processing_process(request: Request, post_id: int):
    return await _forward(
        request, f"/web/processing/{post_id}/process", ok_msg="Обработка запущена",
        force_to=f"/processing/{post_id}?msg={quote('Обработка запущена — прогресс ниже')}",
    )


@router.post("/action/processing/{post_id}/skip")
async def a_processing_skip(request: Request, post_id: int):
    return await _forward(
        request, f"/web/processing/{post_id}/skip", ok_msg="Пост уйдёт без обработки",
        force_to="/processing?msg=" + quote("Отправлено без обработки"),
    )


@router.post("/action/processing/{post_id}/retry")
async def a_processing_retry(request: Request, post_id: int):
    return await _forward(request, f"/web/processing/{post_id}/retry", ok_msg="Возвращено в очередь обработки")


@router.post("/action/processing/{post_id}/unmark")
async def a_processing_unmark(request: Request, post_id: int):
    return await _forward(
        request, f"/web/processing/{post_id}/unmark", ok_msg="Флаг обработки снят",
        force_to="/processing?msg=" + quote("Флаг обработки снят"),
    )


@router.post("/action/processing/batch-skip")
async def a_processing_batch_skip(request: Request):
    form = await request.form()
    n = len(form.getlist("post_ids"))
    return await _forward(
        request, "/web/processing/batch-skip", ok_msg=f"Без обработки: {n}",
        force_to="/processing?msg=" + quote(f"Отправлено без обработки: {n}"),
    )


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

@router.post("/action/settings/save")
async def a_settings_save(request: Request):
    return await _forward(request, "/web/settings/save", ok_msg="Настройки сохранены")


@router.post("/action/settings/update-ytdlp")
async def a_settings_ytdlp(request: Request):
    return await _forward(request, "/web/settings/update-ytdlp", ok_msg="yt-dlp обновляется…")


# ---------------------------------------------------------------------------
# Gelbooru
# ---------------------------------------------------------------------------

@router.post("/action/gelbooru/subs/create")
async def a_gb_sub_create(request: Request):
    return await _forward(request, "/web/gelbooru/subs/create", ok_msg="Подписка создана")


@router.post("/action/gelbooru/subs/{sub_id}/edit")
async def a_gb_sub_edit(request: Request, sub_id: int):
    return await _forward(request, f"/web/gelbooru/subs/{sub_id}/edit", ok_msg="Подписка обновлена")


@router.post("/action/gelbooru/subs/{sub_id}/toggle")
async def a_gb_sub_toggle(request: Request, sub_id: int):
    return await _forward(request, f"/web/gelbooru/subs/{sub_id}/toggle", ok_msg="Статус подписки изменён")


@router.post("/action/gelbooru/subs/{sub_id}/delete")
async def a_gb_sub_delete(request: Request, sub_id: int):
    return await _forward(request, f"/web/gelbooru/subs/{sub_id}/delete", ok_msg="Подписка удалена")


@router.post("/action/gelbooru/subs/{sub_id}/check")
async def a_gb_sub_check(request: Request, sub_id: int):
    return await _forward(request, f"/web/gelbooru/subs/{sub_id}/check", ok_msg="Проверка выполнена")


@router.post("/action/gelbooru/subs/{sub_id}/more")
async def a_gb_sub_more(request: Request, sub_id: int):
    return await _forward(request, f"/web/gelbooru/subs/{sub_id}/more", ok_msg="Догрузка старых постов…")


@router.post("/action/gelbooru/seen/{seen_id}/send")
async def a_gb_seen_send(request: Request, seen_id: int):
    return await _forward(request, f"/web/gelbooru/seen/{seen_id}/send", ok_msg="Отправлено")


@router.post("/action/gelbooru/seen/{seen_id}/skip")
async def a_gb_seen_skip(request: Request, seen_id: int):
    return await _forward(request, f"/web/gelbooru/seen/{seen_id}/skip", ok_msg="Пропущено")


@router.post("/action/gelbooru/seen/batch-send")
async def a_gb_seen_batch_send(request: Request):
    return await _forward(request, "/web/gelbooru/seen/batch-send", ok_msg="Отправлено")


@router.post("/action/gelbooru/seen/batch-skip")
async def a_gb_seen_batch_skip(request: Request):
    form = await request.form()
    n = len(form.getlist("seen_ids"))
    return await _forward(request, "/web/gelbooru/seen/batch-skip", ok_msg=f"Пропущено: {n}")


@router.post("/action/gelbooru/blacklist/add")
async def a_gb_bl_add(request: Request):
    return await _forward(request, "/web/gelbooru/blacklist/add", ok_msg="Тег добавлен")


@router.post("/action/gelbooru/blacklist/remove")
async def a_gb_bl_remove(request: Request):
    return await _forward(request, "/web/gelbooru/blacklist/remove", ok_msg="Тег удалён")
