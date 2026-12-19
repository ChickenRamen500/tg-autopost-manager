"""Репозиторий постов (ТЗ §5.1 posts, §2.1.1, §2.3.4 статусы).

Жизненный цикл поста (ТЗ §2.3.4):
  new -> downloading -> pending -> sent
                          |  └-> failed
                          └-> duplicate / possible_duplicate
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.db import get_db

log = logging.getLogger("repos.posts")


def _tags_to_json(tags: list[str] | None) -> str | None:
    if tags is None:
        return None
    return json.dumps(tags, ensure_ascii=False)


def _row_to_post(row: Any) -> dict[str, Any]:
    d = dict(row)
    # JSON-теги распарсим в список (для удобства в handlers/services)
    raw_tags = d.get("tags")
    if raw_tags:
        try:
            d["tags"] = json.loads(raw_tags)
        except (json.JSONDecodeError, TypeError):
            d["tags"] = []
    else:
        d["tags"] = []
    return d


# --- v0.4.84: фильтры-чекбоксы + группировка/сортировка списков (веб) ------
# Используются страницами «Посты»/«Архив»/«Входящие»/«Очередь»: несколько
# статусов сразу (IN), группировка по очереди/источнику/типу, сортировка
# по дате добавления/отправки в обе стороны.

_ALLOWED_STATUSES = (
    "new", "downloading", "pending", "sent", "failed", "duplicate", "possible_duplicate",
)

# SQL-выражения группировки — БЕЛЫЙ СПИСОК (значения приходят из query-string).
# «Источник» (v0.4.85): custom function source_group_key (зарегистрирована в
# db.database.init_db) — канонический ключ (app/utils/source_groups.py):
# «x.com»/«xcom»/«twitter.com» → «x.com», «gelbooru.com»/«gelbooru» → «gelbooru»,
# «pikabu.ru»/«pikabu» → «pikabu»; телеграм-каналы — по @username. Раньше ключ был
# COALESCE(source_channel, source_type) и один сайт рвался на несколько групп
# («xcom · x.com» vs «xcom» — mode A пишет сырой домен в source_channel).
_GROUP_EXPRS: dict[str, str] = {
    "queue": "queue_id",
    "source": "source_group_key(source_channel, source_type)",
    "type": "file_type",
}


def _group_filter_clause(
    group_by: str | None, group_filter: list[str] | None
) -> tuple[str, list[Any]]:
    """WHERE-условие по выбранным группам (v0.4.85): (sql_fragment, params).

    Репорт: «нужно внедрить выпадающий список с фильтром при группировке —
    группировка по источнику, но выбрать только конкретные источники».
    Значения — канонические ключи групп (для queue — str(queue_id) или
    'none' для Входящих). Пустой список → («», []) = без фильтра.
    """
    if not group_by or not group_filter:
        return "", []
    if group_by == "queue":
        # «none» = Входящие (queue_id IS NULL), остальное — числовые id очередей
        ids: list[int] = []
        want_null = False
        for v in group_filter:
            if v == "none":
                want_null = True
            else:
                try:
                    ids.append(int(v))
                except (TypeError, ValueError):
                    continue  # мусор из URL отбрасываем
        if not ids and not want_null:
            return "", []
        conds = []
        params: list[Any] = []
        if ids:
            conds.append(f"queue_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        if want_null:
            conds.append("queue_id IS NULL")
        return f"({' OR '.join(conds)})", params
    expr = _GROUP_EXPRS.get(group_by)
    if not expr:
        return "", []
    values = [v for v in group_filter if v]
    if not values:
        return "", []
    return f"{expr} IN ({','.join('?' * len(values))})", values


# Колонки сортировки: «когда добавлен» / «когда отправлен».
_SORT_COLS: dict[str, str] = {"created": "created_at", "sent": "sent_at"}


def _statuses_clause(statuses: list[str] | None) -> tuple[str, list[str]]:
    """WHERE-условие по списку статусов: (sql_fragment, params).

    Мусорные значения отбрасываются; пустой результат → («», []) = без фильтра.
    """
    valid = [s for s in (statuses or []) if s in _ALLOWED_STATUSES]
    if not valid:
        return "", []
    return f"status IN ({','.join('?' * len(valid))})", valid


def _order_clause(
    group_by: str | None,
    sort_by: str | None,
    sort_dir: str | None,
    default_sort: str = "created",
) -> str:
    """ORDER BY списков постов (белые списки — SQL-инъекции невозможны).

    Группа идёт ПЕРВОЙ (ASC), внутри группы — сортировка по created_at/sent_at
    (asc/desc), id — tiebreaker для стабильной пагинации. При сортировке по
    sent_at неотправленные (NULL) всегда в КОНЦЕ независимо от направления:
    «по дате отправки» упорядочивает только реально отправленные посты.
    """
    parts: list[str] = []
    if group_by in _GROUP_EXPRS:
        parts.append(f"{_GROUP_EXPRS[group_by]} ASC")
    col = _SORT_COLS.get(sort_by or "", "") or _SORT_COLS[default_sort]
    direction = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"
    if col == "sent_at":
        parts.append("(sent_at IS NULL) ASC")
    parts.append(f"{col} {direction}")
    parts.append(f"id {direction}")
    return ", ".join(parts)


async def create_post(
    *,
    source_type: str,
    file_type: str,
    queue_id: int | None = None,
    source_id: str | None = None,
    source_url: str | None = None,
    source_channel: str | None = None,
    file_path: str | None = None,
    tg_file_id: str | None = None,
    file_unique_id: str | None = None,
    file_size: int | None = None,
    mime_type: str | None = None,
    original_caption: str | None = None,
    processed_caption: str | None = None,
    tags: list[str] | None = None,
    status: str = "pending",
    was_processed: bool = False,
    needs_processing: bool = False,
    processing_status: str | None = None,
    media_group_id: str | None = None,
    scheduled_time: str | None = None,
    on_conflict_file_unique_do_nothing: bool = False,
) -> int:
    """Создаёт пост. По умолчанию статус 'pending' (готов к публикации).

    Для внешних источников (Chrome-расширение, парсеры) используйте status='new'
    — worker Фазы 3 скачает файл и переведёт в pending.

    scheduled_time — ISO-строка или NULL. NULL = отправить сразу по позиции
    очереди; иначе пост будет ждать до scheduled_time (см. get_next_pending).

    on_conflict_file_unique_do_nothing=True — добавить ON CONFLICT(file_unique_id)
    DO NOTHING. Используется в receive_media для атомарной дедупликации (CR-H-V1
    TOCTOU fix): вместо SELECT-then-INSERT (гонка между двумя одновременными
    апдейтами с одним file_unique_id) делаем один INSERT. Возвращает 0, если
    конфликт (пост уже существует с этим file_unique_id), иначе id новой строки.
    Требует partial UNIQUE index idx_posts_file_unique_unique в schema.sql.
    """
    if status not in ("new", "downloading", "pending", "sent", "failed", "duplicate", "possible_duplicate"):
        raise ValueError(f"Недопустимый статус поста: {status!r}")
    if file_type not in ("photo", "video", "gif", "document", "audio", "voice"):
        raise ValueError(f"Недопустимый file_type: {file_type!r}")

    db = get_db()
    sql = """
        INSERT INTO posts (
            queue_id, source_type, source_id, source_url, source_channel,
            file_path, file_type, tg_file_id, file_unique_id, file_size, mime_type,
            was_processed, needs_processing, processing_status,
            original_caption, processed_caption, tags, status, scheduled_time, media_group_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    if on_conflict_file_unique_do_nothing:
        # Conflict target: UNIQUE index idx_posts_file_unique_unique.
        # SQLite матчит индекс по имени колонки file_unique_id.
        # ВАЖНО: при конфликте lastrowid НЕ обнуляется — он остаётся равным
        # последнему успешному INSERT'у на этом соединении (sqlite3-особенность).
        # Поэтому используем RETURNING id — он вернёт строку ТОЛЬКО если вставка
        # реально произошла, и None при тихом игноре (ON CONFLICT DO NOTHING).
        sql += " ON CONFLICT(file_unique_id) DO NOTHING RETURNING id"
        cur = await db.execute(
            sql,
            (
                queue_id,
                source_type,
                source_id,
                source_url,
                source_channel,
                file_path,
                file_type,
                tg_file_id,
                file_unique_id,
                file_size,
                mime_type,
                1 if was_processed else 0,
                1 if needs_processing else 0,
                processing_status,
                original_caption,
                processed_caption,
                _tags_to_json(tags),
                status,
                scheduled_time,
                media_group_id,
            ),
        )
        row = await cur.fetchone()
        await cur.close()
        await db.commit()
        # None → конфликт (file_unique_id уже занят). Возвращаем 0 — сигнал caller'у.
        return row["id"] if row is not None else 0
    cur = await db.execute(
        sql,
        (
            queue_id,
            source_type,
            source_id,
            source_url,
            source_channel,
            file_path,
            file_type,
            tg_file_id,
            file_unique_id,
            file_size,
            mime_type,
            1 if was_processed else 0,
            1 if needs_processing else 0,
            processing_status,
            original_caption,
            processed_caption,
            _tags_to_json(tags),
            status,
            scheduled_time,
            media_group_id,
        ),
    )
    await db.commit()
    rid = cur.lastrowid
    await cur.close()
    return rid


async def delete_post(post_id: int) -> bool:
    """Удаляет пост (для ручной очистки дубликатов из Входящих)."""
    db = get_db()
    cur = await db.execute("DELETE FROM posts WHERE id = ?", (post_id,))
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    return changed


async def set_tg_file_id(post_id: int, tg_file_id: str) -> bool:
    """Сохраняет tg_file_id поста, если его ещё нет.

    Используется для захвата file_id после успешной отправки/архивации:
    исходный tg_file_id есть только у постов из Telegram (ЛС/каналы), а посты
    из расширения и парсеров хранят лишь file_path. Захваченный file_id
    позволяет повторные отправки без файла на диске (стратегия 1, ТЗ §2.5.1).

    Возвращает True если file_id записан (был пустым), False если уже был.
    """
    if not tg_file_id:
        return False
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET tg_file_id = ? WHERE id = ? AND (tg_file_id IS NULL OR tg_file_id = '')",
        (tg_file_id, post_id),
    )
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    return changed


