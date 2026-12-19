"""FastAPI router веб-интерфейса (ТЗ §7, Task 4 + Task 8-9).

HTML-страницы (Jinja2 + Bootstrap 5) — пути без префикса, корневые:
  GET /            — dashboard
  GET /queues      — список очередей + форма создания
  GET /queues/{id} — детали очереди с постами + форма редактирования
  GET /inbox       — входящие (queue_id IS NULL)
  GET /posts       — все посты: чекбоксы статусов, группировка, сортировка (v0.4.84)
  GET /routing     — правила маршрутизации + форма
  GET /channels    — список каналов + форма создания + inline-редактирование

POST-actions (возвращают redirect на referer):
  /web/posts/{id}/assign/{queue_id}      — назначить пост в очередь
  /web/posts/{id}/delete                 — удалить пост
  /web/posts/{id}/status                 — изменить статус (form: status)
  /web/posts/{id}/retry-download         — повторная загрузка поста (v0.4.83)
  /web/group/{mgid}/retry-download       — повторная загрузка альбома (v0.4.83)
  /web/inbox/bulk-assign                 — массово назначить выбранные посты/группы
                                           (form: targets[] = "post:<id>"|"<group>",
                                            queue_id; 0 → Входящие)
  /web/inbox/bulk-delete                 — массово удалить выбранные (form: targets[])
  /web/inbox/bulk-retry                  — массовая повторная загрузка (v0.4.83)
  /web/queues/create                     — создать очередь (Task 8)
  /web/queues/{id}/edit                   — обновить очередь (Task 8)
  /web/queues/{id}/toggle                — вкл/выкл очередь
  /web/queues/{id}/delete                — удалить очередь
  /web/routing/create                    — создать правило
  /web/routing/{id}/delete               — удалить правило
  /web/channels/create                   — создать канал (Task 8)
  /web/channels/{id}/edit                — обновить канал (Task 8)
  /web/channels/{id}/delete              — удалить канал (Task 8)
  /web/settings/save                     — сохранить настройки (v0.4.83: расширенный
                                           набор, страница /settings)

JSON endpoints файлового браузера (local_files):
  GET  /web/local_files/list             — список файлов/папок (+флаг sent)
  POST /web/local_files/add              — создать посты из файлов
  GET  /web/local_files/preview          — превью файла
  GET  /web/local_files/serve            — файл по абсолютному пути
  POST /web/local_files/mkdir            — создать подпапку в текущей директории
  POST /web/local_files/move_sent        — переместить отправленные в <root>/sent/
  GET/POST /web/local_files/roots[...]   — управление корневыми папками
  POST /web/local_files/roots/resolve    — переводчик путей: Windows-путь → контейнер
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.repositories import (
    channels as channels_repo,
)
from app.repositories import (
    posts as posts_repo,
)
from app.repositories import (
    queues as queues_repo,
)
from app.repositories import (
    routing as routing_repo,
)
from app.repositories import (
    task_queue as tq_repo,
)
from app.utils.source_groups import canonical_source_key
from app.web.deps import verify_web_user

log = logging.getLogger("web")

router = APIRouter(prefix="", tags=["web"])

_TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Статусы постов для UI (ТЗ §2.3.4)
# ---------------------------------------------------------------------------
POST_STATUSES = ("new", "downloading", "pending", "sent", "failed", "duplicate", "possible_duplicate")

# --- v0.4.84: фильтры-чекбоксы + группировка/сортировка на страницах списков ---

# Чекбоксы статусов: Посты/Очередь — все; Входящие — без «sent» (отправленных
# во Входящих не бывает, мёртвый чекбокс не показываем).
STATUS_CHECKBOXES_ALL = POST_STATUSES
STATUS_CHECKBOXES_NO_SENT = tuple(s for s in POST_STATUSES if s != "sent")

# Варианты группировки: «по очереди» имеет смысл только там, где посты из
# разных очередей (Посты/Архив); на странице очереди и во Входящих её нет.
GROUP_OPTIONS_FULL = (("queue", "по очереди"), ("source", "по источнику"), ("type", "по типу"))
GROUP_OPTIONS_NO_QUEUE = (("source", "по источнику"), ("type", "по типу"))

# Сортировка: «когда добавлен» / «когда отправлен». Во Входящих отправленных
# нет — только дата добавления.
SORT_OPTIONS_BOTH = (("created", "по дате добавления"), ("sent", "по дате отправки"))
SORT_OPTIONS_CREATED = (("created", "по дате добавления"),)


def _clean_statuses(values: list[str] | None) -> list[str]:
    """Валидация статусов из query-string (?status=a&status=b): мусор отбрасывается."""
    return [v for v in (values or []) if v in POST_STATUSES]


def _clean_group_filter(group_by: str, values: list[str] | None) -> list[str]:
    """Валидация выбранных групп из query-string (?grp=a&grp=b) — v0.4.85.

    Для source/type — ключи как есть (они приходят из БД через list_group_counts,
    мусор просто ничего не на_match'ит). Для queue — только целые числа и 'none'.
    """
    vals = [str(v).strip() for v in (values or []) if str(v).strip()]
    if group_by == "queue":
        out: list[str] = []
        for v in vals:
            if v == "none":
                out.append(v)
            else:
                try:
                    out.append(str(int(v)))
                except ValueError:
                    continue
        return out
    return vals


def _filters_qs(
    statuses: list[str],
    group: str,
    sort: str,
    sdir: str,
    default_sort: str,
    default_dir: str,
    group_filter: list[str] | None = None,
) -> str:
    """Query-string текущих фильтров (с финальным '&') для ссылок пагинации.

    Пагинация обязана сохранять выбранные чекбоксы/группировку/сортировку —
    иначе со 2-й страницы фильтр «слетает» и пользователь видит нефильтрованный
    хвост. Значения, равные дефолту страницы, не пишутся — URL остаётся чистым.
    Пустая строка = фильтров нет.
    v0.4.85: + выбранные группы (grp=...) — фильтр групп тоже живёт между страницами.
    """
    pairs: list[tuple[str, str]] = [("status", s) for s in statuses]
    if group:
        pairs.append(("group", group))
    for g in group_filter or []:
        pairs.append(("grp", g))
    if sort and sort != default_sort:
        pairs.append(("sort", sort))
    if sdir and sdir != default_dir:
        pairs.append(("dir", sdir))
    return urlencode(pairs) + "&" if pairs else ""


def _group_key_of(post: dict[str, Any], group_by: str) -> tuple[Any, ...]:
    """Ключ группы поста — тот же, по которому группирует SQL (_GROUP_EXPRS)."""
    if group_by == "queue":
        return ("queue", post.get("queue_id"))
    if group_by == "source":
        # v0.4.85: канонический ключ — тот же код, что в SQL-функции
        # source_group_key (один сайт = одна группа, репорт «xcom · x.com vs xcom»)
        return ("source", canonical_source_key(post.get("source_channel"), post.get("source_type")))
    if group_by == "type":
        return ("type", post.get("file_type"))
    return ("", None)


def _group_label_of(post: dict[str, Any], group_by: str, queues_by_id: dict[int, Any]) -> str:
    """Человекочитаемый заголовок секции группировки.

    v0.4.85: источник — каноническое имя («x.com», «gelbooru», «pikabu»,
    «@канал»): раньше заголовок был «тип · канал» и один сайт давал
    разные заголовки («xcom · x.com» / «xcom», «gelbooru.com · gelbooru.com»).
    """
    if group_by == "queue":
        q = queues_by_id.get(post.get("queue_id")) if post.get("queue_id") else None
        return q["name"] if q else "Входящие (без очереди)"
    if group_by == "source":
        return canonical_source_key(post.get("source_channel"), post.get("source_type"))
    if group_by == "type":
        return post.get("file_type") or "—"
    return ""


def _sections_flat(
    posts: list[dict[str, Any]], group_by: str, queues_by_id: dict[int, Any]
) -> list[dict[str, Any]]:
    """Нарезает плоский список постов на секции по group_by (заголовки в UI).

    Порядок по ключу группы уже задан SQL (ORDER BY <group_expr> ASC, …) —
    здесь только определяются границы секций. Без группировки — одна секция.
    """
    if not group_by:
        return [{"label": "", "posts": posts}]
    sections: list[dict[str, Any]] = []
    cur_key: tuple[Any, ...] | None = None
    for p in posts:
        key = _group_key_of(p, group_by)
        if key != cur_key:
            cur_key = key
            sections.append({"label": _group_label_of(p, group_by, queues_by_id), "posts": []})
        sections[-1]["posts"].append(p)
    return sections


def _sections_groups(
    groups: list[dict[str, Any]], group_by: str, queues_by_id: dict[int, Any]
) -> list[dict[str, Any]]:
    """То же для «Входящих» — секции из ГРУПП (альбомов), ключ — по первому посту.

    v0.4.85: порядок «Входящих» задаётся SQL по ЯКОРЯМ (свежесть), а не по
    ключу группы — при нарезке «по смене ключа» один источник давал НЕСМЕЖНЫЕ
    секции-дубли («они даже не группируются вместе»). Теперь группы сначала
    раскладываются по ключам (внутри секции — прежний порядок якорей),
    секции выводятся отсортированными по ключу — как на остальных страницах.
    """
    if not group_by:
        return [{"label": "", "groups": groups}]
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}
    for g in groups:
        key = _group_key_of(g["first"], group_by)
        if key not in buckets:
            buckets[key] = {
                "label": _group_label_of(g["first"], group_by, queues_by_id),
                "groups": [],
            }
        buckets[key]["groups"].append(g)
    return [buckets[k] for k in sorted(buckets, key=lambda k: tuple(str(x) for x in k))]


async def _group_filter_items(
    group_by: str,
    current: list[str],
    queues_by_id: dict[int, Any],
    *,
    queue_id: int | None = None,
    inbox_only: bool = False,
    sent_default: bool = False,
    statuses: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Пункты фильтра групп (v0.4.85): [{value, label, count, checked}].

    Репорт: «нужно внедрить выпадающий список/окно с фильтром при группировке,
    к примеру группировка по источнику, но выбрать только конкретные
    источники (каналы)». Показываем все группы области страницы с счётчиками;
    отмеченные — показываются. Сортировка: по убыванию счётчика (самые частые
    сверху), queue-группы — по имени.
    """
    counts = await posts_repo.list_group_counts(
        group_by, queue_id=queue_id, inbox_only=inbox_only,
        statuses=statuses, sent_default=sent_default,
    )
    items: list[dict[str, Any]] = []
    for key, count in counts:
        if group_by == "queue":
            if key == "none":
                label = "Входящие (без очереди)"
            else:
                try:
                    q = queues_by_id.get(int(key))
                    label = q["name"] if q else f"Очередь #{key}"
                except ValueError:
                    label = f"Очередь #{key}"
        else:
            label = key
        items.append({"value": key, "label": label, "count": count, "checked": key in current})
    if group_by == "queue":
        items.sort(key=lambda it: it["label"].lower())
    else:
        items.sort(key=lambda it: (-it["count"], it["label"].lower()))
    return items


def _redirect_back(request: Request) -> RedirectResponse:
    """После POST — возврат на referer (или на главную)."""
    back = request.headers.get("referer", "/")
    return RedirectResponse(url=back, status_code=303)


def _redirect_back_msg(request: Request, msg: str) -> RedirectResponse:
    """Возврат на referer с флеш-сообщением (?msg=…) — страница покажет алерт.

    v0.4.83: для кнопок «повторить загрузку» — пользователь должен видеть
    результат (поставлено в очередь / уже в очереди / пропущено).
    Корректно добавляет параметр к существующему query-string'у referer'а
    (например, ?page=3 сохраняется).
    """
    back = request.headers.get("referer", "/")
    if not back:
        back = "/"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(url=f"{back}{sep}msg={_qs(msg)}", status_code=303)


def _checkbox(value: str | None) -> bool:
    """HTML checkbox отправляет 'on' если отмечен, и отсутствует если нет.

    FastAPI Form(default=None) получит None при отсутствии поля.
    """
    return value is not None and value.lower() not in ("", "off", "false", "0")


def _qs(text: str) -> str:
    """URL-кодирует текст для query-параметра (флеш-сообщения gelbooru-страницы)."""
    from urllib.parse import quote

    return quote(str(text))


def _int_or_none(raw: str | None) -> int | None:
    """int из строки формы или None (v0.4.80 — фильтр подписки в редиректах)."""
    try:
        v = int(str(raw or "").strip())
    except (ValueError, TypeError):
        return None
    return v if v > 0 else None


async def _reload_scheduler_safe() -> None:
    """Перерегистрирует job'ы scheduler'а после изменения очередей.

    Без этого новые очереди, созданные через веб-интерфейс, не получают
    APScheduler job → посты в них никогда не отправляются (scheduler просто
    не знает об очереди). Бот вызывает reload_scheduler в /add_queue,
    но веб-роуты раньше этого не делали.
    """
    try:
        from app.scheduler import reload_scheduler
        n = await reload_scheduler()
        log.info("web: scheduler перерегистрирован (%d очередей)", n)
    except Exception as e:  # noqa: BLE001  # noqa: BLE001
        log.warning("web: reload_scheduler не удался: %s", e)


# ---------------------------------------------------------------------------
# HTML страницы
# ---------------------------------------------------------------------------


@router.get("/")
async def page_dashboard(request: Request, _user: str = Depends(verify_web_user)) -> Any:
    """Dashboard: статистика постов, очереди, worker, последние входящие."""
    counts = {s: await posts_repo.count_by_status(s) for s in POST_STATUSES}
    total_posts = await posts_repo.total_count()

    queues_raw = await queues_repo.list_queues(active_only=False)
    queues = []
    for q in queues_raw:
        pending = await queues_repo.count_pending(q["id"])
        queues.append({**q, "pending_count": pending})

    inbox = await posts_repo.list_inbox(limit=5)
    for p in inbox:
        p["preview"] = _preview_entry(p)

    # Worker stats (как в /health/worker)
    worker_stats = {
        "queued": await tq_repo.count_by_status("queued"),
        "in_progress": await tq_repo.count_by_status("in_progress"),
        "done": await tq_repo.count_by_status("done"),
        "error": await tq_repo.count_by_status("error"),
    }
    worker_running = False
    try:
        from app.worker import get_worker

        worker_running = get_worker().running
    except Exception:  # noqa: BLE001  # noqa: BLE001 — в тестах worker может быть не создан
        pass

    ctx = {
        "request": request,
        "active_page": "dashboard",
        "total_posts": total_posts,
        "counts": counts,
        "queues": queues,
        "inbox": inbox,
        "worker_stats": worker_stats,
        "worker_running": worker_running,
        # v0.4.83: настройки переехали на отдельную вкладку «Настройки» (/settings)
    }
    return templates.TemplateResponse(request, "pages/dashboard.html", ctx)


@router.get("/queues")
async def page_queues(request: Request, _user: str = Depends(verify_web_user)) -> Any:
    """Список всех очередей + форма создания."""
    queues_raw = await queues_repo.list_queues(active_only=False)
    queues = []
    for q in queues_raw:
        pending = await queues_repo.count_pending(q["id"])
        queues.append({**q, "pending_count": pending})
    channels = await channels_repo.list_channels(active_only=False)
    ctx = {
        "request": request,
        "active_page": "queues",
        "queues": queues,
        "channels": channels,
    }
    return templates.TemplateResponse(request, "pages/queues.html", ctx)


@router.get("/queues/{queue_id}")
async def page_queue_detail(
    queue_id: int,
    request: Request,
    page: int = 1,
    status: list[str] | None = Query(default=None),
    group: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    sort_dir: str = Query(default="desc", alias="dir"),
    grp: list[str] | None = Query(default=None),
    _user: str = Depends(verify_web_user),
) -> Any:
    """Детали одной очереди + её посты с пагинацией (v0.4.83) + фильтры v0.4.84.

    Раньше лимит 100 постов без пагинации — при большом числе постов хвост
    очереди был недоступен. Теперь по 50 на страницу + пагинатор.
    v0.4.84: чекбоксы статусов (несколько сразу), группировка по источнику/
    типу, сортировка «когда добавлен/отправлен» в обе стороны.
    v0.4.85: фильтр групп (grp=...) — при активной группировке можно выбрать
    только конкретные источники/типы.
    """
    q = await queues_repo.get_queue(queue_id)
    if q is None:
        raise HTTPException(status_code=404, detail=f"Очередь #{queue_id} не найдена")
    statuses = _clean_statuses(status)
    group = group if group in dict(GROUP_OPTIONS_NO_QUEUE) else ""
    sort = sort if sort in dict(SORT_OPTIONS_BOTH) else "created"
    sdir = sort_dir if sort_dir in ("asc", "desc") else "desc"
    group_filter = _clean_group_filter(group, grp) if group else []

    PAGE_SIZE = 50
    total = await posts_repo.count_queue_posts(
        queue_id, statuses=statuses, group_by=group or None, group_filter=group_filter or None
    )
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = max(1, min(page, pages))
    posts = await posts_repo.list_queue_posts(
        queue_id,
        statuses=statuses,
        group_by=group or None,
        group_filter=group_filter or None,
        sort_by=sort,
        sort_dir=sdir,
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
    )
    await _attach_duplicate_refs(posts)  # ссылки «похож на #N» для дубликатов
    # v0.4.83: флаг «можно перекачать» для кнопки ⟳ (нет файла + HTTP-ссылка)
    for p in posts:
        p["retryable"] = _is_retryable(p)
        # v0.4.85: флаг «можно повторить отправку» — failed-пост с медиа
        p["send_retryable"] = _is_send_retryable(p)
    # v0.4.79: hover-превью постов — как во Входящих/Архиве/Постах
    # (data-preview → панель с миниатюрой при наведении на # / Тип / Источник).
    for p in posts:
        p["preview"] = _preview_entry(p)
    sections = _sections_flat(posts, group, {})
    group_filter_items = (
        await _group_filter_items(
            group, group_filter, {}, queue_id=queue_id, statuses=statuses or None
        )
        if group
        else []
    )
    pending = await queues_repo.count_pending(queue_id)
    channels = await channels_repo.list_channels(active_only=False)
    ctx = {
        "request": request,
        "active_page": "queues",
        "queue": q,
        "posts": posts,
        "sections": sections,
        "statuses_check": STATUS_CHECKBOXES_ALL,
        "current_statuses": statuses,
        "group_options": GROUP_OPTIONS_NO_QUEUE,
        "current_group": group,
        "group_filter_items": group_filter_items,
        "sort_options": SORT_OPTIONS_BOTH,
        "current_sort": sort,
        "current_dir": sdir,
        "filters_qs": _filters_qs(
            statuses, group, sort, sdir, "created", "desc", group_filter
        ),
        "pending_count": pending,
        "channels": channels,
        "total": total,
        "page": page,
        "pages": pages,
        "page_size": PAGE_SIZE,
        "msg": request.query_params.get("msg", ""),
    }
    return templates.TemplateResponse(request, "pages/queue_detail.html", ctx)


# --- Превью для «Входящих»/«Постов»/«Архива»/«Дашборда» (hover-миниатюры) ---

_VIDEO_FILE_TYPES = {"video", "animation", "gif"}
_VIDEO_URL_RE = re.compile(r"\.(mp4|webm|mkv|mov|m3u8)(\?|#|$)", re.IGNORECASE)
# Прямая ссылка на медиа (для redirect-превью ещё не скачанных/удалённых постов)
_MEDIA_URL_RE = re.compile(r"\.(jpe?g|png|webp|bmp|gif|avif|mp4|webm|mkv|mov|m4v)(\?|#|$)", re.IGNORECASE)


def _preview_entry(post: dict[str, Any]) -> dict[str, Any] | None:
    """Данные для hover-превью поста (Входящие/Посты/Архив/Дашборд).

    Всегда отдаём URL выделенного эндпоинта /web/posts/{id}/preview — он сам
    решает: файл на диске (data/downloads ИЛИ media — раньше пути в
    data/downloads давали 403 через local_files/serve, т.к. папка не входит в
    разрешённые корни веб-браузера файлов) → FileResponse; файла нет
    (удалён после отправки / ещё не скачан), но source_url — прямая ссылка
    на медиа (gelbooru/pikabu) → redirect на источник.

    Если у поста нет ни файла, ни прямой ссылки (твит с HTML-permalink) —
    запись не создаём: панель превью не будет показывать сломанные ⚠.
    """
    pid = post.get("id")
    if not pid:
        return None
    file_type = (post.get("file_type") or "photo").lower()
    if post.get("file_path"):
        return {"url": f"/web/posts/{pid}/preview", "video": file_type in _VIDEO_FILE_TYPES}
    src = (post.get("source_url") or "").strip()
    if src.startswith("http") and _MEDIA_URL_RE.search(src):
        return {"url": f"/web/posts/{pid}/preview", "video": bool(_VIDEO_URL_RE.search(src))}
    return None


def _is_retryable(post: dict[str, Any]) -> bool:
    """Пост можно перекачать: файла нет на диске, но есть HTTP source_url (v0.4.83)."""
    return (
        not post.get("file_path")
        and bool((post.get("source_url") or "").strip().startswith("http"))
    )


def _is_send_retryable(post: dict[str, Any]) -> bool:
    """Пост можно повторно ОТПРАВИТЬ (v0.4.85).

    Репорт: «во вкладке Посты не у всех постов с ошибкой есть кнопка повтора
    (в основном у старых постов с ошибкой "Telegram server says - Bad Request:
    file of size"), почему? Ссылки живые». Эти посты падали при ОТПРАВКЕ
    (файл уже скачан на диск) — перекачивать нечего, кнопки ⟳ не было по
    условию _is_retryable. Кнопка «повторить отправку» идёт в существующий
    POST /web/posts/{id}/send_now (send_post_now умеет failed-посты).
    Пригоден пост: failed + есть что отправить (файл на диске ИЛИ tg_file_id)
    + назначен в очередь (send_post_now отклоняет Входящие).
    """
    if post.get("status") != "failed":
        return False
    if not (post.get("file_path") or post.get("tg_file_id")):
        return False
    return bool(post.get("queue_id"))


def _duplicate_ref_url(ref: dict[str, Any]) -> str:
    """Ссылка на «оригинал» визуального дубликата (фидбек: «дубликат чего?»).

    Ведёт на строку поста-оригинала с якорем #post-{id} на подходящей странице:
    отправлен → «Архив», в очереди → страница очереди, иначе → «Входящие».
    """
    if ref.get("status") == "sent":
        return f"/sent#post-{ref['id']}"
    if ref.get("queue_id"):
        return f"/queues/{ref['queue_id']}#post-{ref['id']}"
    return f"/inbox#post-{ref['id']}"


async def _attach_duplicate_refs(posts: list[dict[str, Any]]) -> None:
    """Добавляет к постам duplicate_of/duplicate_of_url (пакетно, один SQL).

    duplicate_of — пост-оригинал (или None, если он уже удалён из базы);
    duplicate_of_url — якорная ссылка на него. Мутирует список на месте.
    """
    ref_ids = sorted({p["duplicate_of_id"] for p in posts if p.get("duplicate_of_id")})
    if not ref_ids:
        return
    originals = await posts_repo.get_posts_by_ids(ref_ids)
    for p in posts:
        ref_id = p.get("duplicate_of_id")
        if not ref_id:
            continue
        ref = originals.get(ref_id)
        p["duplicate_of"] = ref
        if ref:
            p["duplicate_of_url"] = _duplicate_ref_url(ref)


@router.get("/web/posts/{post_id}/preview")
async def web_post_preview(
    post_id: int,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Медиа-превью поста по id (для hover-миниатюр во всех таблицах).

    Приоритет:
      1. file_path из БД (любой путь внутри контейнера — путь приходит из БД,
         а не от пользователя, поэтому проверка allowed roots не нужна;
         local_files/serve ограничен корнями файлового браузера и давал
         403 для /app/data/downloads — из-за этого миниатюры gelbooru/
         pikabu/twitter-видео не работали).
      2. source_url — прямая ссылка на медиа (пост ещё не скачан или файл
         удалён после отправки) → redirect на источник.
      3. Иначе 404 — панель превью не покажет медиа.
    """
    p = await posts_repo.get_post(post_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Пост не найден")

    file_path = p.get("file_path")
    if file_path:
        try:
            path = Path(str(file_path))
        except (OSError, ValueError):
            path = None
        if path is not None and path.is_file():
            return FileResponse(str(path))

    src = (p.get("source_url") or "").strip()
    if src.startswith("http") and _MEDIA_URL_RE.search(src):
        return RedirectResponse(url=src, status_code=302)

    raise HTTPException(status_code=404, detail="Медиа для превью недоступно (файл удалён и source_url не прямая ссылка)")


@router.get("/inbox")
async def page_inbox(
    request: Request,
    page: int = 1,
    status: list[str] | None = Query(default=None),
    group: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    sort_dir: str = Query(default="desc", alias="dir"),
    grp: list[str] | None = Query(default=None),
    _user: str = Depends(verify_web_user),
) -> Any:
    """Входящие посты (queue_id IS NULL) с пагинацией (v0.4.83) + фильтры v0.4.84.

    Посты с одинаковым media_group_id группируются в одну строку с указанием
    количества картинок (например «4 фото»). При назначении такой группы
    в очередь — назначаются ВСЕ посты группы одновременно.
    Для каждой строки формируется data-preview (до 4 медиа) — hover-миниатюра.

    Пагинация по ГРУППАМ (альбом не разрывается между страницами).
    v0.4.84: чекбоксы статусов (без «sent» — отправленных во Входящих нет),
    группировка по источнику/типу, направление сортировки (сверху свежие
    или старые). «По очереди» группировать нечего — все без очереди.
    v0.4.85: фильтр групп (grp=...) при активной группировке.
    """
    statuses = [s for s in _clean_statuses(status) if s != "sent"]
    group = group if group in dict(GROUP_OPTIONS_NO_QUEUE) else ""
    sort = "created"
    sdir = sort_dir if sort_dir in ("asc", "desc") else "desc"
    group_filter = _clean_group_filter(group, grp) if group else []

    PAGE_SIZE = 50
    groups, total = await posts_repo.list_inbox_grouped(
        statuses=statuses or None,
        group_by=group or None,
        group_filter=group_filter or None,
        sort_dir=sdir,
        limit=PAGE_SIZE,
        offset=(max(1, page) - 1) * PAGE_SIZE,
    )
    pages = max(1, math.ceil(total / PAGE_SIZE))
    clamped = max(1, min(page, pages))
    if clamped != page:
        # страница клампилась (например, ?page=99) — перечитываем данные
        groups, _ = await posts_repo.list_inbox_grouped(
            statuses=statuses or None,
            group_by=group or None,
            group_filter=group_filter or None,
            sort_dir=sdir,
            limit=PAGE_SIZE,
            offset=(clamped - 1) * PAGE_SIZE,
        )
    page = clamped
    queues = await queues_repo.list_queues(active_only=False)
    queues_by_id = {q["id"]: q for q in queues}
    # Фидбек «дубликат чего?»: ссылка на пост-оригинал для возможных дубликатов.
    await _attach_duplicate_refs([g["first"] for g in groups])
    for g in groups:
        # v0.4.83: кнопка ⟳ «повторить загрузку» — если хоть один пост группы
        # можно перекачать (нет файла + HTTP-ссылка)
        g["retryable"] = any(_is_retryable(p) for p in g["posts"])
        previews: list[dict[str, Any]] = []
        for p in g["posts"]:
            entry = _preview_entry(p)
            if entry:
                previews.append(entry)
            if len(previews) >= 4:
                break
        g["previews"] = previews
    sections = _sections_groups(groups, group, queues_by_id)
    group_filter_items = (
        await _group_filter_items(
            group, group_filter, queues_by_id, inbox_only=True, statuses=statuses or None
        )
        if group
        else []
    )
    ctx = {
        "request": request,
        "active_page": "inbox",
        "groups": groups,
        "sections": sections,
        "queues": queues,
        "statuses_check": STATUS_CHECKBOXES_NO_SENT,
        "current_statuses": statuses,
        "group_options": GROUP_OPTIONS_NO_QUEUE,
        "current_group": group,
        "group_filter_items": group_filter_items,
        "sort_options": SORT_OPTIONS_CREATED,
        "current_sort": sort,
        "current_dir": sdir,
        "filters_qs": _filters_qs(
            statuses, group, sort, sdir, "created", "desc", group_filter
        ),
        "total": total,
        "page": page,
        "pages": pages,
        "page_size": PAGE_SIZE,
        "msg": request.query_params.get("msg", ""),
    }
    return templates.TemplateResponse(request, "pages/inbox.html", ctx)


@router.get("/sent")
async def page_sent(
    request: Request,
    page: int = 1,
    status: list[str] | None = Query(default=None),
    group: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    sort_dir: str = Query(default="desc", alias="dir"),
    grp: list[str] | None = Query(default=None),
    _user: str = Depends(verify_web_user),
) -> Any:
    """Архив отправленных постов с пагинацией + фильтры v0.4.84.

    По умолчанию — только status='sent' (журнал публикаций: что и когда
    ушло в канал). v0.4.84: чекбоксами можно ДОБАВИТЬ другие статусы
    (дубликаты/ошибки/…) — «что опубликовано и что отброшено» на одной
    странице; группировка по очереди/источнику/типу, сортировка по дате
    отправки/добавления. Пустой выбор статусов = стандартный Архив.
    v0.4.85: фильтр групп (grp=...) при активной группировке.

    При удалении очереди sent посты удаляются (remove_queue), а не засоряют Inbox.
    """
    statuses = _clean_statuses(status) or ["sent"]
    group = group if group in dict(GROUP_OPTIONS_FULL) else ""
    sort = sort if sort in dict(SORT_OPTIONS_BOTH) else "sent"
    sdir = sort_dir if sort_dir in ("asc", "desc") else "desc"
    group_filter = _clean_group_filter(group, grp) if group else []

    PAGE_SIZE = 50
    total = await posts_repo.count_sent(
        statuses=statuses, group_by=group or None, group_filter=group_filter or None
    )
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = max(1, min(page, pages))

    sent_posts = await posts_repo.list_sent(
        statuses=statuses,
        group_by=group or None,
        group_filter=group_filter or None,
        sort_by=sort,
        sort_dir=sdir,
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
    )
    queues = await queues_repo.list_queues(active_only=False)
    queues_by_id = {q["id"]: q for q in queues}
    for p in sent_posts:
        p["queue_obj"] = queues_by_id.get(p["queue_id"]) if p["queue_id"] else None
        p["preview"] = _preview_entry(p)
    sections = _sections_flat(sent_posts, group, queues_by_id)
    group_filter_items = (
        await _group_filter_items(
            group, group_filter, queues_by_id,
            sent_default=True, statuses=statuses,
        )
        if group
        else []
    )
    ctx = {
        "request": request,
        "active_page": "sent",
        "posts": sent_posts,
        "sections": sections,
        "statuses_check": STATUS_CHECKBOXES_ALL,
        "current_statuses": statuses,
        "group_options": GROUP_OPTIONS_FULL,
        "current_group": group,
        "group_filter_items": group_filter_items,
        "sort_options": SORT_OPTIONS_BOTH,
        "current_sort": sort,
        "current_dir": sdir,
        "filters_qs": _filters_qs(
            statuses, group, sort, sdir, "sent", "desc", group_filter
        ),
        "total": total,
        "page": page,
        "pages": pages,
        "page_size": PAGE_SIZE,
    }
    return templates.TemplateResponse(request, "pages/sent.html", ctx)


@router.get("/posts")
async def page_posts(
    request: Request,
    status: list[str] | None = Query(default=None),
    group: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    sort_dir: str = Query(default="desc", alias="dir"),
    page: int = 1,
    grp: list[str] | None = Query(default=None),
    _user: str = Depends(verify_web_user),
) -> Any:
    """Все посты с фильтром-чекбоксами по статусам + пагинацией (v0.4.84).

    Заменяет прежний обход list_queue_posts по всем очередям (лимит 500 на
    очередь + срез [:200]): один запрос list_all с пагинацией — видны ВСЕ посты.
    v0.4.84: несколько статусов сразу (раньше — выпадающий список с одним),
    группировка по очереди/источнику/типу (секции с заголовками), сортировка
    «когда добавлен/отправлен» в обе стороны (неотправленные — в конце).
    Старые ссылки ?status=new продолжают работать (одиночное значение).
    v0.4.85: фильтр групп (grp=...) при активной группировке + кнопка
    «повторить отправку» для failed-постов с медиа (send_retryable).
    """
    statuses = _clean_statuses(status)
    group = group if group in dict(GROUP_OPTIONS_FULL) else ""
    sort = sort if sort in dict(SORT_OPTIONS_BOTH) else "created"
    sdir = sort_dir if sort_dir in ("asc", "desc") else "desc"
    group_filter = _clean_group_filter(group, grp) if group else []

    PAGE_SIZE = 50
    total = await posts_repo.count_all(
        statuses=statuses, group_by=group or None, group_filter=group_filter or None
    )
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = max(1, min(page, pages))

    queues = await queues_repo.list_queues(active_only=False)
    queues_by_id = {q["id"]: q for q in queues}

    posts = await posts_repo.list_all(
        statuses=statuses,
        group_by=group or None,
        group_filter=group_filter or None,
        sort_by=sort,
        sort_dir=sdir,
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
    )
    # Фидбек «дубликат чего?» + причина ошибки — те же ссылки, что во Входящих.
    await _attach_duplicate_refs(posts)
    for p in posts:
        p["queue_obj"] = queues_by_id.get(p["queue_id"]) if p["queue_id"] else None
        p["preview"] = _preview_entry(p)
        p["retryable"] = _is_retryable(p)  # v0.4.83: кнопка ⟳ перекачки
        # v0.4.85: кнопка «повторить отправку» (ошибки ОТПРАВКИ — файл на диске)
        p["send_retryable"] = _is_send_retryable(p)
    sections = _sections_flat(posts, group, queues_by_id)
    group_filter_items = (
        await _group_filter_items(
            group, group_filter, queues_by_id, statuses=statuses or None
        )
        if group
        else []
    )

    ctx = {
        "request": request,
        "active_page": "posts",
        "posts": posts,
        "sections": sections,
        "statuses_check": STATUS_CHECKBOXES_ALL,
        "current_statuses": statuses,
        "group_options": GROUP_OPTIONS_FULL,
        "current_group": group,
        "group_filter_items": group_filter_items,
        "sort_options": SORT_OPTIONS_BOTH,
        "current_sort": sort,
        "current_dir": sdir,
        "filters_qs": _filters_qs(
            statuses, group, sort, sdir, "created", "desc", group_filter
        ),
        "total": total,
        "page": page,
        "pages": pages,
        "page_size": PAGE_SIZE,
    }
    return templates.TemplateResponse(request, "pages/posts.html", ctx)


@router.get("/routing")
async def page_routing(request: Request, _user: str = Depends(verify_web_user)) -> Any:
    """Правила маршрутизации + форма создания."""
    rules = await routing_repo.list_rules(active_only=False)
    queues = await queues_repo.list_queues(active_only=False)
    queues_by_id = {q["id"]: q for q in queues}
    for r in rules:
        r["target_queue_obj"] = queues_by_id.get(r["target_queue_id"])
    ctx = {
        "request": request,
        "active_page": "routing",
        "rules": rules,
        "queues": queues,
        "source_types": [
            ("any", "Любой"),
            ("gelbooru", "Gelbooru"),
            ("danbooru", "Danbooru"),
            ("pixiv", "Pixiv"),
            ("pikabu", "Pikabu"),
            ("xcom", "X.com"),
            ("telegram_channel", "Telegram-канал"),
        ],
    }
    return templates.TemplateResponse(request, "pages/routing.html", ctx)


@router.get("/channels")
async def page_channels(request: Request, _user: str = Depends(verify_web_user)) -> Any:
    """Список каналов."""
    channels = await channels_repo.list_channels(active_only=False)
    ctx = {
        "request": request,
        "active_page": "channels",
        "channels": channels,
    }
    return templates.TemplateResponse(request, "pages/channels.html", ctx)


@router.get("/local_files")
async def page_local_files(request: Request, _user: str = Depends(verify_web_user)) -> Any:
    """Браузер локальных файлов — просмотр медиа, добавление в очереди."""
    queues = await queues_repo.list_queues(active_only=False)
    ctx = {
        "request": request,
        "active_page": "local_files",
        "queues": queues,
    }
    return templates.TemplateResponse(request, "pages/local_files.html", ctx)


# --- JSON endpoints для AJAX из local_files страницы ---


async def _get_allowed_roots() -> list[Path]:
    """Список корневых директорий, доступных для просмотра.

    Источники корней (в порядке приоритета):
    1. settings.media_dir (основная папка)
    2. settings.extra_media_dirs (через запятую в .env)
    3. app_settings: ключ 'web_local_roots' (динамически через веб-интерфейс)
    """
    from app.config.settings import settings
    from app.repositories import app_settings as app_settings_repo

    roots: list[Path] = []
    # 1. Основная media_dir
    roots.append(Path(settings.media_dir).resolve())
    # 2. EXTRA_MEDIA_DIRS из .env
    extra = getattr(settings, "extra_media_dirs", "") or ""
    if extra:
        for part in extra.split(","):
            part = part.strip()
            if part:
                roots.append(Path(part).resolve())
    # 3. Динамические пути из БД (app_settings)
    try:
        dynamic = await app_settings_repo.get("web_local_roots") or ""
        if dynamic:
            for part in dynamic.split("\n"):
                part = part.strip()
                if part:
                    roots.append(Path(part).resolve())
    except Exception:  # noqa: BLE001  # noqa: BLE001 — БД может быть недоступна при инициализации
        pass
    return list(dict.fromkeys(roots))  # dedup preserving order


def _safe_join(base: Path, subpath: str) -> Path | None:
    """Безопасно объединяет base с subpath, предотвращая path traversal."""
    base_resolved = base if base.is_absolute() else base.resolve()
    if not subpath:
        return base_resolved
    parts = [p for p in subpath.replace("\\", "/").split("/") if p and p != ".."]
    result = base_resolved.joinpath(*parts) if parts else base_resolved
    resolved = result.resolve()
    try:
        resolved.relative_to(base_resolved)
    except ValueError:
        return None
    return resolved


# C2 (security): системные/чувствительные директории, которые нельзя добавлять
# как корни файлового браузера (иначе любой авторизованный пользователь получал
# бы чтение /etc/passwd, ключей Docker, логов и т.п.). Проверка по resolved-пути.
#
# _SENSITIVE_EXACT — блокируем точное совпадение (корень диска/системы целиком):
# пользователь должен указать конкретную подпапку с медиафайлами.
_SENSITIVE_EXACT: set[str] = {
    "/", "/app",
    # Корни Windows-дисков целиком (C:\, D:\ ...) внутри контейнера —
    # пользователь должен указать конкретную папку с медиа, а не весь диск.
    "/mnt/c", "/mnt/d", "/mnt/e", "/mnt/f",
    "/host_mnt/c", "/host_mnt/d",
    # Корневые точки монтирования
    "/mnt", "/media", "/host_mnt", "/volumes",
}

# _SENSITIVE_PREFIX — блокируем ЛЮБОЙ подпуть (любая глубина): системные директории
_SENSITIVE_PREFIX: tuple[str, ...] = (
    "/etc", "/proc", "/sys", "/dev", "/boot", "/usr", "/lib", "/lib64",
    "/bin", "/sbin", "/run", "/var", "/root", "/home",
    # Docker / секреты
    "/run/secrets", "/.dockerenv",
)


def _is_sensitive_root(resolved_path: str) -> bool:
    """True если resolved_path — системная/чувствительная директория.

    - Точное совпадение с корнем диска/системы (/mnt/c, /, /app, …) → sensitive.
    - Любой подпуть системной директории (/etc/passwd, /var/lib/docker, …) → sensitive.
    - Конкретная папка пользователя (/mnt/c/Users/me/media) → НЕ sensitive (разрешено).
    """
    if not resolved_path:
        return False
    p = resolved_path.rstrip("/") or "/"
    if p in _SENSITIVE_EXACT:
        return True
    for prefix in _SENSITIVE_PREFIX:
        s = prefix.rstrip("/") or "/"
        if p == s or p.startswith(s + "/"):
            return True
    return False


_MEDIA_EXTS_WEB = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif",
                   ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v"}

# Фоновые задачи архивации (держим ссылки, чтобы GC не убил task до завершения)
_bg_tasks: set[asyncio.Task] = set()


async def _archive_local_posts(post_ids: list[int], media_group_id: str | None) -> None:
    """Архивирует только что созданные посты из локальных файлов в служебный канал.

    v0.4.72: через ingest_archive — видео «нужна обработка» (чекбокс на диске
    включен по умолчанию) НЕ архивируется оригиналом: в архив уйдёт обработанная
    версия после обработки (или оригинал, если пользователь выберет «без обработки»).
    Одиночные — archive_post сразу, альбом — debounce-таймер.
    """
    from app.services.archive import ingest_archive, schedule_album_archive

    try:
        if media_group_id:
            await schedule_album_archive(media_group_id)
            return
        for pid in post_ids:
            await ingest_archive(pid)
    except Exception as e:  # noqa: BLE001 — архивация не критична, не роняем пост
        log.warning("web: архивация локальных постов %s не удалась: %s", post_ids, e)


def _guess_ft(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext in (".gif", ".gifv"):
        return "gif"
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif"):
        return "photo"
    if ext in (".mp4", ".webm", ".mov", ".avi", ".mkv", ".m4v"):
        return "video"
    return "document"


@router.get("/web/local_files/list")
async def web_local_files_list(
    request: Request,
    path: str = "",
    root: str = "",
    sort: str = "name",
    page: int = 1,
    per_page: int = 60,
    hide_sent: str = "1",
    _user: str = Depends(verify_web_user),
) -> dict[str, Any]:
    """JSON: список файлов и поддиректорий (v0.4.74: ПАГИНАЦИЯ).

    Параметры:
      path — относительный путь внутри корня
      root — индекс корня (0 = media_dir, 1+ = extra)
      sort — сортировка: name (по умолч.), size, type, modified
      page — номер страницы (1-based)
      per_page — файлов на странице (12..120, по умолч. 60)
      hide_sent — "1" (по умолч.) не отдавать файлы, уже добавленные в систему:
        скрываются не только отправленные (status='sent', как раньше), но и
        находящиеся в очередях/входящих (v0.4.79: файлы «в очереди» больше не
        показываются повторно — раньше их можно было добавить ещё раз и
        получить дубликат поста)

    ПАГИНАЦИЯ (фидбек: папка с сотнями видео вешала вкладку — рендерер
    Chrome умирал с RESULT_CODE_HUNG, сотни <video preload=metadata> грузили
    метаданные одновременно). Теперь:
      - фильтр «скрыть добавленные» выполняется НА СЕРВЕРЕ (страницы
        стабильны, тумблер перезапрашивает список);
      - файлы нарезаются по страницам, клиенту приходит только текущая;
      - sent_files — относительные пути ВСЕХ отправленных файлов папки
        (кнопка «В sent/» не зависит от фильтра/страницы), sent_count — их число;
        queued_count — сколько файлов папки ждут в очередях/входящих (для
        подписи «скрыто: N»); кнопка «В sent/» по-прежнему двигает ТОЛЬКО
        реально отправленные файлы (status='sent');
      - total/total_pages — для кнопок пагинации.
    Папки не пагинируются (их обычно немного) — отдаются целиком.
    """
    roots = await _get_allowed_roots()
    if not roots:
        raise HTTPException(status_code=500, detail="Корневые директории не настроены")

    try:
        root_idx = int(root) if root else 0
    except ValueError:
        root_idx = 0
    if root_idx < 0 or root_idx >= len(roots):
        raise HTTPException(status_code=400, detail=f"Неверный индекс корня: {root}")

    base = roots[root_idx]
    target = _safe_join(base, path)
    if target is None:
        raise HTTPException(status_code=400, detail="Недопустимый путь")

    if not target.is_dir():
        raise HTTPException(status_code=404, detail=f"Директория не найдена: {path}")

    # Пути файлов отправленных постов — для пометки "sent" в браузере
    # (и гейт для «В sent/»: двигаем только реально отправленные файлы).
    sent_paths: set[str] = set()
    try:
        sent_paths = {str(Path(p).resolve()) for p in await posts_repo.get_sent_file_paths()}
    except Exception:  # noqa: BLE001 — БД недоступна: браузер должен работать без пометок
        log.warning("web: не удалось получить sent-пути для local_files list", exc_info=True)

    # v0.4.79: пути файлов постов, которые ещё не отправлены (очереди/входящие/
    # обработка/failed/дубликаты) — такие файлы тоже «заняты» системой:
    # помечаем и скрываем, чтобы их нельзя было добавить повторно.
    queued_paths: set[str] = set()
    try:
        queued_paths = {str(Path(p).resolve()) for p in await posts_repo.get_queued_file_paths()}
    except Exception:  # noqa: BLE001 — БД недоступна: браузер должен работать без пометок
        log.warning("web: не удалось получить queued-пути для local_files list", exc_info=True)

    directories = []
    files = []
    try:
        for entry in target.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                directories.append({"name": entry.name, "modified": entry.stat().st_mtime})
            elif entry.is_file():
                ext = entry.suffix.lower()
                if ext in _MEDIA_EXTS_WEB:
                    stat = entry.stat()
                    try:
                        rel = str(entry.resolve().relative_to(base))
                    except ValueError:
                        rel = entry.name
                    abs_resolved = base.joinpath(rel) if rel != entry.name else entry.resolve()
                    is_sent = (
                        str(abs_resolved) in sent_paths or str(entry.resolve()) in sent_paths
                    )
                    # v0.4.79: файл занят постом, который ещё не отправлен
                    is_queued = (
                        str(abs_resolved) in queued_paths or str(entry.resolve()) in queued_paths
                    )
                    files.append({
                        "name": entry.name,
                        "size": stat.st_size,
                        "ext": ext,
                        "file_type": _guess_ft(entry.name),
                        "relative_path": rel,
                        "modified": stat.st_mtime,
                        "sent": is_sent,
                        "queued": is_queued,
                    })
    except PermissionError:
        raise HTTPException(status_code=403, detail="Нет доступа к директории") from None

    # Сортировка
    reverse = sort.startswith("-")
    sort_key = sort.lstrip("-")
    if sort_key == "size":
        files.sort(key=lambda f: f["size"], reverse=reverse)
        directories.sort(key=lambda d: d["name"].lower(), reverse=reverse)
    elif sort_key == "type":
        files.sort(key=lambda f: (f["file_type"], f["name"].lower()), reverse=reverse)
        directories.sort(key=lambda d: d["name"].lower(), reverse=reverse)
    elif sort_key == "modified":
        files.sort(key=lambda f: f["modified"], reverse=not reverse)  # newest first by default
        directories.sort(key=lambda d: d["modified"], reverse=not reverse)
    else:  # name (default)
        files.sort(key=lambda f: f["name"].lower(), reverse=reverse)
        directories.sort(key=lambda d: d["name"].lower(), reverse=reverse)

    # --- v0.4.74: серверный фильтр + пагинация ---
    # (v0.4.79: фильтр скрывает и отправленные, и находящиеся в очереди)
    sent_count = sum(1 for f in files if f["sent"])
    queued_count = sum(1 for f in files if f["queued"])
    sent_files = [f["relative_path"] for f in files if f["sent"]][:5000]
    if hide_sent.strip().lower() not in ("0", "false", "no", "off"):
        files = [f for f in files if not f["sent"] and not f["queued"]]

    total = len(files)
    per_page = max(12, min(int(per_page or 60), 120))
    total_pages = max(1, -(-total // per_page))  # ceil
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, total_pages))
    page_files = files[(page - 1) * per_page: page * per_page]

    parent_path = ""
    if path:
        parts = path.rstrip("/").split("/")
        parent_path = "/".join(parts[:-1]) if len(parts) > 1 else ""

    roots_info = [{"index": i, "path": str(r), "name": str(r)} for i, r in enumerate(roots)]

    return {
        "path": path,
        "parent": parent_path,
        "root": root_idx,
        "roots": roots_info,
        "directories": directories,
        "files": page_files,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
        "sent_count": sent_count,
        "sent_files": sent_files,
        "queued_count": queued_count,
    }


@router.post("/web/local_files/add")
async def web_local_files_add(
    request: Request,
    _user: str = Depends(verify_web_user),
) -> Any:
    """JSON: создаёт посты из локальных файлов.

    Тело:
      { "files": ["sub/img1.jpg","sub/img2.jpg"], "root": 0, "queue_id": 1,
        "as_album": false, "title": "caption", "tags": [] }

    Если as_album=true — все файлы получают одинаковый media_group_id
    (scheduler отправит их одним сообщением через send_media_group,
    если у очереди group_albums=True).
    """
    body = await request.json()
    files_list = body.get("files") or []
    if not files_list:
        raise HTTPException(status_code=400, detail="files обязателен (массив путей)")

    roots = await _get_allowed_roots()
    if not roots:
        raise HTTPException(status_code=500, detail="Корневые директории не настроены")

    root_idx = body.get("root", 0)
    try:
        root_idx = int(root_idx)
    except (ValueError, TypeError):
        root_idx = 0
    if root_idx < 0 or root_idx >= len(roots):
        raise HTTPException(status_code=400, detail=f"Неверный индекс корня: {root_idx}")
    base = roots[root_idx]

    queue_id = body.get("queue_id")
    title = body.get("title") or None
    tags = body.get("tags") or []
    as_album = bool(body.get("as_album", False))
    # v0.4.69: «нужна обработка видео» (чекбокс в панели добавления).
    # v0.4.74: флаг применяется и к КАРТИНКАМ — та же страница «Обработка
    # видео» (замазывание марок/кроп), отправка блокируется до обработки.
    # По умолчанию ВКЛ: с диска медиа уходит в раздел обработки.
    needs_processing = bool(body.get("needs_processing", True))

    # media_group_id для альбома
    media_group_id = None
    if as_album and len(files_list) > 1:
        import time
        media_group_id = f"web:{int(time.time())}"

    queue_name = "Входящие"
    if queue_id is not None:
        q = await queues_repo.get_queue(queue_id)
        if q is None:
            raise HTTPException(status_code=404, detail=f"Очередь #{queue_id} не найдена")
        queue_name = q["name"]

    created_ids = []
    errors = []
    for file_rel in files_list:
        file_rel = (file_rel or "").strip()
        if not file_rel:
            continue
        abs_path = _safe_join(base, file_rel)
        if abs_path is None or not abs_path.is_file():
            errors.append(f"Не найден: {file_rel}")
            continue
        ext = abs_path.suffix.lower()
        if ext not in _MEDIA_EXTS_WEB:
            errors.append(f"Неподдерживаемый тип: {file_rel}")
            continue
        try:
            file_type = _guess_ft(abs_path.name)
            file_size = abs_path.stat().st_size
            post_id = await posts_repo.create_post(
                source_type="local_file",
                file_type=file_type,
                queue_id=queue_id,
                source_id=str(abs_path),
                source_url=str(abs_path),
                file_path=str(abs_path),
                file_size=file_size,
                original_caption=title,
                tags=tags,
                status="pending",
                media_group_id=media_group_id,
                needs_processing=(file_type in ("video", "photo") and needs_processing),
                processing_status=(
                    "pending" if (file_type in ("video", "photo") and needs_processing) else None
                ),
            )
            created_ids.append(post_id)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{file_rel}: {e}")

    log.info("web: local_files → %d постов (album=%s, queue='%s', user=%s)",
             len(created_ids), as_album, queue_name, _user)

    # Архивация в служебный канал (ТЗ §2.4.5, блок D) — как в quick_add_upload:
    # одиночные посты — сразу, альбомы (media_group_id) — через debounce-таймер
    # schedule_album_archive (весь альбом одним send_media_group).
    # Выполняется ФОНОВО (asyncio.create_task): пакетное добавление не должно
    # ждать загрузки каждого файла в служебный канал — архив не критичен.
    if created_ids:
        task = asyncio.create_task(
            _archive_local_posts(created_ids, media_group_id),
            name=f"archive-local-{created_ids[0]}",
        )
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    return {
        "success": len(created_ids) > 0,
        "created": len(created_ids),
        "post_ids": created_ids,
        "errors": errors,
        "media_group_id": media_group_id,
        "queue_name": queue_name,
    }


@router.get("/web/local_files/preview")
async def web_local_files_preview(
    request: Request,
    path: str = "",
    root: str = "",
    _user: str = Depends(verify_web_user),
) -> Any:
    """Отдаёт файл для предпросмотра (изображение/видео)."""
    from fastapi.responses import FileResponse

    roots = await _get_allowed_roots()
    if not roots:
        raise HTTPException(status_code=500, detail="Корневые директории не настроены")

    try:
        root_idx = int(root) if root else 0
    except ValueError:
        root_idx = 0
    if root_idx < 0 or root_idx >= len(roots):
        raise HTTPException(status_code=400, detail=f"Неверный индекс корня: {root}")

    base = roots[root_idx]
    abs_path = _safe_join(base, path)
    if abs_path is None or not abs_path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    return FileResponse(str(abs_path))


@router.get("/web/local_files/serve")
async def web_local_files_serve(
    request: Request,
    path: str = "",
    _user: str = Depends(verify_web_user),
) -> Any:
    """Отдаёт файл по абсолютному пути (для ссылок в posts/queue_detail).

    Ищет файл во ВСЕХ корнях. Если найден — отдаёт через FileResponse.
    Это решает проблему: посты хранят абсолютный путь /app/data/media/...,
    а веб-ссылки ведут на /web/local_files/serve?path=/app/data/media/...
    """
    from fastapi.responses import FileResponse

    if not path:
        raise HTTPException(status_code=400, detail="path обязателен")

    # Проверяем, что путь находится внутри одного из корней
    roots = await _get_allowed_roots()
    try:
        target = Path(path).resolve()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Неверный путь") from None

    allowed = False
    for root in roots:
        try:
            target.relative_to(root)
            allowed = True
            break
        except ValueError:
            continue

    if not allowed:
        # Fallback для СТАРЫХ постов: путь сохранён в БД при другом раскладе
        # контейнера (/app/media/... вместо /app/data/media/..., другой MEDIA_DIR)
        # и не входит ни в один из текущих корней. Ищем файл по хвосту пути
        # (последние 1..4 компонента) напрямую под каждым корнем — без рекурсивного
        # обхода диска. Ровно одно совпадение → отдаём; ноль/несколько → 403.
        parts = [p for p in target.parts if p not in ("/",)]
        candidates: set[Path] = set()
        for k in range(1, min(5, len(parts) + 1)):
            tail = parts[-k:]
            for root in roots:
                cand = root.joinpath(*tail)
                try:
                    if cand.is_file():
                        candidates.add(cand.resolve())
                except OSError:
                    continue
        if len(candidates) == 1:
            resolved_match = next(iter(candidates))
            log.info("web: serve fallback: %s → %s (путь из старого хранилища)", path, resolved_match)
            return FileResponse(str(resolved_match))

        hint = ""
        if len(candidates) > 1:
            hint = " Найдено несколько файлов с таким именем — откройте файл через браузер локальных файлов."
        raise HTTPException(
            status_code=403,
            detail=(
                f"Путь поста не входит в разрешённые директории (путь из старого "
                f"хранилища или файл был перемещён/удалён).{hint}"
            ),
        ) from None

    if not target.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    return FileResponse(str(target))


@router.post("/web/local_files/mkdir")
async def web_local_files_mkdir(
    request: Request,
    _user: str = Depends(verify_web_user),
) -> dict[str, Any]:
    """JSON: создаёт подпапку в текущей директории браузера файлов.

    Тело: { "root": 0, "path": "sub/dir", "name": "Новая папка" }
    path — текущая директория относительно корня ("" = корень).
    name — имя новой папки (без слешей, без "..", не начинается с ".").
    """
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name обязателен")
    if "/" in name or "\\" in name or name == ".." or name.startswith("."):
        raise HTTPException(
            status_code=400,
            detail="Недопустимое имя папки: слеши, '..' и точки в начале запрещены",
        )

    roots = await _get_allowed_roots()
    if not roots:
        raise HTTPException(status_code=500, detail="Корневые директории не настроены")

    root_idx = body.get("root", 0)
    try:
        root_idx = int(root_idx)
    except (ValueError, TypeError):
        root_idx = 0
    if root_idx < 0 or root_idx >= len(roots):
        raise HTTPException(status_code=400, detail=f"Неверный индекс корня: {root_idx}")

    base = roots[root_idx]
    parent = _safe_join(base, body.get("path") or "")
    if parent is None or not parent.is_dir():
        raise HTTPException(status_code=404, detail="Родительская директория не найдена")

    new_dir = _safe_join(parent, name)
    if new_dir is None:
        raise HTTPException(status_code=400, detail="Недопустимый путь")
    if new_dir.exists():
        raise HTTPException(status_code=409, detail=f"Уже существует: {new_dir.name}")

    try:
        new_dir.mkdir(parents=True)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Не удалось создать папку: {e}") from None

    log.info("web: создана папка %s (user=%s)", new_dir, _user)
    return {"success": True, "name": name, "path": str(new_dir)}


@router.post("/web/local_files/move_sent")
async def web_local_files_move_sent(
    request: Request,
    _user: str = Depends(verify_web_user),
) -> dict[str, Any]:
    """JSON: перемещает отправленные файлы в папку <root>/sent/.

    Тело: { "root": 0, "files": ["sub/img1.jpg", "img2.mp4"] }

    Правила:
    - Перемещаются только файлы, у которых есть пост со статусом 'sent'
      с совпадающим file_path (защита от случайного перемещения файлов
      из очереди).
    - Структура подпапок сохраняется: <root>/a/b/img.jpg → <root>/sent/a/b/img.jpg.
    - Конфликты имён решаются суффиксом _1, _2, ...
    - Все посты, ссылающиеся на файл, перепривязываются на новый путь
      (posts.file_path), чтобы scheduler не потерял файл.

    Возвращает { moved, errors, repointed }.
    """
    body = await request.json()
    files_list = body.get("files") or []
    if not files_list:
        raise HTTPException(status_code=400, detail="files обязателен (массив путей)")

    roots = await _get_allowed_roots()
    if not roots:
        raise HTTPException(status_code=500, detail="Корневые директории не настроены")

    root_idx = body.get("root", 0)
    try:
        root_idx = int(root_idx)
    except (ValueError, TypeError):
        root_idx = 0
    if root_idx < 0 or root_idx >= len(roots):
        raise HTTPException(status_code=400, detail=f"Неверный индекс корня: {root_idx}")
    base = roots[root_idx]

    # Актуальные sent-пути — сверяем каждый файл перед перемещением
    sent_paths: set[str] = set()
    try:
        sent_paths = {str(Path(p).resolve()) for p in await posts_repo.get_sent_file_paths()}
    except Exception:  # noqa: BLE001
        log.warning("web: не удалось получить sent-пути для move_sent", exc_info=True)

    sent_root = _safe_join(base, "sent")
    if sent_root is None:
        raise HTTPException(status_code=400, detail="Недопустимый путь для папки sent")

    moved = 0
    repointed_total = 0
    errors: list[str] = []
    for file_rel in files_list:
        file_rel = (file_rel or "").strip()
        if not file_rel:
            continue
        src = _safe_join(base, file_rel)
        if src is None or not src.is_file():
            errors.append(f"Не найден: {file_rel}")
            continue

        try:
            rel_norm = src.relative_to(base)
        except ValueError:
            errors.append(f"Вне корня: {file_rel}")
            continue

        # Уже в sent/ — пропускаем без ошибки (идемпотентность повторных кликов)
        if rel_norm.parts[0] == "sent":
            continue

        if str(src.resolve()) not in sent_paths:
            errors.append(f"Нет отправленного поста для: {file_rel}")
            continue

        # Целевая папка: <root>/sent/<относительный путь родителя>
        dest_dir = _safe_join(sent_root, str(rel_norm.parent)) if str(rel_norm.parent) != "." else sent_root
        if dest_dir is None:
            errors.append(f"Недопустимый целевой путь: {file_rel}")
            continue
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            errors.append(f"{file_rel}: {e}")
            continue

        # Разрешение конфликтов имён: img.jpg → img_1.jpg, img_2.jpg ...
        dest = dest_dir / src.name
        if dest.exists():
            stem, suffix = src.stem, src.suffix
            for i in range(1, 1000):
                candidate = dest_dir / f"{stem}_{i}{suffix}"
                if not candidate.exists():
                    dest = candidate
                    break
            else:
                errors.append(f"Не удалось подобрать имя для: {file_rel}")
                continue

        try:
            src.rename(dest)
        except OSError as e:
            errors.append(f"{file_rel}: {e}")
            continue

        moved += 1
        # Перепривязываем посты на новый путь (старая строка и resolved-вариант)
        old_abs = str(src)
        old_resolved = str(src.resolve())
        new_abs = str(dest)
        repointed_total += await posts_repo.repoint_file_path(old_abs, new_abs)
        if old_resolved != old_abs:
            repointed_total += await posts_repo.repoint_file_path(old_resolved, new_abs)

    log.info(
        "web: move_sent → перемещено %d файлов, перепривязано %d постов, ошибок %d (user=%s)",
        moved, repointed_total, len(errors), _user,
    )
    return {"success": moved > 0, "moved": moved, "repointed": repointed_total, "errors": errors}


# --- Управление корневыми директориями (динамически через веб) ---


@router.get("/web/local_files/roots")
async def web_local_files_roots(
    request: Request,
    _user: str = Depends(verify_web_user),
) -> dict[str, Any]:
    """Список всех корневых директорий (для UI переключателя)."""
    roots = await _get_allowed_roots()
    return {"roots": [{"index": i, "path": str(r), "name": str(r)} for i, r in enumerate(roots)]}


@router.post("/web/local_files/roots/resolve")
async def web_local_files_roots_resolve(
    request: Request,
    _user: str = Depends(verify_web_user),
) -> dict[str, Any]:
    """Переводчик путей: Windows-путь → путь(и) внутри контейнера.

    Тело: { "path": "N:\\media_saver_bot\\saved_files" }

    Пользователь знает только пути своего ПК (сетевые диски M:/N: могут
    указывать на C:/D: сервера) — бот ищет папку ПО ХВОСТУ пути среди всех
    примонтированных директорий (настроенные корни + точки монтирования +
    well-known /mnt, /host_mnt, ...). Буква диска и способ монтирования
    не имеют значения.

    Возвращает:
      { "windows_path": ..., "exists_as_is": bool,
        "matches": [{ "container_path", "root" }, ...] }
    """
    from app.services.path_resolver import resolve_windows_path

    body = await request.json()
    raw = (body.get("path") or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="path обязателен")

    # Путь уже существует в контейнере как есть (обычный Linux-путь) —
    # поиск не нужен, единственное совпадение — сам путь.
    try:
        p = Path(raw)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Неверный путь") from None
    if p.is_dir():
        return {
            "windows_path": raw,
            "exists_as_is": True,
            "matches": [{"container_path": str(p.resolve()), "root": str(p.resolve())}],
        }

    roots = await _get_allowed_roots()
    matches = await resolve_windows_path(raw, roots)
    log.info("web: resolve path %r → %d совпадений (user=%s)", raw, len(matches), _user)
    return {"windows_path": raw, "exists_as_is": False, "matches": matches}


@router.post("/web/local_files/roots/add")
async def web_local_files_roots_add(
    request: Request,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Добавляет новую корневую директорию (динамически).

    Тело: { "path": "/mnt/saved_files" } или { "path": "N:\\media_saver_bot\\saved_files" }

    Если путь не существует в контейнере как есть — запускается «переводчик»:
    папка ищется по хвосту пути среди всех примонтированных директорий.
    Найдено ровно одно совпадение → добавляем его. Несколько → возвращаем
    needs_choice=true со списком кандидатов (UI предложит выбрать).
    Сохраняется в app_settings (ключ 'web_local_roots'), newline-separated.
    """
    from app.repositories import app_settings as app_settings_repo
    from app.services.path_resolver import resolve_windows_path

    body = await request.json()
    new_path = (body.get("path") or "").strip()
    if not new_path:
        raise HTTPException(status_code=400, detail="path обязателен")

    try:
        p = Path(new_path)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Неверный путь") from None

    # --- Переводчик путей (Windows-путь → путь контейнера) ---
    if not p.is_dir():
        roots_cfg = await _get_allowed_roots()
        matches = await resolve_windows_path(new_path, roots_cfg)
        if len(matches) == 1:
            p = Path(matches[0]["container_path"])
            log.info("web: путь %r найден по хвосту: %s", new_path, p)
        elif len(matches) > 1:
            log.info("web: путь %r неоднозначен (%d кандидатов) — выбор пользователя", new_path, len(matches))
            return {
                "success": False,
                "needs_choice": True,
                "windows_path": new_path,
                "matches": matches,
            }
        else:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Директория «{new_path}» не найдена ни в одной примонтированной папке. "
                    f"Диски сервера C:\\ и D:\\ доступны в контейнере как /mnt/c и /mnt/d "
                    f"(docker-compose.yml) — папка должна быть на одном из них. "
                    f"Если она на другом диске, добавьте его в volumes, "
                    f"или укажите путь внутри контейнера."
                ),
            ) from None

    if not p.is_dir():
        raise HTTPException(status_code=404, detail=f"Директория не существует: {p}")

    resolved = str(p.resolve())

    # C2 (security): запретить добавлять системные/чувствительные директории
    # как корни файлового браузера — иначе любой авторизованный пользователь
    # мог бы читать /etc/passwd, ключи Docker, логи и т.п. через /web/local_files.
    if _is_sensitive_root(resolved):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Корень «{resolved}» — системная/чувствительная директория, "
                f"добавление запрещено из соображений безопасности. Укажите "
                f"конкретную папку с медиафайлами (не корень диска/системы)."
            ),
        )

    # Читаем текущие пути из БД
    current = await app_settings_repo.get("web_local_roots") or ""
    paths = [line.strip() for line in current.split("\n") if line.strip()]
    if resolved not in paths:
        paths.append(resolved)
        await app_settings_repo.set("web_local_roots", "\n".join(paths))
        log.info("web: добавлен корень local_files: %s (user=%s)", resolved, _user)
    return {"success": True, "roots": await _get_allowed_roots_list()}


