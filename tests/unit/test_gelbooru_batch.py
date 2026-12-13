"""Тесты массовой отправки seen-постов и синхронизации расширение ↔ веб (v0.4.77).

Покрытие:
- репозиторий gelbooru_subs.mark_seen_sent_by_match: матчинг по post_id /
  source_url / md5, помечаются только status='new'
- сервис: extract_gelbooru_post_id, extract_md5_from_gelbooru_file_url,
  sync_seen_posts_from_external (гасит seen при посте из расширения,
  не-gelbooru ссылки игнорирует)
- send_seen_post_to_queue: media_group_id прокидывается в posts-пост;
  дедуп против поста из расширения (find_gelbooru_by_file_url) — дубль не создаётся
- send_seen_posts_batch: одиночная отправка, альбом с общим media_group_id,
  чанки по 10 (лимит Telegram), альбом требует очередь, обработанные пропускаются
- веб-роут /web/gelbooru/seen/batch-send: редиректы с msg, мусорные id,
  отказ от альбома в «Входящие», group_albums-предупреждение
- API /api/quick_add: пост из расширения гасит совпадающие seen-посты
"""
from __future__ import annotations

from urllib.parse import unquote

# ===========================================================================
# Helper: пользователь + подписка + seen-посты
# ===========================================================================

MD5_A = "ee11aa22bb33cc44dd55ee66ff778899"  # 32 hex
MD5_B = "ab12cd34ef56ab12cd34ef56ab12cd34"
FILE_URL_A = f"https://img3.gelbooru.com/images/ee/{MD5_A}.jpg"
FILE_URL_B = f"https://img3.gelbooru.com/images/ab/{MD5_B}.png"
PAGE_URL_A = "https://gelbooru.com/index.php?page=post&s=view&id=777"


async def _make_user_and_sub(tmp_path, tags=None):
    """Создаёт пользователя и подписку, возвращает (sub_id, user_id)."""
    from app.repositories import subscriptions as subs_repo
    from app.repositories import users as users_repo

    user_id = await users_repo.add_user(tg_id=111222333, username="tester", role="admin")
    sub_id = await subs_repo.create_subscription(
        user_id=user_id,
        site="gelbooru",
        tags=tags or ["1girl", "solo"],
    )
    return sub_id, user_id


async def _add_seen(sub_id, gelbooru_post_id, *, md5=None, source_url=None):
    """Создаёт seen-пост, возвращает его id."""
    from app.repositories import gelbooru_subs as gs_repo

    return await gs_repo.add_seen_post(
        sub_id,
        gelbooru_post_id,
        file_unique_id=md5,
        source_url=source_url,
        tags="1girl",
        rating="safe",
    )


# ===========================================================================
# Репозиторий: mark_seen_sent_by_match
# ===========================================================================


def test_mark_seen_sent_by_match_by_post_id(tmp_path):
    """Совпадение по gelbooru post_id помечает seen как sent с post_pk."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo

        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        marked = await gs_repo.mark_seen_sent_by_match(555, post_id=777)
        assert marked == 1
        seen = await gs_repo.get_seen_post(seen_id)
        assert seen["status"] == "sent"
        assert seen["post_pk"] == 555

    run_with_db(tmp_path, body)


def test_mark_seen_sent_by_match_by_url_and_md5(tmp_path):
    """Совпадение по source_url и отдельно по md5 (без post_id в URL)."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo

        seen1 = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        seen2 = await _add_seen(sub_id, 778, md5=MD5_B, source_url=FILE_URL_B)

        # по URL
        assert await gs_repo.mark_seen_sent_by_match(600, source_url=FILE_URL_A) == 1
        s = await gs_repo.get_seen_post(seen1)
        assert s["status"] == "sent" and s["post_pk"] == 600

        # по md5 (пост из режима B — есть только дайджест файла)
        assert await gs_repo.mark_seen_sent_by_match(601, file_unique_id=MD5_B) == 1
        s = await gs_repo.get_seen_post(seen2)
        assert s["status"] == "sent" and s["post_pk"] == 601

    run_with_db(tmp_path, body)


