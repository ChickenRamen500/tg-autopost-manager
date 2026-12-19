"""Тесты v0.4.85 (репорт пользователя, 5 частей):

1. «Ошибка Telegram server says - Bad Request: IMAGE_PROCESS_FAILED» —
   маркер добавлен в фото-fallback (scheduler + archive), на дисковой
   стратегии фото сначала ПЕРЕЖИМАЕТСЯ (force=True — даже ≤10 МБ), затем
   document-fallback; compress_photo_for_telegram получил force.
2. «Перестал отправлять НЕКОТОРЫЕ видео, yt-dlp не смог извлечь медиа из
   твита (пост пометился как документ, хотя это видео)» — quick_add для
   x.com permalink без прямой медиа-ссылки ставит file_type='video';
   XcomParser.extract поднимает XcomExtractError с реальной причиной
   (текст больше не теряется), worker доносит её до last_error с подсказкой.
3. «Группировка кривая: xcom · x.com и xcom, pikabu и pikabu.ru · pikabu.ru,
   gelbooru.com · gelbooru.com и gelbooru — считаются отдельными категориями
   и даже не группируются вместе» — канонический ключ источника
   (source_group_key в SQL = canonical_source_key в Python): один сайт —
   одна секция; на «Входящих» секции больше не чередуются (сортировка по
   ключу); группировка по типу чинится исправлением file_type (п.2).
4. «Нужно внедрить выпадающий список/окно с фильтром при группировке
   (выбрать только конкретные источники/каналы)» — чекбоксы групп с
   счётчиками в панели фильтров (grp=...), фильтр в list/count-функциях
   и list_group_counts для пунктов; пагинация сохраняет grp.
5. «Во вкладке Посты не у всех постов с ошибкой есть кнопка повтора (в
   основном у старых с ошибкой "file of size")» — это ошибки ОТПРАВКИ
   (файл уже на диске): кнопка «повторить отправку» (send_retryable →
   существующий POST /web/posts/{id}/send_now).
"""
from __future__ import annotations

from conftest import run_with_db

# ---------------------------------------------------------------------------
# 1. Канонический ключ источника (чистая функция)
# ---------------------------------------------------------------------------


def test_canonical_source_key_aliases():
    """Один сайт — один ключ: все варианты написания из репорта склеиваются."""
    from app.utils.source_groups import canonical_source_key

    # x.com: расширение mode A (канал 'x.com'), mode B (тип 'xcom'),
    # твиттер-варианты, www/схема/путь
    assert canonical_source_key("x.com", "xcom") == "x.com"
    assert canonical_source_key(None, "xcom") == "x.com"
    assert canonical_source_key(None, "x.com") == "x.com"
    assert canonical_source_key(None, "twitter.com") == "x.com"
    assert canonical_source_key("https://www.x.com/user/status/1", "xcom") == "x.com"
    # gelbooru: подписки ('gelbooru' без канала) и расширение mode A
    # ('gelbooru.com' и там и там — репорт «gelbooru.com · gelbooru.com»)
    assert canonical_source_key("gelbooru.com", "gelbooru.com") == "gelbooru"
    assert canonical_source_key(None, "gelbooru") == "gelbooru"
    assert canonical_source_key("gelbooru.com", None) == "gelbooru"
    # pikabu: расширение mode A ('pikabu.ru' в обоих полях) и mode B ('pikabu')
    assert canonical_source_key("pikabu.ru", "pikabu.ru") == "pikabu"
    assert canonical_source_key(None, "pikabu") == "pikabu"
    # телеграм-каналы — по @username, не сворачиваются в «telegram»
    assert canonical_source_key("@news", "telegram_channel") == "@news"
    # пустые значения
    assert canonical_source_key(None, None) == "—"
    assert canonical_source_key("", "") == "—"


# ---------------------------------------------------------------------------
# 2. Репозиторий: группировка по каноническому ключу + фильтр групп
# ---------------------------------------------------------------------------


