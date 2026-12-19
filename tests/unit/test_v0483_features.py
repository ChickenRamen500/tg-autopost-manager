"""Тесты v0.4.83 (репорт пользователя, 4 части):

1. «Document as Photo» — сохраняется» → глубокий фикс: фото-документ теперь
   СКАЧИВАЕТСЯ из local Bot API и отправляется НАСТОЯЩИМ photo (пережатие >10 МБ),
   document — только fallback при неудаче. «Сжатие больших картинок» вернулось.
2. «на страницах очередей и входящих нет пагинации» → пагинация страницы
   очереди (list_queue_posts/count_queue_posts) и входящих по ГРУППАМ
   (list_inbox_grouped: альбом не разрывается между страницами).
3. «нужны кнопки "повторить загрузку" для "Лимит попыток: Timeout/Сетевая
   ошибка при скачивании"» → роуты retry-download (одиночный/группа/bulk):
   задача в очереди, статус new, защита от дублей, пропуск непригодных.
4. «настройки отдельной вкладкой + объяснения» → runtime-настройки
   (DB > .env, клампинг), отложенный ретрай скачивания (task_queue.next_run_at).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from conftest import run_with_db

BAD_DOC_AS_PHOTO = "Telegram server says - Bad Request: can't use file of type Document as Photo"


def _make_bot(**overrides):
    """Мок бота как в test_photo_document_fallback (v0.4.82)."""
    bot = MagicMock()
    for m in ("send_photo", "send_document", "send_video", "send_animation",
              "send_audio", "send_voice", "send_media_group", "send_message"):
        setattr(bot, m, AsyncMock(return_value=MagicMock()))
    for name, val in overrides.items():
        getattr(bot, name).side_effect = val
    return bot


# ---------------------------------------------------------------------------
# 1. Фото-документ → скачивание и отправка как photo (глубокий фикс)
# ---------------------------------------------------------------------------


def test_send_one_post_downloads_and_sends_as_photo(tmp_path):
    """РЕПОРТ (продолжение): фото-документ из ЛС. v0.4.82 отправлял его как
    document — «сжатие больших картинок перестало работать». v0.4.83:
    send_photo(file_id) падает «Document as Photo» → файл скачивается из
    local Bot API → отправляется send_photo(FSInputFile) НАСТОЯЩИМ фото.
    document-fallback не нужен."""
    from app.config.settings import settings

    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.scheduler import _send_one_post

        ch_id = await channels_repo.create_channel(-1000000000050, "DocPhotoFixCh")
        pid = await posts_repo.create_post(
            source_type="telegram_direct",
            file_type="photo",
            tg_file_id="doc_fid_v0483",
            file_unique_id="u_v0483_1",
            mime_type="image/jpeg",
        )
        post = await posts_repo.get_post(pid)
        channel = await channels_repo.get_channel(ch_id)

        # Реальный файл «в volume»: getFile вернёт путь до него
        src_file = tmp_path / "documents" / "file_7.jpg"
        src_file.parent.mkdir(parents=True, exist_ok=True)
        src_file.write_bytes(b"JPGDATA" * 100)

        file_info = MagicMock()
        file_info.file_path = str(src_file)

        bot = _make_bot()
        # 1-й вызов (file_id) — ошибка, 2-й (FSInputFile с диска) — успех
        bot.send_photo.side_effect = [Exception(BAD_DOC_AS_PHOTO), MagicMock()]
        bot.get_file = AsyncMock(return_value=file_info)

        orig_media_dir = settings.media_dir
        object.__setattr__(settings, "media_dir", tmp_path / "media")
        try:
            with patch("app.bot.runtime.get_bot", return_value=bot):
                await _send_one_post(post, channel)
        finally:
            object.__setattr__(settings, "media_dir", orig_media_dir)

        # Отправлен как photo с диска, НЕ как document
        assert bot.send_photo.await_count == 2
        bot.send_document.assert_not_awaited()
        from aiogram.types import FSInputFile

        second_kwargs = bot.send_photo.await_args_list[1].kwargs
        assert isinstance(second_kwargs.get("photo"), FSInputFile), (
            "второй вызов send_photo должен идти с файлом с диска (FSInputFile)"
        )
        # Файл зарегистрирован в БД — повторные отправки пойдут по файлу
        post2 = await posts_repo.get_post(pid)
        assert post2["file_path"] and post2["file_path"].endswith(".jpg")

    run_with_db(tmp_path, body)


def test_send_one_post_download_fails_falls_back_document(tmp_path):
    """Скачивание не удалось (getFile упал / volume недоступен) → прежний
    fallback v0.4.82: send_document с тем же file_id. Отправка не падает."""
    from app.config.settings import settings

    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.scheduler import _send_one_post

        ch_id = await channels_repo.create_channel(-1000000000051, "DocPhotoFixCh2")
        pid = await posts_repo.create_post(
            source_type="telegram_direct",
            file_type="photo",
            tg_file_id="doc_fid_v0483_2",
            file_unique_id="u_v0483_2",
            mime_type="image/jpeg",
        )
        post = await posts_repo.get_post(pid)
        channel = await channels_repo.get_channel(ch_id)

        bot = _make_bot(send_photo=Exception(BAD_DOC_AS_PHOTO))
        bot.get_file = AsyncMock(side_effect=RuntimeError("volume not mounted"))

        orig_media_dir = settings.media_dir
        object.__setattr__(settings, "media_dir", tmp_path / "media")
        try:
            with patch("app.bot.runtime.get_bot", return_value=bot):
                await _send_one_post(post, channel)
        finally:
            object.__setattr__(settings, "media_dir", orig_media_dir)

        bot.send_document.assert_awaited_once()
        args, kwargs = bot.send_document.await_args
        assert kwargs.get("document") == "doc_fid_v0483_2"

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 2. Пагинация: страница очереди + входящие (по группам)
# ---------------------------------------------------------------------------


def test_queue_posts_pagination(tmp_path):
    """count_queue_posts + list_queue_posts(offset): хвост очереди доступен."""
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch_id = await channels_repo.create_channel(-1000000000060, "PagCh")
        qid = await queues_repo.create_queue(ch_id, "PagQ")
        for i in range(7):
            await posts_repo.create_post(
                source_type="gelbooru", file_type="photo",
                source_url=f"https://x.com/{i}.jpg", queue_id=qid,
            )

        assert await posts_repo.count_queue_posts(qid) == 7
        assert await posts_repo.count_queue_posts(999999) == 0

        p1 = await posts_repo.list_queue_posts(qid, limit=3, offset=0)
        p2 = await posts_repo.list_queue_posts(qid, limit=3, offset=3)
        p3 = await posts_repo.list_queue_posts(qid, limit=3, offset=6)
        assert len(p1) == 3 and len(p2) == 3 and len(p3) == 1
        ids1 = {p["id"] for p in p1}
        ids2 = {p["id"] for p in p2}
        ids3 = {p["id"] for p in p3}
        assert not (ids1 & ids2) and not (ids2 & ids3) and not (ids1 & ids3)
        assert ids1 | ids2 | ids3 == set(range(1, 8))

    run_with_db(tmp_path, body)


def test_inbox_grouped_pagination_no_album_split(tmp_path):
    """Входящие: пагинация по ГРУППАМ — альбом не разрывается между страницами."""
    async def body():
        from app.repositories import posts as posts_repo

        # 2 альбома (3 и 2 поста) + 5 одиночных = 7 групп, 10 постов
        for i in range(3):
            await posts_repo.create_post(
                source_type="extension", file_type="photo",
                source_url=f"https://a.com/{i}.jpg", media_group_id="mgid_a",
            )
        for i in range(2):
            await posts_repo.create_post(
                source_type="extension", file_type="photo",
                source_url=f"https://b.com/{i}.jpg", media_group_id="mgid_b",
            )
        for i in range(5):
            await posts_repo.create_post(
                source_type="extension", file_type="photo",
                source_url=f"https://c.com/{i}.jpg",
            )

        g1, total = await posts_repo.list_inbox_grouped(limit=3, offset=0)
        assert total == 7
        assert len(g1) == 3
        g2, _ = await posts_repo.list_inbox_grouped(limit=3, offset=3)
        assert len(g2) == 3
        g3, _ = await posts_repo.list_inbox_grouped(limit=3, offset=6)
        assert len(g3) == 1

        seen_ids = []
        for g in g1 + g2 + g3:
            if g["media_group_id"]:
                # альбом ЦЕЛИКОМ на одной странице
                assert g["count"] in (2, 3), "альбом не должен рваться между страницами"
            seen_ids.extend(p["id"] for p in g["posts"])
        assert len(seen_ids) == 10, "все посты должны быть видны ровно один раз"
        assert len(set(seen_ids)) == 10
        # sent-посты не попадают во входящие
        await posts_repo.update_status(seen_ids[0], "sent")
        _, total2 = await posts_repo.list_inbox_grouped(limit=50, offset=0)
        assert total2 == 6

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 3. Кнопки «повторить загрузку» (роуты)
# ---------------------------------------------------------------------------


def test_retry_download_route_single(tmp_path):
    """POST /web/posts/{id}/retry-download: задача в очереди, статус new,
    last_error очищен; повторный POST не дублирует задачу."""
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import posts as posts_repo
        from app.repositories import task_queue as tq
        from app.web.router import router

        pid = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo",
            source_url="https://gelbooru.com/timeout.jpg",
        )
        await posts_repo.mark_failed(pid, "Лимит попыток: Timeout при скачивании")

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            resp = client.post(f"/web/posts/{pid}/retry-download", follow_redirects=False)
            assert resp.status_code == 303

            post = await posts_repo.get_post(pid)
            assert post["status"] == "new", "пост снова ждёт скачивания"
            assert not post["last_error"], "текст ошибки должен очиститься"
            assert await tq.has_queued_task(pid, "download")

            # Повторный клик — дублей задач нет
            resp = client.post(f"/web/posts/{pid}/retry-download", follow_redirects=False)
            assert resp.status_code == 303
            from app.db import get_db

            db = get_db()
            cur = await db.execute(
                "SELECT COUNT(*) FROM task_queue WHERE post_id = ? AND task_type = 'download'",
                (pid,),
            )
            row = await cur.fetchone()
            await cur.close()
            assert row[0] == 1, "дубликат download-задачи не создаётся"

    run_with_db(tmp_path, body)


def test_retry_download_route_skips_unsuitable(tmp_path):
    """Пост с файлом на диске (или без HTTP-ссылки) — перекачка не ставится."""
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import posts as posts_repo
        from app.repositories import task_queue as tq
        from app.web.router import router

        # Файл уже скачан
        p1 = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo",
            source_url="https://gelbooru.com/ok.jpg",
            file_path=str(tmp_path / "ok.jpg"),
        )
        # Нет HTTP-ссылки (ЛС-пост по file_id)
        p2 = await posts_repo.create_post(
            source_type="telegram_direct", file_type="photo",
            tg_file_id="fid_no_url", file_unique_id="u_nourl",
        )

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            assert client.post(f"/web/posts/{p1}/retry-download", follow_redirects=False).status_code == 303
            assert client.post(f"/web/posts/{p2}/retry-download", follow_redirects=False).status_code == 303

        assert not await tq.has_queued_task(p1, "download")
        assert not await tq.has_queued_task(p2, "download")

    run_with_db(tmp_path, body)


def test_retry_download_bulk_route(tmp_path):
    """POST /web/inbox/bulk-retry: одиночный пост + альбом одной пачкой."""
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import posts as posts_repo
        from app.repositories import task_queue as tq
        from app.web.router import router

        p1 = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo",
            source_url="https://gelbooru.com/one.jpg",
        )
        await posts_repo.mark_failed(p1, "Лимит попыток: Сетевая ошибка при скачивании")
        for i in range(2):
            await posts_repo.create_post(
                source_type="extension", file_type="photo",
                source_url=f"https://x.com/alb{i}.jpg", media_group_id="mgid_retry",
            )

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            resp = client.post(
                "/web/inbox/bulk-retry",
                data={"targets": [f"post:{p1}", "group:mgid_retry"]},
                follow_redirects=False,
            )
            assert resp.status_code == 303

        assert await tq.has_queued_task(p1, "download")
        group_posts = await posts_repo.find_posts_by_media_group_id("mgid_retry")
        for p in group_posts:
            assert await tq.has_queued_task(p["id"], "download")

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 4. Runtime-настройки + отложенный ретрай скачивания
# ---------------------------------------------------------------------------


def test_runtime_settings_db_overrides_env_and_clamps(tmp_path):
    """Настройки из БД перекрывают .env; кривые значения клампятся/дефолт."""
    async def body():
        from app.repositories import app_settings as app_settings_repo
        from app.services import runtime_settings as rt

        # Нет значения в БД → .env-дефолт
        assert await rt.max_send_attempts() == 3
        assert await rt.worker_retry_delay_seconds() == 30

        # Значение из БД перекрывает
        await app_settings_repo.set("max_send_attempts", "5")
        assert await rt.max_send_attempts() == 5

        # Клампинг сверху и снизу
        await app_settings_repo.set("max_send_attempts", "999")
        assert await rt.max_send_attempts() == 10
        await app_settings_repo.set("max_send_attempts", "0")
        assert await rt.max_send_attempts() == 1

        # Мусор → дефолт
        await app_settings_repo.set("max_send_attempts", "abc")
        assert await rt.max_send_attempts() == 3

        # Дробные секунды троттлинга
        await app_settings_repo.set("send_throttle_seconds", "2.5")
        assert await rt.send_throttle_seconds() == 2.5

        # Булевы
        await app_settings_repo.set("phash_enabled", "0")
        assert await rt.phash_enabled() is False
        await app_settings_repo.set("phash_enabled", "1")
        assert await rt.phash_enabled() is True

    run_with_db(tmp_path, body)


def test_task_queue_delayed_retry(tmp_path):
    """requeue(delay_seconds) → take_next не берёт задачу до наступления
    next_run_at; после «наступления» (сдвигаем назад) — берёт."""
    async def body():
        from app.db import get_db
        from app.repositories import posts as posts_repo
        from app.repositories import task_queue as tq

        pid = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo",
            source_url="https://gelbooru.com/delay.jpg",
        )
        tid = await tq.enqueue(pid, "download")

        task = await tq.take_next()
        assert task and task["attempts"] == 1

        await tq.requeue(tid, delay_seconds=60)
        assert await tq.take_next() is None, "задача не должна браться до истечения паузы"

        # «Время пришло»: двигаем next_run_at в прошлое
        db = get_db()
        await db.execute(
            "UPDATE task_queue SET next_run_at = datetime('now', '-1 minute') WHERE id = ?",
            (tid,),
        )
        await db.commit()

        task2 = await tq.take_next()
        assert task2 and task2["id"] == tid and task2["attempts"] == 2

    run_with_db(tmp_path, body)


def test_worker_retry_delay_integration(tmp_path, monkeypatch):
    """Worker: DownloadError → requeue с паузой (из настроек) → задача не
    подхватывается мгновенно (раньше попытки сгорали за секунды)."""
    async def body():
        from app.repositories import app_settings as app_settings_repo
        from app.repositories import posts as posts_repo
        from app.repositories import task_queue as tq
        from app.worker import process_one_task, reset_worker

        reset_worker()
        await app_settings_repo.set("worker_retry_delay_seconds", "60")

        async def fake_download(url, post_id, **kwargs):
            from app.services.media.downloader import DownloadError

            raise DownloadError("Timeout при скачивании")

        import app.services.media.downloader as dl

        monkeypatch.setattr(dl, "download_media", fake_download)

        pid = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo",
            source_url="https://gelbooru.com/slow.jpg", status="new",
        )
        tid = await tq.enqueue(pid, "download")

        handled = await process_one_task()
        assert handled is True
        from app.db import get_db

        db = get_db()
        cur = await db.execute("SELECT status, attempts, next_run_at FROM task_queue WHERE id = ?", (tid,))
        row = await cur.fetchone()
        await cur.close()
        assert row["status"] == "queued"
        assert row["attempts"] == 1
        assert row["next_run_at"] is not None, "пауза до следующей попытки должна быть выставлена"

        # Повторный process_one_task: задача «не подошла по времени» — не берётся
        handled2 = await process_one_task()
        assert handled2 is False, "отложенная задача не должна подхватываться сразу"
        post = await posts_repo.get_post(pid)
        assert post["status"] != "failed", "пост не должен упасть после первой же попытки"
        reset_worker()

    run_with_db(tmp_path, body)


def test_settings_page_and_save_route(tmp_path):
    """GET /settings отдаёт страницу; POST /web/settings/save пишет значения
    в app_settings (применяются без перезапуска)."""
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import app_settings as app_settings_repo
        from app.web.router import router

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            resp = client.get("/settings")
            assert resp.status_code == 200
            assert "Таймаут скачивания" in resp.text
            assert "На что влияет" in resp.text, "у каждой настройки — объяснение"

            resp = client.post(
                "/web/settings/save",
                data={
                    "download_timeout": "300",
                    "download_attempts": "5",
                    "retry_delay": "45",
                    "stale_timeout": "30",
                    "send_attempts": "4",
                    "send_throttle": "1.5",
                    "uncertain_delay": "60",
                    "notify_threshold": "3",
                    "phash_enabled": "on",
                    "phash_distance": "6",
                    "ask_video_processing_dm": "on",
                    "auto_delete_sent_files": "on",
                    "restart_interval_hours": "12",
                },
                follow_redirects=False,
            )
            assert resp.status_code == 303

            assert (await app_settings_repo.get("worker_download_timeout_seconds")) == "300"
            assert (await app_settings_repo.get("worker_max_attempts")) == "5"
            assert (await app_settings_repo.get("worker_retry_delay_seconds")) == "45"
            assert (await app_settings_repo.get("max_send_attempts")) == "4"
            assert (await app_settings_repo.get("send_throttle_seconds")) == "1.5"
            assert (await app_settings_repo.get_notify_threshold()) == 3
            assert (await app_settings_repo.get("phash_max_distance")) == "6"

            # Сохранённые значения видны на странице
            resp = client.get("/settings")
            assert resp.status_code == 200
            assert 'value="300"' in resp.text

    run_with_db(tmp_path, body)