def test_mark_seen_sent_by_match_only_new(tmp_path):
    """Уже обработанные (sent/ignored) не трогаются; без условий — 0."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo

        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        await gs_repo.mark_ignored(seen_id)
        assert await gs_repo.mark_seen_sent_by_match(555, post_id=777) == 0
        s = await gs_repo.get_seen_post(seen_id)
        assert s["status"] == "ignored"

        # без условий матчинга — 0, ничего не падает
        assert await gs_repo.mark_seen_sent_by_match(555) == 0

    run_with_db(tmp_path, body)


# ===========================================================================
# Сервис: парсинг URL/md5 + sync_seen_posts_from_external
# ===========================================================================


def test_extract_gelbooru_post_id():
    from app.services.gelbooru_subscriptions import extract_gelbooru_post_id

    assert extract_gelbooru_post_id(PAGE_URL_A) == 777
    assert extract_gelbooru_post_id("https://gelbooru.com/index.php?page=post&s=view&id=123456") == 123456
    assert extract_gelbooru_post_id("https://gelbooru.com/index.php?page=post&s=list&tags=1girl") is None
    assert extract_gelbooru_post_id("https://x.com/user/status/1") is None
    assert extract_gelbooru_post_id(None) is None
    assert extract_gelbooru_post_id("") is None


def test_extract_md5_from_gelbooru_file_url():
    from app.services.gelbooru_subscriptions import extract_md5_from_gelbooru_file_url

    assert extract_md5_from_gelbooru_file_url(FILE_URL_A) == MD5_A
    assert extract_md5_from_gelbooru_file_url(FILE_URL_A + "?x=1") == MD5_A
    # не-md5 имя файла → None
    assert extract_md5_from_gelbooru_file_url("https://img3.gelbooru.com/images/ee/photo.jpg") is None
    # sample/preview пути с коротким хэшем → None
    assert extract_md5_from_gelbooru_file_url("https://img3.gelbooru.com/samples/ab/abc.jpg") is None
    assert extract_md5_from_gelbooru_file_url(None) is None


def test_sync_seen_posts_from_external_marks_matching(tmp_path):
    """Пост из расширения (quick_add) гасит совпадающие new-посты подписок."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo
        from app.services.gelbooru_subscriptions import sync_seen_posts_from_external

        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        # 999 не совпадает — остаётся новым
        other_id = await _add_seen(sub_id, 999, md5="cc" * 16, source_url=FILE_URL_B)

        marked = await sync_seen_posts_from_external(
            555, page_url=PAGE_URL_A, media_url=FILE_URL_A,
        )
        assert marked == 1
        s = await gs_repo.get_seen_post(seen_id)
        assert s["status"] == "sent" and s["post_pk"] == 555
        o = await gs_repo.get_seen_post(other_id)
        assert o["status"] == "new"

    run_with_db(tmp_path, body)


def test_sync_seen_posts_from_external_by_file_md5(tmp_path):
    """Режим B (файл загружен): матчинг по дайджесту md5 файла."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo
        from app.services.gelbooru_subscriptions import sync_seen_posts_from_external

        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        marked = await sync_seen_posts_from_external(
            556, page_url="https://gelbooru.com/index.php?page=post&s=view&id=777",
            media_url=None, file_md5=MD5_A.upper(),  # регистр нормализуется
        )
        assert marked == 1
        s = await gs_repo.get_seen_post(seen_id)
        assert s["status"] == "sent" and s["post_pk"] == 556

    run_with_db(tmp_path, body)


def test_sync_seen_posts_from_external_ignores_other_sites(tmp_path):
    """Не-gelbooru ссылки (x.com/pixiv) не трогают seen-посты."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo
        from app.services.gelbooru_subscriptions import sync_seen_posts_from_external

        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        marked = await sync_seen_posts_from_external(
            555, page_url="https://x.com/user/status/123", media_url="https://pbs.twimg.com/media/x.jpg",
        )
        assert marked == 0
        s = await gs_repo.get_seen_post(seen_id)
        assert s["status"] == "new"

    run_with_db(tmp_path, body)


# ===========================================================================
# send_seen_post_to_queue: media_group_id + дедуп против расширения
# ===========================================================================


