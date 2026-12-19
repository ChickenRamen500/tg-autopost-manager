"""REST API для Chrome-расширения (ТЗ §6.1.3, §9 — Фаза 4).

Endpoints:
  POST /api/quick_add         — режим A: только ссылка, скачивает бот (worker, task_queue)
  POST /api/quick_add_upload  — режим B: браузер скачал файл (cookies) → multipart upload
  GET  /api/queues            — список очередей (popup расширения показывает выбор)
  GET  /api/post_status/{id}  — статус поста (расширение может опционально опрашивать)

Авторизация (ТЗ §6.1): секретный токен в заголовке ``X-Secret-Token`` ИЛИ в поле
``secret_token`` тела запроса (расширение по ТЗ §9.5 кладёт токен в body/formdata,
поэтому проверка написана внутри хендлеров, а не через Depends(verify_token)).

Если SECRET_TOKEN не задан в .env — авторизация отключена (локальная разработка),
как и на /health* endpoints (app/main.py::verify_token).

Жизненный цикл постов из расширения:
  quick_add (режим A)     → posts.status='new' + task_queue(download) → worker качает
                            (с Referer из payload) → pHash-дедуп → 'pending'/'possible_duplicate'
  quick_add_upload (реж.) → файл сохраняется в settings.media_dir, pHash считается
                            синхронно, дубликат → 'possible_duplicate' (в Входящие),
                            иначе сразу 'pending'.
Маршрутизация по правилам (ТЗ §2.2) применяется к обоим режимам; если правило не
найдено — пост попадает в «Входящие» (queue_id=NULL).
"""
from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from app.config.settings import settings
from app.repositories import posts as posts_repo
from app.repositories import queues as queues_repo
from app.repositories import task_queue as tq_repo
from app.services.routing.service import route_post

log = logging.getLogger("api.quick_add")

router = APIRouter(prefix="/api", tags=["extension"])

# Разрешённые расширения для quick_add_upload (ТЗ §6.1.3: медиа из браузера).
_ALLOWED_UPLOAD_EXTS = {
    # images
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif",
    # video
    ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v",
}


class QuickAddRequest(BaseModel):
    """Тело POST /api/quick_add (ТЗ §6.1.3)."""

    url: str = Field(..., description="URL страницы-источника (page URL)")
    media_url: str | None = Field(None, description="Прямая ссылка на файл (если известна)")
    referer: str | None = Field(None, description="Referer для скачивания (pixiv/gelbooru требуют)")
    title: str | None = None
    tags: list[str] = Field(default_factory=list)
    site: str | None = Field(None, description="Подсказка источника: gelbooru/danbooru/pixiv/...")
    queue_id: int | None = Field(None, description="Явная очередь (иначе — маршрутизация/Входящие)")
    secret_token: str | None = Field(None, description="SECRET_TOKEN (или заголовок X-Secret-Token)")
    # media_group_id — для постов с 2+ медиа (x.com: твит с 4 картинками).
    # Все медиа одного поста получают одинаковый ID; если у очереди group_albums=True,
    # scheduler отправит их одним сообщением через send_media_group (ТЗ §2.1.1).
    media_group_id: str | None = Field(None, description="ID альбома (для send_media_group)")
    # v0.4.69: «нужна обработка» (чекбокс в пикере расширения; по умолчанию выкл).
    # Для видео пост уходит в раздел «Обработка видео» (кроп/замазывание марок),
    # отправка блокируется до обработки. Для фото флаг игнорируется.
    needs_processing: bool = Field(False, description="Видео требует обработки перед отправкой")


def _checkbox_str(value: str | None) -> bool:
    """FormData-чекбокс: '1'/'on'/'true' → True; отсутствует/пусто → False.

    Расширение присылает '1'/'0' (String(checkbox)), веб-формы — 'on'/отсутствие.
    """
    if value is None:
        return False
    return str(value).strip().lower() in ("1", "on", "true", "yes")


def _check_auth(provided_token: str | None, request: Request) -> None:
    """Проверка секретного токена (constant-time, как verify_token в main.py)."""
    if not settings.secret_token:
        return  # auth отключён (SECRET_TOKEN не задан — локальная разработка)
    header_token = request.headers.get("x-secret-token")
    candidate = provided_token or header_token
    if not candidate or not secrets.compare_digest(candidate, settings.secret_token):
        raise HTTPException(status_code=401, detail="Unauthorized: invalid or missing secret token")