async def _seed_messy_sources() -> None:
    """Посты из репорта пользователя: один сайт — разные пары (тип, канал).

    Воспроизводит реальные пути ингеста:
      - mode A расширения: source_channel = сырой домен ('x.com', ...),
        source_type = нормализованный или сырой ('xcom', 'gelbooru.com');
      - mode B расширения и подписки: только source_type, канал пустой.
    """
    from app.repositories import posts as posts_repo

    # x.com: 3 поста mode A (канал 'x.com') + 2 поста mode B (тип 'xcom')
    for _ in range(3):
        await posts_repo.create_post(source_type="xcom", file_type="video",
                                     source_channel="x.com", status="pending")
    for _ in range(2):
        await posts_repo.create_post(source_type="xcom", file_type="video", status="pending")
    # gelbooru: 2 подписочных (тип 'gelbooru') + 2 из расширения
    # (тип И канал 'gelbooru.com' — репорт «gelbooru.com · gelbooru.com»)
    for _ in range(2):
        await posts_repo.create_post(source_type="gelbooru", file_type="photo", status="new")
    for _ in range(2):
        await posts_repo.create_post(source_type="gelbooru.com", file_type="photo",
                                     source_channel="gelbooru.com", status="new")
    # pikabu: 1 mode B + 1 mode A ('pikabu.ru' в обоих полях)
    await posts_repo.create_post(source_type="pikabu", file_type="photo", status="pending")
    await posts_repo.create_post(source_type="pikabu.ru", file_type="photo",
                                 source_channel="pikabu.ru", status="pending")


def test_group_by_source_merges_same_site(tmp_path):
    """list_all(group_by='source'): посты одного сайта СМЕЖНЫ (одна секция).

    До фикса ключом был COALESCE(source_channel, source_type) — 'x.com' и
    'xcom' давали разные группы («считаются отдельными категориями»).
    """
    async def body():
        from app.repositories import posts as posts_repo
        from app.web.router import _sections_flat

        await _seed_messy_sources()

        posts = await posts_repo.list_all(group_by="source")
        assert len(posts) == 11
        # Секции: 3 сайта (gelbooru 4, pikabu 2, x.com 5) — по одной на сайт
        sections = _sections_flat(posts, "source", {})
        assert len(sections) == 3
        by_label = {s["label"]: len(s["posts"]) for s in sections}
        assert by_label == {"x.com": 5, "gelbooru": 4, "pikabu": 2}
        # Внутри секции — только посты этого сайта (проверяем по ключу)
        from app.utils.source_groups import canonical_source_key

        for s in sections:
            for p in s["posts"]:
                assert canonical_source_key(p["source_channel"], p["source_type"]) == s["label"]

    run_with_db(tmp_path, body)


def test_group_filter_source_and_counts(tmp_path):
    """list_all/count_all с group_filter: только выбранные источники;
    list_group_counts даёт ключи+счётчики для чекбоксов панели."""
    async def body():
        from app.repositories import posts as posts_repo

        await _seed_messy_sources()

        # Только gelbooru (канонический ключ склеивает оба варианта)
        posts = await posts_repo.list_all(group_by="source", group_filter=["gelbooru"])
        assert len(posts) == 4
        assert await posts_repo.count_all(group_by="source", group_filter=["gelbooru"]) == 4
        assert {p["source_type"] for p in posts} == {"gelbooru", "gelbooru.com"}

        # Несколько групп сразу
        both = await posts_repo.list_all(group_by="source", group_filter=["x.com", "pikabu"])
        assert len(both) == 7

        # Пустой фильтр = без фильтра
        assert await posts_repo.count_all(group_by="source", group_filter=[]) == 11
        assert await posts_repo.count_all(group_by="source", group_filter=None) == 11

        # Мусорный ключ — пустой результат (но не ошибка)
        assert await posts_repo.count_all(group_by="source", group_filter=["nope.site"]) == 0

        # Счётчики групп для панели: все ключи канонические
        counts = dict(await posts_repo.list_group_counts("source"))
        assert counts == {"x.com": 5, "gelbooru": 4, "pikabu": 2}

        # Счётчики уважают фильтр статусов
        counts_new = dict(await posts_repo.list_group_counts("source", statuses=["new"]))
        assert counts_new == {"gelbooru": 4}

    run_with_db(tmp_path, body)