async def clear_file_path(post_id: int) -> bool:
    """Обнуляет file_path поста (ставит NULL).

    Используется scheduler'ом при перекачке файла через worker: обнулённый
    file_path заставляет worker не считать файл готовым, пока он не скачает
    его заново по source_url.
    """
    db = get_db()
    cur = await db.execute("UPDATE posts SET file_path = NULL WHERE id = ?", (post_id,))
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    return changed


async def get_sent_file_paths() -> list[str]:
    """Пути к файлам всех отправленных постов (status='sent').

    Для файлового браузера: помечаем файлы, у которых есть отправленный пост.
    Возвращает уникальные непустые file_path.
    """
    db = get_db()
    cur = await db.execute(
        "SELECT DISTINCT file_path FROM posts WHERE status = 'sent' AND file_path IS NOT NULL AND file_path != ''"
    )
    rows = await cur.fetchall()
    await cur.close()
    return [r["file_path"] for r in rows]


async def get_queued_file_paths() -> list[str]:
    """Пути к файлам постов, которые ЕЩЁ НЕ ОТПРАВЛЕНЫ (v0.4.79).

    Статусы new/downloading/pending/failed/duplicate/possible_duplicate —
    пост существует в системе и ссылается на файл: файл «занят» (в очереди,
    во Входящих, ждёт обработки, упал с ошибкой или помечен дубликатом).
    Для файлового браузера: скрываем из веба не только отправленное,
    но и добавленное в очередь — раньше такие файлы показывались снова
    и их можно было повторно добавить (дубликат поста).

    Возвращает уникальные непустые file_path.
    """
    db = get_db()
    cur = await db.execute(
        "SELECT DISTINCT file_path FROM posts WHERE status != 'sent'"
        " AND file_path IS NOT NULL AND file_path != ''"
    )
    rows = await cur.fetchall()
    await cur.close()
    return [r["file_path"] for r in rows]


async def repoint_file_path(old_path: str, new_path: str) -> int:
    """Перепривязывает все посты со старого пути файла на новый.

    Используется при перемещении файла в файловом браузере (папка sent/):
    без этого scheduler не найдёт файл по старому пути и пост уйдёт в failed
    или запустит бессмысленную перекачку.
    Возвращает количество обновлённых постов.
    """
    if not old_path or not new_path or old_path == new_path:
        return 0
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET file_path = ? WHERE file_path = ?",
        (new_path, old_path),
    )
    await db.commit()
    changed = cur.rowcount
    await cur.close()
    return changed


async def count_unsent_by_file_path(file_path: str, exclude_post_id: int | None = None) -> int:
    """Сколько ДРУГИХ постов с тем же file_path ещё не отправлены.

    Статусы 'new'/'downloading'/'pending' — файл ещё понадобится scheduler'у.
    Используется автоочисткой после отправки (AUTO_DELETE_SENT_FILES): если файл
    нужен неотправленному посту (например, один файл назначен в несколько
    очередей) — удалять его с диска нельзя.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT COUNT(*) AS c FROM posts
        WHERE file_path = ?
          AND status IN ('new', 'downloading', 'pending')
          AND (? IS NULL OR id != ?)
        """,
        (file_path, exclude_post_id, exclude_post_id),
    )
    row = await cur.fetchone()
    await cur.close()
    return int(row["c"]) if row else 0