def test_send_seen_post_to_queue_sets_media_group_id(tmp_path):
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import posts as posts_repo
        from app.services.gelbooru_subscriptions import send_seen_post_to_queue

        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        mgid = "gelbooru:web:abc:0"
        post_pk = await send_seen_post_to_queue(seen_id, queue_id=None, media_group_id=mgid)
        assert post_pk is not None

        post = await posts_repo.get_post(post_pk)
        assert post["media_group_id"] == mgid

        # без альбома — media_group_id NULL (обратная совместимость)
        seen2 = await _add_seen(sub_id, 778, md5=MD5_B, source_url=FILE_URL_B)
        pk2 = await send_seen_post_to_queue(seen2)
        assert (await posts_repo.get_post(pk2))["media_group_id"] is None

    run_with_db(tmp_path, body)


def test_send_seen_post_to_queue_links_existing_extension_post(tmp_path):
    """Файл уже добавлен из расширения (gelbooru.com) — дубль не создаётся."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo
        from app.repositories import posts as posts_repo
        from app.services.gelbooru_subscriptions import send_seen_post_to_queue

        # Пост, созданный quick_add: source_type='gelbooru.com', file_url в source_id и source_url
        ext_pk = await posts_repo.create_post(
            source_type="gelbooru.com", file_type="photo",
            source_id=FILE_URL_A, source_url=FILE_URL_A, status="new",
        )
        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)

        post_pk = await send_seen_post_to_queue(seen_id, queue_id=None)
        assert post_pk == ext_pk  # слинковался с существующим, дубля нет

        seen = await gs_repo.get_seen_post(seen_id)
        assert seen["status"] == "sent" and seen["post_pk"] == ext_pk

        # Ни одного нового posts-поста не появилось
        rows = await posts_repo.find_by_source("gelbooru", str(777))
        assert not rows

    run_with_db(tmp_path, body)


# ===========================================================================
# send_seen_posts_batch: одиночная отправка и альбомы
# ===========================================================================


def test_send_seen_posts_batch_individual(tmp_path):
    """Без альбома: N постов → N posts-постов без media_group_id."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import posts as posts_repo
        from app.services.gelbooru_subscriptions import send_seen_posts_batch

        ids = [
            await _add_seen(sub_id, 700 + i, md5=f"{i:032x}", source_url=FILE_URL_A if i == 0 else f"{FILE_URL_B}?v={i}")
            for i in range(3)
        ]
        r = await send_seen_posts_batch(ids, queue_id=None)
        assert len(r["sent"]) == 3
        assert r["skipped"] == 0
        assert r["albums"] == 0
        for pk in r["sent"]:
            post = await posts_repo.get_post(pk)
            assert post["media_group_id"] is None
            assert post["queue_id"] is None

    run_with_db(tmp_path, body)


def test_send_seen_posts_batch_album_shares_mgid(tmp_path):
    """Альбом: все посты получают один media_group_id и очередь."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo
        from app.services.gelbooru_subscriptions import send_seen_posts_batch

        ch = await channels_repo.create_channel(-1001111222333, "AlbCh")
        qid = await queues_repo.create_queue(ch, "AlbQ", group_albums=True)

        ids = [
            await _add_seen(sub_id, 700 + i, md5=f"{i:032x}", source_url=f"{FILE_URL_B}?v={i}")
            for i in range(3)
        ]
        r = await send_seen_posts_batch(ids, queue_id=qid, album=True)
        assert len(r["sent"]) == 3
        assert r["albums"] == 1
        assert r["skipped"] == 0

        mgids = set()
        for pk in r["sent"]:
            post = await posts_repo.get_post(pk)
            assert post["queue_id"] == qid
            mgids.add(post["media_group_id"])
        assert len(mgids) == 1  # один альбом — один media_group_id
        assert mgids.pop().startswith("gelbooru:web:")

    run_with_db(tmp_path, body)


def test_send_seen_posts_batch_album_chunks_of_ten(tmp_path):
    """12 постов альбомом → 2 чанка (10+2) с разными media_group_id."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo
        from app.services.gelbooru_subscriptions import ALBUM_MAX_ITEMS, send_seen_posts_batch

        assert ALBUM_MAX_ITEMS == 10
        ch = await channels_repo.create_channel(-1001111222335, "ChunkCh")
        qid = await queues_repo.create_queue(ch, "ChunkQ", group_albums=True)

        ids = [
            await _add_seen(sub_id, 700 + i, md5=f"{i:032x}", source_url=f"{FILE_URL_B}?v={i}")
            for i in range(12)
        ]
        r = await send_seen_posts_batch(ids, queue_id=qid, album=True)
        assert len(r["sent"]) == 12
        assert r["albums"] == 2

        sizes: dict[str, int] = {}
        for pk in r["sent"]:
            post = await posts_repo.get_post(pk)
            sizes[post["media_group_id"]] = sizes.get(post["media_group_id"], 0) + 1
        assert sorted(sizes.values()) == [2, 10]

    run_with_db(tmp_path, body)


