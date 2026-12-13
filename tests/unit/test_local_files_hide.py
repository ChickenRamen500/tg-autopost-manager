"""Тесты v0.4.79.

1) Браузер файлов скрывает не только отправленные файлы, но и добавленные
   в очередь/входящие (новый posts_repo.get_queued_file_paths + фильтр
   hide_sent эндпоинта /web/local_files/list теперь убирает и их).
2) Страница очереди /queues/{id} получила hover-превью постов —
   как во Входящих/Архиве (data-preview + tgq-preview-zone).
"""

from conftest import run_with_db


def test_get_queued_file_paths_statuses(tmp_path):
    """get_queued_file_paths: все не-отправленные статусы; sent не попадает.

    Файл считается «занятым», пока есть хоть один не-отправленный пост с ним:
    pending (в очереди — как при добавлении из веба), new (входящие/до скачивания),
    failed (упал, но пост в системе), duplicate/possible_duplicate. Отправленный
    (sent) в этот список НЕ входит — для него есть get_sent_file_paths.
    """
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch_id = await channels_repo.create_channel(-100222, "hide-test-channel")
        q_id = await queues_repo.create_queue(ch_id, "Очередь скрытия")

        # в очереди (pending) — как при добавлении из веба с выбором очереди
        q_path = str(tmp_path / "queue_video.mp4")
        await posts_repo.create_post(
            source_type="local_file", file_type="video", queue_id=q_id,
            file_path=q_path, source_url=q_path, status="pending",
        )
        # во входящих (new, queue_id NULL) — файл тоже занят
        inbox_path = str(tmp_path / "inbox_photo.jpg")
        await posts_repo.create_post(
            source_type="local_file", file_type="photo", queue_id=None,
            file_path=inbox_path, source_url=inbox_path, status="new",
        )
        # failed — отправка упала, но пост существует
        f_path = str(tmp_path / "failed.gif")
        await posts_repo.create_post(
            source_type="local_file", file_type="gif", file_path=f_path,
            status="failed",
        )
        # duplicate — помечен дубликатом, пост в системе
        d_path = str(tmp_path / "dup.png")
        await posts_repo.create_post(
            source_type="local_file", file_type="photo", file_path=d_path,
            status="duplicate",
        )
        # отправленный — в queued НЕ попадает
        s_path = str(tmp_path / "sent.jpg")
        await posts_repo.create_post(
            source_type="local_file", file_type="photo", file_path=s_path,
            status="sent",
        )
        # посты без файла (только tg_file_id) и с пустым путём — игнорируются
        await posts_repo.create_post(
            source_type="telegram", file_type="photo", tg_file_id="abc", status="pending",
        )
        await posts_repo.create_post(
            source_type="local_file", file_type="photo", file_path="", status="pending",
        )

        queued = set(await posts_repo.get_queued_file_paths())
        assert queued == {q_path, inbox_path, f_path, d_path}
        assert s_path not in queued

        # sent-метод не изменился: только реально отправленные
        sent = set(await posts_repo.get_sent_file_paths())
        assert sent == {s_path}
        assert q_path not in sent

        # тот же путь вторым постом — выдача без дублей (DISTINCT)
        await posts_repo.create_post(
            source_type="local_file", file_type="video", file_path=q_path,
            status="pending",
        )
        assert len(await posts_repo.get_queued_file_paths()) == 4

    run_with_db(tmp_path, body)


def test_web_local_files_list_hides_queued_and_sent(tmp_path):
    """/web/local_files/list: hide_sent=1 скрывает и «в очереди», и отправленные.

    Раньше скрывались только sent-файлы — файлы, добавленные в очередь,
    показывались снова и их можно было добавить повторно (дубликат поста).
    Кнопка «В sent/» (sent_files) по-прежнему только по реально отправленным.
    """
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.config.settings import settings
        from app.repositories import posts as posts_repo
        from app.web.router import router

        media = tmp_path / "media"
        media.mkdir(parents=True, exist_ok=True)
        (media / "a_free.jpg").write_bytes(b"JPGFREE")
        (media / "b_queued.jpg").write_bytes(b"JPGQUEUED")
        (media / "c_sent.jpg").write_bytes(b"JPGSENT")

        await posts_repo.create_post(
            source_type="local_file", file_type="photo", queue_id=None,
            file_path=str(media / "b_queued.jpg"), status="pending",
        )
        await posts_repo.create_post(
            source_type="local_file", file_type="photo",
            file_path=str(media / "c_sent.jpg"), status="sent",
        )

        _orig_media = settings.media_dir
        object.__setattr__(settings, "media_dir", media)
        try:
            app = FastAPI()
            app.include_router(router)
            with TestClient(app) as client:
                # hide_sent=1 (по умолчанию): виден только свободный файл
                r = client.get("/web/local_files/list?hide_sent=1")
                assert r.status_code == 200, r.text
                data = r.json()
                assert {f["name"] for f in data["files"]} == {"a_free.jpg"}
                assert data["total"] == 1
                assert data["queued_count"] == 1
                assert data["sent_count"] == 1

                # hide_sent=0: все три, флаги по типу поста
                data = client.get("/web/local_files/list?hide_sent=0").json()
                flags = {f["name"]: (f["sent"], f["queued"]) for f in data["files"]}
                assert flags["a_free.jpg"] == (False, False)
                assert flags["b_queued.jpg"] == (False, True)   # в очереди, не отправлен
                assert flags["c_sent.jpg"] == (True, False)
                # «В sent/»: только реально отправленный файл
                assert data["sent_files"] == ["c_sent.jpg"]
                assert len(data["files"]) == 3
        finally:
            object.__setattr__(settings, "media_dir", _orig_media)

    run_with_db(tmp_path, body)


def test_page_queue_detail_previews(tmp_path):
    """/queues/{id}: посты получили hover-превью, как во Входящих/Архиве.

    Строка поста с файлом/прямой ссылкой получает data-preview и ячейки
    tgq-preview-zone; пост без медиа (HTML-permalink) — не получает
    (панель не показывает сломанные превью).
    """
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo
        from app.web.router import router

        media_file = tmp_path / "q_photo.jpg"
        media_file.write_bytes(b"JPGQUEUE")

        ch_id = await channels_repo.create_channel(-100111, "test-channel")
        q_id = await queues_repo.create_queue(ch_id, "Очередь превью")

        p_file = await posts_repo.create_post(
            source_type="local_file", file_type="photo", queue_id=q_id,
            file_path=str(media_file), status="pending",
        )
        p_url = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo", queue_id=q_id,
            source_url="https://img3.gelbooru.com/images/a/b/cd.jpg", status="pending",
        )
        p_none = await posts_repo.create_post(
            source_type="xcom", file_type="photo", queue_id=q_id,
            source_url="https://x.com/some/status/123", status="pending",
        )

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            r = client.get(f"/queues/{q_id}")
            assert r.status_code == 200, r.text
            html = r.text

            # файл на диске → data-preview с эндпоинтом превью
            assert f'id="post-{p_file}"' in html
            assert f'data-preview=\'[{{"url": "/web/posts/{p_file}/preview"' in html
            # прямая ссылка → тоже превью (redirect на источник)
            assert f'data-preview=\'[{{"url": "/web/posts/{p_url}/preview"' in html
            # без медиа — атрибута нет
            assert f'id="post-{p_none}"' in html
            assert f'"/web/posts/{p_none}/preview"' not in html
            # зоны hover и подсказка
            assert "tgq-preview-zone" in html
            assert "Наведите курсор" in html

    run_with_db(tmp_path, body)
