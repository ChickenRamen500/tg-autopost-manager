"""Сервис опроса подписок Gelbooru (ТЗ §2.1.4, Фаза 3 этап 3).

Бизнес-логика автопарсинга подписок:
  1. Для каждой due-подписки (list_due_subscriptions):
     a. Собираем поисковый запрос: tags подписки + глобальный blacklist (-tag).
     b. GelbooruClient.search_posts(query, limit).
     c. Для каждого найденного поста:
        - кросс-подписочная дедупликация по md5 (is_file_seen_anywhere)
        - внутриподписочная дедупликация (is_post_seen)
        - если новый → add_seen_post(status='new')
     d. mark_checked(subscription_id)
  2. Если есть новые посты И подошло время (is_due_for_notify):
     → notify_admin «N новых постов по подписке <tags>» + set_last_notified

Игнор-теги (ТЗ §2.1.4): теги с минусом в строке подписки (например '-rating_explicit')
передаются в gelbooru API как есть — gelbooru сам исключает их из результатов.
Глобальный blacklist добавляется дополнительно через get_blacklist_query_suffix.

Отправка поста в очередь (UI этап 4 → mark_sent + создание posts-поста):
  send_seen_post_to_queue(seen_id, queue_id) → создаёт posts-пост status='new'
  + enqueue download → mark_sent(seen_id, post_pk).

Backfill старых постов (v0.4.76, кнопка «⬇ Загрузить ещё» в боте и вебе):
  load_more_posts(subscription, pages) — догружает страницы pid >= backfill_pid
  (limit=100/страницу) с той же дедупликацией; load_more_all_subscriptions() —
  по всем активным подпискам сразу.
"""
from __future__ import annotations

import html
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

from app.config.settings import settings
from app.repositories import (
    gelbooru_subs as gs_repo,
)
from app.repositories import (
    subscriptions as subs_repo,
)

log = logging.getLogger("gelbooru.subs")

# md5 файла — 32 hex-символа (gelbooru хранит его в поле md5 и в имени файла)
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
_GELBOORU_ID_RE = re.compile(r"[?&]id=(\d+)")


def _build_query(tags: list[str], blacklist_suffix: str) -> str:
    """Собирает поисковый запрос gelbooru из тегов подписки + blacklist.

    tags могут содержать '-tag' (игнор-теги в самой подписке) — они передаются как есть.
    blacklist_suffix — строка '-tag1 -tag2' из глобального blacklist.
    """
    query = " ".join(tags).strip()
    if blacklist_suffix:
        query = f"{query} {blacklist_suffix}".strip()
    return query


def _extract_post_fields(post: dict[str, Any]) -> dict[str, Any]:
    """Извлекает нужные поля из ответа gelbooru API в формат seen_posts.

    Gelbooru возвращает: id, file_url, preview_url, sample_url, file_ext, md5,
    width, height, tags (строка через пробел), rating, source, ...
    """
    return {
        "post_id": int(post.get("id", 0)),
        "file_unique_id": post.get("md5"),  # md5 — стабильный идентификатор файла
        "source_url": post.get("file_url"),
        "preview_url": post.get("preview_url"),
        "tags": post.get("tags", ""),
        "rating": post.get("rating"),
    }


async def check_subscription(subscription: dict[str, Any]) -> int:
    """Опрашивает gelbooru по подписке, добавляет новые посты в seen_posts.

    Возвращает количество НОВЫХ постов (добавленных в этом чеке).
    Не падает при ошибках API — возвращает 0 и логирует warning.

    subscription — dict из subs_repo.get_subscription / list_due_subscriptions
    (с распарсенными tags).
    """
    sub_id = subscription["id"]
    tags = subscription.get("tags") or []
    if not tags:
        log.warning("check_subscription: подписка #%s без тегов — пропуск", sub_id)
        return 0

    # Глобальный blacklist (-tag1 -tag2 ...)
    blacklist_suffix = await gs_repo.get_blacklist_query_suffix()
    query = _build_query(tags, blacklist_suffix)

    log.info("check_subscription: #%s query=%r", sub_id, query)

    # Поиск через gelbooru client (rate limit + cache встроены)
    try:
        from app.services.parsers.gelbooru.client import gelbooru_client

        posts = await gelbooru_client.search_posts(query, pid=0, limit=settings.gelbooru_search_limit)
    except Exception as e:  # noqa: BLE001 — не роняем worker из-за одной подписки
        log.warning("check_subscription: gelbooru API ошибка для #%s: %s", sub_id, e)
        return 0

    if not posts:
        log.info("check_subscription: #%s — 0 постов найдено", sub_id)
        return 0

    new_count = await _ingest_posts(sub_id, posts)

    log.info("check_subscription: #%s — найдено %d, новых %d", sub_id, len(posts), new_count)
    return new_count


