"""Оркестрация обработки видео (v0.4.69): запуск ffmpeg-задач фоном, разрез на
посты, удаление оригинала, скачивание видео из Telegram для обработки.

Посты с needs_processing=1 и processing_status='pending' обрабатываются на
странице «Обработка видео» (ручной запуск пользователем). Задача выполняется
в фоне (asyncio.create_task), статус пишется в posts.processing_status:
  pending → processing → processed | failed.

Разрез (split_minutes > 0): ffmpeg создаёт N частей; часть 1 перезаписывает
file_path исходного поста, для частей 2..N создаются посты-клоны (та же
очередь/подпись, « (ч. i/N)»), идущие после исходного по created_at.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from app.config.settings import settings
from app.repositories import posts as posts_repo

log = logging.getLogger("media.processing")

# Активные задачи обработки (post_id → Task) — защита от двойного запуска.
_running: dict[int, asyncio.Task] = {}


def is_running(post_id: int) -> bool:
    task = _running.get(post_id)
    return task is not None and not task.done()


def start_processing_job(post_id: int, config: dict[str, Any], keep_original: bool) -> bool:
    """Запускает фоновую задачу обработки. False = уже идёт обработка."""
    if is_running(post_id):
        return False
    cfg = dict(config)
    cfg["keep_original"] = keep_original
    task = asyncio.create_task(_process_job(post_id, cfg), name=f"vproc-{post_id}")
    _running[post_id] = task
    task.add_done_callback(lambda _t: _running.pop(post_id, None))
    return True


async def _process_job(post_id: int, config: dict[str, Any]) -> None:
    """Тело фоновой задачи: ffmpeg → части → посты-клоны → (опц.) удаление оригинала."""
    from app.services.media import video_edit

    post = await posts_repo.get_post(post_id)
    if post is None:
        log.warning("Обработка #%s: пост не найден", post_id)
        return
    src = post.get("file_path")
    if not src or not Path(src).is_file():
        await posts_repo.mark_processing_failed(post_id, f"Файл не найден на диске: {src}")
        return

    await posts_repo.mark_processing_started(post_id)
    log.info("Обработка #%s: старт (%s)", post_id, json.dumps(config, ensure_ascii=False)[:300])

    try:
        cfg = video_edit.normalize_config(config)
        work_dir = Path(settings.media_dir) / f"processed_{post_id}"
        # Чистим остатки прошлой обработки (частичные part_*.mp4)
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
        parts = await video_edit.process_video(src, cfg, work_dir=work_dir)
    except video_edit.ProcessingError as e:
        log.error("Обработка #%s: ошибка ffmpeg: %s", post_id, e)
        await posts_repo.mark_processing_failed(post_id, str(e))
        return
    except Exception as e:  # noqa: BLE001 — любая ошибка не должна висеть в 'processing'
        log.exception("Обработка #%s: неожиданная ошибка", post_id)
        await posts_repo.mark_processing_failed(post_id, f"{type(e).__name__}: {e}")
        return

    try:
        await _apply_results(post, src, parts, cfg)
    except Exception as e:  # noqa: BLE001
        log.exception("Обработка #%s: ошибка применения результатов", post_id)
        await posts_repo.mark_processing_failed(post_id, f"{type(e).__name__}: {e}")
        return

    log.info("Обработка #%s: готово (%d частей)", post_id, len(parts))


async def _apply_results(
    post: dict[str, Any], src: str, parts: list[Path], cfg: dict[str, Any]
) -> None:
    """Применяет выход ffmpeg: перезапись поста частью 1 + клоны для 2..N."""
    post_id = post["id"]
    first = parts[0]

    # Размер части 1 (финальный файл остаётся в processed_<id>/ — он и уходит в отправку)
    first_size = first.stat().st_size
    await posts_repo.mark_processed(post_id, file_path=str(first), file_size=first_size)

    # Клоны для частей 2..N: та же очередь/подпись/теги, идут после исходного.
    total = len(parts)
    for i, part in enumerate(parts[1:], start=2):
        caption = (post.get("original_caption") or "")
        title = f"{caption} (ч. {i}/{total})" if caption else f"Часть {i}/{total}"
        clone_id = await posts_repo.create_post(
            source_type=post.get("source_type") or "split",
            file_type="video",
            queue_id=post.get("queue_id"),
            source_id=post.get("source_id"),
            source_url=post.get("source_url"),
            source_channel=post.get("source_channel"),
            file_path=str(part),
            file_size=part.stat().st_size,
            mime_type=post.get("mime_type") or "video/mp4",
            original_caption=title,
            tags=post.get("tags") or [],
            status="pending",
            was_processed=True,          # обработанный файл — отправка с диска
            needs_processing=True,
            processing_status="processed",
            media_group_id=None,          # части уходят ОТДЕЛЬНЫМИ сообщениями
        )
        log.info("Обработка #%s: часть %d/%d → новый пост #%s", post_id, i, total, clone_id)

    # Что делать с оригиналом (вопрос задавался при запуске обработки):
    # удалять можно только если на этот путь больше не ссылается неотправленный пост.
    if not cfg.get("keep_original", True):
        others = await posts_repo.count_unsent_by_file_path(src, exclude_post_id=post_id)
        if others > 0:
            log.info(
                "Обработка #%s: оригинал оставлен — на путь ссылается %d неотправленных постов",
                post_id, others,
            )
        else:
            try:
                os.remove(src)
                log.info("Обработка #%s: оригинал удалён с диска (%s)", post_id, src)
            except OSError as e:
                log.warning("Обработка #%s: не удалось удалить оригинал: %s", post_id, e)


# ---------------------------------------------------------------------------
# Скачивание видео из Telegram (посты из ЛС хранят только tg_file_id)
# ---------------------------------------------------------------------------

def _mask_secret(text: str) -> str:
    """Маскирует токен бота в URL/путях, попадающих в логи."""
    token = settings.bot_token
    return text.replace(token, "bot***") if token else text


def _download_url_variants(file_path: str) -> list[str]:
    """Все правдоподобные HTTP-URL для скачивания файла с local-bot-api.

    getFile при --local возвращает file_path в РАЗНЫХ форматах в зависимости
    от версии сервера:
      - абсолютный: /var/lib/telegram-bot-api/<tokendir>/videos/file_N.mp4
      - относительный: videos/file_N.mp4
      - редкие сборки: <tokendir>/videos/file_N.mp4 (без /var/lib/...)
    Рабочий URL: {api}/file/bot{token}/{path БЕЗ директории токена}.
    Сервер отдаёт 404 на неверные варианты — пробуем все по очереди.
    """
    token = settings.bot_token
    rel = file_path.lstrip("/")
    had_abs_prefix = False
    for prefix in ("/var/lib/telegram-bot-api/", "var/lib/telegram-bot-api/"):
        if rel.startswith(prefix):
            rel = rel[len(prefix):]
            had_abs_prefix = True
            break
    variants: list[str] = [rel]
    first_seg, sep, rest = rel.partition("/")
    tokendir_like = first_seg in (token, f"bot{token}") or ":" in first_seg
    if sep and (had_abs_prefix or tokendir_like):
        variants.append(rest)
    urls: list[str] = []
    seen: set[str] = set()
    for v in variants:
        if v and v not in seen:
            seen.add(v)
            urls.append(f"{settings.bot_api_url}/file/bot{token}/{v}")
    return urls


async def _http_download(url: str, dest: Path) -> int:
    """Скачивает url в dest (потоково, чанками 1 МБ). Возвращает HTTP-статус.

    200 = файл записан полностью; остальные статусы — вызывающий код пробует
    следующий вариант. Сетевые ошибки (обрыв/таймаут) пробрасываются выше.
    """
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=1800, sock_read=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status == 200:
                with open(dest, "wb") as f:
                    async for chunk in resp.content.iter_chunked(1 << 20):
                        f.write(chunk)
            return resp.status


async def _copy_from_volume(file_path: str, dest: Path) -> bool:
    """Резервное скачивание: прямой доступ к volume bot-api-data (ro mount).

    Помогает, когда ни один HTTP-URL не подошёл (структура директорий сервера
    отличается от ожидаемой). candidates включают поиск по basename в любых
    поддиректориях (utils.local_bot_api). Копирование ПОТОКОВОЕ — видео бывают
    сотни МБ, читать в память целиком нельзя.
    """
    from app.utils.local_bot_api import _resolve_local_file_candidates

    for cand in _resolve_local_file_candidates(file_path):
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                with open(cand, "rb") as fsrc, open(dest, "wb") as fdst:
                    while True:
                        chunk = fsrc.read(1 << 20)
                        if not chunk:
                            break
                        fdst.write(chunk)
                log.info("fetch_telegram_video: файл взят из volume: %s", cand)
                return True
        except OSError as e:
            log.warning("fetch_telegram_video: candidate %s нечитаем: %s", cand, e)
    return False


async def fetch_telegram_video(post_id: int) -> str:
    """Скачивает файл поста через Bot API в media_dir, возвращает новый file_path.

    Нужен для обработки постов из ЛС: у них есть только tg_file_id (файл не
    скачан). Стратегия (HTTP-варианты → volume-фолбэк):
      1. До 3 попыток, в каждой — все варианты URL (форматы file_path
         различаются между версиями local-bot-api).
      2. Паузы между попытками: getFile возвращает путь сразу, а файл крупных
         видео local-bot-api может ещё докачивать на диск → 404 временами.
      3. Если HTTP не удался — потоковое чтение из volume bot-api-data,
         примонтированного в контейнер bot (compose: bot-api-data:/app/bot-api-data:ro).
    Бросает RuntimeError с человекочитаемым текстом.
    """
    post = await posts_repo.get_post(post_id)
    if post is None:
        raise RuntimeError(f"Пост #{post_id} не найден")
    if not post.get("tg_file_id"):
        raise RuntimeError(f"У поста #{post_id} нет tg_file_id — скачивать нечего")

    from app.bot.runtime import get_bot

    bot = get_bot()
    file_info = await bot.get_file(post["tg_file_id"])
    if not file_info or not file_info.file_path:
        raise RuntimeError("getFile вернул пустой file_path")

    # Диагностика: формат file_path — ключ к разгадке 404 (токен маскируем).
    log.info(
        "fetch_telegram_video #%s: getFile file_path=%r", post_id,
        _mask_secret(file_info.file_path),
    )

    settings.media_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(file_info.file_path).suffix or ".mp4"
    dest = Path(settings.media_dir) / f"tg_{post_id}{ext}"

    import aiohttp  # noqa: F401 — для except ниже (ClientError)

    urls = _download_url_variants(file_info.file_path)
    last_status: int | str = 0
    for attempt in range(3):
        for url in urls:
            try:
                status = await _http_download(url, dest)
            except (aiohttp.ClientError, TimeoutError, OSError) as e:
                last_status = "сеть"
                log.warning(
                    "fetch_telegram_video #%s: %s → сетевая ошибка: %s",
                    post_id, _mask_secret(url), e,
                )
                continue
            if status == 200:
                await posts_repo.set_file_info(
                    post_id, file_path=str(dest), file_size=dest.stat().st_size
                )
                log.info(
                    "fetch_telegram_video: пост #%s скачан по HTTP → %s (%d байт)",
                    post_id, dest, dest.stat().st_size,
                )
                return str(dest)
            last_status = status
            log.warning(
                "fetch_telegram_video #%s: HTTP %d → %s", post_id, status, _mask_secret(url)
            )
        if attempt < 2:
            # Файл мог ещё докачиваться на диск local-bot-api — ждём и пробуем заново.
            await asyncio.sleep(2 + attempt * 3)

    if await _copy_from_volume(file_info.file_path, dest):
        await posts_repo.set_file_info(
            post_id, file_path=str(dest), file_size=dest.stat().st_size
        )
        log.info(
            "fetch_telegram_video: пост #%s скачан из volume → %s (%d байт)",
            post_id, dest, dest.stat().st_size,
        )
        return str(dest)

    raise RuntimeError(
        f"HTTP {last_status or 'сеть'} при скачивании файла "
        "(проверены все варианты URL и чтение из volume)"
    )