async def count_statuses_for_queue(queue_id: int) -> dict[str, int]:
    """Распределение постов очереди по статусам (одним запросом).

    Возвращает dict {status: count} для очереди. Статусы без постов отсутствуют
    в результате — для удобства вызывающий код может .get(status, 0).
    Используется уведомлением о запуске (сводка по очередям) и дашбордом.
    """
    db = get_db()
    cur = await db.execute(
        "SELECT status, COUNT(*) AS c FROM posts WHERE queue_id = ? GROUP BY status",
        (queue_id,),
    )
    rows = await cur.fetchall()
    await cur.close()
    return {r["status"]: int(r["c"]) for r in rows}


async def find_album_posts(queue_id: int, media_group_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """Все pending-посты альбома (с одинаковым media_group_id) в очереди.

    Для групповой отправки через send_media_group (ТЗ §2.1.1).
    Возвращает посты в порядке создания.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT * FROM posts
        WHERE queue_id = ? AND media_group_id = ? AND status = 'pending'
        ORDER BY created_at ASC, id ASC
        LIMIT ?
        """,
        (queue_id, media_group_id, limit),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def count_album_unready(queue_id: int, media_group_id: str) -> int:
    """Количество постов альбома в статусах new/downloading (ещё не готовы к отправке).

    Используется scheduler'ом (C3): если хотя бы один пост альбома ещё качается
    worker'ом, весь альбом пропускается на этом тике — иначе альбом отправился бы
    без недостающего поста (split), а тот дошёл бы позже отдельным сообщением.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT COUNT(*) AS c FROM posts
        WHERE queue_id = ? AND media_group_id = ?
          AND status IN ('new', 'downloading')
        """,
        (queue_id, media_group_id),
    )
    row = await cur.fetchone()
    await cur.close()
    return int(row["c"]) if row else 0


async def count_album_unprocessed(queue_id: int, media_group_id: str) -> int:
    """Количество постов альбома — видео, требующих обработки (v0.4.69).

    Аналогично C3 (count_album_unready): если в альбоме есть видео с
    needs_processing=1 и не processed/skipped — альбом пропускается на тике,
    иначе уйдёт без необработанного видео (split), а то дошло бы отдельно.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT COUNT(*) AS c FROM posts
        WHERE queue_id = ? AND media_group_id = ?
          AND needs_processing = 1
          AND (processing_status IS NULL
               OR processing_status NOT IN ('processed', 'skipped'))
        """,
        (queue_id, media_group_id),
    )
    row = await cur.fetchone()
    await cur.close()
    return int(row["c"]) if row else 0