async def _ingest_posts(sub_id: int, posts: list[dict[str, Any]]) -> int:
    """Добавляет посты gelbooru в seen_posts со статусом 'new' с дедупликацией.

    Общая логика для регулярного чека (check_subscription, pid=0) и backfill
    (load_more_posts, старые страницы): кросс-подписочная дедуп по md5 +
    внутриподписочная по post_id. Возвращает число реально добавленных постов.

    v0.4.80: дедуп против posts-таблицы (find_gelbooru_existing). Файл мог быть
    отправлен раньше из Chrome-расширения или из веба — в том числе из уже
    УДАЛЁННОЙ подписки (её seen-строчки ушли по CASCADE, а posts-пост остался).
    Такой пост НЕ показывается «новым»: seen-строка создаётся сразу со статусом
    'sent' и ссылкой на существующий пост (история + md5-дедуп для будущих
    подписок).
    """
    from app.repositories import posts as posts_repo

    new_count = 0
    for raw_post in posts:
        try:
            fields = _extract_post_fields(raw_post)
        except (ValueError, TypeError) as e:
            log.warning("_ingest_posts: пост без id (sub #%s): %s", sub_id, e)
            continue

        if not fields["post_id"]:
            continue

        # Кросс-подписочная дедупликация по md5 (один пост может быть в нескольких подписках)
        if fields["file_unique_id"] and await gs_repo.is_file_seen_anywhere(fields["file_unique_id"]):
            continue

        # Внутриподписочная дедупликация по post_id
        if await gs_repo.is_post_seen(sub_id, fields["post_id"]):
            continue

        # v0.4.80: файл уже в системе (расширение / другая, возможно удалённая,
        # подписка) — гасим сразу как 'sent', «новым» не показываем
        existing_post = await posts_repo.find_gelbooru_existing(
            fields["post_id"],
            fields["source_url"],
            fields["file_unique_id"],
        )
        if existing_post is not None:
            await gs_repo.add_seen_post(
                subscription_id=sub_id,
                post_id=fields["post_id"],
                file_unique_id=fields["file_unique_id"],
                source_url=fields["source_url"],
                preview_url=fields["preview_url"],
                tags=fields["tags"],
                rating=fields["rating"],
                status="sent",
                post_pk=existing_post["id"],
            )
            log.info(
                "_ingest_posts: sub #%s, пост %s уже в системе (пост #%s, %s) — помечен sent без показа",
                sub_id, fields["post_id"], existing_post["id"], existing_post.get("source_type"),
            )
            continue

        # Добавляем как новый
        added = await gs_repo.add_seen_post(
            subscription_id=sub_id,
            post_id=fields["post_id"],
            file_unique_id=fields["file_unique_id"],
            source_url=fields["source_url"],
            preview_url=fields["preview_url"],
            tags=fields["tags"],
            rating=fields["rating"],
        )
        if added is not None:
            new_count += 1
    return new_count


async def check_all_due_subscriptions() -> dict[str, int]:
    """Опрашивает все due-подписки. Возвращает статистику {checked, new_posts, notified}.

    Вызывается worker'ом по расписанию. Не падает на одной подписке — продолжает остальные.
    """
    due = await subs_repo.list_due_subscriptions()
    if not due:
        return {"checked": 0, "new_posts": 0, "notified": 0}

    total_new = 0
    notified = 0
    for sub in due:
        try:
            new_count = await check_subscription(sub)
            total_new += new_count
            # mark_checked ВНЕ зависимости от new_count (чтобы не опрашивать снова до interval)
            await subs_repo.mark_checked(sub["id"])

            # Уведомление админу (с учётом notify_interval)
            if new_count > 0:
                if await _maybe_notify(sub, new_count):
                    notified += 1
        except Exception as e:  # noqa: BLE001 — не роняем цикл из-за одной подписки
            log.exception("check_all_due_subscriptions: подписка #%s упала: %s", sub.get("id"), e)

    log.info(
        "check_all_due_subscriptions: проверено %d подписок, новых постов %d, уведомлений %d",
        len(due), total_new, notified,
    )
    return {"checked": len(due), "new_posts": total_new, "notified": notified}