def test_send_seen_posts_batch_album_requires_queue(tmp_path):
    """Альбом в «Входящие» (queue_id=None) → ValueError."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.services.gelbooru_subscriptions import send_seen_posts_batch

        ids = [await _add_seen(sub_id, 701, md5=MD5_A, source_url=FILE_URL_A)]
        try:
            await send_seen_posts_batch(ids, queue_id=None, album=True)
            raise AssertionError("ожидали ValueError")
        except ValueError as e:
            assert "очередь" in str(e)

    run_with_db(tmp_path, body)


def test_send_seen_posts_batch_skips_processed(tmp_path):
    """Уже отправленный seen не роняет пачку — уходит в skipped."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo
        from app.services.gelbooru_subscriptions import send_seen_posts_batch

        done = await _add_seen(sub_id, 700, md5=MD5_A, source_url=FILE_URL_A)
        await gs_repo.mark_ignored(done)
        fresh = await _add_seen(sub_id, 701, md5=MD5_B, source_url=FILE_URL_B)

        r = await send_seen_posts_batch([done, fresh, 999999], queue_id=None)
        assert len(r["sent"]) == 1
        assert r["skipped"] == 2  # ignored + несуществующий

    run_with_db(tmp_path, body)


# ===========================================================================
# Веб-роут /web/gelbooru/seen/batch-send
# ===========================================================================


async def _make_app():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web.router import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_gelbooru_page_includes_batch_ui(tmp_path):
    """GET /gelbooru?tab=new рендерит чекбоксы, тулбар и обе кнопки."""

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        await _add_seen(sub_id, 700, md5=MD5_A, source_url=FILE_URL_A)

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web.router import router

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            resp = client.get("/gelbooru?tab=new")
            assert resp.status_code == 200
            html = resp.text
            assert "tgq-gb-check" in html  # чекбокс на карточке
            assert "gb-select-all" in html
            assert "gb-batch-send" in html
            assert "gb-batch-album" in html
            assert "/web/gelbooru/seen/batch-send" in html
            assert "gb-batch-queue" in html