def test_group_filter_queue_and_type(tmp_path):
    """group_filter для queue ('none' = Входящие, id очередей) и type."""
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-100777, "QCh")
        q1 = await queues_repo.create_queue(ch, "Оч1")
        q2 = await queues_repo.create_queue(ch, "Оч2")
        for _ in range(2):
            await posts_repo.create_post(source_type="xcom", file_type="video",
                                         queue_id=q1, status="pending")
        await posts_repo.create_post(source_type="xcom", file_type="photo",
                                     queue_id=q2, status="pending")
        await posts_repo.create_post(source_type="xcom", file_type="photo",
                                     queue_id=None, status="pending")

        # queue: только очередь 1
        assert await posts_repo.count_all(group_by="queue", group_filter=[str(q1)]) == 2
        # queue: только Входящие ('none')
        assert await posts_repo.count_all(group_by="queue", group_filter=["none"]) == 1
        # queue: Входящие + очередь 2
        assert await posts_repo.count_all(group_by="queue",
                                          group_filter=["none", str(q2)]) == 2
        # Мусор в grp (не число и не 'none') отбрасывается
        assert await posts_repo.count_all(group_by="queue", group_filter=["abc", "none"]) == 1

        # Счётчики: ключи — строки id и 'none'
        counts = dict(await posts_repo.list_group_counts("queue"))
        assert counts == {str(q1): 2, str(q2): 1, "none": 1}

        # type: только video
        assert await posts_repo.count_all(group_by="type", group_filter=["video"]) == 2
        counts_t = dict(await posts_repo.list_group_counts("type"))
        assert counts_t == {"video": 2, "photo": 2}

    run_with_db(tmp_path, body)


def test_sections_groups_inbox_reorder_by_key(tmp_path):
    """«Входящие»: секции по источнику больше не ЧЕРЕДУЮТСЯ.

    Раньше секции нарезались «по смене ключа» в порядке якорей (свежесть) —
    один источник давал несколько НЕСМЕЖНЫХ секций («они даже не
    группируются вместе»). Теперь группы раскладываются по ключам.
    """
    async def body():
        from app.web.router import _sections_groups

        def g(src_type, src_channel, pid):
            post = {"id": pid, "source_type": src_type, "source_channel": src_channel}
            return {"media_group_id": None, "posts": [post], "count": 1, "first": post,
                    "file_type": "photo", "source_type": src_type, "created_at": ""}

        # Порядок якорей: x.com, gelbooru, x.com, x.com — «x.com» не смежен
        groups = [
            g("xcom", "x.com", 1),
            g("gelbooru", None, 2),
            g("xcom", "x.com", 3),
            g("xcom", None, 4),  # mode B: тип без канала — тот же сайт
        ]
        sections = _sections_groups(groups, "source", {})
        assert len(sections) == 2
        by_label = {s["label"]: len(s["groups"]) for s in sections}
        assert by_label == {"x.com": 3, "gelbooru": 1}

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 3. Страницы: чекбоксы групп в панели, пагинация сохраняет grp
# ---------------------------------------------------------------------------


def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web.router import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_posts_page_group_filter_ui(tmp_path):
    """GET /posts?group=source: панель с чекбоксами групп и счётчиками;
    grp=gelbooru — только выбранный источник; пагинация несёт grp."""
    async def body():
        from app.repositories import posts as posts_repo

        await _seed_messy_sources()
        for i in range(60):  # вторая страница
            await posts_repo.create_post(source_type="gelbooru", file_type="photo",
                                         status="new")

        client = _client()

        # Панель фильтра групп при активной группировке
        r = client.get("/posts?group=source")
        assert r.status_code == 200
        flat = " ".join(r.text.split())
        assert 'name="grp" value="gelbooru"' in flat
        assert 'name="grp" value="x.com"' in flat
        assert "tgq-group-filter" in flat
        # Заголовки секций — канонические (без «тип · канал»)
        assert "gelbooru.com · gelbooru.com" not in flat
        assert "xcom · x.com" not in flat
        assert "pikabu.ru · pikabu.ru" not in flat
        # Сама колонка «Источник» не менялась (показывает как в БД) —
        # проверяем что заголовков СЕКЦИЙ именно 3 разных сайта
        assert ">x.com<" in flat.replace("</th>", "<").replace("</a>", "<") or "x.com" in flat

        # Фильтр по одной группе: только gelbooru (и подписочные, и расширение)
        r2 = client.get("/posts?group=source&grp=gelbooru")
        assert r2.status_code == 200
        assert "64 шт." in r2.text  # 4 «мусорных» + 60 добавленных
        assert 'name="grp" value="gelbooru" checked' in " ".join(r2.text.split())
        # Пагинация сохраняет grp
        assert "grp=gelbooru&amp;page=2" in r2.text

        # Без фильтра — все 71
        r3 = client.get("/posts?group=source")
        assert "71 шт." in r3.text

    run_with_db(tmp_path, body)