async def _maybe_notify(subscription: dict[str, Any], new_count: int) -> bool:
    """Отправляет уведомление админу если подошло время (is_due_for_notify).

    Возвращает True если уведомление отправлено.
    """
    sub_id = subscription["id"]
    if not await subs_repo.is_due_for_notify(sub_id):
        return False

    tags_str = " ".join(subscription.get("tags") or [])
    total_new = await gs_repo.count_new_posts(sub_id)

    text = (
        f"🔔 <b>Новые посты Gelbooru</b>\n"
        f"Подписка #{sub_id} «{html.escape(tags_str)}»\n"
        f"Найдено {new_count} новых (всего непросмотренных: {total_new})\n"
        f"Просмотр: /menu → Gelbooru"
    )
    try:
        from app.services.notifications import notify_admin

        await notify_admin(text)
    except Exception as e:  # noqa: BLE001 — уведомления не критичны
        log.warning("_maybe_notify: не удалось отправить уведомление: %s", e)
        return False

    await subs_repo.set_last_notified(sub_id)
    return True


# ---------------------------------------------------------------------------
# Backfill — догрузка СТАРЫХ постов (кнопка «⬇ Загрузить ещё», v0.4.76)
# ---------------------------------------------------------------------------

# Лимит постов на страницу backfill (gelbooru API max = 100).
# Регулярный чек использует settings.gelbooru_search_limit (обычно 50) на pid=0;
# backfill ходит по pid >= backfill_pid при limit=100 — первая догрузка (pid=0,
# limit=100) покрывает и посты 51–100, пропущенные чеком с меньшим лимитом.
BACKFILL_PAGE_LIMIT = 100
BACKFILL_MAX_PAGES = 10  # защита от runaway-догрузки за один вызов


async def load_more_posts(subscription: dict[str, Any], pages: int = 1) -> dict[str, Any]:
    """Догружает СТАРЫЕ посты подписки (страницы pid >= backfill_pid, v0.4.76).

    Проблема: check_subscription всегда запрашивает pid=0 — посты старше
    первой страницы не попадают в seen_posts никогда. Кнопка «⬇ Загрузить ещё»
    (бот + веб) вызывает эту функцию.

    Как работает:
      1. pid = backfill_pid подписки (0 при первом вызове — страница с
         limit=100 включает посты, пропущенные регулярным чеком).
      2. search_posts(query, pid, limit=BACKFILL_PAGE_LIMIT) — запрос тот же,
         что у чека (tags + глобальный blacklist).
      3. Ингест через _ingest_posts — дедупликация отсекает уже известные.
      4. backfill_pid увеличивается на число реально догруженных страниц.
    Пустая страница → стоп (старее постов нет), pid НЕ двигается —
    чтобы следующий клик не перескочил страницу.

    Возвращает dict: {added, fetched, pages_loaded, empty, error}.
    """
    sub_id = subscription["id"]
    result: dict[str, Any] = {"added": 0, "fetched": 0, "pages_loaded": 0, "empty": False, "error": None}

    tags = subscription.get("tags") or []
    if not tags:
        result["error"] = "подписка без тегов"
        return result

    pages = max(1, min(pages, BACKFILL_MAX_PAGES))

    # Глобальный blacklist (-tag1 -tag2 ...) — как у регулярного чека
    blacklist_suffix = await gs_repo.get_blacklist_query_suffix()
    query = _build_query(tags, blacklist_suffix)

    from app.services.parsers.gelbooru.client import gelbooru_client

    start_pid = int(subscription.get("backfill_pid") or 0)
    pid = start_pid
    for _ in range(pages):
        try:
            posts = await gelbooru_client.search_posts(query, pid=pid, limit=BACKFILL_PAGE_LIMIT)
        except Exception as e:  # noqa: BLE001 — не роняем вызывающего
            log.warning("load_more_posts: gelbooru API ошибка для #%s pid=%d: %s", sub_id, pid, e)
            result["error"] = str(e)
            break
        if not posts:
            # Пустая страница: старее постов нет (или API капризничает) —
            # pid НЕ двигаем, чтобы не пропускать страницу при следующем клике.
            result["empty"] = True
            break
        result["fetched"] += len(posts)
        result["added"] += await _ingest_posts(sub_id, posts)
        result["pages_loaded"] += 1
        pid += 1

    if pid > start_pid:
        await subs_repo.set_backfill_pid(sub_id, pid)

    log.info(
        "load_more_posts: #%s — страниц %d (pid %d→%d), найдено %d, новых %d%s",
        sub_id, result["pages_loaded"], start_pid, pid,
        result["fetched"], result["added"], ", пусто" if result["empty"] else "",
    )
    return result