async def count_processing_blocked(queue_id: int) -> int:
    """Постов очереди, которые НЕ ОТПРАВЛЯЮТСЯ из-за обработки видео (v0.4.73).

    Ровно те, что отфильтровывает get_next_pending: status='pending' +
    needs_processing=1 + processing_status не processed/skipped. Если таких
    в очереди «все pending» — очередь заблокирована обработкой: тик не может
    ничего отправить, но и уведомление «Очередь закончилась» не придёт
    (pending > 0). Для уведомления админа о такой блокировке.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT COUNT(*) AS c FROM posts
        WHERE queue_id = ? AND status = 'pending'
          AND needs_processing = 1
          AND (processing_status IS NULL
               OR processing_status NOT IN ('processed', 'skipped'))
        """,
        (queue_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    return int(row["c"]) if row else 0


async def get_post(post_id: int) -> dict[str, Any] | None:
    db = get_db()
    cur = await db.execute("SELECT * FROM posts WHERE id = ?", (post_id,))
    row = await cur.fetchone()
    await cur.close()
    return _row_to_post(row) if row else None


async def get_next_pending(queue_id: int, *, shuffle: bool = False) -> dict[str, Any] | None:
    """Следующий пост к отправке из очереди (ТЗ §2.5.1).

    Порядок: по scheduled_time asc (NULLs first), затем по created_at asc.

    shuffle=True (queues.shuffle_enabled — раньше поле нигде не применялось):
    случайный выбор среди доступных pending-постов (ORDER BY RANDOM()).
    Новые посты, добавленные в непустую очередь, сразу перемешиваются со
    старыми (раньше они всегда вставали в конец и ждали своей очереди).
    Альбомы не ломаются: scheduler, получив любой пост альбома, собирает
    ВСЕ pending-посты с тем же media_group_id и отправляет одним сообщением.

    Фильтрация будущих scheduled_time (CR-H-R3): посты с scheduled_time в
    будущем НЕ отдаются планировщиком — иначе можно было «проскочить»
    отложенный пост и отправить следующий раньше времени. NULL считается
    доступным сейчас (отправлять по позиции очереди).
    """
    db = get_db()
    # v0.4.78: id ASC — тайбрейкер к created_at. SQLite CURRENT_TIMESTAMP имеет
    # разрешение до секунды: пачка постов, созданная одним махом (batch-send
    # gelbooru, local_files «Добавить»), получает ОДИНАКОВЫЙ created_at, и без
    # тайбрейкера порядок выдачи внутри такой пачки не определён — а он важен:
    # посты должны уходить в порядке выделения на странице (в порядке создания).
    order = (
        "ORDER BY RANDOM()"
        if shuffle
        else "ORDER BY scheduled_time IS NOT NULL, scheduled_time ASC, created_at ASC, id ASC"
    )
    cur = await db.execute(
        f"""
        SELECT * FROM posts
        WHERE queue_id = ? AND status = 'pending'
          AND (scheduled_time IS NULL OR scheduled_time <= datetime('now'))
          -- v0.4.69: видео с флагом «нужна обработка» НЕ отдаётся, пока ffmpeg
          -- не отработал (processing_status='processed') или пользователь явно
          -- отказался ('skipped'). Иначе в канал уйдёт необработанное видео.
          AND NOT (needs_processing = 1
                   AND (processing_status IS NULL
                        OR processing_status NOT IN ('processed', 'skipped')))
        {order}
        LIMIT 1
        """,
        (queue_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    return _row_to_post(row) if row else None


async def list_queue_posts(
    queue_id: int,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
    *,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Посты очереди с пагинацией — страница очереди (v0.4.83) + фильтры v0.4.84.

    Раньше лимит 100 без offset: при большом числе постов хвост очереди был
    недоступен в UI. Теперь LIMIT/OFFSET + count_queue_posts для пагинатора.
    v0.4.84: statuses — несколько статусов сразу (чекбоксы); group_by
    (source/type) и sort_by/sort_dir (created/sent × asc/desc).
    v0.4.85: group_filter — показывать только выбранные группы (ключи
    source_group_key/file_type).
    Совместимо со старым одиночным status= (queue_time, бот).
    """
    db = get_db()
    clause, params = _statuses_clause(statuses or ([status] if status else []))
    gclause, gparams = _group_filter_clause(group_by, group_filter)
    conds = ["queue_id = ?"]
    all_params: list[Any] = [queue_id]
    if clause:
        conds.append(clause)
        all_params.extend(params)
    if gclause:
        conds.append(gclause)
        all_params.extend(gparams)
    where = " AND ".join(conds)
    order = _order_clause(group_by, sort_by, sort_dir, default_sort="created")
    cur = await db.execute(
        f"SELECT * FROM posts WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
        (*all_params, limit, offset),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def count_queue_posts(
    queue_id: int,
    status: str | None = None,
    *,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
) -> int:
    """Количество постов очереди (для пагинации страницы очереди, v0.4.83).

    v0.4.85: group_by+group_filter — тот же фильтр групп, что в list_queue_posts
    (пагинатор должен считать одни и те же посты).
    """
    db = get_db()
    clause, params = _statuses_clause(statuses or ([status] if status else []))
    gclause, gparams = _group_filter_clause(group_by, group_filter)
    conds = ["queue_id = ?"]
    all_params: list[Any] = [queue_id]
    if clause:
        conds.append(clause)
        all_params.extend(params)
    if gclause:
        conds.append(gclause)
        all_params.extend(gparams)
    cur = await db.execute(f"SELECT COUNT(*) FROM posts WHERE {' AND '.join(conds)}", all_params)
    row = await cur.fetchone()
    await cur.close()
    return int(row[0]) if row else 0


async def list_inbox(limit: int = 100) -> list[dict[str, Any]]:
    """«Входящие» — посты без очереди (queue_id IS NULL), ручная сортировка (ТЗ §2.2.2).

    ВАЖНО: excludes sent posts — они уже отправлены и не требуют модерации.
    Sent посты из удалённых очередей удаляются в remove_queue(), но если
    какой-то sent пост остался без очереди (edge case), он сюда не попадёт —
    используйте list_sent() для просмотра отправленных.
    """
    db = get_db()
    cur = await db.execute(
        "SELECT * FROM posts WHERE queue_id IS NULL AND status != 'sent' "
        "ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def list_inbox_grouped(
    limit: int = 100,
    offset: int = 0,
    *,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
    sort_dir: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """«Входящие» с группировкой по media_group_id + пагинация по ГРУППАМ (v0.4.83).

    Возвращает (groups, total_groups). Группа — альбом (один media_group_id)
    или одиночный пост. Пагинация НЕ разрывает альбом: сначала выбираются
    «якоря» групп (MIN(id) по ключу COALESCE(media_group_id, 's:'||id)),
    затем все посты выбранных групп одним запросом.

    Каждая группа — словарь (структура как раньше):
      media_group_id / posts / count / first / file_type / source_type / created_at

    v0.4.84: statuses — показывать только группы с этими статусами (чекбоксы;
    фильтр применяется и к якорям, и к постам групп), sort_dir — направление
    (desc = свежие сначала, как раньше; asc = старые сначала).
    v0.4.85: group_by+group_filter — фильтр групп (как на «Постах»: выбранные
    источники/типы; ключ группы — по ПЕРВОМУ посту альбома, как в секциях).

    Раньше (до v0.4.83): limit=200 без offset — при большом числе входящих
    хвост списка был недоступен в UI.
    """
    db = get_db()
    direction = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"
    clause, params = _statuses_clause(statuses)
    status_cond = f" AND {clause}" if clause else ""
    gclause, gparams = _group_filter_clause(group_by, group_filter)
    group_cond = f" AND {gclause}" if gclause else ""
    base_cond = f"queue_id IS NULL AND status != 'sent'{status_cond}{group_cond}"
    # 1. Якоря групп (по одному на группу), с пагинацией и направлением
    cur = await db.execute(
        f"SELECT COALESCE(media_group_id, 's:' || id) AS gkey, MIN(id) AS anchor_id "
        f"FROM posts WHERE {base_cond} "
        f"GROUP BY gkey ORDER BY anchor_id {direction} LIMIT ? OFFSET ?",
        (*params, *gparams, limit, offset),
    )
    anchor_rows = await cur.fetchall()
    await cur.close()
    total_cur = await db.execute(
        "SELECT COUNT(*) FROM ("
        "  SELECT COALESCE(media_group_id, 's:' || id) AS gkey "
        f"  FROM posts WHERE {base_cond} GROUP BY gkey"
        ")",
        (*params, *gparams),
    )
    total_row = await total_cur.fetchone()
    await total_cur.close()
    total = int(total_row[0]) if total_row else 0
    if not anchor_rows:
        return [], total

    # 2. Все посты выбранных групп: медиа-группы по mgid, одиночные — по id
    mgids = [r["gkey"] for r in anchor_rows if not r["gkey"].startswith("s:")]
    single_ids = [r["anchor_id"] for r in anchor_rows if r["gkey"].startswith("s:")]
    conds: list[str] = []
    posts_params: list[Any] = []
    if mgids:
        conds.append(f"media_group_id IN ({','.join('?' * len(mgids))})")
        posts_params.extend(mgids)
    if single_ids:
        conds.append(f"id IN ({','.join('?' * len(single_ids))})")
        posts_params.extend(single_ids)
    # Внутри альбома порядок хронологический (id ASC) — порядок СТРАНИЦ задаётся
    # якорями, порядок картинок внутри альбома меняться не должен.
    cur = await db.execute(
        f"SELECT * FROM posts WHERE {base_cond} "
        f"AND ({' OR '.join(conds)}) ORDER BY created_at DESC, id ASC",
        (*params, *gparams, *posts_params),
    )
    rows = await cur.fetchall()
    await cur.close()
    posts = [_row_to_post(r) for r in rows]

    # 3. Группировка как раньше (порядок групп — по свежести якоря)
    groups: dict[str, dict[str, Any]] = {}
    singles: list[dict[str, Any]] = []
    for p in posts:
        mgid = p.get("media_group_id")
        if mgid:
            if mgid not in groups:
                groups[mgid] = {
                    "media_group_id": mgid,
                    "posts": [],
                    "count": 0,
                    "first": p,
                    "file_type": p["file_type"],
                    "source_type": p["source_type"],
                    "created_at": p["created_at"],
                }
            groups[mgid]["posts"].append(p)
            groups[mgid]["count"] += 1
        else:
            singles.append({
                "media_group_id": None,
                "posts": [p],
                "count": 1,
                "first": p,
                "file_type": p["file_type"],
                "source_type": p["source_type"],
                "created_at": p["created_at"],
            })
    by_gkey: dict[str, dict[str, Any]] = {}
    for g in list(groups.values()) + singles:
        gkey = g["media_group_id"] or f"s:{g['first']['id']}"
        by_gkey[gkey] = g
    # Порядок страниц — по якорям (anchor DESC = свежие сначала)
    ordered = [by_gkey[r["gkey"]] for r in anchor_rows if r["gkey"] in by_gkey]
    return ordered, total


async def find_posts_by_media_group_id(media_group_id: str) -> list[dict[str, Any]]:
    """Все посты с данным media_group_id (для назначения группы в очередь разом)."""
    db = get_db()
    cur = await db.execute(
        "SELECT * FROM posts WHERE media_group_id = ? ORDER BY id ASC",
        (media_group_id,),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def list_sent(
    limit: int = 200,
    queue_id: int | None = None,
    offset: int = 0,
    *,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Список отправленных постов — для страницы «Архив/Sent».

    Если queue_id задан — фильтрует по очереди; иначе все sent посты.
    Сортировка по умолчанию: sent_at DESC (сначала самые свежие отправленные).
    offset/limit — пагинация страницы «Архив».

    v0.4.84: statuses — чекбоксы статусов. Пусто → только sent (стандартный
    Архив); иначе status IN (...) — например, sent+duplicate («что опубликовано
    и что отброшено»). group_by/sort_by/sort_dir — как в list_all.
    v0.4.85: group_filter — показывать только выбранные группы.
    """
    db = get_db()
    clause, params = _statuses_clause(statuses)
    status_cond = clause if clause else "status = 'sent'"
    conds = [status_cond]
    if queue_id is not None:
        conds.append("queue_id = ?")
        params = [*params, queue_id]
    gclause, gparams = _group_filter_clause(group_by, group_filter)
    if gclause:
        conds.append(gclause)
        params = [*params, *gparams]
    order = _order_clause(group_by, sort_by, sort_dir, default_sort="sent")
    cur = await db.execute(
        f"SELECT * FROM posts WHERE {' AND '.join(conds)} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def count_sent(
    queue_id: int | None = None,
    *,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
) -> int:
    """Количество sent постов (для пагинации страницы «Архив»).

    v0.4.84: statuses — те же чекбоксы (пусто = только sent).
    v0.4.85: group_by+group_filter — фильтр групп (пагинатор = список).
    """
    db = get_db()
    clause, params = _statuses_clause(statuses)
    status_cond = clause if clause else "status = 'sent'"
    conds = [status_cond]
    if queue_id is not None:
        conds.append("queue_id = ?")
        params = [*params, queue_id]
    gclause, gparams = _group_filter_clause(group_by, group_filter)
    if gclause:
        conds.append(gclause)
        params = [*params, *gparams]
    cur = await db.execute(f"SELECT COUNT(*) FROM posts WHERE {' AND '.join(conds)}", params)
    row = await cur.fetchone()
    await cur.close()
    return int(row[0]) if row else 0


async def list_all(
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
    *,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Все посты (любая очередь, включая Входящие) с пагинацией — страница «Посты».

    Один SQL с пагинацией (LIMIT/OFFSET). По умолчанию свежие сверху
    (created_at DESC ≈ прежний id DESC).

    v0.4.84: statuses — несколько статусов сразу (чекбоксы, IN); group_by
    (queue/source/type) — группировка, секции нарезает роутер; sort_by
    (created/sent) + sort_dir (asc/desc) — сортировка, при sent не-отправленные
    (sent_at IS NULL) всегда в конце.
    v0.4.85: group_filter — только выбранные группы (ключи source_group_key /
    file_type / id очередей).
    """
    db = get_db()
    clause, params = _statuses_clause(statuses or ([status] if status else []))
    conds = [c for c in (clause,) if c]
    gclause, gparams = _group_filter_clause(group_by, group_filter)
    if gclause:
        conds.append(gclause)
        params = [*params, *gparams]
    where = " AND ".join(conds)
    sql = f"SELECT * FROM posts{' WHERE ' + where if where else ''}"
    order = _order_clause(group_by, sort_by, sort_dir, default_sort="created")
    cur = await db.execute(
        f"{sql} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def count_all(
    status: str | None = None,
    *,
    statuses: list[str] | None = None,
    group_by: str | None = None,
    group_filter: list[str] | None = None,
) -> int:
    """Количество постов (опционально по статусам) — для пагинации «Постов»."""
    db = get_db()
    clause, params = _statuses_clause(statuses or ([status] if status else []))
    conds = [c for c in (clause,) if c]
    gclause, gparams = _group_filter_clause(group_by, group_filter)
    if gclause:
        conds.append(gclause)
        params = [*params, *gparams]
    where = " AND ".join(conds)
    sql = f"SELECT COUNT(*) FROM posts{' WHERE ' + where if where else ''}"
    cur = await db.execute(sql, params)
    row = await cur.fetchone()
    await cur.close()
    return int(row[0]) if row else 0


async def list_group_counts(
    group_by: str,
    *,
    queue_id: int | None = None,
    inbox_only: bool = False,
    statuses: list[str] | None = None,
    sent_default: bool = False,
) -> list[tuple[str, int]]:
    """Список групп + количество постов — для фильтра групп (v0.4.85).

    Возвращает [(ключ_группы, count)], отсортировано по ключу. Ключ:
      - source — канонический ключ (source_group_key): «x.com», «gelbooru»…;
      - type — file_type;
      - queue — str(queue_id) или 'none' (Входящие).

    Область — та же, что у страницы-владельца фильтра:
      - «Посты»: все посты (без ограничений);
      - «Архив»: sent_default=True (пустые statuses → только sent);
      - «Входящие»: inbox_only=True (queue_id IS NULL, status != 'sent');
      - страница очереди: queue_id=N.
    statuses — активные чекбоксы статусов (считаем в тех же рамках).
    """
    expr = _GROUP_EXPRS.get(group_by)
    if not expr:
        return []
    db = get_db()
    clause, params = _statuses_clause(statuses)
    conds: list[str] = []
    if inbox_only:
        conds.append("queue_id IS NULL")
        conds.append("status != 'sent'")
        if clause:
            conds.append(clause)
    elif sent_default:
        conds.append(clause if clause else "status = 'sent'")
    else:
        if clause:
            conds.append(clause)
    if queue_id is not None:
        conds.append("queue_id = ?")
        params = [*params, queue_id]
    where = " AND ".join(conds) if conds else ""
    if group_by == "queue":
        select_expr = "CASE WHEN queue_id IS NULL THEN 'none' ELSE CAST(queue_id AS TEXT) END"
    else:
        select_expr = expr
    sql = (
        f"SELECT {select_expr} AS gkey, COUNT(*) AS c FROM posts"
        f"{' WHERE ' + where if where else ''} GROUP BY gkey ORDER BY gkey ASC"
    )
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()
    await cur.close()
    return [(str(r["gkey"]), int(r["c"])) for r in rows]


async def update_status(post_id: int, status: str, error: str | None = None) -> bool:
    if status not in ("new", "downloading", "pending", "sent", "failed", "duplicate", "possible_duplicate"):
        raise ValueError(f"Недопустимый статус поста: {status!r}")
    db = get_db()
    if status == "sent":
        cur = await db.execute(
            "UPDATE posts SET status = 'sent', sent_at = CURRENT_TIMESTAMP, last_error = NULL WHERE id = ?",
            (post_id,),
        )
    else:
        cur = await db.execute(
            "UPDATE posts SET status = ?, last_error = ? WHERE id = ?",
            (status, error, post_id),
        )
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    return changed


async def mark_sent(post_id: int) -> bool:
    return await update_status(post_id, "sent")


async def bulk_mark_sent(post_ids: list[int]) -> int:
    """Атомарно помечает несколько постов как sent (одна транзакция).

    Возвращает количество обновлённых постов. Решает P1-9 (code review):
    раньше каждый mark_sent был отдельным commit → crash между = partial-send дубликаты.
    """
    if not post_ids:
        return 0
    db = get_db()
    placeholders = ",".join("?" * len(post_ids))
    cur = await db.execute(
        f"UPDATE posts SET status = 'sent', sent_at = CURRENT_TIMESTAMP, last_error = NULL WHERE id IN ({placeholders})",
        post_ids,
    )
    await db.commit()
    changed = cur.rowcount
    await cur.close()
    return changed


async def mark_failed(post_id: int, error: str) -> bool:
    return await update_status(post_id, "failed", error=error)


async def increment_attempt(post_id: int) -> int:
    """Увеличивает счётчик попыток отправки. Возвращает новое значение (ТЗ §2.5.2 п.4)."""
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET send_attempts = send_attempts + 1 WHERE id = ? RETURNING send_attempts",
        (post_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    await db.commit()
    return row["send_attempts"] if row else 0


async def assign_queue(post_id: int, queue_id: int | None) -> bool:
    """Назначить/перенести пост в очередь (или во «Входящие» при queue_id=None).

    ВАЖНО: при назначении в очередь (queue_id не None) статус possible_duplicate
    или duplicate меняется на pending — пользователь вручную одобрил пост,
    игнорируя дедупликацию. Иначе scheduler пропустит его (ищет только pending),
    и для альбомов find_album_posts тоже его не найдёт.
    """
    db = get_db()
    if queue_id is not None:
        # Назначаем в очередь + если статус был duplicate/possible_duplicate → pending
        cur = await db.execute(
            "UPDATE posts SET queue_id = ?, "
            "status = CASE WHEN status IN ('duplicate', 'possible_duplicate') "
            "              THEN 'pending' ELSE status END "
            "WHERE id = ?",
            (queue_id, post_id),
        )
    else:
        # Перенос во Входящие — статус не меняем (возможный дубликат остаётся
        # possible_duplicate для ручной проверки)
        cur = await db.execute("UPDATE posts SET queue_id = ? WHERE id = ?", (queue_id, post_id))
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    if changed and queue_id is not None:
        # v0.4.69: политика очереди crop_video — видео уходит в «Обработку видео»
        try:
            await apply_queue_video_policy(post_id)
        except Exception as e:  # noqa: BLE001 — политика не должна ломать назначение
            log.warning("apply_queue_video_policy(#%s): %s", post_id, e)
    return changed


async def set_file_info(
    post_id: int,
    *,
    file_path: str | None = None,
    file_type: str | None = None,
    file_size: int | None = None,
    mime_type: str | None = None,
) -> bool:
    """Сохраняет метаданные скачанного файла в posts (ТЗ §4.2.2, Фаза 3).

    Вызывается worker'ом после успешного download_media(). file_type может
    обновляться (Content-Type точнее, чем предположение при создании поста).
    Переданные None-поля не затрагиваются (COALESCE).
    """
    db = get_db()
    cur = await db.execute(
        """
        UPDATE posts SET
            file_path  = COALESCE(?, file_path),
            file_type  = COALESCE(?, file_type),
            file_size  = COALESCE(?, file_size),
            mime_type  = COALESCE(?, mime_type)
        WHERE id = ?
        """,
        (file_path, file_type, file_size, mime_type, post_id),
    )
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    return changed


# Шаблон hex-строки: только 0-9a-f, чётной длины (байты). Длина произвольная,
# т.к. pHash-алгоритмы дают разную битность (64 бита = 16 hex, 128 бит = 32 hex и т.д.).
_PHEX_RE = re.compile(r"^(?:[0-9a-fA-F]{2})+$")


async def set_phash(post_id: int, phash: str) -> bool:
    """Сохраняет pHash в posts.phash. Возвращает True, если строка обновилась.

    ВАЛИДАЦИЯ (CR-L-R7): phash должен быть hex-строкой чётной длины
    (0-9a-f), иначе ValueError. Защищает _hamming_hex от мусора в БД.
    """
    if not phash or not _PHEX_RE.match(phash):
        raise ValueError(f"Недопустимый phash (нужен hex чётной длины): {phash!r}")
    db = get_db()
    cur = await db.execute("UPDATE posts SET phash = ? WHERE id = ?", (phash, post_id))
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    return changed


async def set_duplicate_of(post_id: int, duplicate_of_id: int) -> bool:
    """Сохраняет ссылку на «оригинал» визуального дубликата (фидбек: «дубликат чего?»).

    Вызывается worker'ом / quick_add_upload, когда pHash-проверка нашла похожий
    пост: posts.duplicate_of_id = id ближайшего совпадения (минимальное
    расстояние Хэмминга). UI «Входящих» показывает «похож на #N» со ссылкой.
    Не перезаписывает уже установленную ссылку (первое совпадение важнее).
    """
    if not duplicate_of_id or duplicate_of_id <= 0:
        return False
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET duplicate_of_id = ? WHERE id = ? AND duplicate_of_id IS NULL",
        (duplicate_of_id, post_id),
    )
    await db.commit()
    changed = cur.rowcount > 0
    await cur.close()
    return changed


async def get_posts_by_ids(post_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Пакетное получение постов по id (для ссылок «похож на #N» в UI).

    Возвращает {id: post}. Несуществующие id в результате отсутствуют.
    """
    if not post_ids:
        return {}
    db = get_db()
    placeholders = ",".join("?" * len(post_ids))
    cur = await db.execute(f"SELECT * FROM posts WHERE id IN ({placeholders})", post_ids)
    rows = await cur.fetchall()
    await cur.close()
    return {r["id"]: _row_to_post(r) for r in rows}


async def find_by_file_unique_id(file_unique_id: str) -> list[dict[str, Any]]:
    """Точный поиск дубликата по file_unique_id Telegram (ТЗ §2.4.3)."""
    db = get_db()
    cur = await db.execute(
        "SELECT * FROM posts WHERE file_unique_id = ? ORDER BY created_at DESC LIMIT 5",
        (file_unique_id,),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def find_by_source(source_type: str, source_id: str) -> list[dict[str, Any]]:
    """Поиск постов по точному источнику (ТЗ §2.4.2 — дедуп внешних источников).

    Используется API расширения (quick_add): один и тот же media_url не должен
    создавать повторные посты/задачи скачивания.
    """
    db = get_db()
    cur = await db.execute(
        "SELECT * FROM posts WHERE source_type = ? AND source_id = ? ORDER BY created_at DESC LIMIT 5",
        (source_type, source_id),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def find_gelbooru_by_file_url(file_url: str) -> dict[str, Any] | None:
    """Ищет существующий пост gelbooru с этим file_url (v0.4.77, синхронизация).

    Расширение (quick_add) кладёт file_url в source_id и source_url при
    source_type='gelbooru.com'; веб-отправка send_seen_post_to_queue создаёт
    source_type='gelbooru' c source_url=file_url. Поиск по обоим вариантам
    source_type и обоим полям находит пост, уже добавленный другой стороной,
    чтобы не качать и не отправлять файл дважды.

    Статусы 'failed'/'duplicate' не учитываются (мёртвые посты — файл можно
    добавить заново). Возвращает пост или None.
    """
    if not file_url:
        return None
    db = get_db()
    cur = await db.execute(
        """
        SELECT * FROM posts
        WHERE source_type IN ('gelbooru', 'gelbooru.com')
          AND (source_url = ? OR source_id = ?)
          AND status NOT IN ('failed', 'duplicate')
        ORDER BY id ASC LIMIT 1
        """,
        (file_url, file_url),
    )
    row = await cur.fetchone()
    await cur.close()
    return _row_to_post(row) if row else None


async def find_gelbooru_existing(
    post_id: int,
    file_url: str | None,
    file_unique_id: str | None = None,
) -> dict[str, Any] | None:
    """Ищет уже добавленный пост gelbooru по id/file_url/md5 (v0.4.80).

    Дедупликация НА ВХОДЕ подписок (_ingest_posts): файл мог быть отправлен
    раньше из Chrome-расширения (source_type='gelbooru.com', source_id=file_url)
    или из веба (source_type='gelbooru', source_id=str(post_id),
    source_url=file_url) — в том числе из уже УДАЛЁННОЙ подписки: её
    seen-строчки удалены по CASCADE, а posts-пост остался, и без этой проверки
    новая пересекающаяся подписка показывала бы тот же файл «новым».

    Совпадение — любое из условий (OR):
      - source_url == file_url (веб/расширение кладут file_url в source_url);
      - source_id == file_url (расширение кладёт file_url в source_id);
      - source_id == str(post_id) (веб кладёт gelbooru id в source_id);
      - file_unique_id == md5 (worker посчитал md5 после скачивания);
      - '/<md5>.' входит в source_url — имена файлов gelbooru = md5, это ловит
        смену CDN-хоста (img1/img3) и query-параметры после расширения.

    Статусы 'failed'/'duplicate' не считаются (мёртвый пост можно добавить
    заново — подписка покажет файл ещё раз). Возвращает пост или None.
    """
    conds: list[str] = ["source_id = ?"]
    params: list[Any] = [str(post_id)]
    if file_url:
        conds.append("source_url = ?")
        params.append(file_url)
        conds.append("source_id = ?")
        params.append(file_url)
    if file_unique_id:
        conds.append("file_unique_id = ?")
        params.append(file_unique_id)
        # '<md5>.' в имени файла: /images/<2hex>/<md5>.<ext> — хост-независимо
        conds.append("source_url LIKE ?")
        params.append(f"%/{file_unique_id}.%")
    db = get_db()
    cur = await db.execute(
        "SELECT * FROM posts "
        "WHERE source_type IN ('gelbooru', 'gelbooru.com') "
        "AND status NOT IN ('failed', 'duplicate') "
        f"AND ({' OR '.join(conds)}) "
        "ORDER BY id ASC LIMIT 1",
        params,
    )
    row = await cur.fetchone()
    await cur.close()
    return _row_to_post(row) if row else None


async def count_by_status(status: str) -> int:
    db = get_db()
    cur = await db.execute("SELECT COUNT(*) AS c FROM posts WHERE status = ?", (status,))
    row = await cur.fetchone()
    await cur.close()
    return row["c"] if row else 0


async def total_count() -> int:
    db = get_db()
    cur = await db.execute("SELECT COUNT(*) AS c FROM posts")
    row = await cur.fetchone()
    await cur.close()
    return row["c"] if row else 0


# ---------------------------------------------------------------------------
# Bulk-операции (для очистки очереди / переноса постов пачкой)
# ---------------------------------------------------------------------------

async def bulk_assign_queue(queue_id: int | None, target_queue_id: int | None) -> int:
    """Переносит ВСЕ посты из очереди queue_id в target_queue_id одним UPDATE.

    queue_id=None не поддерживается (бессмысленно — inbox не «очередь»).
    target_queue_id=None → перенос во «Входящие». Возвращает количество строк.
    """
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET queue_id = ? WHERE queue_id = ?",
        (target_queue_id, queue_id),
    )
    await db.commit()
    changed = cur.rowcount
    await cur.close()
    return changed


async def bulk_delete_by_queue(queue_id: int) -> int:
    """Удаляет ВСЕ посты очереди одним DELETE. Возвращает количество удалённых."""
    db = get_db()
    cur = await db.execute("DELETE FROM posts WHERE queue_id = ?", (queue_id,))
    await db.commit()
    changed = cur.rowcount
    await cur.close()
    return changed


async def bulk_increment_attempt(post_ids: list[int]) -> None:
    """Инкремент send_attempts сразу для списка постов одним запросом.

    Чанкование по 500 — защита от SQLite-лимита на количество параметров
    (SQLITE_MAX_VARIABLE_NUMBER по умолчанию 999).
    """
    if not post_ids:
        return
    db = get_db()
    CHUNK = 500
    for i in range(0, len(post_ids), CHUNK):
        chunk = post_ids[i:i + CHUNK]
        placeholders = ",".join("?" * len(chunk))
        cur = await db.execute(
            f"UPDATE posts SET send_attempts = send_attempts + 1 WHERE id IN ({placeholders})",
            chunk,
        )
        await cur.close()
    await db.commit()


# ---------------------------------------------------------------------------
# Обработка видео (v0.4.69): кроп/замазывание марок/сжатие/разрез.
# Посты с needs_processing=1 видны на странице «Обработка видео» и не
# отправляются scheduler'ом, пока processing_status не 'processed'/'skipped'.
# ---------------------------------------------------------------------------

# Валидные значения processing_status
PROCESSING_STATUSES = (
    "awaiting_decision",  # ЛС: ждём ответа пользователя (Да/Нет в чате)
    "pending",            # ждёт обработки на странице «Обработка видео»
    "processing",         # ffmpeg работает прямо сейчас
    "processed",          # готово — можно отправлять
    "failed",             # ffmpeg упал (processing_error содержит stderr)
    "skipped",            # пользователь отказался от обработки
)


async def set_processing_flags(
    post_id: int,
    *,
    needs_processing: bool | None = None,
    processing_status: str | None = None,
    processing_error: str | None = None,
) -> None:
    """Обновляет флаги обработки поста (partial UPDATE — NULL не перезаписывает).

    processing_error: None = не трогать; пустая строка '' = очистить.
    """
    if processing_status is not None and processing_status not in PROCESSING_STATUSES:
        raise ValueError(f"Недопустимый processing_status: {processing_status!r}")
    sets: list[str] = []
    params: list[Any] = []
    if needs_processing is not None:
        sets.append("needs_processing = ?")
        params.append(1 if needs_processing else 0)
    if processing_status is not None:
        sets.append("processing_status = ?")
        params.append(processing_status)
    if processing_error is not None:
        sets.append("processing_error = ?")
        params.append(processing_error or None)
    if not sets:
        return
    db = get_db()
    cur = await db.execute(f"UPDATE posts SET {', '.join(sets)} WHERE id = ?", (*params, post_id))
    await db.commit()
    await cur.close()


async def set_processing_config(post_id: int, config_json: str) -> None:
    """Сохраняет JSON-конфиг обработки (кроп/зоны/качество/разрез)."""
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET processing_config = ? WHERE id = ?", (config_json, post_id)
    )
    await db.commit()
    await cur.close()


async def mark_processing_started(post_id: int) -> None:
    """Переводит пост в состояние 'processing' (ffmpeg запущен) и очищает ошибку."""
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET processing_status = 'processing', processing_error = NULL WHERE id = ?",
        (post_id,),
    )
    await db.commit()
    await cur.close()


async def mark_processing_failed(post_id: int, error_tail: str) -> None:
    """Помечает обработку как failed с хвостом stderr для показа в UI."""
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET processing_status = 'failed', processing_error = ? WHERE id = ?",
        (error_tail[-2000:], post_id),
    )
    await db.commit()
    await cur.close()


async def mark_processed(
    post_id: int,
    *,
    file_path: str | None = None,
    file_size: int | None = None,
) -> None:
    """Успешная обработка: was_processed=1 (отправка с диска, не по file_id) + processed.

    file_path/file_size — обновляются, если обработка создала НОВЫЙ файл
    (кроп/сжатие/разрез меняют файл; пропускает запись если None).
    """
    db = get_db()
    if file_path is not None:
        cur = await db.execute(
            """
            UPDATE posts SET file_path = ?, file_size = COALESCE(?, file_size),
                   was_processed = 1, processing_status = 'processed', processing_error = NULL
            WHERE id = ?
            """,
            (file_path, file_size, post_id),
        )
    else:
        cur = await db.execute(
            """
            UPDATE posts SET was_processed = 1, processing_status = 'processed', processing_error = NULL
            WHERE id = ?
            """,
            (post_id,),
        )
    await db.commit()
    await cur.close()


async def list_processing_posts(statuses: list[str] | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """Все посты с needs_processing=1 (для страницы «Обработка видео»).

    statuses=None → все; иначе фильтр по processing_status.
    """
    db = get_db()
    if statuses:
        placeholders = ",".join("?" * len(statuses))
        sql = (
            f"SELECT * FROM posts WHERE needs_processing = 1 "
            f"AND processing_status IN ({placeholders}) "
            f"ORDER BY created_at DESC LIMIT ?"
        )
        cur = await db.execute(sql, (*statuses, limit))
    else:
        cur = await db.execute(
            "SELECT * FROM posts WHERE needs_processing = 1 ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def count_processing(status: str | None = None) -> int:
    """Количество постов в очереди на обработку (для дашборда/бейджа)."""
    db = get_db()
    if status:
        cur = await db.execute(
            "SELECT COUNT(*) AS c FROM posts WHERE needs_processing = 1 AND processing_status = ?",
            (status,),
        )
    else:
        # «Ждут обработки» = pending + awaiting_decision + processing
        cur = await db.execute(
            "SELECT COUNT(*) AS c FROM posts WHERE needs_processing = 1 "
            "AND processing_status IN ('pending', 'awaiting_decision', 'processing')"
        )
    row = await cur.fetchone()
    await cur.close()
    return int(row["c"]) if row else 0


async def list_stale_awaiting(minutes: int) -> list[dict[str, Any]]:
    """Посты processing_status='awaiting_decision' старше N минут.

    Scheduler-джоб автоответа: пользователь не ответил на вопрос «нужна
    обработка?» в ЛС — по умолчанию видео уходит как есть (выкл).
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT * FROM posts
        WHERE processing_status = 'awaiting_decision'
          AND created_at <= datetime('now', ?)
        """,
        (f"-{int(minutes)} minutes",),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [_row_to_post(r) for r in rows]


async def reset_stale_processing_on_startup() -> int:
    """Сброс зависших 'processing' → 'pending' при старте приложения.

    Контейнер мог быть перезапущен (авто-перезапуск/деплой) во время работы
    ffmpeg — процесс убит, но статус остался 'processing'. При старте
    возвращаем такие посты в 'pending', чтобы их можно было обработать заново.
    Возвращает количество сброшенных.
    """
    db = get_db()
    cur = await db.execute(
        "UPDATE posts SET processing_status = 'pending' WHERE processing_status = 'processing'"
    )
    await db.commit()
    changed = cur.rowcount
    await cur.close()
    if changed:
        log.info("Обработка видео: сброшено зависших 'processing' → 'pending': %d", changed)
    return changed


async def apply_queue_video_policy(post_id: int) -> bool:
    """Применяет правило очереди crop_video к посту (v0.4.69).

    Если очередь поста имеет crop_video=1 и пост — видео без обработки
    (needs_processing=0, was_processed=0) → помечаем needs_processing=1,
    processing_status='pending' (уйдёт в раздел «Обработка видео», отправка
    заблокирована до обработки). Возвращает True если флаг установлен.

    Центральная точка политики «с каналов — при создании правила (очереди)
    указывать, нужен ли кроп». Вызывается из assign_queue, quick_add,
    worker (после скачивания), media handler.
    """
    db = get_db()
    cur = await db.execute(
        """
        SELECT p.file_type, p.needs_processing, p.was_processed, q.crop_video
        FROM posts p LEFT JOIN queues q ON q.id = p.queue_id
        WHERE p.id = ?
        """,
        (post_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    if row is None:
        return False
    if not row["crop_video"]:
        return False
    if row["file_type"] != "video":
        return False
    if row["needs_processing"] or row["was_processed"]:
        return False
    await set_processing_flags(
        post_id, needs_processing=True, processing_status="pending"
    )
    log.info(
        "Обработка видео: пост #%s попал в очередь с crop_video=1 → needs_processing=1",
        post_id,
    )
    return True