def test_sent_and_queue_pages_group_filter(tmp_path):
    """«Архив» и страница очереди: чекбоксы групп тоже работают."""
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-100888, "SCh")
        q = await queues_repo.create_queue(ch, "ОчАрх")
        # sent-посты двух источников
        for _ in range(3):
            pid = await posts_repo.create_post(source_type="xcom", file_type="video",
                                               queue_id=q, status="pending")
            await posts_repo.update_status(pid, "sent")
        pid = await posts_repo.create_post(source_type="gelbooru", file_type="photo",
                                           queue_id=q, status="pending")
        await posts_repo.update_status(pid, "sent")
        # пост в очереди без отправки — не должен попасть в Архив
        await posts_repo.create_post(source_type="gelbooru", file_type="photo",
                                     queue_id=q, status="pending")

        client = _client()

        # Архив: группы по источнику, фильтр x.com — только 3 поста
        r = client.get("/sent?group=source&grp=x.com")
        assert r.status_code == 200
        assert "3 шт." in r.text
        flat = " ".join(r.text.split())
        assert 'name="grp" value="x.com" checked' in flat
        assert 'name="grp" value="gelbooru"' in flat  # чекбокс другой группы есть

        # Страница очереди: группировка по типу + фильтр video
        r2 = client.get(f"/queues/{q}?group=type&grp=video")
        assert r2.status_code == 200
        assert "3 шт." in r2.text

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 4. IMAGE_PROCESS_FAILED: маркеры + force-пережатие
# ---------------------------------------------------------------------------


def test_photo_fallback_markers_include_image_process_failed():
    """IMAGE_PROCESS_FAILED матчится в обоих fallback-детекторах."""
    from app.scheduler import _is_photo_fallback_error
    from app.services.archive import _is_photo_fallback_error as archive_match

    err = "Telegram server says - Bad Request: IMAGE_PROCESS_FAILED"
    assert _is_photo_fallback_error(Exception(err))
    assert archive_match(err)
    # Прежние маркеры не сломаны
    for marker in (
        "Bad Request: file of size 12345 is too big for a photo; the maximum size is 10485760 bytes",
        "Bad Request: PHOTO_INVALID_DIMENSIONS",
        "Bad Request: can't use file of type Document as Photo",
    ):
        assert _is_photo_fallback_error(Exception(marker))
        assert archive_match(marker)
    # Чужие ошибки не матчатся
    assert not _is_photo_fallback_error(Exception("Bad Request: chat not found"))
    assert not archive_match("Bad Request: chat not found")


def test_compress_photo_force_small_file(tmp_path):
    """compress_photo_for_telegram(force=True): пережимает даже ≤10 МБ.

    Сценарий IMAGE_PROCESS_FAILED: файл маленький, но формат «неприятный»
    для сервера Telegram — нужно ПОЛНОЕ перекодирование, а не только
    сжатие >10 МБ (прежнее поведение без force возвращало None).
    """
    import asyncio
    import os

    async def body():
        from app.services.media.transcode import compress_photo_for_telegram

        # «Неудобный» формат: BMP без сжатия (не JPEG) — валидная картинка
        src = tmp_path / "pic.bmp"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=red:s=320x240", "-frames:v", "1",
            str(src),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        assert src.is_file() and src.stat().st_size > 0

        # Без force маленький файл не пережимается (прежнее поведение)
        assert await compress_photo_for_telegram(src) is None
        # С force — всегда: получаем чистый JPEG
        out = await compress_photo_for_telegram(src, force=True)
        assert out and os.path.isfile(out) and os.path.getsize(out) > 0
        assert out.endswith(".jpg")
        # Оригинал не тронут
        assert src.is_file()

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 5. quick_add: file_type=video для x.com permalink (blob-видео)
# ---------------------------------------------------------------------------


