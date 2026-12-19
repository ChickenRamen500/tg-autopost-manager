"""Сервис служебного канала (блок D — архив всех медиа).

При приёме медиа ботом — дублирует в служебный канал (от имени бота, через file_id).
Теги в подписи: #from_<source> #to_<channel> #<type>

Примеры:
- Фото из канала: #from_1001686639428 #to_1002257882757 #pic
- Альбом из ЛС: #from_dm #to_1002257882757 #pic #vid

Важно: chat_id каналов начинается с -100..., но в тегах минус убираем
(#from_1002435408188, не #from_-1002435408188) — иначе Telegram ломает хэштег.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

from app.repositories import app_settings as app_settings_repo

log = logging.getLogger("archive")

# --- Throttle для отправки в служебный канал (защита от flood control) ---
#
# Контекст: при массовой отправке постов/альбомов (например, импорт 10 альбомов
# или обработка нескольких постов из очереди подряд) бот шлёт много запросов в
# служебный канал за короткое время. Telegram возвращает 429 Too Many Requests
# с retry_after (часто 5 сек):
#     "Flood control exceeded on method 'SendMediaGroup' in chat -100...
#      Retry in 5 seconds. Original description: Too Many Requests: retry after 5"
#
# Решение: глобальный throttle (минимальная пауза ARCHIVE_SEND_INTERVAL между
# запросами в служебный канал) + retry при TelegramRetryAfter (sleep retry_after
# + 0.5 сек, повтор один раз). Throttle через asyncio.Lock — гарантирует, что
# даже concurrent archive_post/archive_album вызовы идут последовательно.
#
# Лимит Telegram: ~30 сообщений в минуту в один chat → 2 сек между запросами
# с запасом. ARCHIVE_SEND_INTERVAL=1.5 даёт ~40 запросов/мин (с учётом send_media_group
# считается как 1 сообщение — безопасно).

_archive_lock: asyncio.Lock | None = None
_last_archive_send_time: float = 0.0
ARCHIVE_SEND_INTERVAL: float = float(os.getenv("ARCHIVE_SEND_INTERVAL", "1.5"))


def _get_archive_lock() -> asyncio.Lock:
    """Lazy-init Lock (не на module-level — иначе event loop ещё не запущен при импорте)."""
    global _archive_lock
    if _archive_lock is None:
        _archive_lock = asyncio.Lock()
    return _archive_lock


async def _capture_archive_file_id(post_id: int, result: Any) -> None:
    """Сохраняет file_id из архивного сообщения в posts.tg_file_id (если был пуст).

    Архивация идёт при приёме медиа (ингест), ДО первой отправки в целевой
    канал: захваченный file_id позволяет scheduler'у отправлять пост по
    file_id (стратегия 1) даже если локальный файл позже удалён с диска.

    Для list[Message] (send_media_group) берётся первый элемент — полная
    привязка всех постов альбома выполняется в archive_album.
    Ошибки захвата не влияют на архивацию (архив и так не критичен).
    """
    try:
        from app.repositories import posts as posts_repo
        from app.utils.telegram_files import extract_file_id_from_message

        fid = extract_file_id_from_message(result)
        if fid and await posts_repo.set_tg_file_id(post_id, fid):
            log.info("Пост #%s: захвачен tg_file_id из архивного сообщения", post_id)
    except Exception:  # noqa: BLE001 — захват не критичен
        log.warning("Пост #%s: не удалось захватить file_id из архива", post_id, exc_info=True)


async def _throttled_archive_send(
    send_callable,
    *,
    op_name: str,
    post_id: int | None = None,
) -> Any:
    """Отправляет в служебный канал с throttle + retry на TelegramRetryAfter.

    Гарантирует:
    - Минимальная пауза ARCHIVE_SEND_INTERVAL между запросами (даже если concurrent callers)
    - При 429 RetryAfter — sleep retry_after + 0.5 сек, retry 1 раз
    - Любые другие ошибки ПОДНИМАЮТСЯ (caller решает: archive_post — fallback на
      document, archive_album — return False). Раньше всё проглатывалось и
      возвращалось None → photo→document fallback был мёртвым кодом, а
      archive_post ложно возвращал True («архивирован») при провале (H1/H2).

    Возвращает результат send_callable (никогда не None при успехе).
    """
    from aiogram.exceptions import TelegramRetryAfter

    global _last_archive_send_time
    lock = _get_archive_lock()

    async with lock:
        # Throttle: спим, если с последней отправки прошло меньше ARCHIVE_SEND_INTERVAL
        elapsed = time.monotonic() - _last_archive_send_time
        if elapsed < ARCHIVE_SEND_INTERVAL:
            await asyncio.sleep(ARCHIVE_SEND_INTERVAL - elapsed)

        try:
            result = await send_callable()
        except TelegramRetryAfter as e:
            # M5: валидируем retry_after (может быть None/нечисловым) и ограничиваем
            try:
                retry = min(float(e.retry_after or 1) + 0.5, 60.0)
            except (TypeError, ValueError):
                retry = 5.0
            log.warning(
                "Flood control на %s (пост #%s): ждём %.1f сек, retry",
                op_name, post_id, retry,
            )
            await asyncio.sleep(retry)
            # retry может поднять — пробрасываем (caller обработает через свой except)
            result = await send_callable()

        # Обновляем время последней отправки (даже если была RetryAfter — после
        # успешного retry сервер Telegram уже не считает запрос flood'ом, но
        # всё равно лучше выдержать паузу перед следующим)
        _last_archive_send_time = time.monotonic()
        # Захват file_id из архивного сообщения — повторные отправки поста
        # смогут идти по file_id без файла на диске
        if post_id is not None:
            await _capture_archive_file_id(post_id, result)
        return result

# ---------------------------------------------------------------------------
# v0.4.72: видео «нужна обработка» не архивируется, пока не обработано/скипнуто
#
# Раньше видео, помеченное «нужна обработка», архивировалось в служебный канал
# В МОМЕНТ ИНГЕСТА — в архив уходил оригинал (немазаный), а после обработки
# в архиве ничего не появлялось. Теперь:
#   1. На ингесте видео с активной обработкой ПРОПУСКАЕТСЯ (ingest_archive);
#   2. Альбомы с таким видео ждут (guard в _do_album_archive_check);
#   3. После обработки/скипа архивация запускается явно
#      (archive_post_after_processing) — в архив уходит УЖЕ ОБРАБОТАННЫЙ файл.
# ---------------------------------------------------------------------------

# Статусы, после которых видео считается «обработанным/пропущенным» и
# может архивироваться.
_PROCESSING_DONE_STATUSES = ("processed", "skipped")


def awaiting_processing(post: dict[str, Any]) -> bool:
    """True — видео помечено «нужна обработка» и ещё не прошло её.

    processed/skipped → False (архивировать можно, причём обработанное —
    по file_path, не по tg_file_id оригинала)."""
    if not post.get("needs_processing"):
        return False
    return (post.get("processing_status") or "pending") not in _PROCESSING_DONE_STATUSES


async def _target_channel_for_post(post: dict[str, Any]) -> int:
    """tg_chat_id канала по очереди поста (для тегов #to_...); 0 если неизвестен."""
    try:
        from app.repositories import channels as channels_repo
        from app.repositories import queues as queues_repo

        queue_id = post.get("queue_id")
        if queue_id:
            q = await queues_repo.get_queue(queue_id)
            if q:
                ch = await channels_repo.get_channel(q["channel_id"])
                if ch:
                    return int(ch["tg_chat_id"])
    except Exception:  # noqa: BLE001 — теги не критичны
        pass
    return 0


async def ingest_archive(post_id: int) -> None:
    """Архивация при приёме поста — единая точка входа (v0.4.72).

    Видео «нужна обработка» (не processed/skipped) НЕ архивируется:
    в архив уйдёт обработанная версия после завершения обработки
    (или оригинал, если пользователь выберет «без обработки»).

    v0.4.81: медиа из ЛС и форварды из каналов НЕ скачиваются при приёме
    (стратегия file_id: file_path=None, но есть tg_file_id) — архивируем
    по file_id, как было до v0.4.72. Guard «только file_path» молча
    пропускал такие посты: пересланные в личку посты вообще никогда
    не попадали в служебный канал (scheduler отправляет их по file_id,
    file_path не появляется).
    """
    try:
        from app.repositories import posts as posts_repo

        post = await posts_repo.get_post(post_id)
        if not post:
            return
        if not post.get("file_path") and not post.get("tg_file_id"):
            return  # нет ни файла на диске, ни file_id — архивировать нечем
        if awaiting_processing(post):
            log.info(
                "Пост #%s: не архивирую на ингесте — видео ждёт обработки "
                "(архивируется обработанная версия после)",
                post_id,
            )
            return
        mgid = post.get("media_group_id")
        if mgid:
            await schedule_album_archive(mgid)
        else:
            await archive_post(post, await _target_channel_for_post(post),
                               [post.get("file_type", "document")])
    except Exception as e:  # noqa: BLE001 — архивация не критична
        log.warning("ingest_archive поста #%s не удался: %s", post_id, e)


async def archive_post_after_processing(post_id: int) -> None:
    """Архивация ПОСЛЕ обработки/скипа видео (v0.4.72).

    Вызывается из: processing._apply_results (успешная обработка),
    skip/unmark на странице обработки, «Нет» в ЛС, авто-«Нет» через 30 мин.
    Одиночный пост — archive_post сразу; альбом — debounce-таймер, который
    соберёт всю группу (guard пропустит, пока хотя бы один пост ждёт обработки).
    Обработанный пост архивируется по file_path (не по tg_file_id оригинала).

    v0.4.81: как и ingest_archive — пост с tg_file_id без file_path
    (ответ «Нет» / авто-«Нет» для медиа из ЛС) архивируется по file_id.
    """
    try:
        from app.repositories import posts as posts_repo

        post = await posts_repo.get_post(post_id)
        if not post:
            return
        if not post.get("file_path") and not post.get("tg_file_id"):
            return  # нет ни файла на диске, ни file_id — архивировать нечем
        if awaiting_processing(post):
            return  # на всякий случай: обрабатывается повторно — не архивируем
        mgid = post.get("media_group_id")
        if mgid:
            await schedule_album_archive(mgid)
        else:
            await archive_post(post, await _target_channel_for_post(post),
                               [post.get("file_type", "document")])
    except Exception as e:  # noqa: BLE001 — архивация не критична
        log.warning("archive_post_after_processing #%s не удался: %s", post_id, e)


# Маппинг типов файлов в теги
TYPE_TAGS = {
    "photo": "pic",
    "video": "vid",
    "gif": "gif",
    "document": "doc",
    "audio": "aud",
    "voice": "voice",
}


def _is_photo_fallback_error(err: Exception | str) -> bool:
    """True — Telegram отклонил фото, нужен fallback на document.

    Маркеры (v0.4.82, синхронно с scheduler._is_photo_fallback_error):
      - «too big for a photo» — файл > 10 МБ;
      - PHOTO_INVALID_DIMENSIONS — <320px / пропорции;
      - «can't use file of type Document as Photo» — большая картинка из ЛС
        отправлена ФАЙЛОМ: file_id ссылается на документ, send_photo невозможен;
      - IMAGE_PROCESS_FAILED (v0.4.85) — сервер не смог обработать формат
        картинки (CMYK/16-bit PNG/экзотика): архивируем как document,
        пост НЕ падает.
    """
    s = (err if isinstance(err, str) else str(err)).lower()
    return (
        "too big for a photo" in s
        or "photo_invalid_dimensions" in s
        or "can't use file of type document as photo" in s
        or "image_process_failed" in s
    )


# ---------------------------------------------------------------------------
# Debounce-архивация альбомов (fix: альбом архивировался N раз)
#
# Проблема: расширение присылает N постов альбома через N последовательных
# HTTP-запросов (quick_add_upload). Каждый запрос видит все предыдущие посты
# уже с file_path → архивирует частичный альбом (1, 2, 3... медиа).
#
# Также для смешанных альбомов (фото mode B + видео mode A): фото приходит
# сразу (pending), видео скачивается 2-3 сек через worker. Нужно дождаться
# скачивания видео перед архивацией.
#
# Решение: debounce-таймер. При каждом поступлении поста с media_group_id
# откладываем архивацию на ALBUM_ARCHIVE_DELAY сек. Если за это время приходит
# новый пост группы — сбрасываем таймер. Когда таймер срабатывает, проверяем
# все ли посты имеют file_path, и если да — архивируем целиком.
# ---------------------------------------------------------------------------

_ALBUM_ARCHIVE_DELAY: float = float(os.getenv("ALBUM_ARCHIVE_DELAY", "15.0"))
_album_archive_timers: dict[str, asyncio.Task] = {}
_album_archive_timers_lock: asyncio.Lock | None = None
# Множество уже архивированных групп — защита от повторной архивации.
# После успешной archive_album группа добавляется сюда. Если debounce-таймер
# срабатывает повторно (race condition), _do_album_archive_check видит группу
# в этом множестве и пропускает.
_archived_groups: dict[str, float] = {}  # media_group_id → timestamp
# Таймаут для очистки _archived_groups — чтобы при повторной отправке того же
# твита (через час) альбом мог архивироваться заново.
_ARCHIVED_GROUPS_TTL: int = 3600  # 1 час
# v0.4.67: группы, чья архивация идёт ПРЯМО СЕЙЧАС (send_media_group в полёте).
# Защита от дубля альбома в служебном канале: маркер _archived_groups ставится
# только ПОСЛЕ успешной отправки, поэтому два таймера, сработавшие с интервалом
# меньше длительности отправки, оба проходили проверку и отправляли альбом
# дважды. Маркер ставится ДО отправки — параллельный таймер его видит и
# пропускает группу.
_album_archiving_now: set[str] = set()


def _get_album_timers_lock() -> asyncio.Lock:
    global _album_archive_timers_lock
    if _album_archive_timers_lock is None:
        _album_archive_timers_lock = asyncio.Lock()
    return _album_archive_timers_lock


async def schedule_album_archive(media_group_id: str) -> None:
    """Откладывает архивацию альбома на ALBUM_ARCHIVE_DELAY секунд.

    Если уже есть запланированная архивация для этой группы — отменяем её
    и начинаем новый отсчёт. Когда таймер срабатывает, проверяем все ли посты
    группы имеют file_path, и если да — archive_album.

    v0.4.67: таймер, чья архивация УЖЕ идёт (send_media_group в полёте),
    НЕ отменяем — отмена рвёт HTTP-запрос на середине: Telegram мог уже
    опубликовать альбом, а маркер «архивировано» не ставится → повторная
    архивация = дубль в служебном канале. Вместо отмены просто планируем
    новый таймер: он сработает позже и пропустит группу через _archived_groups.
    """
    lock = _get_album_timers_lock()
    async with lock:
        # Отменяем существующий таймер для этой группы (если он ещё спит —
        # если его архивация уже идёт, не трогаем, см. комментарий выше)
        existing = _album_archive_timers.get(media_group_id)
        if (
            existing
            and not existing.done()
            and media_group_id not in _album_archiving_now
        ):
            existing.cancel()

        # Планируем новый
        task = asyncio.create_task(_do_album_archive_check(media_group_id))
        _album_archive_timers[media_group_id] = task


async def _do_album_archive_check(media_group_id: str) -> None:
    """Ждёт ALBUM_ARCHIVE_DELAY сек, затем архивирует альбом если все посты готовы."""
    import time

    try:
        await asyncio.sleep(_ALBUM_ARCHIVE_DELAY)

        # Очистка старых записей в _archived_groups (TTL)
        now = time.time()
        expired = [k for k, ts in _archived_groups.items() if now - ts > _ARCHIVED_GROUPS_TTL]
        for k in expired:
            _archived_groups.pop(k, None)

        # Защита от повторной архивации: если группа уже архивирована ИЛИ её
        # архивация идёт прямо сейчас — пропускаем (v0.4.67: раньше проверялся
        # только _archived_groups, который заполняется ПОСЛЕ успешной отправки,
        # поэтому два таймера с близким временем срабатывания оба отправляли
        # альбом → дубль в служебном канале).
        if (
            media_group_id in _archived_groups
            or media_group_id in _album_archiving_now
        ):
            log.info("Альбом %s уже архивирован/архивируется — пропускаем", media_group_id)
            return

        from app.repositories import posts as posts_repo

        group_posts = await posts_repo.find_posts_by_media_group_id(media_group_id)
        if not group_posts:
            return

        # Проверяем: все ли посты готовы (скачаны ИЛИ имеют tg_file_id)?
        # v0.4.81: пост с tg_file_id готов и без file_path — медиа из ЛС/
        # форвардов не скачивается при приёме, архив уходит по file_id.
        def _ready(p: dict) -> bool:
            return bool(p.get("file_path") or p.get("tg_file_id"))

        ready = [p for p in group_posts if _ready(p)]
        not_ready = [p for p in group_posts if not _ready(p)]

        if not_ready:
            log.info(
                "Альбом %s: %d/%d постов готовы (%d без file_path) — пропускаем, "
                "ждём когда скачаются остальные",
                media_group_id, len(ready), len(group_posts), len(not_ready),
            )
            return

        # v0.4.72: если в альбоме есть видео, ждущее обработки — не архивируем
        # оригинал. Архивация произойдёт после обработки/скипа
        # (archive_post_after_processing перезапустит debounce-таймер).
        awaiting = [p for p in group_posts if awaiting_processing(p)]
        if awaiting:
            log.info(
                "Альбом %s: посты %s ждут обработки видео — архивация отложена",
                media_group_id, [p["id"] for p in awaiting],
            )
            return

        # Все посты готовы → архивируем как один альбом. H3: помечаем
        # архивированной ТОЛЬКО при успехе — раньше marker ставился до отправки,
        # и при провале archive_album (возвращает False без исключения) группа
        # оставалась в _archived_groups навсегда и повторная архивация не выполнялась.
        # v0.4.67: маркер «идёт архивация» ставим ДО отправки (параллельный
        # таймер пропустит группу), снимаем в finally при любом исходе.
        _album_archiving_now.add(media_group_id)
        try:
            ok = await archive_album(group_posts, 0)
        finally:
            _album_archiving_now.discard(media_group_id)
        if ok:
            _archived_groups[media_group_id] = now
            log.info(
                "Альбом %s архивирован после debounce (%d постов)",
                media_group_id, len(group_posts),
            )
        else:
            log.warning(
                "Альбом %s: archive_album вернул ошибку — не помечаем архивированным, "
                "попробуем при следующем поступлении поста группы",
                media_group_id,
            )
    except asyncio.CancelledError:
        # Таймер отменён новым постом группы — нормально
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("Album archive check failed for %s: %s", media_group_id, e)
        # При ошибке — убираем из archived, чтобы можно было повторить
        _archived_groups.pop(media_group_id, None)
    finally:
        lock = _get_album_timers_lock()
        async with lock:
            # v0.4.67: убираем из словаря только СВОЮ запись. Раньше отменённый
            # таймер стирал запись НОВОГО таймера (перезаписанную в
            # schedule_album_archive): следующий пост группы не находил таймер
            # в словаре → не отменял живущий → ДВА таймера жили параллельно и
            # оба отправляли альбом → дубль в служебном канале.
            try:
                if _album_archive_timers.get(media_group_id) is asyncio.current_task():
                    _album_archive_timers.pop(media_group_id, None)
            except Exception:  # noqa: BLE001 — cleanup не критичен
                pass


def _sanitize_tag_id(value: str | int | None) -> str:
    """Убирает минус из chat_id для тегов (Telegram ломает #from_-100...).

    -1002435408188 → 1002435408188
    """
    if value is None:
        return ""
    return str(value).lstrip("-")


def _source_tag(post: dict[str, Any], target_channel_id: int) -> str:
    """Формирует тег источника: #from_<chat_id> или #from_dm."""
    st = post.get("source_type", "")
    sid = post.get("source_id")
    if st in ("telegram_channel",) and sid:
        return f"#from_{_sanitize_tag_id(sid)}"
    # telegram_direct, telegram_user и всё из ЛС — #from_dm
    return "#from_dm"


def _build_tags(post: dict[str, Any], target_channel_id: int, all_types: list[str]) -> str:
    """Собирает строку тегов для подписи архивного сообщения."""
    tags = [
        _source_tag(post, target_channel_id),
        f"#to_{_sanitize_tag_id(target_channel_id)}",
    ]
    for ft in all_types:
        tag = TYPE_TAGS.get(ft, ft)
        hashtag = f"#{tag}"
        if hashtag not in tags:
            tags.append(hashtag)
    return " ".join(tags)


async def archive_post(post: dict[str, Any], target_channel_id: int, all_types: list[str] | None = None) -> bool:
    """Дублирует пост в служебный канал с тегами.

    all_types — список типов файлов (для альбома: ['photo', 'video']).
    Возвращает True если отправлено, False если архив выключен/ошибка.

    Поддерживает два режима:
    1. tg_file_id (Telegram-файлы из ЛС) — отправка по file_id.
    2. file_path (скачанные внешние файлы: gelbooru и т.д.) — отправка через FSInputFile.
    """
    archive_channel = await app_settings_repo.get_archive_channel_id()
    if not archive_channel:
        return False  # архив выключен

    tg_file_id = post.get("tg_file_id")
    file_path = post.get("file_path")
    if not tg_file_id and not file_path:
        return False  # нет ни file_id, ни file_path — не архивируем

    types = all_types or [post.get("file_type", "document")]
    tags = _build_tags(post, target_channel_id, types)

    try:
        import os

        from aiogram.types import FSInputFile

        from app.bot.runtime import get_bot

        bot = get_bot()
        file_type = post.get("file_type", "document")
        caption = post.get("original_caption")
        full_caption = f"{tags}\n{caption}" if caption else tags
        if len(full_caption) > 1024:
            full_caption = full_caption[:1021] + "..."

        # Определяем медиа-объект: tg_file_id (приоритет) или FSInputFile из file_path.
        # v0.4.72: обработанное видео (was_processed=1) архивируем ПО ФАЙЛУ —
        # tg_file_id указывает на оригинал до замазывания/кропа (та же политика,
        # что у scheduler._send_one_post).
        media_obj = tg_file_id
        if not media_obj or (file_path and bool(post.get("was_processed"))):
            media_obj = FSInputFile(file_path, filename=os.path.basename(file_path))

        post_id = post.get("id")
        if file_type == "photo":
            try:
                await _throttled_archive_send(
                    lambda: bot.send_photo(chat_id=archive_channel, photo=media_obj, caption=full_caption),
                    op_name="send_photo", post_id=post_id,
                )
            except Exception as photo_err:  # noqa: BLE001
                # «too big» / PHOTO_INVALID_DIMENSIONS / «can't use file of type
                # Document as Photo» (v0.4.82) — fallback на document.
                # H1: теперь это живой код (_throttled_archive_send пробрасывает исключение,
                # раньше проглатывал → fallback никогда не срабатывал).
                if _is_photo_fallback_error(photo_err):
                    log.warning("Пост #%s: фото отклонено (photo-метод) — fallback на send_document", post_id)
                    await _throttled_archive_send(
                        lambda: bot.send_document(chat_id=archive_channel, document=media_obj, caption=full_caption),
                        op_name="send_document", post_id=post_id,
                    )
                else:
                    raise
        elif file_type == "video":
            await _throttled_archive_send(
                lambda: bot.send_video(chat_id=archive_channel, video=media_obj, caption=full_caption),
                op_name="send_video", post_id=post_id,
            )
        elif file_type == "gif":
            await _throttled_archive_send(
                lambda: bot.send_animation(chat_id=archive_channel, animation=media_obj, caption=full_caption),
                op_name="send_animation", post_id=post_id,
            )
        elif file_type == "audio":
            await _throttled_archive_send(
                lambda: bot.send_audio(chat_id=archive_channel, audio=media_obj, caption=full_caption),
                op_name="send_audio", post_id=post_id,
            )
        elif file_type == "voice":
            await _throttled_archive_send(
                lambda: bot.send_voice(chat_id=archive_channel, voice=media_obj, caption=full_caption),
                op_name="send_voice", post_id=post_id,
            )
        else:
            await _throttled_archive_send(
                lambda: bot.send_document(chat_id=archive_channel, document=media_obj, caption=full_caption),
                op_name="send_document", post_id=post_id,
            )
        log.info("Пост #%s архивирован в канал %s", post_id, archive_channel)
        return True
    except Exception as e:  # noqa: BLE001 — архив не критичен (fallback дляunexpected errors outside send)
        log.warning("Не удалось архивировать пост #%s: %s", post.get("id"), e)
        return False


async def archive_album(posts: list[dict[str, Any]], target_channel_id: int) -> bool:
    """Дублирует альбом (несколько постов) в служебный канал через send_media_group.

    Поддерживает два источника медиа (как archive_post):
      1. tg_file_id — посты из Telegram (отправка по file_id).
      2. file_path — посты из расширения/парсера (FSInputFile, локальный файл).
    """
    archive_channel = await app_settings_repo.get_archive_channel_id()
    if not archive_channel:
        return False

    all_types = list(dict.fromkeys(p.get("file_type", "document") for p in posts))
    tags = _build_tags(posts[0] if posts else {}, target_channel_id, all_types)

    try:
        import os

        from aiogram.types import (
            FSInputFile,
            InputMediaAudio,
            InputMediaDocument,
            InputMediaPhoto,
            InputMediaVideo,
        )

        from app.bot.runtime import get_bot

        bot = get_bot()
        media: list[InputMediaPhoto | InputMediaVideo | InputMediaDocument | InputMediaAudio] = []
        sent_idx = 0
        for p in posts:
            fid = p.get("tg_file_id")
            file_path = p.get("file_path")
            if not fid and not file_path:
                log.warning("Пост #%s альбома без tg_file_id и file_path — пропущен в архиве", p.get("id"))
                continue
            ft = p.get("file_type", "document")
            cap = tags if sent_idx == 0 else None
            sent_idx += 1
            # Определяем медиа-объект: tg_file_id (приоритет) или FSInputFile из file_path.
            # v0.4.72: обработанное (was_processed=1) — по файлу, tg_file_id — оригинал.
            media_obj = fid
            if not media_obj or (file_path and bool(p.get("was_processed"))):
                media_obj = FSInputFile(file_path, filename=os.path.basename(file_path))
            if ft == "photo":
                media.append(InputMediaPhoto(media=media_obj, caption=cap))
            elif ft == "video":
                media.append(InputMediaVideo(media=media_obj, caption=cap))
            elif ft == "audio":
                media.append(InputMediaAudio(media=media_obj, caption=cap))
            else:
                media.append(InputMediaDocument(media=media_obj, caption=cap))

        if not media:
            return False
        # Обрезаем подпись первого элемента до 1024 (лимит Telegram для album caption)
        if media and media[0].caption and len(media[0].caption) > 1024:
            media[0].caption = media[0].caption[:1021] + "..."

        # post_id первого поста альбома — для логов
        first_post_id = posts[0].get("id") if posts else None

        try:
            result = await _throttled_archive_send(
                lambda: bot.send_media_group(chat_id=archive_channel, media=media),
                op_name="send_media_group", post_id=first_post_id,
            )
        except Exception as group_err:  # noqa: BLE001
            # v0.4.82: группа отклонена из-за фото («too big» / dimensions /
            # «can't use file of type Document as Photo» — фото-документ из ЛС).
            # Отправляем посты по одному: archive_post сам делает document-fallback
            # для проблемного фото (симметрично scheduler._send_album_group).
            if _is_photo_fallback_error(group_err):
                log.warning(
                    "Альбом (первый пост #%s) отклонён (%s) — архивирую посты по одному",
                    first_post_id, type(group_err).__name__,
                )
                ok_any = False
                for p in posts:
                    if await archive_post(p, target_channel_id):
                        ok_any = True
                return ok_any
            raise
        if result is None:
            log.warning("Не удалось архивировать альбом (первый пост #%s) — все retry исчерпаны", first_post_id)
            return False
        # Захват file_id для всех постов альбома (message[i] ↔ media[i] ↔ posts[i])
        try:
            from app.repositories import posts as posts_repo
            from app.utils.telegram_files import extract_file_id_from_message

            if isinstance(result, (list, tuple)):
                for i, msg in enumerate(result):
                    if i < len(posts):
                        fid = extract_file_id_from_message(msg)
                        if fid:
                            await posts_repo.set_tg_file_id(posts[i]["id"], fid)
            elif posts:
                fid = extract_file_id_from_message(result)
                if fid:
                    await posts_repo.set_tg_file_id(posts[0]["id"], fid)
        except Exception:  # noqa: BLE001 — захват не критичен
            log.warning("Не удалось захватить file_id после архивации альбома", exc_info=True)
        log.info("Альбом (%d медиа) архивирован", len(media))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось архивировать альбом: %s", e)
        return False
