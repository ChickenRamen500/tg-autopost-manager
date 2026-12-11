"""Оркестрация обработки видео (v0.4.69, расширено v0.4.73): запуск ffmpeg-задач
фоном, разрез на посты, удаление оригинала, скачивание видео из Telegram.

Посты с needs_processing=1 и processing_status='pending' обрабатываются на
странице «Обработка видео» (ручной запуск пользователем). Задача выполняется
в фоне (asyncio.create_task), статус пишется в posts.processing_status:
  pending → processing → processed | failed.

Результат (v0.4.72): части переносятся в ПАПКУ ОРИГИНАЛА с именами
«<оригинал>_замазано.mp4» / «_обработано» (без зон) + «_чiизN» для 2..N.
После обработки/скипа пост архивируется в служебный канал ОБРАБОТАННОЙ
версией (до v0.4.72 в архив уходил необработанный оригинал на ингесте).

Разрез (split_minutes > 0): ffmpeg создаёт N частей; часть 1 становится
file_path исходного поста, для частей 2..N создаются посты-клоны (та же
очередь/подпись, « (ч. i/N)»), идущие после исходного по created_at.

Скачивание из ТГ (v0.4.73): ТОЛЬКО через volume bot-api-data. Локальный Bot
API сервер не отдаёт файлы по HTTP в принципе (маршрута /file/bot<token>/
в tdlib/telegram-bot-api нет ни в одном релизе — это фича облачного
api.telegram.org), поэтому любые URL-варианты давали гарантированный 404
(посты #2324/#2325). Права: файлы сервера создаются от root (0600/0711) —
контейнер bot работает от root (docker-compose: user: "0:0").

Обработка КАРТИНОК (v0.4.74): тем же пайплайном — зоны/кроп/качество,
process_image в video_edit; расширение .mp4 больше не захардкожено.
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

# v0.4.75: фаза активной задачи для UI (ffmpeg → сохранение → архивация).
_phases: dict[int, str] = {}


def is_running(post_id: int) -> bool:
    task = _running.get(post_id)
    return task is not None and not task.done()


def _cleanup_job(post_id: int, _task: asyncio.Task) -> None:
    """Коллбэк завершения задачи: чистим реестры (v0.4.75 — и прогресс ffmpeg)."""
    _running.pop(post_id, None)
    _phases.pop(post_id, None)
    try:
        from app.services.media import video_edit

        video_edit.clear_ffmpeg_progress(post_id)
    except Exception:  # noqa: BLE001 — чистка не критична
        pass


def get_progress(post_id: int) -> dict[str, Any] | None:
    """Прогресс обработки поста для UI-поллинга: фаза + статистика ffmpeg.

    None — задачи нет (не запущена или уже завершена; терминальный статус
    читается из БД через web_processing_status).
    """
    if not is_running(post_id):
        return None
    phase = _phases.get(post_id, "processing")
    try:
        from app.services.media import video_edit

        stats = video_edit.get_ffmpeg_progress(post_id)
    except Exception:  # noqa: BLE001
        stats = None
    out: dict[str, Any] = {"phase": phase}
    if stats:
        out.update(stats)
    return out


def running_progress() -> list[dict[str, Any]]:
    """Прогресс ВСЕХ активных задач (для списка «Обработка видео»)."""
    out: list[dict[str, Any]] = []
    for post_id, task in list(_running.items()):
        if task.done():
            continue
        info = get_progress(post_id) or {"phase": "processing"}
        info["post_id"] = post_id
        out.append(info)
    return out


def start_processing_job(post_id: int, config: dict[str, Any], keep_original: bool) -> bool:
    """Запускает фоновую задачу обработки. False = уже идёт обработка."""
    if is_running(post_id):
        return False
    cfg = dict(config)
    cfg["keep_original"] = keep_original
    # Чистим возможные остатки прошлой записи прогресса
    try:
        from app.services.media import video_edit

        video_edit.clear_ffmpeg_progress(post_id)
    except Exception:  # noqa: BLE001
        pass
    _phases[post_id] = "ffmpeg"
    task = asyncio.create_task(_process_job(post_id, cfg), name=f"vproc-{post_id}")
    _running[post_id] = task
    task.add_done_callback(lambda _t, _pid=post_id: _cleanup_job(_pid, _t))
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
        # v0.4.74: картинки обрабатываются тем же пайплайном (зоны/кроп);
        # видео — как раньше. Разрез для картинок не поддерживается.
        # v0.4.75: progress_key=post_id — полоса прогресса ffmpeg в UI
        # (для картинок не трекается — они обрабатываются мгновенно).
        if video_edit.is_image_file(src):
            parts = await video_edit.process_image(src, cfg, work_dir=work_dir, progress_key=post_id)
        else:
            parts = await video_edit.process_video(src, cfg, work_dir=work_dir, progress_key=post_id)
    except video_edit.ProcessingError as e:
        log.error("Обработка #%s: ошибка ffmpeg: %s", post_id, e)
        await posts_repo.mark_processing_failed(post_id, str(e))
        return
    except Exception as e:  # noqa: BLE001 — любая ошибка не должна висеть в 'processing'
        log.exception("Обработка #%s: неожиданная ошибка", post_id)
        await posts_repo.mark_processing_failed(post_id, f"{type(e).__name__}: {e}")
        return

    try:
        _phases[post_id] = "saving"
        await _apply_results(post, src, parts, cfg, work_dir=work_dir)
    except Exception as e:  # noqa: BLE001
        log.exception("Обработка #%s: ошибка применения результатов", post_id)
        await posts_repo.mark_processing_failed(post_id, f"{type(e).__name__}: {e}")
        return

    log.info("Обработка #%s: готово (%d частей)", post_id, len(parts))

    # v0.4.72: архивация ПОСЛЕ обработки — в служебный канал уходит
    # ОБРАБОТАННЫЙ файл, а не оригинал (см. services/archive.py).
    _phases[post_id] = "archiving"
    try:
        from app.services.archive import archive_post_after_processing

        await archive_post_after_processing(post_id)
    except Exception as e:  # noqa: BLE001 — архивация не критична
        log.warning("Обработка #%s: архивация после обработки не удалась: %s", post_id, e)


async def _apply_results(
    post: dict[str, Any], src: str, parts: list[Path], cfg: dict[str, Any], *,
    work_dir: Path,
) -> None:
    """Применяет выход ffmpeg: перезапись поста частью 1 + клоны для 2..N.

    v0.4.72: выходные части ПЕРЕНОСЯТСЯ из work_dir (processed_<id>/part_NNN.mp4)
    в папку оригинала с понятным именем: <имя оригинала>_замазано.mp4
    (или _обработано, если зон замазывания не было) + «_чiизN» для частей 2..N.
    Раньше обработанный файл оставался в data/media/processed_<id>/part_001.mp4 —
    непонятно где и под служебным именем.

    v0.4.74: расширение выхода берётся из самой части (картинки — .jpg/.png/.webp,
    видео — .mp4); для картинок часть всегда одна (клонов нет).
    """
    post_id = post["id"]
    src_path = Path(src)
    out_dir = src_path.parent

    # Приписка: замазывание было → _замазано; только кроп/сжатие → _обработано.
    suffix = "_замазано" if cfg.get("zones") else "_обработано"
    total = len(parts)

    def _target(i: int, ext: str) -> Path:
        base = f"{src_path.stem}{suffix}" if i == 1 else f"{src_path.stem}{suffix}_ч{i}из{total}"
        candidate = out_dir / f"{base}{ext}"
        n = 2
        while candidate.exists():  # коллизия имён — не перезаписываем чужие файлы
            candidate = out_dir / f"{base}_{n}{ext}"
            n += 1
        return candidate

    moved: list[Path] = []
    for i, part in enumerate(parts, start=1):
        target = _target(i, part.suffix.lower() or ".mp4")
        shutil.move(str(part), str(target))
        moved.append(target)
        log.info("Обработка #%s: результат %d/%d → %s", post_id, i, total, target)
    # work_dir опустел — убираем служебную папку
    shutil.rmtree(work_dir, ignore_errors=True)

    first = moved[0]

    # Финальный файл остаётся рядом с оригиналом — он и уходит в отправку
    first_size = first.stat().st_size
    await posts_repo.mark_processed(post_id, file_path=str(first), file_size=first_size)

    # Клоны для частей 2..N: та же очередь/подпись/теги, идут после исходного.
    for i, part in enumerate(moved[1:], start=2):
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
    """Маскирует токен бота в URL/путях, попадающих в логи.

    v0.4.73: маскируются ОБЕ формы записи — «bot123:ABC» (в URL) и сырой
    «123:ABC» (в путях volume). Раньше маскировалась только та форма, что
    лежит в settings, и лог кандидата с tokendir без префикса bot уходил
    с ПОЛНЫМ токеном (пост #2324, «candidate /app/bot-api-data/<token>/...»).
    Формы различимы после маскирования: bot-префикс → «bot***», сырой → «***».
    """
    token = settings.bot_token
    if not token:
        return text
    text = text.replace(f"bot{token}", "bot***")
    return text.replace(token, "***")


async def _copy_from_volume(file_path: str, dest: Path) -> bool:
    """Читает файл local-bot-api из volume bot-api-data (ro mount) в dest.

    ЕДИНСТВЕННЫЙ рабочий способ получить файл (v0.4.73): локальный Bot API
    сервер не отдаёт файлы по HTTP (маршрута /file/bot<token>/<path> в
    tdlib/telegram-bot-api нет ни в одном релизе — HttpConnection парсит
    только /bot<token>/<метод>, и отдаёт JSON, а не байты). Файл при этом
    физически лежит на диске сервера: <files_dir>/<токен>/videos/file_N
    (tokendir = сырой токен БЕЗ префикса bot — Client.cpp:
    files_dir_ = files_directory + bot_token + '/').

    candidates включают все форматы пути и поиск по basename в любых
    поддиректориях (utils.local_bot_api). Копирование ПОТОКОВОЕ — видео
    бывают сотни МБ, читать в память целиком нельзя.

    v0.4.73: маскирование токена в логах (путь кандидата и текст OSError
    содержали полный токен); до 3 сканов с паузами + проверка стабильности
    размера (файл может ещё дописываться на диск сервера — v0.4.72).
    """
    from app.utils.local_bot_api import _resolve_local_file_candidates

    for scan in range(3):
        for cand in _resolve_local_file_candidates(file_path):
            try:
                if not cand.is_file() or cand.stat().st_size <= 0:
                    continue
                # Стабильность: размер не растёт две проверки подряд → файл готов
                size_a = cand.stat().st_size
                await asyncio.sleep(1.0)
                if not cand.is_file() or cand.stat().st_size != size_a:
                    log.info(
                        "fetch_telegram_video: candidate %s ещё дописывается",
                        _mask_secret(str(cand)),
                    )
                    continue
                with open(cand, "rb") as fsrc, open(dest, "wb") as fdst:
                    while True:
                        chunk = fsrc.read(1 << 20)
                        if not chunk:
                            break
                        fdst.write(chunk)
                log.info(
                    "fetch_telegram_video: файл взят из volume: %s",
                    _mask_secret(str(cand)),
                )
                return True
            except OSError as e:
                # v0.4.73: маскируем и путь, и текст ошибки — текст Permission
                # denied содержит полный путь с токеном.
                log.warning(
                    "fetch_telegram_video: candidate %s нечитаем: %s",
                    _mask_secret(str(cand)), _mask_secret(str(e)),
                )
        if scan < 2:
            await asyncio.sleep(3)
    return False


async def _log_volume_diagnostics(file_path: str) -> None:
    """Диагностика полного провала скачивания (v0.4.72, маскирование v0.4.73).

    Логирует содержимое volume bot-api-data (2 уровня) и результаты basename-
    поиска — по этому логу видно: файл физически отсутствует на диске сервера,
    лежит в другом tokendir, volume не примонтирован или закрыт правами.
    Токен маскируется в ОБЕИХ формах (URL и пути volume).
    """
    from app.utils.local_bot_api import _local_api_mount, _resolve_local_file_candidates

    mount = _local_api_mount()
    log.error(
        "fetch_telegram_video: ДИАГНОСТИКА. file_path=%r, mount=%s (exists=%s, is_dir=%s)",
        _mask_secret(file_path), mount, mount.exists(), mount.is_dir(),
    )
    try:
        if mount.is_dir():
            for entry in sorted(mount.iterdir())[:10]:
                log.error("fetch_telegram_video: volume: %s", _mask_secret(str(entry)))
                if entry.is_dir():
                    for sub in sorted(entry.iterdir())[:8]:
                        log.error(
                            "fetch_telegram_video: volume:   %s", _mask_secret(str(sub))
                        )
    except OSError as e:
        # Текст OSError содержит путь с токеном — маскируем (v0.4.73).
        log.error("fetch_telegram_video: volume недоступен (права?): %s", _mask_secret(str(e)))
    try:
        cands = [str(c) for c in _resolve_local_file_candidates(file_path)]
        log.error("fetch_telegram_video: candidates=%s", [_mask_secret(c) for c in cands])
    except Exception as e:  # noqa: BLE001
        log.error("fetch_telegram_video: candidates не построены: %s", _mask_secret(str(e)))


async def fetch_telegram_video(post_id: int) -> str:
    """Скачивает файл поста из Telegram в media_dir, возвращает новый file_path.

    Нужен для обработки постов из ЛС: у них есть только tg_file_id (файл не
    скачан). Стратегия (v0.4.73) — ЧТЕНИЕ ИЗ VOLUME bot-api-data, без HTTP:

      1. Свежий getFile (до 3 попыток): сервер начинает скачивание файла,
         если тот ещё не на диске, и возвращает путь вида
         /var/lib/telegram-bot-api/<токен>/videos/file_N (tokendir = сырой
         токен без префикса bot — Client.cpp:
         files_dir_ = files_directory + bot_token + '/').
      2. Потоковое чтение из volume bot-api-data (compose:
         bot-api-data:/app/bot-api-data:ro) по candidates — все форматы пути
         + basename-поиск, до 3 сканов с паузами (файл мог ещё дописываться).
      3. Провал → диагностика volume в лог + RuntimeError с причинами.

    ПОЧЕМУ БЕЗ HTTP: локальный Bot API сервер не реализует маршрут
    /file/bot<token>/<path> (это умеет только облачный api.telegram.org) —
    все варианты URL гарантированно давали 404 (посты #2324/#2325, логи
    2026-12-06: три варианта × три попытки → 404 при существующем файле).

    ПРАВА: файлы сервера создаются от root (файлы 0600, tokendir 0711) —
    контейнер bot должен работать от root (compose: user: "0:0" в сервисе
    bot), иначе Permission denied (баг репорта поста #2324).
    Бросает RuntimeError с человекочитаемым текстом.
    """
    post = await posts_repo.get_post(post_id)
    if post is None:
        raise RuntimeError(f"Пост #{post_id} не найден")
    if not post.get("tg_file_id"):
        raise RuntimeError(f"У поста #{post_id} нет tg_file_id — скачивать нечего")

    from app.bot.runtime import get_bot

    bot = get_bot()

    settings.media_dir.mkdir(parents=True, exist_ok=True)
    # v0.4.74: у поста-картинки правильное расширение (.jpg) — редактор зон
    # и ffmpeg опираются на суффикс; видео — как раньше (.mp4).
    is_image = str(post.get("mime_type") or "").startswith("image/") or post.get("file_type") == "photo"
    dest = Path(settings.media_dir) / (f"tg_{post_id}.jpg" if is_image else f"tg_{post_id}.mp4")

    # Свежий getFile (до 3 попыток): запускает скачивание файла сервером,
    # если тот ещё не на диске, и даёт актуальный file_path.
    file_info = None
    for attempt in range(3):
        try:
            file_info = await bot.get_file(post["tg_file_id"])
            if file_info and file_info.file_path:
                break
            log.warning(
                "fetch_telegram_video #%s: getFile вернул пустой file_path (попытка %d/3)",
                post_id, attempt + 1,
            )
            file_info = None
        except Exception as e:  # noqa: BLE001 — сетевые/API-ошибки getFile
            log.warning(
                "fetch_telegram_video #%s: getFile не удался (попытка %d/3): %s",
                post_id, attempt + 1, e,
            )
        if attempt < 2:
            await asyncio.sleep(3 + attempt * 4)
    if not file_info or not file_info.file_path:
        raise RuntimeError(
            "getFile не вернул file_path — local-bot-api не скачал файл "
            "(проверьте, что сервер запущен и бот разлогинен с облачного API: logOut)"
        )
    file_path = file_info.file_path
    log.info(
        "fetch_telegram_video #%s: getFile file_path=%r — читаю из volume bot-api-data",
        post_id, _mask_secret(file_path),
    )

    if await _copy_from_volume(file_path, dest):
        await posts_repo.set_file_info(
            post_id, file_path=str(dest), file_size=dest.stat().st_size
        )
        log.info(
            "fetch_telegram_video: пост #%s скачан из volume → %s (%d байт)",
            post_id, dest, dest.stat().st_size,
        )
        return str(dest)

    await _log_volume_diagnostics(file_path)
    raise RuntimeError(
        "Файл недоступен в volume bot-api-data. Возможные причины: "
        '(1) права доступа — в docker-compose у сервиса bot должен быть user: "0:0" '
        "(файлы local-bot-api создаются от root, прежний appuser получал Permission denied); "
        "(2) volume bot-api-data не примонтирован; "
        "(3) сервер ещё не дописал файл (см. ДИАГНОСТИКА в логе выше)"
    )