async def load_more_all_subscriptions(pages: int = 1) -> dict[str, int]:
    """Догружает старые посты по ВСЕМ активным подпискам (кнопка в списке постов).

    Возвращает {subs, added, errors}.
    """
    subs = await subs_repo.list_subscriptions(active_only=True)
    total_added = 0
    errors = 0
    for sub in subs:
        r = await load_more_posts(sub, pages=pages)
        total_added += r["added"]
        if r["error"]:
            errors += 1
    log.info(
        "load_more_all_subscriptions: подписок %d, догружено %d постов, ошибок %d",
        len(subs), total_added, errors,
    )
    return {"subs": len(subs), "added": total_added, "errors": errors}


# ---------------------------------------------------------------------------
# Синхронизация расширение ↔ веб (v0.4.77)
#
# Проблема: пост, отправленный из Chrome-расширения (кнопка «→ В очередь»/
# «→ Отправить выбранные» на gelbooru.com), создаёт posts-пост, но НЕ трогал
# gelbooru_seen_posts — подписки позже находили тот же файл и он снова висел
# «новым» во вкладке «Новые посты» веба и в боте. Обратная проблема: пост,
# отправленный из веба, не дедуплицировался против поста из расширения
# (разные source_type: 'gelbooru' vs 'gelbooru.com') → файл качался дважды.
#
# Решение: quick_add/quick_add_upload помечают совпадающие seen-посты
# (sync_seen_posts_from_external), а send_seen_post_to_queue перед созданием
# поста ищет существующий пост с тем же file_url (find_gelbooru_by_file_url)
# и линкуется к нему вместо дубля.
#
# v0.4.80 — третий фронт той же войны: рассинхрон в ОБРАТНУЮ сторону по
# времени. Отправка из расширения гасит только УЖЕ СУЩЕСТВУЮЩИЕ seen-строки;
# если подписка проверилась ПОЗЖЕ отправки — пост добавлялся как «новый»
# (никто не смотрел назад в posts). Плюс пересекающиеся подписки: после
# удаления подписки её seen-строки уходят CASCADE, а posts-пост остаётся —
# новая подписка с теми же тегами показывала файл заново. Теперь _ingest_posts
# перед показом сверяется с posts-таблицей (find_gelbooru_existing) и гасит
# совпавшие сразу как 'sent'.
# ---------------------------------------------------------------------------


def _is_gelbooru_url(url: str | None) -> bool:
    """True если URL ведёт на gelbooru.com / img*.gelbooru.com."""
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "gelbooru.com" or host.endswith(".gelbooru.com")


def extract_gelbooru_post_id(page_url: str | None) -> int | None:
    """Парсит id поста gelbooru из URL страницы (...page=post&s=view&id=N)."""
    if not page_url:
        return None
    m = _GELBOORU_ID_RE.search(page_url)
    return int(m.group(1)) if m else None


def extract_md5_from_gelbooru_file_url(url: str | None) -> str | None:
    """md5 из имени файла gelbooru: /images/<2hex>/<md5>.<ext>.

    Gelbooru называет файлы оригиналов md5-хэшем содержимого — то же самое
    значение лежит в поле md5 API-ответа (у нас это seen_posts.file_unique_id).
    """
    if not url:
        return None
    name = url.split("?")[0].rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0]
    return stem if _MD5_RE.match(stem) else None


