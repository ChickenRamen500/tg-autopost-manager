"""Runtime-настройки: значения из БД (app_settings) с фолбэком на .env.

Страница «Настройки» в вебе (v0.4.83) пишет значения в таблицу app_settings;
код читает их через этот модуль. Если в БД значения нет — используется
значение из .env (app.config.settings). Применяются сразу, без перезапуска.

Все числовые значения клампятся в безопасные границы: кривое значение в БД
(вбитое руками через SQL или потерявшееся при миграции) не должно ломать
отправку/скачивание — оно приводится к ближайшей допустимой границе.
"""
from __future__ import annotations

import logging

from app.config.settings import settings
from app.repositories import app_settings as app_settings_repo

log = logging.getLogger("runtime_settings")


async def _raw(key: str) -> str | None:
    """Сырое значение из БД (None — настройки нет, используем .env-дефолт)."""
    try:
        val = await app_settings_repo.get(key)
        return str(val).strip() if val is not None else None
    except Exception as e:  # noqa: BLE001 — БД недоступна → работаем на .env
        log.warning("runtime_settings: чтение %s не удалось (%s) — использую .env", key, e)
        return None


async def _int_setting(key: str, default: int, lo: int, hi: int) -> int:
    raw = await _raw(key)
    if raw is None or raw == "":
        return default
    try:
        v = int(float(raw))
    except (ValueError, TypeError):
        log.warning("runtime_settings: %s=%r не число — использую %s", key, raw, default)
        return default
    return max(lo, min(v, hi))


async def _float_setting(key: str, default: float, lo: float, hi: float) -> float:
    raw = await _raw(key)
    if raw is None or raw == "":
        return default
    try:
        v = float(raw)
    except (ValueError, TypeError):
        log.warning("runtime_settings: %s=%r не число — использую %s", key, raw, default)
        return default
    return max(lo, min(v, hi))


async def _bool_setting(key: str, default: bool) -> bool:
    raw = await _raw(key)
    if raw is None or raw == "":
        return default
    return raw not in ("0", "false", "no", "off", "")


# --- Отправка постов (scheduler) --------------------------------------------


async def max_send_attempts() -> int:
    """Лимит попыток отправки поста до перевода в failed (ТЗ §2.5.2 п.4)."""
    return await _int_setting("max_send_attempts", settings.max_send_attempts, 1, 10)


async def send_throttle_seconds() -> float:
    """Минимальная пауза между отправками в одну очередь (защита от 429)."""
    return await _float_setting(
        "send_throttle_seconds", settings.send_throttle_seconds, 0.3, 120.0
    )


async def network_uncertain_retry_delay() -> float:
    """Пауза перед «осторожным» ретраем после неопределённой сетевой ошибки."""
    return await _float_setting(
        "network_uncertain_retry_delay",
        settings.network_uncertain_retry_delay,
        1.0,
        600.0,
    )


# --- Скачивание (worker) -----------------------------------------------------


async def worker_max_attempts() -> int:
    """Лимит попыток download-задачи до перевода в error («Лимит попыток: …»)."""
    return await _int_setting(
        "worker_max_attempts", settings.worker_max_attempts, 1, 10
    )


async def worker_download_timeout_seconds() -> int:
    """Таймаут HTTP-скачивания внешних файлов, сек."""
    return await _int_setting(
        "worker_download_timeout_seconds",
        settings.worker_download_timeout_seconds,
        5,
        3600,
    )


async def worker_retry_delay_seconds() -> int:
    """Пауза между повторными попытками скачивания (новое в v0.4.83).

    Раньше requeue возвращал задачу в очередь мгновенно: 3 попытки сгорали
    за ~6 секунд при кратковременном пропадании сети/недоступности источника
    → «Лимит попыток: Timeout при скачивании». Теперь повтор идёт через
    паузу (по умолчанию 30 сек) — источник успевает восстановиться.
    0 — прежнее поведение (мгновенный ретрай).
    """
    return await _int_setting("worker_retry_delay_seconds", 30, 0, 3600)


async def worker_stale_timeout_minutes() -> int:
    """Зависшие in_progress задачи старше N минут сбрасываются в queued."""
    return await _int_setting(
        "worker_stale_timeout_minutes", settings.worker_stale_timeout_minutes, 1, 1440
    )


# --- Дубликаты (pHash) --------------------------------------------------------


async def phash_enabled() -> bool:
    """Включить визуальную дедупликацию (imagehash.phash)."""
    return await _bool_setting("phash_enabled", settings.phash_enabled)


async def phash_max_distance() -> int:
    """Порог расстояния Хэмминга для «похожих» изображений."""
    return await _int_setting(
        "phash_max_distance", settings.phash_max_distance, 0, 32
    )


# --- Файлы --------------------------------------------------------------------


async def auto_delete_sent_files() -> bool:
    """Удалять файл с диска после успешной отправки поста."""
    return await _bool_setting("auto_delete_sent_files", settings.auto_delete_sent_files)


# --- Приём из ЛС ---------------------------------------------------------------


async def ask_video_processing_dm() -> bool:
    """Спрашивать «нужна обработка?» для видео/картинок из лички."""
    return await _bool_setting("ask_video_processing_dm", True)