@router.post("/web/local_files/roots/remove")
async def web_local_files_roots_remove(
    request: Request,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Удаляет корневую директорию (динамически).

    Тело: { "path": "/mnt/saved_files" }
    """
    from app.repositories import app_settings as app_settings_repo

    body = await request.json()
    rm_path = (body.get("path") or "").strip()
    if not rm_path:
        raise HTTPException(status_code=400, detail="path обязателен")

    try:
        p = Path(rm_path).resolve()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Неверный путь") from None

    current = await app_settings_repo.get("web_local_roots") or ""
    paths = [line.strip() for line in current.split("\n") if line.strip()]
    if str(p) in paths:
        paths.remove(str(p))
        await app_settings_repo.set("web_local_roots", "\n".join(paths))
        log.info("web: удалён корень local_files: %s (user=%s)", p, _user)
    return {"success": True, "roots": await _get_allowed_roots_list()}


async def _get_allowed_roots_list() -> list[dict]:
    """Возвращает список корней в формате для JSON."""
    return [{"index": i, "path": str(r), "name": str(r)} for i, r in enumerate(await _get_allowed_roots())]


# ---------------------------------------------------------------------------
# POST-actions (redirect after submit)
# ---------------------------------------------------------------------------


@router.post("/web/posts/{post_id}/assign/{queue_id}")
async def action_assign_post(
    post_id: int,
    queue_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Назначить пост в очередь (queue_id=0 → во Входящие, queue_id=NULL).

    Если у поста есть media_group_id — назначаем ВСЕ посты с тем же
    media_group_id (чтобы альбом не дробился по разным очередям).
    """
    post = await posts_repo.get_post(post_id)
    if post is None:
        raise HTTPException(status_code=404, detail=f"Пост #{post_id} не найден")

    target = None if queue_id == 0 else queue_id
    mgid = post.get("media_group_id")
    if mgid:
        # Группа: назначаем все посты с этим media_group_id
        group_posts = await posts_repo.find_posts_by_media_group_id(mgid)
        count = 0
        for p in group_posts:
            await posts_repo.assign_queue(p["id"], target)
            count += 1
        log.info(
            "web: группа %s (%d постов) → очередь %s (user=%s)",
            mgid, count, target or "Входящие", _user,
        )
    else:
        # Одиночный пост
        await posts_repo.assign_queue(post_id, target)
        log.info("web: пост #%s → очередь %s (user=%s)", post_id, target or "Входящие", _user)
    return _redirect_back(request)


@router.post("/web/group/{media_group_id}/assign/{queue_id}")
async def action_assign_group(
    media_group_id: str,
    queue_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Назначить ВСЕ посты альбома (по media_group_id) в очередь."""
    target = None if queue_id == 0 else queue_id
    group_posts = await posts_repo.find_posts_by_media_group_id(media_group_id)
    if not group_posts:
        raise HTTPException(status_code=404, detail=f"Группа {media_group_id} не найдена")
    count = 0
    for p in group_posts:
        await posts_repo.assign_queue(p["id"], target)
        count += 1
    log.info(
        "web: группа %s (%d постов) → очередь %s (user=%s)",
        media_group_id, count, target or "Входящие", _user,
    )
    return _redirect_back(request)


@router.post("/web/posts/{post_id}/send_now")
async def action_send_post_now(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Ручная отправка поста прямо сейчас (кнопка «Отправить сейчас» на странице очереди).

    Отправка идёт фоновым заданием (asyncio.create_task): страница сразу
    редиректится обратно, результат виден по статусу поста (pending → sent)
    и в логах scheduler'а. Ошибки доставки обрабатываются штатно —
    retry → failed → уведомление админу (как при интервальной отправке).
    """
    post = await posts_repo.get_post(post_id)
    if post is None:
        raise HTTPException(status_code=404, detail=f"Пост #{post_id} не найден")

    log.info("web: ручная отправка поста #%s запрошена (user=%s)", post_id, _user)

    from app.scheduler import send_post_now  # ленивый импорт — цикл web↔scheduler

    async def _runner() -> None:
        try:
            reason = await send_post_now(post_id)
            if reason:
                log.warning("web: ручная отправка поста #%s отклонена: %s", post_id, reason)
            else:
                log.info("web: ручная отправка поста #%s выполнена (user=%s)", post_id, _user)
        except Exception as e:  # noqa: BLE001 — фоновая задача не должна ронять event loop
            log.error(
                "web: ручная отправка поста #%s упала с ошибкой: %s", post_id, e, exc_info=True
            )

    asyncio.create_task(_runner())
    return _redirect_back(request)


# --- Повторная загрузка (v0.4.83) ---------------------------------------------
#
# Репорт: «нужно везде добавить кнопки "повторить загрузку", чтобы попытаться
# скачать снова посты с ошибками "Лимит попыток: Timeout при скачивании" /
# "Лимит попыток: Сетевая ошибка при скачивании"».
#
# Механика: для поста без файла на диске (file_path IS NULL) с HTTP source_url
# создаётся новая download-задача в task_queue (attempts с нуля), статус поста
# сбрасывается в new, last_error очищается. Worker скачает файл → pending.
# Дубли задач защищены (has_queued_task).


async def _retry_download_posts(posts: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Ставит download-задачи для пригодных постов.

    Пригоден пост: нет file_path + source_url начинается с http + нет уже
    стоящей download-задачи. Возвращает (поставлено, уже_в_очереди, пропущено).
    """
    requeued = 0
    already = 0
    skipped = 0
    for p in posts:
        if not p:
            continue
        pid = p["id"]
        if p.get("file_path"):
            skipped += 1  # файл уже на диске — перекачивать нечего
            continue
        src = (p.get("source_url") or "").strip()
        if not src.startswith("http"):
            skipped += 1  # перекачать нельзя (нет HTTP-ссылки)
            continue
        if await tq_repo.has_queued_task(pid, "download"):
            already += 1
            continue
        await tq_repo.enqueue(pid, "download")
        # Статус → new (ждёт скачивания), ошибка очищается — визуальный фидбек
        await posts_repo.update_status(pid, "new", error=None)
        requeued += 1
    return requeued, already, skipped


def _retry_msg(requeued: int, already: int, skipped: int) -> str:
    parts = [f"повторная загрузка поставлена: {requeued}"]
    if already:
        parts.append(f"уже в очереди: {already}")
    if skipped:
        parts.append(f"пропущено (файл есть или нет ссылки): {skipped}")
    return "; ".join(parts) + ". Worker скачает файлы (стр. «Входящие» → статус «Новый»)"


@router.post("/web/posts/{post_id}/retry-download")
async def action_retry_download_post(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Повторная загрузка одного поста (кнопка ⟳ на страницах постов)."""
    post = await posts_repo.get_post(post_id)
    if post is None:
        raise HTTPException(status_code=404, detail=f"Пост #{post_id} не найден")
    requeued, already, skipped = await _retry_download_posts([post])
    log.info(
        "web: повторная загрузка поста #%s (user=%s): поставлено=%d уже_в_очереди=%d пропущено=%d",
        post_id, _user, requeued, already, skipped,
    )
    return _redirect_back_msg(request, _retry_msg(requeued, already, skipped))


@router.post("/web/group/{media_group_id}/retry-download")
async def action_retry_download_group(
    media_group_id: str,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Повторная загрузка всех постов альбома (кнопка ⟳ на строке группы)."""
    group_posts = await posts_repo.find_posts_by_media_group_id(media_group_id)
    if not group_posts:
        raise HTTPException(status_code=404, detail=f"Группа {media_group_id} не найдена")
    requeued, already, skipped = await _retry_download_posts(group_posts)
    log.info(
        "web: повторная загрузка группы %s (%d постов, user=%s): поставлено=%d уже_в_очереди=%d пропущено=%d",
        media_group_id, len(group_posts), _user, requeued, already, skipped,
    )
    return _redirect_back_msg(request, _retry_msg(requeued, already, skipped))


@router.post("/web/inbox/bulk-retry")
async def action_inbox_bulk_retry(
    request: Request,
    targets: list[str] = Form(...),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Массовая повторная загрузка выбранных постов/альбомов (v0.4.83).

    targets[] = "post:<id>" | "group:<media_group_id>" — как у bulk-assign.
    """
    post_ids, group_ids = _parse_bulk_targets(targets)
    posts: list[dict[str, Any]] = []
    for pid in post_ids:
        p = await posts_repo.get_post(pid)
        if p:
            posts.append(p)
    for mgid in group_ids:
        posts.extend(await posts_repo.find_posts_by_media_group_id(mgid))
    if not posts:
        return _redirect_back_msg(request, "Не выбрано постов для повторной загрузки")
    requeued, already, skipped = await _retry_download_posts(posts)
    log.info(
        "web: массовая повторная загрузка (%d постов, user=%s): поставлено=%d уже_в_очереди=%d пропущено=%d",
        len(posts), _user, requeued, already, skipped,
    )
    return _redirect_back_msg(request, _retry_msg(requeued, already, skipped))


@router.post("/web/group/{media_group_id}/delete")
async def action_delete_group(
    media_group_id: str,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Удалить ВСЕ посты альбома (по media_group_id)."""
    group_posts = await posts_repo.find_posts_by_media_group_id(media_group_id)
    if not group_posts:
        raise HTTPException(status_code=404, detail=f"Группа {media_group_id} не найдена")
    count = 0
    for p in group_posts:
        await posts_repo.delete_post(p["id"])
        count += 1
    log.info("web: удалена группа %s (%d постов) (user=%s)", media_group_id, count, _user)
    return _redirect_back(request)


# --- Массовые действия во «Входящих» -----------------------------------------


def _parse_bulk_targets(targets: list[str]) -> tuple[list[int], list[str]]:
    """Разбирает значения чекбоксов: 'post:<id>' → id, иначе → media_group_id.

    Возвращает (post_ids, group_ids). Некорректные значения молча пропускаются.
    """
    post_ids: list[int] = []
    group_ids: list[str] = []
    for raw in targets:
        value = (raw or "").strip()
        if not value:
            continue
        if value.startswith("post:"):
            try:
                post_ids.append(int(value[5:]))
            except ValueError:
                continue
        elif value.startswith("group:"):
            mgid = value[6:]
            if mgid:
                group_ids.append(mgid)
        else:
            # Фоллбек: числовое значение — одиночный пост (совместимость)
            try:
                post_ids.append(int(value))
            except ValueError:
                continue
    return post_ids, group_ids


async def _expand_bulk_target_posts(post_ids: list[int], group_ids: list[str]) -> list[dict[str, Any]]:
    """Все посты, затронутые выбором: одиночные + развёрнутые альбомы (без дублей)."""
    result: dict[int, dict[str, Any]] = {}
    for pid in post_ids:
        p = await posts_repo.get_post(pid)
        if p is not None:
            result[p["id"]] = p
    for mgid in group_ids:
        for p in await posts_repo.find_posts_by_media_group_id(mgid):
            result[p["id"]] = p
    return list(result.values())


@router.post("/web/inbox/bulk-assign")
async def action_bulk_assign(
    request: Request,
    targets: list[str] = Form(...),
    queue_id: int = Form(0),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Массовое назначение выбранных чекбоксами строк «Входящих» в очередь.

    targets — список значений чекбоксов: 'post:<id>' или 'group:<media_group_id>'
    (группа разворачивается во все посты альбома). queue_id=0 → Входящие
    (снять с очереди). Очередь с указанным id должна существовать.
    """
    if queue_id != 0:
        q = await queues_repo.get_queue(queue_id)
        if q is None:
            raise HTTPException(status_code=404, detail=f"Очередь #{queue_id} не найдена")
    target = None if queue_id == 0 else queue_id

    post_ids, group_ids = _parse_bulk_targets(targets)
    affected = await _expand_bulk_target_posts(post_ids, group_ids)
    if not affected:
        raise HTTPException(status_code=400, detail="Не выбрано ни одного существующего поста")

    for p in affected:
        await posts_repo.assign_queue(p["id"], target)
    log.info(
        "web: bulk-assign — %d постов (post_ids=%s, groups=%s) → очередь %s (user=%s)",
        len(affected), post_ids, group_ids, target or "Входящие", _user,
    )
    return _redirect_back(request)


@router.post("/web/inbox/bulk-delete")
async def action_bulk_delete(
    request: Request,
    targets: list[str] = Form(...),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Массовое удаление выбранных чекбоксами строк «Входящих» (включая альбомы)."""
    post_ids, group_ids = _parse_bulk_targets(targets)
    affected = await _expand_bulk_target_posts(post_ids, group_ids)
    if not affected:
        raise HTTPException(status_code=400, detail="Не выбрано ни одного существующего поста")

    for p in affected:
        await posts_repo.delete_post(p["id"])
    log.info(
        "web: bulk-delete — %d постов (post_ids=%s, groups=%s) (user=%s)",
        len(affected), post_ids, group_ids, _user,
    )
    return _redirect_back(request)


@router.post("/web/posts/{post_id}/delete")
async def action_delete_post(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    ok = await posts_repo.delete_post(post_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Пост #{post_id} не найден")
    log.info("web: удалён пост #%s (user=%s)", post_id, _user)
    return _redirect_back(request)


@router.post("/web/posts/{post_id}/status")
async def action_change_status(
    post_id: int,
    request: Request,
    status: str = Form(...),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    if status not in POST_STATUSES:
        raise HTTPException(status_code=400, detail=f"Недопустимый статус: {status!r}")
    ok = await posts_repo.update_status(post_id, status)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Пост #{post_id} не найден")
    log.info("web: пост #%s → статус %s (user=%s)", post_id, status, _user)
    return _redirect_back(request)


@router.post("/web/queues/{queue_id}/toggle")
async def action_toggle_queue(
    queue_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    q = await queues_repo.get_queue(queue_id)
    if q is None:
        raise HTTPException(status_code=404, detail=f"Очередь #{queue_id} не найдена")
    new_state = not bool(q["is_active"])
    await queues_repo.set_active(queue_id, new_state)
    log.info("web: очередь #%s is_active=%s (user=%s)", queue_id, new_state, _user)
    await _reload_scheduler_safe()
    return _redirect_back(request)


@router.post("/web/queues/{queue_id}/delete")
async def action_delete_queue(
    queue_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    ok = await queues_repo.remove_queue(queue_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Очередь #{queue_id} не найдена")
    log.info("web: удалена очередь #%s (user=%s)", queue_id, _user)
    await _reload_scheduler_safe()
    # Удаление очереди — возвращаем на /queues, а не на referer (там удалённой очереди уже нет)
    return RedirectResponse(url="/queues", status_code=303)


@router.post("/web/routing/create")
async def action_create_rule(
    request: Request,
    source_type: str = Form(...),
    source_pattern: str = Form(...),
    target_queue_id: int = Form(...),
    priority: int = Form(0),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    if not source_pattern.strip():
        raise HTTPException(status_code=400, detail="source_pattern не может быть пустым")
    # Проверяем что target_queue существует
    q = await queues_repo.get_queue(target_queue_id)
    if q is None:
        raise HTTPException(status_code=404, detail=f"Очередь #{target_queue_id} не найдена")
    await routing_repo.create_rule(
        source_type=source_type.strip(),
        source_pattern=source_pattern.strip(),
        target_queue_id=target_queue_id,
        priority=priority,
        is_active=True,
    )
    log.info(
        "web: создано правило source=%s pattern=%r → queue #%s (user=%s)",
        source_type, source_pattern, target_queue_id, _user,
    )
    return _redirect_back(request)


@router.post("/web/routing/{rule_id}/delete")
async def action_delete_rule(
    rule_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    ok = await routing_repo.remove_rule(rule_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Правило #{rule_id} не найдено")
    log.info("web: удалено правило #%s (user=%s)", rule_id, _user)
    return _redirect_back(request)


# ---------------------------------------------------------------------------
# Queue CRUD (Task 8) — create / edit
# ---------------------------------------------------------------------------


@router.post("/web/queues/create")
async def action_create_queue(
    request: Request,
    name: str = Form(...),
    channel_id: int = Form(...),
    interval_minutes: int = Form(60),
    is_active: str | None = Form(None),
    crop_video: str | None = Form(None),
    shuffle_enabled: str | None = Form(None),
    group_albums: str | None = Form(None),
    strip_caption: str | None = Form(None),
    signature_template: str | None = Form(None),
    start_at: str | None = Form(None),
    end_at: str | None = Form(None),
    daily_window_start: str | None = Form(None),
    daily_window_end: str | None = Form(None),
    end_strategy: str | None = Form(None),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Имя очереди не может быть пустым")
    if interval_minutes < 1:
        raise HTTPException(
            status_code=400,
            detail=f"interval_minutes должен быть >= 1, получено {interval_minutes}",
        )
    # Проверяем что канал существует
    ch = await channels_repo.get_channel(channel_id)
    if ch is None:
        raise HTTPException(
            status_code=404, detail=f"Канал #{channel_id} не найден"
        )
    qid = await queues_repo.create_queue(
        channel_id=channel_id,
        name=name,
        interval_minutes=interval_minutes,
        is_active=_checkbox(is_active),
        crop_video=_checkbox(crop_video),
        shuffle_enabled=_checkbox(shuffle_enabled),
        group_albums=_checkbox(group_albums),
        strip_caption=_checkbox(strip_caption),
        signature_template=(signature_template or None),
        start_at=(start_at or None),
        end_at=(end_at or None),
        daily_window_start=(daily_window_start or None),
        daily_window_end=(daily_window_end or None),
        end_strategy=(end_strategy or "continue_next_day"),
    )
    log.info(
        "web: создана очередь #%s name=%r channel_id=%s interval=%s (user=%s)",
        qid, name, channel_id, interval_minutes, _user,
    )
    await _reload_scheduler_safe()
    return RedirectResponse(url=f"/queues/{qid}", status_code=303)


@router.post("/web/queues/{queue_id}/edit")
async def action_edit_queue(
    queue_id: int,
    request: Request,
    name: str = Form(...),
    channel_id: int = Form(...),
    interval_minutes: int = Form(60),
    is_active: str | None = Form(None),
    crop_video: str | None = Form(None),
    shuffle_enabled: str | None = Form(None),
    group_albums: str | None = Form(None),
    strip_caption: str | None = Form(None),
    signature_template: str | None = Form(None),
    start_at: str | None = Form(None),
    end_at: str | None = Form(None),
    daily_window_start: str | None = Form(None),
    daily_window_end: str | None = Form(None),
    end_strategy: str | None = Form(None),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    q = await queues_repo.get_queue(queue_id)
    if q is None:
        raise HTTPException(status_code=404, detail=f"Очередь #{queue_id} не найдена")
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Имя очереди не может быть пустым")
    if interval_minutes < 1:
        raise HTTPException(
            status_code=400,
            detail=f"interval_minutes должен быть >= 1, получено {interval_minutes}",
        )
    ch = await channels_repo.get_channel(channel_id)
    if ch is None:
        raise HTTPException(
            status_code=404, detail=f"Канал #{channel_id} не найден"
        )
    await queues_repo.update_queue(
        queue_id,
        name=name,
        channel_id=channel_id,
        interval_minutes=interval_minutes,
        is_active=_checkbox(is_active),
        crop_video=_checkbox(crop_video),
        shuffle_enabled=_checkbox(shuffle_enabled),
        group_albums=_checkbox(group_albums),
        strip_caption=_checkbox(strip_caption),
        signature_template=(signature_template or None),
        start_at=(start_at or None),
        end_at=(end_at or None),
        daily_window_start=(daily_window_start or None),
        daily_window_end=(daily_window_end or None),
        end_strategy=(end_strategy or "continue_next_day"),
    )
    log.info(
        "web: обновлена очередь #%s name=%r channel_id=%s interval=%s (user=%s)",
        queue_id, name, channel_id, interval_minutes, _user,
    )
    await _reload_scheduler_safe()
    return RedirectResponse(url=f"/queues/{queue_id}", status_code=303)


# ---------------------------------------------------------------------------
# Channel CRUD (Task 8) — create / edit / delete
# ---------------------------------------------------------------------------


@router.post("/web/channels/create")
async def action_create_channel(
    request: Request,
    name: str = Form(...),
    tg_chat_id: int = Form(...),
    username: str = Form(""),
    is_active: str | None = Form(None),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Имя канала не может быть пустым")
    username = (username or "").strip()
    try:
        cid = await channels_repo.create_channel(
            tg_chat_id=tg_chat_id,
            name=name,
            username=username or None,
            is_active=_checkbox(is_active),
        )
    except channels_repo.DuplicateChannelError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Канал с tg_chat_id={e.tg_chat_id} уже существует",
        ) from e
    log.info(
        "web: создан канал #%s name=%r tg_chat_id=%s (user=%s)",
        cid, name, tg_chat_id, _user,
    )
    return RedirectResponse(url="/channels", status_code=303)


@router.post("/web/channels/{channel_id}/edit")
async def action_edit_channel(
    channel_id: int,
    request: Request,
    name: str = Form(...),
    tg_chat_id: int = Form(...),
    username: str = Form(""),
    is_active: str | None = Form(None),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    ch = await channels_repo.get_channel(channel_id)
    if ch is None:
        raise HTTPException(
            status_code=404, detail=f"Канал #{channel_id} не найден"
        )
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Имя канала не может быть пустым")
    username = (username or "").strip()
    try:
        await channels_repo.update_channel(
            channel_id,
            name=name,
            tg_chat_id=tg_chat_id,
            username=username or "",
            is_active=_checkbox(is_active),
        )
    except channels_repo.DuplicateChannelError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Канал с tg_chat_id={e.tg_chat_id} уже существует",
        ) from e
    log.info(
        "web: обновлён канал #%s name=%r tg_chat_id=%s (user=%s)",
        channel_id, name, tg_chat_id, _user,
    )
    return _redirect_back(request)


@router.post("/web/channels/{channel_id}/delete")
async def action_delete_channel(
    channel_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    ok = await channels_repo.remove_channel(channel_id)
    if not ok:
        raise HTTPException(
            status_code=404, detail=f"Канал #{channel_id} не найден"
        )
    log.info("web: удалён канал #%s (user=%s)", channel_id, _user)
    # Удаление канала каскадно сносит очереди (FK ON DELETE CASCADE) —
    # возвращаемся на /channels (referere может быть на удалённой странице канала).
    return RedirectResponse(url="/channels", status_code=303)


# ---------------------------------------------------------------------------
# Обработка видео (v0.4.69): список, редактор (кроп/замазывание марок/сжатие/
# разрез), скачивание из ТГ, запуск ffmpeg-задач, настройки приложения.
# ---------------------------------------------------------------------------


def _processing_badges(p: dict[str, Any]) -> dict[str, str]:
    """Человекочитаемые подписи статуса обработки для UI."""
    status = p.get("processing_status") or "pending"
    labels = {
        "awaiting_decision": ("Ждёт ответа в ТГ", "text-bg-secondary"),
        "pending": ("Ждёт обработки", "text-bg-warning"),
        "processing": ("Обрабатывается…", "text-bg-info"),
        "processed": ("Обработано", "text-bg-success"),
        "failed": ("Ошибка", "text-bg-danger"),
        "skipped": ("Без обработки", "text-bg-secondary"),
    }
    label, badge = labels.get(status, (status, "text-bg-secondary"))
    return {"pstatus": status, "pstatus_label": label, "pstatus_badge": badge}


@router.get("/processing")
async def page_processing(request: Request, _user: str = Depends(verify_web_user)) -> Any:
    """Страница «Обработка видео»: все посты с needs_processing=1.

    Разделы: ждут обработки (pending/awaiting/processing) и готовые/ошибки.
    """
    waiting = await posts_repo.list_processing_posts(
        statuses=["pending", "awaiting_decision", "processing"]
    )
    done = await posts_repo.list_processing_posts(statuses=["processed", "failed", "skipped"])
    for p in waiting + done:
        p["preview"] = _preview_entry(p)
        p.update(_processing_badges(p))
        # Ссылки «похож на #N» не нужны здесь, но очередь/канал показываем
        qid = p.get("queue_id")
        p["queue_name"] = None
        if qid:
            q = await queues_repo.get_queue(qid)
            p["queue_name"] = q["name"] if q else f"#{qid}"
    counts = {
        "waiting": len(waiting),
        "processing_now": sum(1 for p in waiting if p["pstatus"] == "processing"),
        "total": len(waiting) + len(done),
    }
    ctx = {
        "request": request,
        "active_page": "processing",
        "waiting": waiting,
        "done": done,
        "counts": counts,
    }
    return templates.TemplateResponse(request, "pages/processing.html", ctx)


async def _get_processing_post(post_id: int, *, require_marked: bool = True) -> dict[str, Any]:
    """Пост для страницы обработки: должен существовать и быть видео на обработку.

    require_marked=False — для skip/unmark (v0.4.73): флаг «нужна обработка»
    мог быть снят ПОКА страница была открыта (автоответ «Нет» в ЛС через
    30 мин / sweep_stale_video_awaiting / ответ в ЛС) — раньше кнопка
    «Отправить без обработки» падала с 400 «Пост #N не помечен „нужна
    обработка“» (#2377). Пропуск и снятие флага — идемпотентные операции:
    выполняем их независимо от текущего флага.
    """
    p = await posts_repo.get_post(post_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"Пост #{post_id} не найден")
    if require_marked and not p.get("needs_processing"):
        raise HTTPException(status_code=400, detail=f"Пост #{post_id} не помечен «нужна обработка»")
    p.update(_processing_badges(p))
    return p


@router.get("/processing/{post_id}")
async def page_processing_editor(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Редактор обработки одного видео/картинки: кроп (px), замазывание марок
    (зоны на кадрах), качество, разрез (только видео), вопрос про оригинал.

    v0.4.74: КАРТИНКИ обрабатываются тем же пайплайном — для них «кадр» один
    (превью файла), разрез скрыт. is_image определяем по file_type/расширению
    — до скачивания тоже (для постов из ЛС), чтобы редактор открылся.
    """
    from app.services.media import video_edit

    p = await _get_processing_post(post_id)
    is_image = (
        p.get("file_type") == "photo"
        or (bool(p.get("file_path")) and video_edit.is_image_file(str(p["file_path"])))
    )
    probe: dict[str, Any] = {}
    frames: list[dict[str, Any]] = []
    ffmpeg_ok = True
    ffmpeg_err = ""
    if p.get("file_path") and Path(str(p["file_path"])).is_file():
        try:
            probe = await video_edit.probe_video(str(p["file_path"]))
        except Exception as e:  # noqa: BLE001
            ffmpeg_ok = False
            ffmpeg_err = str(e)
    else:
        ffmpeg_ok = False
        ffmpeg_err = (
            "Файла нет на диске — у постов из Telegram он скачивается кнопкой "
            "«Скачать файл для обработки»."
        )
    if is_image:
        frames.append({"idx": 0, "url": f"/web/processing/{post_id}/frame/0"})
    elif probe.get("duration"):
        for i in range(4):
            frames.append({"idx": i, "url": f"/web/processing/{post_id}/frame/{i}"})
    # Текущий конфиг (после неудачной обработки — восстановим значения)
    config: dict[str, Any] = {}
    if p.get("processing_config"):
        try:
            import json as _json

            config = _json.loads(p["processing_config"])
        except (ValueError, TypeError):
            config = {}
    qid = p.get("queue_id")
    qname = None
    if qid:
        q = await queues_repo.get_queue(qid)
        qname = q["name"] if q else f"#{qid}"
    ctx = {
        "request": request,
        "active_page": "processing",
        "post": p,
        "probe": probe,
        "frames": frames,
        "config": config,
        "queue_name": qname,
        "ffmpeg_ok": ffmpeg_ok,
        "ffmpeg_err": ffmpeg_err,
        "is_image": is_image,
        "running": _processing_running(post_id),
    }
    return templates.TemplateResponse(request, "pages/processing_editor.html", ctx)


def _processing_running(post_id: int) -> bool:
    try:
        from app.services.processing import is_running

        return is_running(post_id)
    except Exception:  # noqa: BLE001
        return False


@router.get("/web/processing/{post_id}/status")
async def web_processing_status(
    post_id: int,
    _user: str = Depends(verify_web_user),
) -> Any:
    """JSON статус обработки (поллинг из редактора).

    v0.4.75: поле progress — фаза + статистика ffmpeg (frame/total_frames/
    percent) для полосы «обработано N из M кадров».
    """
    from app.services.processing import get_progress

    p = await posts_repo.get_post(post_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Пост не найден")
    fp = p.get("file_path")
    return {
        "post_id": post_id,
        "status": p.get("processing_status"),
        "error": p.get("processing_error"),
        "has_file": bool(fp and Path(str(fp)).is_file()),
        "file_size": p.get("file_size"),
        "running": _processing_running(post_id),
        "progress": get_progress(post_id),
    }


@router.get("/web/processing/progress")
async def web_processing_progress(_user: str = Depends(verify_web_user)) -> Any:
    """JSON прогресс ВСЕХ активных задач обработки (поллинг списка /processing).

    v0.4.75: [{post_id, phase, frame, total_frames, percent, fps, out_time…}]
    """
    from app.services.processing import running_progress

    return {"items": running_progress()}


@router.get("/web/processing/{post_id}/probe")
async def web_processing_probe(
    post_id: int,
    _user: str = Depends(verify_web_user),
) -> Any:
    """JSON метаданные видео (для обновления редактора после скачивания файла)."""
    p = await _get_processing_post(post_id)
    if not p.get("file_path"):
        raise HTTPException(status_code=404, detail="Файл ещё не скачан")
    from app.services.media import video_edit

    probe = await video_edit.probe_video(str(p["file_path"]))
    return probe


@router.get("/web/processing/{post_id}/file")
async def web_processing_file(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Видео поста для <video> в редакторе. Поддержка Range (перемотка без
    полной загрузки: браузер запрашивает байты частями).

    Путь берётся из БД (не от пользователя) — проверка allowed roots не нужна
    (как в /web/posts/{id}/preview).
    """
    from fastapi.responses import StreamingResponse

    p = await posts_repo.get_post(post_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Пост не найден")
    fp = p.get("file_path")
    if not fp:
        raise HTTPException(status_code=404, detail="Файл не скачан")
    path = Path(str(fp))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Файл отсутствует на диске")

    size = path.stat().st_size
    content_type = "video/mp4" if path.suffix.lower() != ".webm" else "video/webm"
    range_header = request.headers.get("range")

    if not range_header:
        return FileResponse(str(path), media_type=content_type)

    # Range: bytes=start-end (end может отсутствовать)
    m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not m:
        return FileResponse(str(path), media_type=content_type)
    start_s, end_s = m.group(1), m.group(2)
    start = int(start_s) if start_s else 0
    end = int(end_s) if end_s else size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return StreamingResponse(
            iter(()),
            status_code=416,
            headers={"Content-Range": f"bytes */{size}"},
        )

    # Синхронный генератор с offset: starlette итерирует его в threadpool
    # (aiofiles в зависимостях нет и не нужен). Чанки по 1 МБ.
    CHUNK = 1 << 20

    def _read_chunks() -> Any:
        remaining = end - start + 1
        with open(path, "rb") as f:
            f.seek(start)
            while remaining > 0:
                data = f.read(min(CHUNK, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    return StreamingResponse(
        _read_chunks(),
        status_code=206,
        media_type=content_type,
        headers={
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Accept-Ranges": "bytes",
        },
    )


@router.get("/web/processing/{post_id}/frame/{idx}")
async def web_processing_frame(
    post_id: int,
    idx: int,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Кадр видео/превью картинки (кэш в data/frames/<post_id>/frame_<idx>.jpg)
    для редактора зон.

    v0.4.74: для картинок «кадр» один — уменьшенная копия оригинала
    (extract_image_preview), idx всегда 0.
    """
    from fastapi.responses import FileResponse

    p = await posts_repo.get_post(post_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Пост не найден")
    fp = p.get("file_path")
    if not fp or not Path(str(fp)).is_file():
        raise HTTPException(status_code=404, detail="Файл не скачан")
    from app.config.settings import settings
    from app.services.media import video_edit

    cache_dir = Path(settings.data_dir) / "frames" / str(post_id)
    frame = cache_dir / f"frame_{idx}.jpg"
    if not frame.is_file():
        try:
            if video_edit.is_image_file(str(fp)):
                # Картинка: один «кадр» — превью оригинала
                if idx != 0:
                    raise HTTPException(status_code=404, detail="У картинки только один кадр")
                await video_edit.extract_image_preview(str(fp), cache_dir)
            else:
                # Генерируем все 4 сразу (кэш), затем отдаём запрошенный.
                await video_edit.extract_frames(str(fp), cache_dir)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Не удалось извлечь кадры: {e}") from e
    if not frame.is_file():
        raise HTTPException(status_code=500, detail="Кадр не создан")
    return FileResponse(str(frame), media_type="image/jpeg")


@router.post("/web/processing/{post_id}/fetch")
async def web_processing_fetch(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Скачивает файл поста из Telegram в media_dir (для постов из ЛС,
    у которых есть только tg_file_id). После — редирект назад в редактор."""
    p = await posts_repo.get_post(post_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Пост не найден")
    if p.get("file_path") and Path(str(p["file_path"])).is_file():
        return RedirectResponse(url=f"/processing/{post_id}", status_code=303)
    try:
        from app.services.processing import fetch_telegram_video

        await fetch_telegram_video(post_id)
        log.info("web: видео #%s скачано из ТГ для обработки (user=%s)", post_id, _user)
    except Exception as e:  # noqa: BLE001
        log.error("web: скачивание видео #%s из ТГ не удалось: %s", post_id, e)
        raise HTTPException(status_code=502, detail=f"Скачивание из Telegram не удалось: {e}") from e
    return RedirectResponse(url=f"/processing/{post_id}", status_code=303)


@router.post("/web/processing/{post_id}/process")
async def web_processing_process(
    post_id: int,
    request: Request,
    crop_left: str = Form("0"),
    crop_right: str = Form("0"),
    crop_top: str = Form("0"),
    crop_bottom: str = Form("0"),
    zones: str = Form("[]"),
    quality: str = Form("max"),
    keep_original: str = Form("1"),
    _user: str = Depends(verify_web_user),
) -> Any:
    """Запускает ffmpeg-обработку фоном: кроп (px) + замазывание зон + качество.
    keep_original=1 → оригинал остаётся на диске.

    v0.4.75: «Разрез видео» удалён из UI (бесполезен в текущем виде) —
    поле split_minutes из формы больше не приходит, конфиг всегда без разреза.
    """
    from app.services.media.video_edit import normalize_config
    from app.services.processing import is_running, start_processing_job

    p = await _get_processing_post(post_id)
    src = p.get("file_path")
    if not src or not Path(str(src)).is_file():
        raise HTTPException(status_code=400, detail="Файл не скачан — сначала «Скачать файл»")
    if p.get("processing_status") == "processing" or is_running(post_id):
        raise HTTPException(status_code=409, detail="Обработка уже идёт")

    # Парсим зоны из JSON-строки
    try:
        import json as _json

        zones_list = _json.loads(zones) if zones else []
        if not isinstance(zones_list, list):
            zones_list = []
    except ValueError:
        zones_list = []

    config = normalize_config(
        {
            "crop": {
                "left": crop_left,
                "right": crop_right,
                "top": crop_top,
                "bottom": crop_bottom,
            },
            "zones": zones_list,
            "quality": quality,
            "split_minutes": 0,
            "keep_original": keep_original in ("1", "on", "true", "True"),
        }
    )
    import json as _json

    await posts_repo.set_processing_config(post_id, _json.dumps(config, ensure_ascii=False))
    started = start_processing_job(post_id, config, keep_original=config["keep_original"])
    if not started:
        raise HTTPException(status_code=409, detail="Обработка уже идёт")
    log.info(
        "web: запущена обработка #%s (crop=%s zones=%d quality=%s keep_orig=%s, user=%s)",
        post_id, config["crop"], len(config["zones"]), config["quality"],
        config["keep_original"], _user,
    )
    return RedirectResponse(url=f"/processing/{post_id}", status_code=303)


@router.post("/web/processing/batch-skip")
async def web_processing_batch_skip(
    request: Request,
    post_ids: list[str] = Form(...),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Массовое «отправить без обработки» для выбранных чекбоксами постов (v0.4.75).

    Идемпотентно по каждому посту (require_marked=False — флаг мог быть снят,
    пока страница открыта, см. web_processing_skip). Посты, у которых прямо
    сейчас идёт обработка, пропускаются с ошибкой в лог — пачка не падает.
    После каждого поста — архивация (как в одиночном skip, v0.4.72).
    """
    from app.services.archive import archive_post_after_processing

    skipped: list[int] = []
    blocked: list[int] = []
    for raw in post_ids[:500]:
        try:
            post_id = int(str(raw).strip())
        except (ValueError, TypeError):
            continue
        try:
            p = await _get_processing_post(post_id, require_marked=False)
        except HTTPException:
            continue  # пост уже удалён — не повод ронять всю пачку
        if p.get("processing_status") == "processing" or _processing_running(post_id):
            blocked.append(post_id)
            continue
        await posts_repo.set_processing_flags(
            post_id, needs_processing=False, processing_status="skipped"
        )
        skipped.append(post_id)
        try:
            await archive_post_after_processing(post_id)
        except Exception as e:  # noqa: BLE001 — архивация одного поста не критична
            log.warning("web: архивация после batch-skip #%s не удалась: %s", post_id, e)
    if blocked:
        log.warning("web: batch-skip — пропущены (идёт обработка): %s", blocked)
    log.info(
        "web: batch-skip — %d постов без обработки (выбрано %d, user=%s)",
        len(skipped), len(post_ids), _user,
    )
    return RedirectResponse(url="/processing", status_code=303)


@router.post("/web/processing/{post_id}/skip")
async def web_processing_skip(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """«Отправить без обработки»: снимаем блокировку отправки.

    v0.4.73: require_marked=False — пост мог потерять флаг «нужна обработка»
    пока страница была открыта (автоответ «Нет» в ЛС) — раньше это давало
    400 «Пост #N не помечен „нужна обработка“» (#2377). Операция идемпотентна.
    """
    p = await _get_processing_post(post_id, require_marked=False)
    if p.get("processing_status") == "processing" or _processing_running(post_id):
        raise HTTPException(status_code=409, detail="Обработка идёт — дождитесь завершения")
    await posts_repo.set_processing_flags(
        post_id, needs_processing=False, processing_status="skipped"
    )
    log.info("web: видео #%s отправится без обработки (user=%s)", post_id, _user)
    # v0.4.72: видео раньше не архивировалось на ингесте (ждало обработки) —
    # при «отправить без обработки» в архив уходит оригинал.
    try:
        from app.services.archive import archive_post_after_processing

        await archive_post_after_processing(post_id)
    except Exception as e:  # noqa: BLE001
        log.warning("web: архивация после skip #%s не удалась: %s", post_id, e)
    # v0.4.73: после skip пост исчезает со страницы обработки (needs_processing=0)
    # — возврат с редактора ведёт на список, иначе пользователь попадёт на 400.
    back = _redirect_back(request)
    if f"/processing/{post_id}" in str(back.headers.get("location", "")):
        return RedirectResponse(url="/processing", status_code=303)
    return back


@router.post("/web/processing/{post_id}/retry")
async def web_processing_retry(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """После failed/processed: вернуть в очередь обработки (с прежним конфигом)."""
    p = await _get_processing_post(post_id)
    if p.get("processing_status") == "processing" or _processing_running(post_id):
        raise HTTPException(status_code=409, detail="Обработка уже идёт")
    await posts_repo.set_processing_flags(
        post_id, needs_processing=True, processing_status="pending"
    )
    log.info("web: видео #%s снова в очереди обработки (user=%s)", post_id, _user)
    return _redirect_back(request)


@router.post("/web/processing/{post_id}/unmark")
async def web_processing_unmark(
    post_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Полностью снять флаг «нужна обработка» (скрыть со страницы обработки).

    v0.4.73: require_marked=False — идемпотентная операция, не падаем если
    флаг уже снят (см. _get_processing_post).
    """
    p = await _get_processing_post(post_id, require_marked=False)
    if p.get("processing_status") == "processing" or _processing_running(post_id):
        raise HTTPException(status_code=409, detail="Обработка идёт — дождитесь завершения")
    await posts_repo.set_processing_flags(
        post_id, needs_processing=False, processing_status="skipped"
    )
    log.info("web: флаг обработки снят с поста #%s (user=%s)", post_id, _user)
    # v0.4.72: как в skip — пост мог не быть архивирован на ингесте.
    try:
        from app.services.archive import archive_post_after_processing

        await archive_post_after_processing(post_id)
    except Exception as e:  # noqa: BLE001
        log.warning("web: архивация после unmark #%s не удалась: %s", post_id, e)
    return RedirectResponse(url="/processing", status_code=303)


# ---------------------------------------------------------------------------
# Настройки приложения (v0.4.69 → v0.4.83): отдельная вкладка в меню.
# v0.4.69: автоперезапуск контейнера + вопрос про обработку видео в ЛС.
# v0.4.83: вынесены с дашборда на отдельную страницу /settings, добавлены
# таймауты/лимиты попыток скачивания и отправки, пороги pHash, автоочистка
# файлов — значения хранятся в app_settings (БД), читаются через
# services/runtime_settings (DB > .env), применяются без перезапуска.
# ---------------------------------------------------------------------------


def _setting_int(raw: str | None, default: int, lo: int, hi: int) -> int:
    """int из формы с клампингом; пусто/мусор → default."""
    try:
        v = int(float(str(raw or "").strip()))
    except (ValueError, TypeError):
        return default
    return max(lo, min(v, hi))


def _setting_float(raw: str | None, default: float, lo: float, hi: float) -> float:
    """float из формы с клампингом (дробные секунды); пусто/мусор → default."""
    try:
        v = float(str(raw or "").strip())
    except (ValueError, TypeError):
        return default
    return max(lo, min(round(v, 2), hi))


@router.get("/settings")
async def page_settings(request: Request, _user: str = Depends(verify_web_user)) -> Any:
    """Страница настроек (v0.4.83): текущие значения (DB > .env) + объяснения."""
    from app.config.settings import settings as env_settings
    from app.repositories import app_settings as app_settings_repo
    from app.services import runtime_settings as rt

    # v0.4.85: версия yt-dlp (видео из X) — индикатор «почему не качает»:
    # X часто меняет API, старые версии перестают извлекать некоторые видео.
    ytdlp_version = "не установлен"
    try:
        import yt_dlp

        ytdlp_version = str(getattr(getattr(yt_dlp, "version", None), "__version__", "") or "")
        if not ytdlp_version:
            ytdlp_version = getattr(yt_dlp, "version__", "") or "?"
    except Exception:  # noqa: BLE001 — версия не критична для страницы
        pass

    ctx = {
        "request": request,
        "active_page": "settings",
        "msg": request.query_params.get("msg", ""),
        # --- Скачивание (worker) ---
        "s_download_timeout": await rt.worker_download_timeout_seconds(),
        "s_download_attempts": await rt.worker_max_attempts(),
        "s_retry_delay": await rt.worker_retry_delay_seconds(),
        "s_stale_timeout": await rt.worker_stale_timeout_minutes(),
        # --- Отправка (scheduler) ---
        "s_send_attempts": await rt.max_send_attempts(),
        "s_send_throttle": await rt.send_throttle_seconds(),
        "s_uncertain_delay": await rt.network_uncertain_retry_delay(),
        "s_notify_threshold": await app_settings_repo.get_notify_threshold(),
        # --- Дубликаты ---
        "s_phash_enabled": await rt.phash_enabled(),
        "s_phash_distance": await rt.phash_max_distance(),
        # --- Приём / файлы / служебное ---
        "s_ask_video_dm": await rt.ask_video_processing_dm(),
        "s_auto_delete_files": await rt.auto_delete_sent_files(),
        "s_restart_hours": await app_settings_repo.get("restart_interval_hours", "0"),
        "ytdlp_version": ytdlp_version,
        # .env-дефолты — подсказки «что было изначально»
        "env_download_timeout": env_settings.worker_download_timeout_seconds,
        "env_download_attempts": env_settings.worker_max_attempts,
        "env_send_attempts": env_settings.max_send_attempts,
        "env_send_throttle": env_settings.send_throttle_seconds,
        "env_phash_distance": env_settings.phash_max_distance,
    }
    return templates.TemplateResponse(request, "pages/settings.html", ctx)


@router.post("/web/settings/save")
async def web_settings_save(
    request: Request,
    # Скачивание
    download_timeout: str = Form(""),
    download_attempts: str = Form(""),
    retry_delay: str = Form(""),
    stale_timeout: str = Form(""),
    # Отправка
    send_attempts: str = Form(""),
    send_throttle: str = Form(""),
    uncertain_delay: str = Form(""),
    notify_threshold: str = Form(""),
    # Дубликаты
    phash_enabled: str | None = Form(None),
    phash_distance: str = Form(""),
    # Приём / файлы / служебное
    ask_video_processing_dm: str | None = Form(None),
    auto_delete_sent_files: str | None = Form(None),
    restart_interval_hours: str = Form("0"),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Сохранение настроек (v0.4.83): app_settings key-value, применение сразу.

    Все числовые значения клампятся в границы (см. runtime_settings) —
    кривой ввод не ломает отправку/скачивание. Пустое поле = значение
    по умолчанию из .env (для числовых полей формы всегда заполнены
    текущим значением, пусто бывает только при ручном POST).
    """
    from app.repositories import app_settings as app_settings_repo

    async def _set(key: str, value: str) -> None:
        await app_settings_repo.set(key, value)

    # --- Скачивание ---
    await _set("worker_download_timeout_seconds", str(_setting_int(download_timeout, 120, 5, 3600)))
    await _set("worker_max_attempts", str(_setting_int(download_attempts, 3, 1, 10)))
    await _set("worker_retry_delay_seconds", str(_setting_int(retry_delay, 30, 0, 3600)))
    await _set("worker_stale_timeout_minutes", str(_setting_int(stale_timeout, 30, 1, 1440)))
    # --- Отправка ---
    await _set("max_send_attempts", str(_setting_int(send_attempts, 3, 1, 10)))
    await _set("send_throttle_seconds", str(_setting_float(send_throttle, 1.1, 0.3, 120.0)))
    await _set("network_uncertain_retry_delay", str(_setting_float(uncertain_delay, 30.0, 1.0, 600.0)))
    await app_settings_repo.set_notify_threshold(_setting_int(notify_threshold, 5, 0, 1000))
    # --- Дубликаты ---
    await _set("phash_enabled", "1" if _checkbox(phash_enabled) else "0")
    await _set("phash_max_distance", str(_setting_int(phash_distance, 5, 0, 32)))
    # --- Приём / файлы / служебное ---
    await _set("ask_video_processing_dm", "1" if _checkbox(ask_video_processing_dm) else "0")
    await _set("auto_delete_sent_files", "1" if _checkbox(auto_delete_sent_files) else "0")
    try:
        hours = max(0, min(int(float(str(restart_interval_hours).strip() or "0")), 168))
    except (ValueError, TypeError):
        hours = 0
    await _set("restart_interval_hours", str(hours))

    log.info("web: настройки сохранены (user=%s): timeout=%s d_attempts=%s delay=%s, "
             "s_attempts=%s throttle=%s phash=%s/%s auto_del=%s",
             _user, download_timeout, download_attempts, retry_delay,
             send_attempts, send_throttle, _checkbox(phash_enabled), phash_distance,
             _checkbox(auto_delete_sent_files))
    return RedirectResponse(
        url="/settings?msg=" + _qs("Настройки сохранены — применяются сразу, без перезапуска"),
        status_code=303,
    )


# v0.4.85: обновление yt-dlp в работающем контейнере. X часто меняет API —
# старый yt-dlp перестаёт извлекать некоторые видео («перестал отправлять
# НЕКОТОРЫЕ видео, yt-dlp не смог извлечь медиа из твита»). Кнопка на
# /settings запускает pip install --upgrade yt-dlp; yt_dlp импортируется
# лениво (внутри функций парсера) — следующее скачивание пойдёт новой
# версией БЕЗ перезапуска бота. Контейнер работает от root (v0.4.73) —
# pip имеет право писать в site-packages.
_YTDLP_UPDATE_LOCK = asyncio.Lock()


def _ytdlp_current_version() -> str:
    try:
        import yt_dlp

        return str(getattr(yt_dlp.version, "__version__", "") or "?")
    except Exception:  # noqa: BLE001
        return "не установлен"


@router.post("/web/settings/update-ytdlp")
async def web_settings_update_ytdlp(
    request: Request, _user: str = Depends(verify_web_user)
) -> RedirectResponse:
    """Обновляет yt-dlp до последней версии с PyPI (кнопка на /settings)."""
    import sys

    before = _ytdlp_current_version()
    if _YTDLP_UPDATE_LOCK.locked():
        return RedirectResponse(
            url="/settings?msg=" + _qs("yt-dlp уже обновляется — дождитесь окончания"),
            status_code=303,
        )
    async with _YTDLP_UPDATE_LOCK:
        log.info("web: обновление yt-dlp запрошено (user=%s), было: %s", _user, before)
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=300)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                return RedirectResponse(
                    url="/settings?msg=" + _qs("Обновление yt-dlp не уложилось в 5 минут — прервано"),
                    status_code=303,
                )
            tail = (out or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
            after = _ytdlp_current_version()
            if proc.returncode == 0:
                log.info("web: yt-dlp обновлён %s → %s (user=%s)", before, after, _user)
                msg = f"yt-dlp обновлён: {before} → {after}. Новая версия применится к следующему скачиванию (без перезапуска)."
            else:
                log.warning("web: обновление yt-dlp упало (code=%s): %s", proc.returncode, tail)
                msg = f"Обновление yt-dlp не удалось (код {proc.returncode}). Последние строки pip: {' | '.join(tail)}"
        except Exception as e:  # noqa: BLE001
            log.error("web: обновление yt-dlp упало: %s", e, exc_info=True)
            msg = f"Обновление yt-dlp не удалось: {e}"
    return RedirectResponse(url="/settings?msg=" + _qs(msg), status_code=303)


# ---------------------------------------------------------------------------
# Gelbooru в вебе (v0.4.75): дублирует раздел бота (подписки, новые посты,
# blacklist) отдельной вкладкой — то же, что /menu → Gelbooru, но в браузере.
# Данные те же таблицы (tag_subscriptions, gelbooru_seen_posts,
# gelbooru_blacklist_tags), действия те же сервисы — бот и веб не конфликтуют.
# ---------------------------------------------------------------------------

# v0.4.78: сколько карточек «Новых постов» на странице — селект 50/75/100.
GELBOORU_PER_PAGE_DEFAULT = 50
GELBOORU_PER_PAGE_CHOICES = (50, 75, 100)


def _gelbooru_pp(raw: str | int | None) -> int:
    """Санитизация per_page из форм/URL: мусор → дефолт (v0.4.80).

    Выбор размера страницы теперь пробрасывается через POST-редиректы
    (отправка/скип/догрузка) — раньше он терялся и сбрасывался на 50.
    """
    try:
        v = int(str(raw).strip())
    except (ValueError, TypeError):
        return GELBOORU_PER_PAGE_DEFAULT
    return v if v in GELBOORU_PER_PAGE_CHOICES else GELBOORU_PER_PAGE_DEFAULT


def _gelbooru_new_url(msg: str, per_page: int = GELBOORU_PER_PAGE_DEFAULT, sub_id: int | None = None) -> str:
    """URL вкладки «Новые посты» с сохранением per_page и фильтра подписки (v0.4.80)."""
    url = f"/gelbooru?tab=new&per_page={_gelbooru_pp(per_page)}"
    if sub_id:
        url += f"&sub_id={int(sub_id)}"
    return url + "&msg=" + _qs(msg)


async def _gelbooru_admin_user_id() -> int | None:
    """user_id для подписок, создаваемых из веба.

    Веб-аутентификация — HTTP Basic (не tg), своего users-ряд тут нет.
    Берём первого admin'а из users (в проде он всегда есть — бот создаёт при
    /start); если пользователей нет вовсе — None: user_id подписки — FK на
    users, создание из веба недоступно до первого /start в боте.
    """
    try:
        from app.repositories import users as users_repo

        users = await users_repo.list_users()
        for u in users:
            if u.get("role") == "admin":
                return int(u["id"])
        if users:
            return int(users[0]["id"])
    except Exception as e:  # noqa: BLE001
        log.warning("gelbooru: не удалось найти пользователя: %s", e)
    return None


@router.get("/gelbooru")
async def page_gelbooru(
    request: Request,
    tab: str = "new",
    page: int = 1,
    sub_id: int | None = None,
    per_page: int = GELBOORU_PER_PAGE_DEFAULT,
    msg: str | None = None,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Страница «Gelbooru» (v0.4.75): новые посты, подписки, blacklist.

    ?tab=new|subs|blacklist, ?page= — пагинация новых постов,
    ?sub_id= — фильтр новых постов по подписке, ?msg= — флеш-сообщение,
    ?per_page= — карточек на странице (v0.4.78, 50/75/100; мусор → 50).
    """
    from app.repositories import gelbooru_subs as gs_repo
    from app.repositories import subscriptions as subs_repo

    if tab not in ("new", "subs", "blacklist"):
        tab = "new"
    # v0.4.78: размер страницы приходит из селекта тулбара; не-число или
    # значение вне списка → дефолт (мусорный ?per_page=999 не раздует страницу)
    if per_page not in GELBOORU_PER_PAGE_CHOICES:
        per_page = GELBOORU_PER_PAGE_DEFAULT

    new_total = await gs_repo.count_new_posts_all()
    sent_total = await gs_repo.count_sent_posts_all()

    # --- Новые посты (с пагинацией) ---
    seen: list[dict[str, Any]] = []
    seen_total = 0
    pages = 1
    page = max(1, page)
    if tab == "new":
        seen_total = new_total if sub_id is None else await gs_repo.count_new_posts(sub_id)
        pages = max(1, math.ceil(seen_total / per_page))
        page = max(1, min(page, pages))
        seen = await gs_repo.list_new_posts_all(
            limit=per_page,
            offset=(page - 1) * per_page,
            subscription_id=sub_id,
        )

    # --- Подписки (+ новые посты, + имена очередей) ---
    subs: list[dict[str, Any]] = []
    if tab == "subs":
        subs = await subs_repo.list_subscriptions(active_only=False)
        queues = await queues_repo.list_queues(active_only=True)
        queues_by_id = {q["id"]: q["name"] for q in queues}
        for s in subs:
            s["new_count"] = await gs_repo.count_new_posts(s["id"])
            s["queue_name"] = queues_by_id.get(s.get("default_queue_id"))

    # --- Очереди для формы «Отправить» и формы подписки ---
    queues = await queues_repo.list_queues(active_only=True)
    blacklist = await gs_repo.list_blacklist_tags() if tab == "blacklist" else []

    # Активные подписки (v0.4.80): карточка «⬇ Загрузить ещё» на вкладке
    # «Новые посты» получила СЕЛЕКТ подписки — раньше без фильтра догружались
    # старые посты сразу ВСЕХ подписок; теперь выбирается конкретная
    # («Все подписки» — явный пункт в конце списка).
    active_subs: list[dict[str, Any]] = []
    if tab == "new":
        active_subs = await subs_repo.list_subscriptions(active_only=True)
    subs_any = bool(active_subs)

    ctx = {
        "request": request,
        "active_page": "gelbooru",
        "tab": tab,
        "msg": msg,
        "sub_id": sub_id,
        "new_total": new_total,
        "sent_total": sent_total,
        "seen": seen,
        "seen_total": seen_total,
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "per_page_choices": GELBOORU_PER_PAGE_CHOICES,
        "subs": subs,
        "queues": queues,
        "blacklist": blacklist,
        "subs_any": subs_any,
        "active_subs": active_subs,
    }
    return templates.TemplateResponse(request, "pages/gelbooru.html", ctx)


@router.post("/web/gelbooru/subs/create")
async def web_gelbooru_sub_create(
    request: Request,
    tags: str = Form(""),
    check_interval_hours: str = Form("6"),
    notify_interval_minutes: str = Form("60"),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Создание подписки Gelbooru из веба (аналог FSM бота)."""
    from app.repositories import subscriptions as subs_repo

    tag_list = [t for t in (tags or "").split() if t]
    if not tag_list:
        return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs("Теги не могут быть пустыми"), status_code=303)
    try:
        hours = max(1, min(int(float(check_interval_hours)), 168))
    except (ValueError, TypeError):
        hours = 6
    try:
        minutes = max(0, min(int(float(notify_interval_minutes)), 1440))
    except (ValueError, TypeError):
        minutes = 60

    owner_id = await _gelbooru_admin_user_id()
    if owner_id is None:
        return RedirectResponse(
            url="/gelbooru?tab=subs&msg=" + _qs(
                "В БД нет пользователей — сделайте /start в боте, затем создайте подписку"
            ),
            status_code=303,
        )
    try:
        sub_id = await subs_repo.create_subscription(
            user_id=owner_id,
            site="gelbooru",
            tags=tag_list,
            check_interval_hours=hours,
            notify_interval_minutes=minutes,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("web: gelbooru create sub: %s", e)
        return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs(f"Ошибка создания: {e}"), status_code=303)
    log.info("web: gelbooru подписка #%s создана (tags=%s, user=%s)", sub_id, tag_list, _user)
    return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs(f"Подписка #{sub_id} создана"), status_code=303)


@router.post("/web/gelbooru/subs/{sub_id}/edit")
async def web_gelbooru_sub_edit(
    sub_id: int,
    request: Request,
    check_interval_hours: str = Form("6"),
    notify_interval_minutes: str = Form("60"),
    default_queue_id: str = Form("0"),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Правка подписки: интервалы проверки/уведомлений + очередь по умолчанию."""
    from app.repositories import subscriptions as subs_repo

    sub = await subs_repo.get_subscription(sub_id)
    if sub is None:
        raise HTTPException(status_code=404, detail=f"Подписка #{sub_id} не найдена")
    try:
        hours = max(1, min(int(float(check_interval_hours)), 168))
    except (ValueError, TypeError):
        hours = int(sub.get("check_interval_hours") or 6)
    try:
        minutes = max(0, min(int(float(notify_interval_minutes)), 1440))
    except (ValueError, TypeError):
        minutes = int(sub.get("notify_interval_minutes") or 60)
    try:
        qid = int(default_queue_id)
    except (ValueError, TypeError):
        qid = 0

    try:
        await subs_repo.set_check_interval(sub_id, hours)
    except ValueError as e:
        return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs(str(e)), status_code=303)
    await subs_repo.set_notify_interval(sub_id, minutes)
    await subs_repo.set_default_queue(sub_id, None if qid == 0 else qid)
    log.info("web: gelbooru подписка #%s обновлена (check=%sч notify=%sмин queue=%s, user=%s)",
             sub_id, hours, minutes, qid, _user)
    return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs(f"Подписка #{sub_id} обновлена"), status_code=303)


@router.post("/web/gelbooru/subs/{sub_id}/toggle")
async def web_gelbooru_sub_toggle(
    sub_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Вкл/выкл подписку (is_active)."""
    from app.repositories import subscriptions as subs_repo

    sub = await subs_repo.get_subscription(sub_id)
    if sub is None:
        raise HTTPException(status_code=404, detail=f"Подписка #{sub_id} не найдена")
    new_active = not bool(sub.get("is_active"))
    await subs_repo.set_active(sub_id, new_active)
    log.info("web: gelbooru подписка #%s %s (user=%s)", sub_id, "включена" if new_active else "выключена", _user)
    return RedirectResponse(url="/gelbooru?tab=subs", status_code=303)


@router.post("/web/gelbooru/subs/{sub_id}/delete")
async def web_gelbooru_sub_delete(
    sub_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Удаление подписки (seen-посты уходят по CASCADE)."""
    from app.repositories import subscriptions as subs_repo

    ok = await subs_repo.remove_subscription(sub_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Подписка #{sub_id} не найдена")
    log.info("web: gelbooru подписка #%s удалена (user=%s)", sub_id, _user)
    return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs(f"Подписка #{sub_id} удалена"), status_code=303)


@router.post("/web/gelbooru/subs/{sub_id}/check")
async def web_gelbooru_sub_check(
    sub_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Ручная проверка подписки прямо сейчас (check_subscription + mark_checked)."""
    from app.repositories import subscriptions as subs_repo
    from app.services.gelbooru_subscriptions import check_subscription

    sub = await subs_repo.get_subscription(sub_id)
    if sub is None:
        raise HTTPException(status_code=404, detail=f"Подписка #{sub_id} не найдена")
    try:
        new_count = await check_subscription(sub)
        await subs_repo.mark_checked(sub_id)
    except Exception as e:  # noqa: BLE001
        log.warning("web: gelbooru check #%s: %s", sub_id, e)
        return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs(f"Ошибка проверки: {e}"), status_code=303)
    log.info("web: gelbooru подписка #%s проверена вручную (+%d новых, user=%s)", sub_id, new_count, _user)
    return RedirectResponse(
        url="/gelbooru?tab=subs&msg=" + _qs(f"Проверено: {new_count} новых постов"), status_code=303
    )


@router.post("/web/gelbooru/subs/{sub_id}/more")
async def web_gelbooru_sub_more(
    sub_id: int,
    request: Request,
    pages: str = Form("1"),
    back_to: str = Form("subs"),
    per_page: str = Form(""),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """⬇ Догрузка СТАРЫХ постов подписки (backfill, v0.4.76).

    sub_id=0 — по всем активным подпискам (теперь ЯВНЫЙ выбор в селекте
    карточки, v0.4.80 — раньше без фильтра подписки кнопка молча грузила
    всех). pages — сколько страниц (по 100 постов) загрузить за раз.
    back_to — куда вернуться: 'subs' | 'new'. per_page — размер страницы
    «Новых постов» (сохраняется в редиректе, v0.4.80).
    """
    from app.repositories import subscriptions as subs_repo
    from app.services.gelbooru_subscriptions import load_more_all_subscriptions, load_more_posts

    try:
        n_pages = max(1, min(int(float(pages)), 10))
    except (ValueError, TypeError):
        n_pages = 1
    if back_to not in ("subs", "new"):
        back_to = "subs"
    pp = _gelbooru_pp(per_page)

    def _back(msg: str) -> RedirectResponse:
        if back_to == "new":
            return RedirectResponse(url=_gelbooru_new_url(msg, per_page=pp, sub_id=sub_id if sub_id > 0 else None), status_code=303)
        return RedirectResponse(url="/gelbooru?tab=subs&msg=" + _qs(msg), status_code=303)

    if sub_id == 0:
        r = await load_more_all_subscriptions(pages=n_pages)
        log.info("web: gelbooru backfill все подписки +%d постов (user=%s)", r["added"], _user)
        if r["added"] == 0 and r["errors"]:
            return _back("Ошибка загрузки (gelbooru API)")
        if r["added"] == 0:
            return _back("Старее постов не найдено (по всем подпискам)")
        return _back(f"Догружено {r['added']} старых постов по {r['subs']} подпискам")

    sub = await subs_repo.get_subscription(sub_id)
    if sub is None:
        return _back(f"Подписка #{sub_id} не найдена")
    r = await load_more_posts(sub, pages=n_pages)
    log.info("web: gelbooru backfill #%s +%d постов (user=%s)", sub_id, r["added"], _user)
    if r["error"]:
        return _back(f"Ошибка загрузки: {r['error']}")
    if r["empty"]:
        return _back("Больше постов по этим тегам не найдено (дошли до конца)")
    return _back(f"Догружено {r['added']} старых постов (страниц: {r['pages_loaded']})")


@router.post("/web/gelbooru/seen/{seen_id}/send")
async def web_gelbooru_seen_send(
    seen_id: int,
    request: Request,
    queue_id: str = Form("0"),
    per_page: str = Form(""),
    back_sub_id: str = Form(""),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Отправка seen-поста в очередь/Входящие (send_seen_post_to_queue)."""
    from app.services.gelbooru_subscriptions import send_seen_post_to_queue

    try:
        qid = int(queue_id)
    except (ValueError, TypeError):
        qid = 0
    target = None if qid == 0 else qid
    back_sub = _int_or_none(back_sub_id)
    try:
        post_pk = await send_seen_post_to_queue(seen_id, queue_id=target)
    except Exception as e:  # noqa: BLE001
        log.exception("web: gelbooru send seen #%s: %s", seen_id, e)
        return RedirectResponse(url=_gelbooru_new_url(f"Ошибка отправки: {e}", per_page=per_page, sub_id=back_sub), status_code=303)
    if post_pk is None:
        return RedirectResponse(
            url=_gelbooru_new_url("Не удалось отправить (пост уже обработан или нет URL)", per_page=per_page, sub_id=back_sub),
            status_code=303,
        )
    label = "Входящие" if target is None else f"очередь #{target}"
    log.info("web: gelbooru seen #%s → пост #%s (%s, user=%s)", seen_id, post_pk, label, _user)
    return RedirectResponse(
        url=_gelbooru_new_url(f"Отправлено в {label} (пост #{post_pk}) — worker скачает файл", per_page=per_page, sub_id=back_sub),
        status_code=303,
    )


@router.post("/web/gelbooru/seen/{seen_id}/skip")
async def web_gelbooru_seen_skip(
    seen_id: int,
    request: Request,
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Пропустить seen-пост (mark_ignored)."""
    from app.repositories import gelbooru_subs as gs_repo

    ok = await gs_repo.mark_ignored(seen_id)
    if not ok:
        return RedirectResponse(
            url="/gelbooru?tab=new&msg=" + _qs("Пост уже обработан или не найден"), status_code=303
        )
    log.info("web: gelbooru seen #%s пропущен (user=%s)", seen_id, _user)
    return _redirect_back(request)


@router.post("/web/gelbooru/seen/batch-send")
async def web_gelbooru_seen_batch_send(
    request: Request,
    seen_ids: list[str] = Form(...),
    queue_id: str = Form("0"),
    album: str | None = Form(None),
    per_page: str = Form(""),
    back_sub_id: str = Form(""),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Массовая отправка выбранных чекбоксами seen-постов (v0.4.77).

    album=on: посты объединяются в альбомы (по 10 — лимит Telegram
    send_media_group) с общим media_group_id; scheduler отправит их одним
    сообщением, если у очереди включены «Групп. альбомы» (group_albums).
    Без album — каждый пост отдельным сообщением, как одиночная кнопка.
    per_page/back_sub_id — сохранение размера страницы и фильтра подписки
    в редиректе (v0.4.80).
    """
    from app.services.gelbooru_subscriptions import send_seen_posts_batch

    try:
        qid = int(queue_id)
    except (ValueError, TypeError):
        qid = 0
    use_album = _checkbox(album)
    back_sub = _int_or_none(back_sub_id)

    ids: list[int] = []
    for raw in seen_ids[:500]:
        try:
            ids.append(int(str(raw).strip()))
        except (ValueError, TypeError):
            continue  # мусорные id игнорируем — пачку не роняем

    def _back(msg: str) -> RedirectResponse:
        return RedirectResponse(url=_gelbooru_new_url(msg, per_page=per_page, sub_id=back_sub), status_code=303)

    if not ids:
        return _back("Ничего не выбрано — отметьте посты чекбоксами")

    if use_album and qid == 0:
        return _back("Для альбома выберите конкретную очередь (не «Входящие»)")

    try:
        r = await send_seen_posts_batch(ids, queue_id=None if qid == 0 else qid, album=use_album)
    except ValueError as e:
        return _back(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("web: gelbooru batch-send: %s", e)
        return _back(f"Ошибка массовой отправки: {e}")

    sent, skipped, albums = len(r["sent"]), r["skipped"], r["albums"]
    label = f"очередь #{qid}" if qid else "Входящие"
    if sent == 0:
        return _back("Не отправлено ни одного поста (уже обработаны или без URL)")

    if use_album:
        msg = f"Отправлено {sent} постов как {albums} альбом(ов) → {label} — worker скачает файлы"
        # Подсказка: альбом уйдёт одним сообщением только при group_albums
        try:
            q = await queues_repo.get_queue(qid)
            if q is not None and not q.get("group_albums"):
                msg += (
                    f". Внимание: в очереди «{q['name']}» выключены «Групп. альбомы» — "
                    f"посты уйдут по одному; включите опцию в свойствах очереди"
                )
        except Exception as e:  # noqa: BLE001
            log.warning("web: batch-send group_albums check: %s", e)
    else:
        msg = f"Отправлено {sent} постов → {label} — worker скачает файлы"
    if skipped:
        msg += f" (пропущено: {skipped} — уже обработаны)"

    log.info(
        "web: gelbooru batch-send — %d постов → %s (album=%s, альбомов %d, пропущено %d, user=%s)",
        sent, label, use_album, albums, skipped, _user,
    )
    return _back(msg)


@router.post("/web/gelbooru/seen/batch-skip")
async def web_gelbooru_seen_batch_skip(
    request: Request,
    seen_ids: list[str] = Form(...),
    per_page: str = Form(""),
    back_sub_id: str = Form(""),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Массовый скип seen-постов, выбранных чекбоксами (v0.4.78).

    Кнопка «Пропустить выбранные (N)» в тулбаре — скипнуть сразу несколько,
    не тыкая «Пропустить» на каждой карточке. Идемпотентно по каждому посту:
    уже обработанные (status != 'new') молча игнорируются, мусорные id — тоже;
    пачка не падает. Возвращает msg «Пропущено N из M». per_page/back_sub_id —
    сохранение размера страницы и фильтра подписки в редиректе (v0.4.80).
    """
    from app.repositories import gelbooru_subs as gs_repo

    ids: list[int] = []
    for raw in seen_ids[:500]:
        try:
            ids.append(int(str(raw).strip()))
        except (ValueError, TypeError):
            continue  # мусорные id игнорируем — пачку не роняем

    back_sub = _int_or_none(back_sub_id)

    def _back(msg: str) -> RedirectResponse:
        return RedirectResponse(url=_gelbooru_new_url(msg, per_page=per_page, sub_id=back_sub), status_code=303)

    if not ids:
        return _back("Ничего не выбрано — отметьте посты чекбоксами")

    skipped = 0
    for seen_id in ids:
        if await gs_repo.mark_ignored(seen_id):
            skipped += 1
    msg = f"Пропущено {skipped} из {len(ids)} выбранных"
    log.info("web: gelbooru batch-skip — %d из %d (user=%s)", skipped, len(ids), _user)
    return _back(msg)


@router.post("/web/gelbooru/blacklist/add")
async def web_gelbooru_blacklist_add(
    request: Request,
    tag: str = Form(""),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Добавить тег в глобальный blacklist (исключается из ВСЕХ подписок)."""
    from app.repositories import gelbooru_subs as gs_repo

    clean = (tag or "").strip().lstrip("-").lower()
    if not clean:
        return RedirectResponse(url="/gelbooru?tab=blacklist&msg=" + _qs("Тег не может быть пустым"), status_code=303)
    try:
        rid = await gs_repo.add_blacklist_tag(clean)
    except Exception as e:  # noqa: BLE001
        return RedirectResponse(url="/gelbooru?tab=blacklist&msg=" + _qs(f"Ошибка: {e}"), status_code=303)
    if rid is None:
        return RedirectResponse(url="/gelbooru?tab=blacklist&msg=" + _qs(f"Тег «{clean}» уже в blacklist"), status_code=303)
    log.info("web: gelbooru blacklist + %s (user=%s)", clean, _user)
    return RedirectResponse(url="/gelbooru?tab=blacklist&msg=" + _qs(f"Тег «{clean}» добавлен"), status_code=303)


@router.post("/web/gelbooru/blacklist/remove")
async def web_gelbooru_blacklist_remove(
    request: Request,
    tag: str = Form(...),
    _user: str = Depends(verify_web_user),
) -> RedirectResponse:
    """Удалить тег из blacklist."""
    from app.repositories import gelbooru_subs as gs_repo

    ok = await gs_repo.remove_blacklist_tag(tag)
    if not ok:
        return RedirectResponse(url="/gelbooru?tab=blacklist&msg=" + _qs(f"Тег «{tag}» не найден"), status_code=303)
    log.info("web: gelbooru blacklist - %s (user=%s)", tag, _user)
    return RedirectResponse(url="/gelbooru?tab=blacklist", status_code=303)


@router.get("/web/gelbooru/preview")
async def web_gelbooru_preview(
    seen_id: int,
    _user: str = Depends(verify_web_user),
) -> Any:
    """Превью seen-поста через наш сервер (v0.4.75).

    Gelbooru блокирует хотлинкинг: <img src=preview_url> из браузера (Referer =
    наша страница) отдаёт отказ. Сервер скачивает превью с браузерным UA и
    Referer gelbooru.com (как бот в карточках) и кэширует в
    data/gelbooru_previews/<seen_id>.<ext>.
    """
    from fastapi.responses import Response

    from app.repositories import gelbooru_subs as gs_repo

    seen = await gs_repo.get_seen_post(seen_id)
    if seen is None or not seen.get("preview_url"):
        raise HTTPException(status_code=404, detail="Превью недоступно")
    url = str(seen["preview_url"])

    low = url.lower().split("?")[0]
    ext = ".jpg"
    for e in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        if low.endswith(e):
            ext = e
            break
    media_type = {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif",
    }.get(ext, "image/jpeg")

    cache_dir: Path | None = None
    try:
        from app.config.settings import settings

        cache_dir = Path(settings.data_dir) / "gelbooru_previews"
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log.warning("gelbooru preview: кэш недоступен: %s", e)
        cache_dir = None
    cache = (cache_dir / f"{seen_id}{ext}") if cache_dir is not None else None
    if cache is not None and cache.is_file() and cache.stat().st_size > 0:
        return FileResponse(str(cache), media_type=media_type)

    import aiohttp

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Referer": "https://gelbooru.com/",
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    raise HTTPException(status_code=502, detail=f"Gelbooru отдал HTTP {resp.status}")
                data = await resp.read()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — сеть/таймаут
        raise HTTPException(status_code=502, detail=f"Не удалось скачать превью: {e}") from e

    if cache is not None and data:
        try:
            cache.write_bytes(data)
        except OSError:
            pass
    return Response(content=data, media_type=media_type)