async def sync_seen_posts_from_external(
    post_pk: int,
    page_url: str | None = None,
    media_url: str | None = None,
    file_md5: str | None = None,
) -> int:
    """Помечает seen-посты gelbooru как 'sent', когда тот же пост приходит из расширения.

    Вызывается из quick_add / quick_add_upload (расширение): созданный posts-пост
    «гасит» совпадающие new-строчки gelbooru_seen_posts, чтобы файл не висел
    «новым» в подписках. Матчинг (OR):
      - gelbooru post_id — из page_url (page=post&s=view&id=N);
      - source_url — file_url из API совпадает с media_url расширения;
      - md5 — file_md5 (загруженный файл) или извлечённый из имени файла media_url.

    Не-gelbooru ссылки игнорируются (возвращается 0). Возвращает число помеченных.
    """
    if not (_is_gelbooru_url(page_url) or _is_gelbooru_url(media_url)):
        return 0
    gel_id = extract_gelbooru_post_id(page_url)
    md5 = (file_md5 or "").strip().lower() or None
    if md5 and not _MD5_RE.match(md5):
        md5 = None
    if md5 is None:
        md5 = extract_md5_from_gelbooru_file_url(media_url)
    marked = await gs_repo.mark_seen_sent_by_match(
        post_pk,
        post_id=gel_id,
        source_url=media_url or None,
        file_unique_id=md5,
    )
    if marked:
        log.info(
            "sync_seen_posts_from_external: пост #%s (gelbooru id=%s, md5=%s) пометил %d seen-пост(ов) как sent",
            post_pk, gel_id, (md5 or "-")[:8], marked,
        )
    return marked


# ---------------------------------------------------------------------------
# Отправка seen_post в очередь (UI этап 4 вызывает это при кнопке «Отправить»)
# ---------------------------------------------------------------------------

# Лимит Telegram на один send_media_group (альбом)
ALBUM_MAX_ITEMS = 10


def _new_web_album_mgid(chunk_index: int) -> str:
    """media_group_id для альбома, собранного в вебе (v0.4.77)."""
    return f"gelbooru:web:{time.time_ns():x}:{chunk_index}"