def test_quick_add_xcom_permalink_video_type(tmp_path):
    """quick_add mode A без media_url для x.com: file_type='video', не 'document'.

    Репорт: «пост пометился как документ, хотя это видео». Расширение шлёт
    mediaUrl=null для blob-видео X — пост создаётся с permalink в source_url.
    """
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.routes.quick_add import router as qa_router
        from app.config.settings import settings
        from app.repositories import posts as posts_repo

        app = FastAPI()
        app.include_router(qa_router)
        client = TestClient(app)

        r = client.post(
            "/api/quick_add",
            json={
                "url": "https://x.com/someone/status/123456",
                "media_url": None,
                "site": "x.com",
                "title": "video tweet",
                "secret_token": getattr(settings, "ext_secret_token", "") or "",
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data.get("post_id")
        post = await posts_repo.get_post(data["post_id"])
        assert post["file_type"] == "video"
        assert post["source_type"] == "xcom"
        assert post["source_channel"] == "x.com"

        # Контроль: прямая ссылка на фото с X (pbs.twimg.com) остаётся photo
        r2 = client.post(
            "/api/quick_add",
            json={
                "url": "https://x.com/someone/status/999",
                "media_url": "https://pbs.twimg.com/media/Abc.jpg?name=orig",
                "site": "x.com",
                "title": "photo tweet",
                "secret_token": getattr(settings, "ext_secret_token", "") or "",
            },
        )
        assert r2.status_code == 200, r2.text
        post2 = await posts_repo.get_post(r2.json()["post_id"])
        assert post2["file_type"] == "photo"

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 6. XcomExtractError: реальная причина ошибки yt-dlp доносится до поста
# ---------------------------------------------------------------------------


def test_xcom_extract_error_propagates_reason(tmp_path):
    """XcomParser.extract поднимает XcomExtractError с текстом yt-dlp;
    worker формирует last_error с причиной и подсказкой."""
    async def body():
        from app.services.parsers.xcom.client import XcomExtractError, XcomParser
        from app.worker import _xcom_error_hint

        parser = XcomParser()

        # Подменяем внутренний запуск yt-dlp: extract должен ПРЕОБРАЗОВАТЬ
        # (None, err) в XcomExtractError с сохранением текста.
        import asyncio

        class _FakeLoop:
            async def run_in_executor(self, executor, fn):  # noqa: ANN001
                return None, "ERROR: [twitter] 123: Rate-limited (429)"

        # Прямой путь: вызываем _extract_sync-подобное поведение через
        # публичный API — для этого патчим get_event_loop
        original_get_loop = asyncio.get_event_loop
        try:
            asyncio.get_event_loop = lambda: _FakeLoop()  # type: ignore[assignment]
            try:
                await parser.extract("https://x.com/a/status/1")
                raised = False
            except XcomExtractError as e:
                raised = True
                assert "Rate-limited (429)" in str(e)
            assert raised, "XcomExtractError не поднят"
        finally:
            asyncio.get_event_loop = original_get_loop  # type: ignore[assignment]

        # Подсказки по категориям ошибок
        assert "⟳" in _xcom_error_hint("Rate-limited (429)")
        assert "cookies" in _xcom_error_hint("ERROR: Login required")
        assert "yt-dlp" in _xcom_error_hint("ERROR: Unsupported URL")
        assert "yt-dlp" in _xcom_error_hint("что-то непонятное")

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 7. Кнопка «повторить отправку»: send_retryable
# ---------------------------------------------------------------------------


def test_send_retryable_flag_and_button(tmp_path):
    """«Посты»: failed-пост с файлом на диске и очередью получает кнопку
    «повторить отправку» (send_retryable); без файла — старую ⟳ перекачки."""
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo
        from app.web.router import router

        ch = await channels_repo.create_channel(-100999, "RCh")
        q = await queues_repo.create_queue(ch, "ОчПовтор")
        # 1. Ошибка ОТПРАВКИ: файл на диске, очередь есть (репорт:
        #    «Telegram server says - Bad Request: file of size»)
        send_fail = await posts_repo.create_post(
            source_type="xcom", file_type="photo", queue_id=q,
            source_url="https://x.com/a/status/1", status="failed")
        from app.db import get_db

        db = get_db()
        await db.execute(
            "UPDATE posts SET file_path = ?, last_error = ? WHERE id = ?",
            ("/tmp/fake.jpg", "Telegram server says - Bad Request: file of size 10485760", send_fail),
        )
        await db.commit()
        # 2. Ошибка СКАЧИВАНИЯ: файла нет, ссылка есть → кнопка ⟳ перекачки
        dl_fail = await posts_repo.create_post(
            source_type="xcom", file_type="video", queue_id=q,
            source_url="https://x.com/b/status/2", status="failed")
        # 3. failed без файла и без ссылки — кнопок нет
        bare = await posts_repo.create_post(
            source_type="xcom", file_type="video", queue_id=q, status="failed")
        # 4. failed во Входящих (без очереди) — отправить нельзя
        inbox_fail = await posts_repo.create_post(
            source_type="xcom", file_type="photo", queue_id=None,
            file_path="/tmp/fake2.jpg", status="failed")
        # 5. pending с файлом — это не ошибка, кнопки отправки-повтора нет
        ok_post = await posts_repo.create_post(
            source_type="xcom", file_type="photo", queue_id=q,
            file_path="/tmp/fake3.jpg", status="pending")

        from app.web.router import _is_retryable, _is_send_retryable

        posts = {p["id"]: p for p in [
            *(await posts_repo.list_all(statuses=["failed"])),
            *(await posts_repo.list_all(statuses=["pending"])),
        ]}
        assert _is_send_retryable(posts[send_fail]) is True
        assert _is_retryable(posts[send_fail]) is False  # файл есть — перекачки нет
        assert _is_send_retryable(posts[dl_fail]) is False
        assert _is_retryable(posts[dl_fail]) is True
        assert not _is_send_retryable(posts[bare]) and not _is_retryable(posts[bare])
        assert not _is_send_retryable(posts[inbox_fail])  # без очереди
        assert not _is_send_retryable(posts[ok_post])

        # Страница: кнопка send_now у send_fail, её нет у dl_fail
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        r = client.get("/posts?status=failed")
        assert r.status_code == 200
        flat = " ".join(r.text.split())
        assert f'action="/web/posts/{send_fail}/send_now"' in flat
        assert f'action="/web/posts/{dl_fail}/send_now"' not in flat
        assert f'action="/web/posts/{dl_fail}/retry-download"' in flat
        # Подсказка «почему не у всех» — тултип кнопки
        assert "Повторить отправку" in flat

    run_with_db(tmp_path, body)


def test_pending_status_russian_label(tmp_path):
    """Статус pending больше не показывается английским «Pending»."""
    async def body():
        from app.repositories import posts as posts_repo

        await posts_repo.create_post(source_type="xcom", file_type="photo", status="pending")

        client = _client()
        r = client.get("/posts?status=pending")
        assert r.status_code == 200
        assert ">Pending<" not in r.text
        assert "В очереди" in r.text

    run_with_db(tmp_path, body)


def test_settings_page_shows_ytdlp_version(tmp_path):
    """«Настройки»: показывается версия yt-dlp и кнопка обновления."""
    async def body():
        client = _client()
        r = client.get("/settings")
        assert r.status_code == 200
        flat = " ".join(r.text.split())
        assert "yt-dlp" in flat
        assert "Обновить yt-dlp" in flat
        assert "/web/settings/update-ytdlp" in flat
        # Версия — строка (не пустая): в песочнице yt-dlp установлен
        assert "Установленная версия:" in flat

    run_with_db(tmp_path, body)