def _guess_file_type(url: str) -> str:
    """Предположительный file_type по расширению URL (для поста со status='new')."""
    path = urlparse(url or "").path.lower()
    ext = path[path.rfind("."):] if "." in path else ""
    if ext in (".gif", ".gifv"):
        return "gif"
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif"):
        return "photo"
    if ext in (".mp4", ".webm", ".mov", ".avi", ".mkv", ".m4v"):
        return "video"
    return "document"


async def _sync_gelbooru_seen(
    post_pk: int, page_url: str | None, media_url: str | None, file_md5: str | None = None,
) -> None:
    """Гасит gelbooru seen-посты, совпадающие с постом из расширения (v0.4.77).

    Не роняет вызывающего при любой ошибке — синхронизация не критична для
    основного потока (пост уже создан).
    """
    try:
        from app.services.gelbooru_subscriptions import sync_seen_posts_from_external

        await sync_seen_posts_from_external(
            post_pk, page_url=page_url, media_url=media_url, file_md5=file_md5,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("gelbooru seen sync (пост #%s) не удался: %s", post_pk, e)


def _normalize_site(site: str | None, page_url: str) -> str:
    """source_type поста: нормализованный идентификатор источника.

    ВАЖНО: всегда возвращает 'xcom' (без точки) для x.com/twitter.com —
    независимо от того, передано ли site='x.com' явно или выведено из URL.
    Иначе mode A (quick_add) даёт source_type='x.com', а mode B (quick_add_upload)
    даёт source_type='xcom' — и правила маршрутизации не матчатся между ними.
    """
    if site:
        s = site.strip().lower()
        # Нормализация: 'x.com' → 'xcom', 'twitter.com' → 'xcom', 'twitter' → 'xcom'
        if s in ("x.com", "twitter.com", "twitter", "xcom"):
            return "xcom"
        return s
    host = (urlparse(page_url).hostname or "").lower()
    # Сначала проверяем x.com/twitter.com (полные хосты)
    if "x.com" in host or "twitter.com" in host:
        return "xcom"
    for key in ("gelbooru", "danbooru", "pixiv", "pikabu"):
        if key in host:
            return key
    return "web"


async def _resolve_target_queue(
    source_type: str, source_id: str | None, tags: list[str], explicit_queue_id: int | None,
) -> tuple[int | None, str]:
    """Определяет очередь: явная > правила маршрутизации > Входящие (None).

    Возвращает (queue_id, human-readable название).
    """
    if explicit_queue_id is not None:
        q = await queues_repo.get_queue(explicit_queue_id)
        if q is None:
            raise HTTPException(status_code=404, detail=f"Очередь #{explicit_queue_id} не найдена")
        return q["id"], q["name"]

    routed_qid = await route_post(source_type, source_id, tags)
    if routed_qid is not None:
        q = await queues_repo.get_queue(routed_qid)
        return routed_qid, (q["name"] if q else f"#{routed_qid}")
    return None, "Входящие"


@router.post("/quick_add")
async def quick_add(body: QuickAddRequest, request: Request) -> dict[str, Any]:
    """Режим A (ТЗ §9.5): расширение присылает только ссылки — качает бот.

    Создаёт post(status='new') и задачу download в task_queue; worker Фазы 3
    скачает файл с Referer/UA, посчитает pHash и переведёт в pending.
    """
    _check_auth(body.secret_token, request)

    parsed = urlparse(body.url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Поле 'url' должно быть http(s)-ссылкой")

    media_url = (body.media_url or "").strip() or body.url
    source_type = _normalize_site(body.site, body.url)
    queue_id, queue_name = await _resolve_target_queue(source_type, body.url, body.tags, body.queue_id)

    # v0.4.85: тип поста. Базовая догадка — по расширению URL; исключение —
    # твит-permalink БЕЗ прямой медиа-ссылки (расширение шлёт mode A с
    # media_url=null для blob-видео X: прямой ссылки на видео нет, качает
    # воркер через yt-dlp). Раньше такой пост получал file_type='document'
    # (у permalink нет расширения) и при ошибке/до скачивания висел
    # «документом», хотя это видео (репорт: «пост пометился как документ,
    # хотя это видео» + кривая группировка по типу). Фото с X всегда идут
    # с прямыми ссылками pbs.twimg.com — случай не задет.
    guessed_type = _guess_file_type(media_url)
    if guessed_type == "document" and source_type == "xcom" and not (body.media_url or "").strip():
        guessed_type = "video"

    # Дедупликация по source_id (ТЗ §2.4.2: точный уровень для внешних источников).
    # ВАЖНО: если задан media_group_id — пропускаем дедуп! В альбоме N медиа
    # из одного твита имеют одинаковый source_id (permalink твита). Без этого
    # видео (mode A, media_url=null → source_id=permalink) считается дублем
    # фото (mode B, source_id=permalink) → видео пост не создаётся → альбом
    # теряет видео. file_unique_id дедуп в quick_add_upload защищает от
    # повторной загрузки одного и того же файла.
    if not body.media_group_id:
        existing = await posts_repo.find_by_source(source_type, media_url)
        if existing:
            p = existing[0]
            # v0.4.77: расширение ↔ веб — этот же файл мог «висеть» новым в
            # подписках gelbooru; гасим его, чтобы он не показывался снова.
            await _sync_gelbooru_seen(p["id"], body.url, media_url)
            return {
                "success": True,
                "duplicate": True,
                "post_id": p["id"],
                "queue_id": p["queue_id"],
                "status": p["status"],
                "message": f"Пост уже в базе (#{p['id']}, статус {p['status']})",
            }

    post_id = await posts_repo.create_post(
        source_type=source_type,
        file_type=guessed_type,
        queue_id=queue_id,
        source_id=media_url,
        source_url=media_url,
        source_channel=body.site or parsed.hostname,
        original_caption=body.title,
        tags=body.tags,
        status="new",
        media_group_id=body.media_group_id,
    )
    await tq_repo.enqueue(
        post_id,
        "download",
        {
            "media_url": media_url,
            "page_url": body.url,
            "referer": body.referer,
            "site": source_type,
            # v0.4.69: worker применит флаг к видео после скачивания (file_type
            # известен точно только после скачивания/конвертации).
            "needs_processing": bool(body.needs_processing),
            # v0.4.74: флаг теперь применяется и к КАРТИНКАМ (worker пометит
            # после скачивания file_type в video/photo).
        },
    )
    # Политика очереди (crop_video) применяется и здесь (для не-видео постов
    # она ничего не сделает; для видео — если worker не установит флаг из payload).
    try:
        await posts_repo.apply_queue_video_policy(post_id)
    except Exception as e:  # noqa: BLE001
        log.warning("apply_queue_video_policy(#%s): %s", post_id, e)
    log.info("quick_add: пост #%s (%s) → очередь '%s'", post_id, source_type, queue_name)
    # v0.4.77: расширение ↔ веб — гасим совпадающие seen-посты gelbooru
    await _sync_gelbooru_seen(post_id, body.url, media_url)
    return {
        "success": True,
        "post_id": post_id,
        "queue_id": queue_id,
        "queue_name": queue_name,
        "message": f"Пост #{post_id} добавлен в очередь '{queue_name}' (ожидает скачивания)",
    }


@router.post("/quick_add_upload")
async def quick_add_upload(
    request: Request,
    file: UploadFile = File(...),
    url: str = Form(""),
    title: str = Form(""),
    tags: str = Form("[]"),
    queue_id: str | None = Form(None),
    secret_token: str | None = Form(None),
    media_group_id: str | None = Form(None),
    needs_processing: str | None = Form(None),
) -> dict[str, Any]:
    """Режим B (ТЗ §6.1.3, §9.5): расширение скачало файл браузером (cookies x.com)
    и прислало его через multipart/form-data.

    Файл сохраняется в settings.media_dir, pHash считается сразу (файл на диске),
    дедупликация по file_unique_id (md5) и визуальному порогу.
    """
    _check_auth(secret_token, request)

    # Лимит размера (ТЗ §6.1.3: настраивается, по умолчанию 200 МБ)
    max_bytes = settings.max_upload_mb * 1024 * 1024
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Файл больше лимита {settings.max_upload_mb} МБ — отправьте ссылку поста боту (yt-dlp)",
        )
    if not data:
        raise HTTPException(status_code=400, detail="Пустой файл")

    # Расширение + имя
    orig_name = file.filename or "upload.bin"
    ext = Path(orig_name).suffix.lower()
    if ext not in _ALLOWED_UPLOAD_EXTS:
        # x.com отдаёт файлы без нормального расширения — пробуем по content_type
        ct = (file.content_type or "").split(";")[0].strip().lower()
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
               "image/gif": ".gif", "video/mp4": ".mp4", "video/webm": ".webm"}.get(ct, ".bin")
        if ext == ".bin":
            raise HTTPException(status_code=400, detail=f"Неподдерживаемый тип файла: {file.content_type}")

    # md5 как стабильный file_unique_id для внешних файлов (exact-дедуп уровня 1)
    import hashlib

    digest = hashlib.md5(data).hexdigest()
    file_unique_id = f"md5:{digest}"
    existing = await posts_repo.find_by_file_unique_id(file_unique_id)
    if existing:
        p = existing[0]
        # v0.4.77: расширение ↔ веб — этот же файл мог «висеть» новым в
        # подписках gelbooru; гасим его, чтобы он не показывался снова.
        await _sync_gelbooru_seen(p["id"], url, media_url=None, file_md5=digest)
        return {
            "success": True,
            "duplicate": True,
            "post_id": p["id"],
            "queue_id": p["queue_id"],
            "status": p["status"],
            "message": f"Такой файл уже в базе (#{p['id']}, статус {p['status']})",
        }

    try:
        tag_list = json.loads(tags) if tags else []
        if not isinstance(tag_list, list):
            tag_list = []
    except (json.JSONDecodeError, TypeError):
        tag_list = []

    source_type = _normalize_site(None, url) if url else "extension"
    queue_id_int: int | None = None
    if queue_id:
        try:
            queue_id_int = int(queue_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="queue_id должен быть числом") from None
    target_qid, queue_name = await _resolve_target_queue(source_type, url or None, tag_list, queue_id_int)

    # Сохраняем файл в media_dir под id-именем (пост ещё не создан — используем временное
    # уникальное имя из md5: путь всё равно хранится в posts.file_path).
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"ext_{digest[:16]}{ext}"
    file_path = settings.media_dir / stored_name
    file_path.write_bytes(data)

    # webm/mkv/... от расширения → конвертируем в mp4 (Telegram плохо играет webm).
    # До create_post, чтобы file_path/file_size сразу указывали на mp4.
    guessed_type = _guess_file_type(f"file{ext}")

    # Проверка на NSFW-заглушку пикабу (v0.4.61): если браузер тоже скачал
    # заглушку — пользователь не залогинен на pikabu.ru или у него выключен
    # показ 18+. Отдаём понятную ошибку вместо «успешного» поста-заглушки.
    if source_type == "pikabu" and guessed_type in ("photo", "gif"):
        from app.services.media.nsfw_stub import is_pikabu_nsfw_stub

        if is_pikabu_nsfw_stub(file_path):
            file_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=400,
                detail=(
                    "Пикабу отдал заглушку NSFW (18+) вместо картинки даже браузеру: "
                    "войдите на pikabu.ru в этом браузере и включите показ 18+ "
                    "в настройках профиля, затем добавьте пост заново"
                ),
            )
    if guessed_type == "video":
        try:
            from app.services.media.transcode import convert_video_to_mp4

            converted = await convert_video_to_mp4(file_path)
            if converted:
                file_path = Path(converted)
        except Exception as e:  # noqa: BLE001 — конвертация не критична
            log.warning("quick_add_upload: конвертация видео не удалась (оставляю исходник): %s", e)

    from app.services.dedup.phash import check_visual_duplicate, compute_and_store_phash

    post_id = await posts_repo.create_post(
        source_type=source_type,
        file_type=guessed_type,
        queue_id=target_qid,
        source_id=url or None,
        source_url=url or None,
        file_path=str(file_path),
        file_unique_id=file_unique_id,
        file_size=file_path.stat().st_size if file_path.exists() else len(data),
        mime_type="video/mp4" if (guessed_type == "video" and file_path.suffix == ".mp4" and ext != ".mp4") else file.content_type,
        original_caption=title or None,
        tags=tag_list,
        status="pending",
        media_group_id=media_group_id,
        # v0.4.69: чекбокс «нужна обработка» из пикера расширения (для видео).
        # v0.4.74: и для КАРТИНОК — тот же пайплайн замазывания марок.
        needs_processing=(guessed_type in ("video", "photo") and _checkbox_str(needs_processing)),
        processing_status=(
            "pending" if (guessed_type in ("video", "photo") and _checkbox_str(needs_processing)) else None
        ),
    )

    # pHash для изображений: визуальный дедуп (ТЗ §2.4.3)
    final_status = "pending"
    phash = await compute_and_store_phash(post_id, str(file_path), guessed_type)
    if phash is not None:
        dupes = await check_visual_duplicate(phash, exclude_post_id=post_id)
        if dupes:
            final_status = "possible_duplicate"
            # Фидбек «дубликат чего?»: ближайший оригинал для ссылки в UI.
            await posts_repo.set_duplicate_of(post_id, dupes[0]["post_id"])
            await posts_repo.update_status(post_id, final_status)
            await posts_repo.assign_queue(post_id, None)  # спорные — в Входящие на модерацию
            log.warning(
                "quick_add_upload: пост #%s — возможный визуальный дубликат (%s)",
                post_id, [d["post_id"] for d in dupes[:5]],
            )

    # Архивация в служебный канал (ТЗ §2.4.5, блок D).
    # v0.4.72: через ingest_archive — видео «нужна обработка» НЕ архивируется
    # оригиналом (в архив уйдёт обработанная версия после обработки).
    # Для альбомов ingest_archive сам ставит debounce-таймер (все посты группы
    # последовательно приходят от расширения, затем архивируются одним send_media_group).
    try:
        from app.services.archive import ingest_archive

        await ingest_archive(post_id)
    except Exception as e:  # noqa: BLE001 — архивация не критична
        log.warning("quick_add_upload: архивация поста #%s не удалась: %s", post_id, e)

    # v0.4.77: расширение ↔ веб — гасим совпадающие seen-посты gelbooru
    # (md5 загруженного файла = md5 из API gelbooru)
    await _sync_gelbooru_seen(post_id, url, media_url=None, file_md5=digest)

    message = (
        f"Пост #{post_id} — возможен дубликат, проверьте во «Входящих»"
        if final_status == "possible_duplicate"
        else f"Пост #{post_id} добавлен в очередь '{queue_name}'"
    )
    log.info("quick_add_upload: %s (%d байт)", message, len(data))
    return {
        "success": True,
        "post_id": post_id,
        "queue_id": None if final_status == "possible_duplicate" else target_qid,
        "queue_name": "Входящие" if final_status == "possible_duplicate" else queue_name,
        "status": final_status,
        "message": message,
    }


@router.get("/queues")
async def api_queues(request: Request, secret_token: str | None = None) -> dict[str, Any]:
    """Список активных очередей для popup расширения (?secret_token=... или заголовок)."""
    _check_auth(secret_token, request)
    qs = await queues_repo.list_queues(active_only=False)
    out = []
    for q in qs:
        pending = await queues_repo.count_pending(q["id"])
        out.append({
            "id": q["id"],
            "name": q["name"],
            "channel_name": q.get("channel_name"),
            "interval_minutes": q["interval_minutes"],
            "is_active": bool(q["is_active"]),
            "pending": pending,
        })
    return {"queues": out}


@router.get("/post_status/{post_id}")
async def api_post_status(post_id: int, request: Request, secret_token: str | None = None) -> dict[str, Any]:
    """Статус поста по id (для подтверждения расширения)."""
    _check_auth(secret_token, request)
    p = await posts_repo.get_post(post_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Пост не найден")
    return {
        "post_id": p["id"],
        "status": p["status"],
        "queue_id": p["queue_id"],
        "source_type": p["source_type"],
        "created_at": p["created_at"],
    }