async def send_seen_post_to_queue(
    seen_id: int,
    queue_id: int | None = None,
    media_group_id: str | None = None,
) -> int | None:
    """Создаёт posts-пост из seen_post и ставит task_queue download.

    Жизненный цикл:
      1. Достаём seen_post (status='new').
      2. v0.4.77 (синхронизация): ищем существующий пост с тем же file_url
         (мог прийти из расширения) — если найден, НЕ создаём дубль, а линкуем
         seen_post к нему (mark_sent) и возвращаем его id.
      3. Создаём posts-пост: source_type='gelbooru', source_id=post_id,
         source_url=file_url, file_type (по file_ext), status='new',
         queue_id (None = Входящие), media_group_id (для альбома).
      4. enqueue(post_id, 'download', payload={referer, ...}).
      5. mark_sent(seen_id, post_pk).

    Возвращает post_pk (ID posts-поста) или None при ошибке.
    """
    from app.repositories import posts as posts_repo
    from app.repositories import task_queue as tq

    seen = await gs_repo.get_seen_post(seen_id)
    if seen is None:
        log.warning("send_seen_post_to_queue: seen_post #%s не найден", seen_id)
        return None
    if seen["status"] != "new":
        log.warning("send_seen_post_to_queue: seen_post #%s уже обработан (status=%s)", seen_id, seen["status"])
        return None

    if not seen.get("source_url"):
        log.warning("send_seen_post_to_queue: seen_post #%s без source_url", seen_id)
        return None

    # v0.4.77: файл уже мог быть добавлен из расширения — не дублируем
    existing = await posts_repo.find_gelbooru_by_file_url(str(seen["source_url"]))
    if existing is not None:
        await gs_repo.mark_sent(seen_id, existing["id"])
        log.info(
            "send_seen_post_to_queue: seen #%s уже в базе (пост #%s, %s от расширения) — помечен sent без дубля",
            seen_id, existing["id"], existing.get("source_type"),
        )
        return existing["id"]

    # Определяем file_type по расширению source_url или tags
    file_type = _file_type_from_url(seen.get("source_url") or "")

    try:
        post_pk = await posts_repo.create_post(
            source_type="gelbooru",
            source_id=str(seen["post_id"]),
            source_url=seen["source_url"],
            file_type=file_type,
            tags=seen.get("tags") or [],
            queue_id=queue_id,
            status="new",
            media_group_id=media_group_id,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("send_seen_post_to_queue: не удалось создать пост: %s", e)
        return None

    # enqueue download — worker скачает и применит pHash-дедуп
    payload = {
        "referer": "https://gelbooru.com/",
        "site": "gelbooru",
    }
    try:
        await tq.enqueue(post_pk, "download", payload)
    except Exception as e:  # noqa: BLE001
        log.exception("send_seen_post_to_queue: не удалось enqueue: %s", e)
        # Пост создан, но без task — он зависнет в 'new'. Логируем, но seen_post помечаем sent
        # (иначе при retry будет дубликат posts-поста)

    # Помечаем seen_post как sent
    await gs_repo.mark_sent(seen_id, post_pk)
    log.info(
        "send_seen_post_to_queue: seen #%s → post #%s (queue=%s, type=%s, album=%s)",
        seen_id, post_pk, queue_id, file_type, bool(media_group_id),
    )
    return post_pk


async def send_seen_posts_batch(
    seen_ids: list[int],
    queue_id: int | None = None,
    album: bool = False,
) -> dict[str, Any]:
    """Массовая отправка seen-постов в очередь (v0.4.77, чекбоксы на вкладке «Новые посты»).

    album=False: каждый пост — отдельный posts-пост (как одиночная кнопка
    «Отправить» в карточке).

    album=True: посты объединяются в альбомы — чанками по ALBUM_MAX_ITEMS (10,
    лимит Telegram send_media_group) с общим media_group_id. Scheduler отправит
    каждый чанк одним сообщением, если у очереди включены «Групп. альбомы»
    (group_albums=True); иначе посты уйдут по одному, но останутся помеченными
    группой. Требует конкретную очередь (queue_id не None) — альбом во
    «Входящих» не имеет смысла: scheduler отправляет только из очередей.

    Уже обработанные seen-посты (не 'new') и несуществующие пропускаются, не
    роняя пачку (идемпотентность как у batch-skip).
    Возвращает {sent: [post_pk], skipped: int, albums: int}.
    """
    result: dict[str, Any] = {"sent": [], "skipped": 0, "albums": 0}
    if album and queue_id is None:
        raise ValueError("Для альбома выберите конкретную очередь (не «Входящие»)")

    ids = list(dict.fromkeys(seen_ids))  # дедуп повторов, порядок сохранён
    if not ids:
        return result

    if not album:
        for seen_id in ids:
            post_pk = await send_seen_post_to_queue(seen_id, queue_id=queue_id)
            if post_pk is None:
                result["skipped"] += 1
            else:
                result["sent"].append(post_pk)
        return result

    chunk_start = 0
    while chunk_start < len(ids):
        chunk = ids[chunk_start:chunk_start + ALBUM_MAX_ITEMS]
        mgid = _new_web_album_mgid(chunk_start)
        created_in_chunk = 0
        for seen_id in chunk:
            post_pk = await send_seen_post_to_queue(seen_id, queue_id=queue_id, media_group_id=mgid)
            if post_pk is None:
                result["skipped"] += 1
            else:
                result["sent"].append(post_pk)
                created_in_chunk += 1
        if created_in_chunk:
            result["albums"] += 1
        chunk_start += ALBUM_MAX_ITEMS
    return result


def _file_type_from_url(url: str) -> str:
    """Определяет file_type по расширению URL gelbooru.

    gelbooru file_ext: jpg/png/gif/webm/mp4/webp. GIF может быть как анимация.
    """
    url_lower = url.lower().split("?")[0]
    if url_lower.endswith(".gif"):
        return "gif"
    if url_lower.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp")):
        return "photo"
    if url_lower.endswith((".mp4", ".webm", ".mov", ".avi", ".mkv")):
        return "video"
    # По умолчанию — photo (gelbooru преимущественно изображения)
    return "photo"