def test_batch_send_endpoint_individual(tmp_path):
    """POST /web/gelbooru/seen/batch-send: 3 поста → 303 + msg, посты созданы."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import posts as posts_repo

        ids = [
            await _add_seen(sub_id, 700 + i, md5=f"{i:032x}", source_url=f"{FILE_URL_B}?v={i}")
            for i in range(3)
        ]
        client = await _make_app()
        resp = client.post(
            "/web/gelbooru/seen/batch-send",
            data={"seen_ids": [str(i) for i in ids], "queue_id": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "Отправлено 3 постов" in unquote(resp.headers["location"])
        assert (await posts_repo.count_by_status("new")) == 3

    run_with_db(tmp_path, body)


def test_batch_send_endpoint_album_creates_mgid(tmp_path):
    """album=1: посты в очереди с общим media_group_id + предупреждение про group_albums."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-1001111222334, "AlbCh")
        qid = await queues_repo.create_queue(ch, "AlbQ", group_albums=False)

        ids = [
            await _add_seen(sub_id, 700 + i, md5=f"{i:032x}", source_url=f"{FILE_URL_B}?v={i}")
            for i in range(3)
        ]
        client = await _make_app()
        resp = client.post(
            "/web/gelbooru/seen/batch-send",
            data={"seen_ids": [str(i) for i in ids], "queue_id": str(qid), "album": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        loc = unquote(resp.headers["location"])
        assert "альбом" in loc
        assert "Групп. альбомы" in loc  # предупреждение: в очереди grouping выключен

        rows = await posts_repo.list_queue_posts(qid)
        assert len(rows) == 3
        mgids = set()
        for p in rows:
            assert p["queue_id"] == qid
            mgids.add(p["media_group_id"])
        assert len(mgids) == 1

    run_with_db(tmp_path, body)


def test_batch_send_endpoint_album_in_inbox_rejected(tmp_path):
    """album=1 + queue_id=0 («Входящие») → отказ с понятным msg."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        seen_id = await _add_seen(sub_id, 700, md5=MD5_A, source_url=FILE_URL_A)
        client = await _make_app()
        resp = client.post(
            "/web/gelbooru/seen/batch-send",
            data={"seen_ids": [str(seen_id)], "queue_id": "0", "album": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "конкретную очередь" in unquote(resp.headers["location"])

    run_with_db(tmp_path, body)


def test_batch_send_endpoint_garbage_and_empty(tmp_path):
    """Мусорные id игнорируются; пустой набор после фильтра → «ничего не выбрано»."""
    from conftest import run_with_db

    async def body():
        client = await _make_app()
        resp = client.post(
            "/web/gelbooru/seen/batch-send",
            data={"seen_ids": ["abc", ""], "queue_id": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "Ничего не выбрано" in unquote(resp.headers["location"])

    run_with_db(tmp_path, body)


# ===========================================================================
# API /api/quick_add: синхронизация seen-постов
# ===========================================================================


def test_quick_add_syncs_seen_posts(tmp_path):
    """quick_add (расширение) гасит seen-пост с тем же gelbooru id/file_url."""
    from conftest import run_with_db

    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.routes.quick_add import router as api_router
        from app.repositories import gelbooru_subs as gs_repo

        sub_id, _ = await _make_user_and_sub(tmp_path)
        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)
        # другой пост — остаётся новым
        other_id = await _add_seen(sub_id, 999, md5="cc" * 16, source_url=FILE_URL_B)

        app = FastAPI()
        app.include_router(api_router)
        with TestClient(app) as client:
            resp = client.post(
                "/api/quick_add",
                json={
                    "url": PAGE_URL_A,
                    "media_url": FILE_URL_A,
                    "site": "gelbooru.com",
                    "tags": ["1girl"],
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is True
            assert not data.get("duplicate")
            post_pk = data["post_id"]

        s = await gs_repo.get_seen_post(seen_id)
        assert s["status"] == "sent"
        assert s["post_pk"] == post_pk
        o = await gs_repo.get_seen_post(other_id)
        assert o["status"] == "new"

    run_with_db(tmp_path, body)


def test_quick_add_duplicate_path_also_syncs(tmp_path):
    """Повторная отправка (duplicate) тоже гасит seen — файл уже в системе."""
    from conftest import run_with_db

    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.routes.quick_add import router as api_router
        from app.repositories import gelbooru_subs as gs_repo
        from app.repositories import posts as posts_repo

        sub_id, _ = await _make_user_and_sub(tmp_path)
        seen_id = await _add_seen(sub_id, 777, md5=MD5_A, source_url=FILE_URL_A)

        # пост уже существует (добавлен ранее через расширение)
        ext_pk = await posts_repo.create_post(
            source_type="gelbooru.com", file_type="photo",
            source_id=FILE_URL_A, source_url=FILE_URL_A, status="new",
        )

        app = FastAPI()
        app.include_router(api_router)
        with TestClient(app) as client:
            resp = client.post(
                "/api/quick_add",
                json={
                    "url": PAGE_URL_A,
                    "media_url": FILE_URL_A,
                    "site": "gelbooru.com",
                },
            )
            assert resp.status_code == 200
            assert resp.json()["duplicate"] is True

        s = await gs_repo.get_seen_post(seen_id)
        assert s["status"] == "sent"
        assert s["post_pk"] == ext_pk

    run_with_db(tmp_path, body)


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
