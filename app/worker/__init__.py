"""Worker — обработчик персистентной очереди задач task_queue (ТЗ §4.2.2, Фаза 3).

Жизненный цикл поста (ТЗ §2.3.4):
    new → downloading → pending → sent
                  |       └→ failed
                  └→ duplicate / possible_duplicate

Worker опрашивает task_queue на задачи со статусом 'queued' и обрабатывает их:
  - task_type='download': скачивает медиа (new → downloading → pending).
      * Если у поста есть tg_file_id (Telegram-источник) — скачивать не нужно,
        сразу переводим в pending (стратегия file_id, ТЗ §2.1.1 п.4).
      * Иначе — download_media(source_url) → сохраняем file_path/file_type/file_size.
  - task_type='process': медиа-конвейер (кроп, перекодировка) — Фаза 5, пока stub.
  - task_type='repost': повторная отправка — пока stub.

Retry-стратегия:
  - task_queue.attempts инкрементируется в take_next() при каждом захвате.
  - При retryable-ошибке (сеть/429/5xx/timeout): если attempts < max_attempts →
    requeue (status=queued, attempts сохраняется); иначе → mark_error + mark_failed.
  - При permanent-ошибке (4xx/превышение размера/нет URL): сразу mark_error +
    mark_failed, без ретрая.

Stale-cleanup: периодически (worker_cleanup_interval_seconds) сбрасывает зависшие
in_progress задачи (worker упал / рестарт) обратно в queued — см. reset_stale_in_progress.

Запускается внутри uvicorn-процесса (как и scheduler) — отдельный процесс не нужен,
т.к. SQLite single-writer и task_queue рассчитана на одного потребителя.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any
from urllib.parse import urlparse

from app.config.settings import settings
from app.repositories import (
    posts as posts_repo,
)
from app.repositories import (
    task_queue as tq,
)
from app.services import runtime_settings as rt
from app.services.parsers.xcom import XcomExtractError

log = logging.getLogger("worker")


def _xcom_error_hint(reason: str) -> str:
    """Подсказка «что делать» к ошибке yt-dlp (v0.4.85).

    X.com часто меняет API — старый yt-dlp перестаёт извлекать твиты
    («перестал отправлять НЕКОТОРЫЕ видео»). Подсказка в last_error
    подсказывает конкретное действие вместо безликого «не смог извлечь».
    """
    r = reason.lower()
    if any(m in r for m in ("rate", "429", "too many requests")):
        return " (X ограничил частоту запросов — подождите немного и нажмите ⟳ повторной загрузки)"
    if any(m in r for m in ("login", "auth", "cookies", "sign in", "sensitive")):
        return (
            " (твит требует входа в X: положите cookies.txt в data/ и укажите"
            " путь в XCOM_COOKIES_PATH, либо сохраните пост из браузера расширением)"
        )
    if "unsupported url" in r or "unable to extract" in r or "not found" in r:
        return (
            " (похоже, твит удалён/скрыт, либо устарел yt-dlp — обновите его:"
            " Настройки → «Обновить yt-dlp» и повторите загрузку ⟳)"
        )
    return " (если твит открывается в браузере — обновите yt-dlp: Настройки → «Обновить yt-dlp» и повторите ⟳)"


# ---------------------------------------------------------------------------
# Хелперы для определения типа URL (x.com tweet vs прямая ссылка на медиа)
# ---------------------------------------------------------------------------

# Расширения, которые указывают на прямой медиа-файл (не HTML страницу).
_MEDIA_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".gifv",
               ".mp4", ".webm", ".mov", ".avi", ".mkv", ".m4v")


def _is_xcom_url(url: str) -> bool:
    """True если URL ведёт на x.com или twitter.com (tweet page или медиа CDN)."""
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    host = host.lower()
    return host in ("x.com", "twitter.com") or host.endswith(".x.com") or host.endswith(".twitter.com")


def _is_direct_media_url(url: str) -> bool:
    """True если URL указывает на прямой медиа-файл (по расширению или CDN-хосту).

    Прямые медиа-URL:
      - pbs.twimg.com/media/... (Twitter image CDN)
      - video.twimg.com/... (Twitter video CDN)
      - Любой URL с медиа-расширением (.jpg, .mp4, ...)
    НЕ прямые (нужен yt-dlp):
      - x.com/user/status/123 (tweet page)
      - twitter.com/user/status/123
    """
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    # Twitter CDN хосты — всегда прямые медиа-ссылки
    if host in ("pbs.twimg.com", "video.twimg.com", "ton.twimg.com"):
        return True
    # Проверяем расширение в path
    path = parsed.path.lower()
    return any(path.endswith(ext) or (ext in path) for ext in _MEDIA_EXTS)


class Worker:
    """Фоновый обработчик task_queue + опросчик подписок Gelbooru.

    Один экземпляр на процесс (singleton через get_worker()). Запускает три asyncio-задачи:
      - _poll_loop: цикл опроса task_queue (download/process/repost);
      - _cleanup_loop: периодический сброс stale in_progress задач;
      - _subscription_loop: опрос due-подписок gelbooru (Фаза 3 этап 3).

    Безопасен для graceful shutdown: stop() отменяет все задачи и ждёт их завершения.
    """

    def __init__(self) -> None:
        self._poll_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._subscription_task: asyncio.Task | None = None
        self._running = False
        # Счётчики для /health/worker и логирования
        self.processed = 0
        self.errors = 0
        self.requeued = 0
        # Счётчики подписок (Фаза 3 этап 3)
        self.subs_checked = 0
        self.subs_new_posts = 0
        self.subs_notified = 0

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        """Запускает polling-, cleanup- и subscription-циклы. Idempotent."""
        if self._running:
            log.warning("Worker.start(): уже запущен — пропуск")
            return
        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop(), name="worker.poll")
        self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="worker.cleanup")
        if settings.gelbooru_subs_enabled:
            self._subscription_task = asyncio.create_task(self._subscription_loop(), name="worker.subs")
        else:
            log.info("Worker: подписки Gelbooru отключены (gelbooru_subs_enabled=False)")
        log.info(
            "Worker запущен (poll=%.1fs, max_attempts=%d, stale=%dмин, cleanup=%ds, subs=%ds)",
            settings.worker_poll_interval_seconds,
            settings.worker_max_attempts,
            settings.worker_stale_timeout_minutes,
            settings.worker_cleanup_interval_seconds,
            settings.gelbooru_subs_poll_interval_seconds if settings.gelbooru_subs_enabled else 0,
        )

    async def stop(self) -> None:
        """Останавливает циклы и ждёт их завершения (graceful shutdown)."""
        if not self._running:
            return
        self._running = False
        tasks = [t for t in (self._poll_task, self._cleanup_task, self._subscription_task) if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception as e:  # noqa: BLE001 — не роняем shutdown
                log.warning("Worker task завершился с ошибкой при stop: %s", e)
        self._poll_task = None
        self._cleanup_task = None
        self._subscription_task = None
        log.info(
            "Worker остановлен (processed=%d, errors=%d, requeued=%d, subs_checked=%d, subs_new=%d, subs_notified=%d)",
            self.processed, self.errors, self.requeued,
            self.subs_checked, self.subs_new_posts, self.subs_notified,
        )

    # ------------------------------------------------------------------
    # Основной polling-цикл
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        """Цикл: take_next → process → mark_done/error/requeue → sleep → повтор."""
        log.info("Worker poll-loop запущен")
        while self._running:
            try:
                task = await tq.take_next()
                if task is None:
                    # Очередь пуста — спим, чтобы не грузить БД busy-loop'ом
                    await asyncio.sleep(settings.worker_poll_interval_seconds)
                    continue
                await self._process_task(task)
            except asyncio.CancelledError:
                log.info("Worker poll-loop отменён")
                raise
            except Exception as e:  # noqa: BLE001 — не роняем цикл из-за одной задачи
                log.exception("Worker poll-loop: необработанная ошибка: %s", e)
                # Короткая пауза перед продолжением — защита от tight error-loop
                await asyncio.sleep(min(settings.worker_poll_interval_seconds, 5.0))

    async def _process_task(self, task: dict[str, Any]) -> None:
        """Обрабатывает одну захваченную задачу (status уже in_progress)."""
        task_id = task["id"]
        task_type = task["task_type"]
        post_id = task["post_id"]
        attempts = task.get("attempts", 0)
        self.processed += 1

        log.info("Worker: задача #%s (type=%s, post #%s, attempts=%d)", task_id, task_type, post_id, attempts)

        try:
            if task_type == "download":
                await self._handle_download(task)
            elif task_type == "process":
                # Медиа-конвейер (кроп/перекодировка) — Фаза 5. Пока stub.
                log.info("Worker: task_type='process' (post #%s) — не реализован, mark done", post_id)
            elif task_type == "repost":
                # Повторная отправка — будущий этап. Пока stub.
                log.info("Worker: task_type='repost' (post #%s) — не реализован, mark done", post_id)
            else:
                log.warning("Worker: неизвестный task_type=%r (задача #%s) — mark error", task_type, task_id)
                await tq.mark_error(task_id, f"Неизвестный task_type: {task_type}")
                self.errors += 1
                return

            await tq.mark_done(task_id)
        except _PermanentTaskError as e:
            # Неустранимая ошибка — без ретрая
            log.error("Worker: permanent error (задача #%s, post #%s): %s", task_id, post_id, e)
            await tq.mark_error(task_id, str(e))
            await posts_repo.mark_failed(post_id, str(e))
            self.errors += 1
        except _RetryableTaskError as e:
            # Ретраимая ошибка — проверяем лимит попыток
            max_attempts = await rt.worker_max_attempts()
            if attempts >= max_attempts:
                log.error(
                    "Worker: retryable error, лимит попыток исчерпан (задача #%s, post #%s, attempts=%d): %s",
                    task_id, post_id, attempts, e,
                )
                await tq.mark_error(task_id, f"Лимит попыток ({attempts}): {e}")
                await posts_repo.mark_failed(post_id, f"Лимит попыток: {e}")
                self.errors += 1
            else:
                # v0.4.83: отложенный ретрай — раньше задача возвращалась в очередь
                # мгновенно и все попытки сгорали за секунды при кратковременном
                # обрыве сети. Пауза берётся из «Настроек» (worker_retry_delay_seconds).
                delay = await rt.worker_retry_delay_seconds()
                log.warning(
                    "Worker: retryable error, requeue через %d сек (задача #%s, post #%s, attempts=%d/%d): %s",
                    delay, task_id, post_id, attempts, max_attempts, e,
                )
                await tq.requeue(task_id, delay_seconds=delay)
                self.requeued += 1
        except asyncio.CancelledError:
            # Shutdown — задачу НЕ помечаем done/error (она останется in_progress,
            # будет сброшена cleanup'ом при следующем старте). Поднимаем дальше.
            log.info("Worker: задача #%s отменена при shutdown (останется in_progress → stale cleanup)", task_id)
            raise
        except Exception as e:  # noqa: BLE001 — любая неожиданная ошибка = retryable
            # Неизвестная ошибка — трактуем как retryable (безопаснее, чем permanent)
            max_attempts = await rt.worker_max_attempts()
            if attempts >= max_attempts:
                log.exception(
                    "Worker: неожиданная ошибка, лимит попыток (задача #%s, post #%s): %s",
                    task_id, post_id, e,
                )
                await tq.mark_error(task_id, f"Неожиданная ошибка (попыток {attempts}): {e}")
                await posts_repo.mark_failed(post_id, str(e))
                self.errors += 1
            else:
                delay = await rt.worker_retry_delay_seconds()
                log.warning(
                    "Worker: неожиданная ошибка, requeue через %d сек (задача #%s, post #%s, attempts=%d/%d): %s",
                    delay, task_id, post_id, attempts, max_attempts, e,
                )
                await tq.requeue(task_id, delay_seconds=delay)
                self.requeued += 1

    # ------------------------------------------------------------------
    # Обработчики по task_type
    # ------------------------------------------------------------------

    async def _handle_download(self, task: dict[str, Any]) -> None:
        """Обрабатывает task_type='download': скачивает медиа для поста.

        Стратегия (ТЗ §2.1.1 п.4, §4.2.2):
          1. Пост уже имеет tg_file_id (Telegram-источник) → скачивать не нужно,
             сразу pending (отправка пойдёт по file_id).
          2. Пост имеет file_path (mode B расширения) → уже на диске, → pending.
          3. Пост имеет source_url — внешний источник → download_media().
             ОСОБЫЙ СЛУЧАЙ: x.com/twitter tweet URL (не прямая ссылка на медиа) —
             прямое HTTP GET вернёт HTML страницу. В этом случае используем
             yt-dlp (через XcomParser) для извлечения прямой ссылки на медиа,
             затем скачиваем её.
          4. Нет ни того, ни другого → permanent error.

        Жизненный цикл: new → downloading → pending (success) | failed (error).
        """
        post_id = task["post_id"]
        payload = task.get("payload") or {}

        post = await posts_repo.get_post(post_id)
        if post is None:
            raise _PermanentTaskError(f"Пост #{post_id} не найден (удалён?)")

        # 1. file_id-стратегия: пост из Telegram, скачивать не нужно
        if post.get("tg_file_id") and not post.get("source_url"):
            log.info("Worker: пост #%s уже имеет tg_file_id — скачивание не требуется, → pending", post_id)
            await posts_repo.update_status(post_id, "pending")
            return

        # 2. Если у поста уже есть file_path (mode B расширения загрузило файл
        # браузером и прислало через quick_add_upload) — считаем готовым к отправке.
        # ВАЖНО: архивируем такой пост! Раньше здесь был return БЕЗ архивации —
        # фото из расширения никогда не попадали в архив (только видео, которые
        # шли через yt-dlp download path). Теперь архивация вызывается для ВСЕХ
        # постов с file_path, независимо от пути (download или early-return).
        if post.get("file_path"):
            log.info("Worker: пост #%s уже имеет file_path=%s — → pending", post_id, post["file_path"])
            await posts_repo.update_status(post_id, "pending")
            # Архивация (ТЗ §2.4.5, блок D) — дублируем в служебный канал.
            await self._archive_post_safe(post_id)
            return

        url = post.get("source_url") or payload.get("media_url") or payload.get("url")
        if not url:
            raise _PermanentTaskError(
                f"Пост #{post_id}: нет tg_file_id, file_path и source_url — скачать невозможно"
            )

        # 3а. Особый случай: x.com/twitter tweet URL — НЕ прямая ссылка на медиа.
        # Прямое HTTP GET вернёт HTML страницу твита. Используем yt-dlp для извлечения
        # прямой ссылки на медиа, затем скачиваем её обычным download_media().
        source_type = post.get("source_type") or payload.get("site") or ""
        is_xcom = source_type in ("xcom", "x.com") or _is_xcom_url(url)
        is_direct_media = _is_direct_media_url(url)

        if is_xcom and not is_direct_media:
            log.info("Worker: пост #%s — x.com tweet URL, извлекаем медиа через yt-dlp: %s", post_id, url)
            await posts_repo.update_status(post_id, "downloading")
            try:
                media_url = await self._extract_xcom_media_url(url, post_id)
            except _PermanentTaskError:
                raise
            except XcomExtractError as e:
                # v0.4.85: yt-dlp упал с конкретной причиной (Rate-limited /
                # Login required / Unsupported URL / …) — доносим её до
                # last_error поста, иначе непонятно что делать. Раньше текст
                # терялся и пост падал с безликим «не смог извлечь медиа».
                reason = str(e).strip() or type(e).__name__
                hint = _xcom_error_hint(reason)
                raise _PermanentTaskError(
                    f"Пост #{post_id}: yt-dlp не смог извлечь медиа из твита {url}: "
                    f"{reason}{hint}"
                ) from e
            except Exception as e:
                raise _RetryableTaskError(f"yt-dlp extract failed для {url} (post #{post_id}): {e}") from e

            if not media_url:
                raise _PermanentTaskError(
                    f"Пост #{post_id}: yt-dlp не смог извлечь медиа из твита {url} "
                    "(медиа в твите не найдено — возможно, твит удалён или содержит только текст; "
                    "если твит живой — обновите yt-dlp: Настройки → «Обновить yt-dlp»)"
                )
            log.info("Worker: пост #%s — yt-dlp извлёк медиа: %s", post_id, media_url)
            url = media_url  # скачиваем прямую ссылку

        # 3б. Скачивание внешнего файла
        await posts_repo.update_status(post_id, "downloading")

        # Если URL — m3u8 (HLS плейлист), download_media не справится (получит текст).
        # Используем yt-dlp для скачивания (он умеет HLS) — на тот же tweet URL,
        # но с --write-download-cache и форматом bestvideo+bestaudio.
        is_m3u8 = url.endswith(".m3u8") or "m3u8" in url.lower()

        if is_m3u8:
            # Для m3u8 (GIF-видео Twitter) — скачиваем через yt-dlp напрямую.
            # Используем исходный tweet URL из post.source_url, не m3u8 URL.
            tweet_url = post.get("source_url") or payload.get("url") or url
            log.info("Worker: пост #%s — m3u8 URL, скачиваем через yt-dlp: %s", post_id, tweet_url)
            result = await self._download_via_ytdlp(tweet_url, post_id)
        else:
            try:
                from app.services.media.downloader import (
                    DownloadError,
                    PermanentDownloadError,
                    download_media,
                )

                result = await download_media(
                    url=url,
                    post_id=post_id,
                    referer=payload.get("referer"),
                    user_agent=payload.get("user_agent"),
                    extra_headers=payload.get("headers"),
                )
            except PermanentDownloadError as e:
                raise _PermanentTaskError(str(e)) from e
            except DownloadError as e:
                raise _RetryableTaskError(str(e)) from e

        # Конвертация видео в mp4 (webm/mkv/... с gelbooru и др. — Telegram
        # плохо играет webm; пользователь просил mp4). Файл заменяется на месте
        # (post_<id>.mp4), при неудаче остаётся исходник. Только для file_type=video:
        # gif (animation) не трогаем.
        if result["file_type"] == "video":
            try:
                from app.services.media.transcode import convert_video_to_mp4

                converted = await convert_video_to_mp4(result["file_path"])
                if converted:
                    result = {
                        **result,
                        "file_path": converted,
                        "mime_type": "video/mp4",
                        "file_size": os.path.getsize(converted),
                    }
            except Exception as e:  # noqa: BLE001 — конвертация не должна валить задачу
                log.warning("Worker: конвертация видео поста #%s не удалась (оставляю исходник): %s", post_id, e)

        # Проверка на NSFW-заглушку пикабу (v0.4.61): CDN пикабу отдаёт 18+
        # картинки только с cookies браузера — анонимное скачивание сервером
        # получает белую GIF-заглушку «NSFW» в размерах реальной картинки.
        # Раньше она молча уходила в очередь и публиковалась в канал. Теперь
        # пост помечается failed с понятным сообщением (и подсказкой про
        # расширение: картинки pikabu качаются браузером, mode B).
        if source_type == "pikabu" and result["file_type"] in ("photo", "gif"):
            from app.services.media.nsfw_stub import is_pikabu_nsfw_stub

            if is_pikabu_nsfw_stub(result["file_path"]):
                try:
                    os.remove(result["file_path"])
                except OSError:
                    pass
                raise _PermanentTaskError(
                    "Пикабу отдал заглушку NSFW (18+) вместо картинки: CDN отдаёт "
                    "18+ медиа только с cookies браузера, а сервер качает анонимно. "
                    "Обновите расширение до v1.2+ (картинки pikabu качаются браузером "
                    "автоматически) и добавьте пост с залогиненным pikabu.ru."
                )

        # Сохраняем метаданные файла + переводим в pending (готов к отправке)
        await posts_repo.set_file_info(
            post_id,
            file_path=result["file_path"],
            file_type=result["file_type"],
            file_size=result["file_size"],
            mime_type=result["mime_type"],
        )

        # v0.4.69: чекбокс «нужна обработка» из расширения — применяется после
        # скачивания, когда file_type известен точно. v0.4.74: и для КАРТИНОК
        # (тот же пайплайн замазывания марок); пост уходит в раздел «Обработка
        # видео», отправка блокируется до обработки.
        if result["file_type"] in ("video", "photo") and payload.get("needs_processing"):
            fresh = await posts_repo.get_post(post_id)
            if fresh and not fresh.get("needs_processing") and not fresh.get("was_processed"):
                await posts_repo.set_processing_flags(
                    post_id, needs_processing=True, processing_status="pending"
                )
                log.info(
                    "Worker: пост #%s — %s помечено «нужна обработка» (из расширения)",
                    post_id, result["file_type"],
                )
        # Политика очереди (crop_video) — если пост уже привязан к очереди.
        try:
            await posts_repo.apply_queue_video_policy(post_id)
        except Exception as e:  # noqa: BLE001
            log.warning("Worker: apply_queue_video_policy(#%s): %s", post_id, e)

        # pHash-дедупликация (ТЗ §2.4.3, Фаза 3 этап 2):
        # После скачивания вычисляем pHash (только для изображений), сохраняем в БД,
        # ищем визуальные дубликаты. Если найден → possible_duplicate (не pending),
        # ручная проверка модератором. Иначе → pending (готов к отправке).
        final_status = "pending"
        try:
            from app.services.dedup.phash import check_visual_duplicate, compute_and_store_phash

            phash = await compute_and_store_phash(post_id, result["file_path"], result["file_type"])
            if phash is not None:
                dupes = await check_visual_duplicate(phash, exclude_post_id=post_id)
                if dupes:
                    dupe_ids = [d["post_id"] for d in dupes[:5]]
                    log.warning(
                        "Worker: пост #%s — визуальный дубликат (pHash=%s, distance≤%d): похожие посты %s",
                        post_id, phash, await rt.phash_max_distance(), dupe_ids,
                    )
                    final_status = "possible_duplicate"
                    # Фидбек «дубликат чего?»: сохраняем ближайший оригинал,
                    # чтобы UI «Входящих» показал ссылку на него.
                    await posts_repo.set_duplicate_of(post_id, dupes[0]["post_id"])
                else:
                    log.info("Worker: пост #%s — pHash уникален (%s)", post_id, phash)
        except Exception as e:  # noqa: BLE001 — дедупликация не должна блокировать отправку
            log.warning("Worker: pHash-проверка поста #%s не удалась (пропуск, → pending): %s", post_id, e)

        await posts_repo.update_status(post_id, final_status)
        log.info("Worker: пост #%s → %s (file_path=%s)", post_id, final_status, result["file_path"])

        # Архивация в служебный канал (ТЗ §2.4.5, блок D).
        # После скачивания файла — дублируем в служебный канал (если задан).
        # Вынесено в _archive_post_safe — используется и здесь, и в early-return path.
        await self._archive_post_safe(post_id)

    async def _archive_post_safe(self, post_id: int) -> None:
        """Архивирует пост в служебный канал (если задан archive_channel).

        v0.4.72: делегирует в services.archive.ingest_archive — единая точка
        входа, которая пропускает видео «нужна обработка» (не processed/skipped):
        в архив уйдёт ОБРАБОТАННАЯ версия после завершения обработки
        (archive_post_after_processing), а не оригинал.
        """
        try:
            from app.services.archive import ingest_archive

            await ingest_archive(post_id)
        except Exception as e:  # noqa: BLE001 — архивация не критична
            log.warning("Worker: архивация поста #%s не удалась: %s", post_id, e)

    async def _extract_xcom_media_url(self, tweet_url: str, post_id: int) -> str | None:
        """Извлекает прямую ссылку на медиа из твита через yt-dlp (XcomParser).

        Вызывается когда worker получает URL вида https://x.com/user/status/123 —
        это tweet page (HTML), а не прямая ссылка на медиа. yt-dlp извлекает
        прямую ссылку на изображение/видео из твита.

        Для твитов с 2+ изображениями yt-dlp возвращает только первое (album).
        В будущем можно расширить до multi-media extraction.

        Возвращает прямой URL медиа или None если не удалось.
        """
        from app.services.parsers.xcom import get_xcom_parser

        parser = get_xcom_parser()
        external_post = await parser.extract(tweet_url)
        if external_post is None:
            log.warning("Worker: yt-dlp не извлёк медиа из %s (post #%s)", tweet_url, post_id)
            return None
        # ExternalPost.source_url — прямая ссылка на файл (pbs.twimg.com/... или video.twimg.com/...)
        return external_post.source_url

    async def _download_via_ytdlp(self, tweet_url: str, post_id: int) -> dict[str, Any]:
        """Скачивает медиа из твита через yt-dlp напрямую (с HLS-поддержкой).

        Используется когда XcomParser вернул m3u8 URL (HLS плейлист) — обычный
        download_media не умеет HLS и скачает текстовый плейлист вместо видео.
        yt-dlp умеет HLS: он сам парсит m3u8 и скачивает сегменты.

        Сохраняет файл в settings.downloads_dir/post_{id}.mp4 (или .jpg).

        Возвращает dict с ключами: file_path, file_type, file_size, mime_type.
        """
        import asyncio
        import os

        from app.config.settings import settings

        cookies_path = getattr(settings, "xcom_cookies_path", "") or ""
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
        }
        if cookies_path and os.path.exists(cookies_path):
            ydl_opts["cookiefile"] = cookies_path

        # Выходной файл: post_{id}.mp4 (yt-dlp добавит расширение если нужно)
        out_tmpl = str(settings.downloads_dir / f"post_{post_id}.%(ext)s")
        ydl_opts["outtmpl"] = out_tmpl

        loop = asyncio.get_event_loop()

        def _download_sync() -> dict[str, Any]:
            import yt_dlp

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(tweet_url, download=True)
                if not info:
                    raise RuntimeError(f"yt-dlp extract_info вернул None для {tweet_url}")
                # Определяем путь к скачанному файлу
                # yt-dlp сохраняет по outtmpl; достаём через prepare_filename
                filename = ydl.prepare_filename(info)
                if not os.path.exists(filename):
                    raise RuntimeError(f"yt-dlp не сохранил файл {filename}")
                ext = (info.get("ext") or "").lower()
                if ext in ("mp4", "webm", "mov", "avi", "mkv"):
                    file_type = "video"
                elif ext == "gif":
                    file_type = "gif"
                elif ext in ("jpg", "jpeg", "png", "webp", "bmp"):
                    file_type = "photo"
                else:
                    file_type = "document"
                size = os.path.getsize(filename)
                ct_map = {"mp4": "video/mp4", "webm": "video/webm", "jpg": "image/jpeg",
                          "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif"}
                mime = ct_map.get(ext, "application/octet-stream")
                return {"file_path": filename, "file_type": file_type, "file_size": size, "mime_type": mime}

        try:
            result = await loop.run_in_executor(None, _download_sync)
        except Exception as e:
            raise _RetryableTaskError(f"yt-dlp download failed для {tweet_url} (post #{post_id}): {e}") from e

        log.info(
            "Worker: пост #%s — yt-dlp скачал %s (%d байт, type=%s)",
            post_id, result["file_path"], result["file_size"], result["file_type"],
        )
        return result

    # ------------------------------------------------------------------
    # Stale-cleanup цикл
    # ------------------------------------------------------------------

    async def _cleanup_loop(self) -> None:
        """Периодически сбрасывает зависшие in_progress задачи в queued."""
        log.info("Worker cleanup-loop запущен (интервал %ds)", settings.worker_cleanup_interval_seconds)
        while self._running:
            try:
                await asyncio.sleep(settings.worker_cleanup_interval_seconds)
                if not self._running:
                    break
                reset = await tq.reset_stale_in_progress(await rt.worker_stale_timeout_minutes())
                if reset > 0:
                    log.warning(
                        "Worker cleanup: сброшено %d зависших in_progress задач (stale > %dмин)",
                        reset, await rt.worker_stale_timeout_minutes(),
                    )
            except asyncio.CancelledError:
                log.info("Worker cleanup-loop отменён")
                raise
            except Exception as e:  # noqa: BLE001 — не роняем cleanup-цикл
                log.exception("Worker cleanup-loop: необработанная ошибка: %s", e)
                await asyncio.sleep(60.0)  # пауза перед повтором

    # ------------------------------------------------------------------
    # Subscription-цикл (Фаза 3 этап 3 — опрос подписок Gelbooru)
    # ------------------------------------------------------------------

    async def _subscription_loop(self) -> None:
        """Периодически опрашивает due-подписки gelbooru (ТЗ §2.1.4).

        Интервал: settings.gelbooru_subs_poll_interval_seconds (по умолчанию 60с).
        Внутри цикла вызывается check_all_due_subscriptions(), которая:
          - берёт подписки с подошедшим check_interval_hours;
          - для каждой: search_posts(tags + blacklist) → новые посты → seen_posts;
          - уведомляет админа по notify_interval_minutes.
        """
        log.info("Worker subscription-loop запущен (интервал %ds)", settings.gelbooru_subs_poll_interval_seconds)
        while self._running:
            try:
                await asyncio.sleep(settings.gelbooru_subs_poll_interval_seconds)
                if not self._running:
                    break
                from app.services.gelbooru_subscriptions import check_all_due_subscriptions

                stats = await check_all_due_subscriptions()
                if stats["checked"] > 0 or stats["new_posts"] > 0:
                    self.subs_checked += stats["checked"]
                    self.subs_new_posts += stats["new_posts"]
                    self.subs_notified += stats["notified"]
                    log.info(
                        "Worker subs: проверено %d подписок, новых %d, уведомлений %d",
                        stats["checked"], stats["new_posts"], stats["notified"],
                    )
            except asyncio.CancelledError:
                log.info("Worker subscription-loop отменён")
                raise
            except Exception as e:  # noqa: BLE001 — не роняем subs-цикл
                log.exception("Worker subscription-loop: необработанная ошибка: %s", e)
                await asyncio.sleep(60.0)


# ---------------------------------------------------------------------------
# Внутренние классы ошибок (для разграничения retry/permanent в _process_task)
# ---------------------------------------------------------------------------


class _PermanentTaskError(Exception):
    """Неустранимая ошибка задачи — mark_error + mark_failed без ретрая."""


class _RetryableTaskError(Exception):
    """Ретраимая ошибка задачи — requeue (с учётом max_attempts)."""


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_worker: Worker | None = None


def get_worker() -> Worker:
    """Возвращает singleton Worker (создаёт при первом вызове)."""
    global _worker
    if _worker is None:
        _worker = Worker()
    return _worker


def reset_worker() -> None:
    """Сбрасывает singleton (для тестов). Останавливает работающий worker если есть."""
    global _worker
    if _worker is not None and _worker.running:
        # В тестах нет running event loop для await stop() — используем синхронную
        # отмену задач. Реальный stop() вызывается в lifespan.
        for t in (_worker._poll_task, _worker._cleanup_task, _worker._subscription_task):  # noqa: SLF001
            if t is not None and not t.done():
                t.cancel()
    _worker = None


def start_worker() -> Worker:
    """Запускает singleton worker (вызывается из main.py lifespan)."""
    w = get_worker()
    w.start()
    return w


async def stop_worker() -> None:
    """Останавливает singleton worker (вызывается из main.py lifespan shutdown)."""
    global _worker
    if _worker is not None:
        await _worker.stop()
    _worker = None


# ---------------------------------------------------------------------------
# Публичный API для тестов: обработать одну задачу синхронно (без loop)
# ---------------------------------------------------------------------------


async def process_one_task() -> bool:
    """Берёт и обрабатывает одну задачу из очереди. Для тестов и ручного запуска.

    Возвращает True если задача была обработана, False если очередь пуста.
    НЕ запускает polling-loop — просто один шаг.
    """
    task = await tq.take_next()
    if task is None:
        return False
    await get_worker()._process_task(task)  # noqa: SLF001 — публичный API для тестов
    return True
