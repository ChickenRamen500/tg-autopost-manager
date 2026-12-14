"""Тесты v0.4.80.

1) ДЕДУП ПОДПИСОК ПРОТИВ posts-ТАБЛИЦЫ (пересекающиеся подписки + расширение):
   пост, уже отправленный из Chrome-расширения или из веба (в т.ч. из уже
   УДАЛЁННОЙ подписки — её seen-строчки уходят по CASCADE, а posts-пост
   остаётся), больше НЕ показывается «новым» в других подписках:
   _ingest_posts гасит его сразу как 'sent' со ссылкой на существующий пост.
2) per_page и фильтр подписки СОХРАНЯЮТСЯ в POST-редиректах gelbooru-страниц
   (раньше выбор «100 на странице» сбрасывался на 50 после отправки/скипа).
"""

from conftest import run_with_db


async def _make_user_and_sub(tmp_path, tags=None, **sub_kwargs):
    """Создаёт пользователя и подписку, возвращает (sub_id, user_id)."""
    from app.repositories import subscriptions as subs_repo
    from app.repositories import users as users_repo

    user_id = await users_repo.add_user(tg_id=111222333, username="tester", role="admin")
    sub_id = await subs_repo.create_subscription(
        user_id=user_id,
        site="gelbooru",
        tags=tags or ["1girl", "solo"],
        **sub_kwargs,
    )
    return sub_id, user_id


def _api_post(post_id=9001, md5="a" * 32, file_url=None):
    """Пост в формате ответа gelbooru API (для _ingest_posts)."""
    return {
        "id": post_id,
        "md5": md5,
        "file_url": file_url or f"https://img3.gelbooru.com/images/aa/{md5}.jpg",
        "preview_url": f"https://img3.gelbooru.com/thumbnails/aa/{md5}.jpg",
        "tags": "1girl solo blue_hair",
        "rating": "safe",
    }


# ===========================================================================
# posts_repo.find_gelbooru_existing: пути матчинга
# ===========================================================================


def test_find_gelbooru_existing_match_paths(tmp_path):
    async def body():
        from app.repositories import posts as posts_repo

        # веб-пост: source_type='gelbooru', source_id=str(post_id), source_url=file_url
        web_url = "https://img3.gelbooru.com/images/aa/" + "b" * 32 + ".jpg"
        web_post = await posts_repo.create_post(
            source_type="gelbooru", source_id="9001", source_url=web_url,
            file_type="photo", status="new",
        )
        # пост расширения: source_type='gelbooru.com', source_id=source_url=file_url
        ext_url = "https://img3.gelbooru.com/images/cc/" + "c" * 32 + ".webm"
        ext_post = await posts_repo.create_post(
            source_type="gelbooru.com", source_id=ext_url, source_url=ext_url,
            file_type="video", status="pending",
        )

        # 1. по file_url (source_url веб-поста)
        assert (await posts_repo.find_gelbooru_existing(1, web_url, None))["id"] == web_post
        # 2. по file_url (source_id расширения)
        assert (await posts_repo.find_gelbooru_existing(2, ext_url, None))["id"] == ext_post
        # 3. по gelbooru post_id (source_id веб-поста)
        assert (await posts_repo.find_gelbooru_existing(9001, None, None))["id"] == web_post
        # 4. по file_unique_id (md5 после скачивания) — URL не совпадает вовсе
        assert (await posts_repo.find_gelbooru_existing(3, None, "c" * 32))["id"] == ext_post
        # 5. по md5 в ИМЕНИ файла — другой CDN-хост + query, тот же md5
        #    (md5 известен из ответа API, а file_url подписки указывает на другой хост)
        other_host = "https://img1.gelbooru.com/images/cc/" + "c" * 32 + ".webm?123"
        assert (await posts_repo.find_gelbooru_existing(4, other_host, "c" * 32))["id"] == ext_post

        # не-gelbooru посты не матчатся
        await posts_repo.create_post(
            source_type="xcom", source_id="9001", source_url="https://x.com/x",
            file_type="photo", status="new",
        )
        assert await posts_repo.find_gelbooru_existing(5, "https://x.com/x", "d" * 32) is None

    run_with_db(tmp_path, body)


def test_find_gelbooru_existing_ignores_dead_posts(tmp_path):
    async def body():
        from app.repositories import posts as posts_repo

        url = "https://img3.gelbooru.com/images/ee/" + "e" * 32 + ".jpg"
        await posts_repo.create_post(
            source_type="gelbooru", source_id="777", source_url=url,
            file_type="photo", status="failed",
        )
        await posts_repo.create_post(
            source_type="gelbooru.com", source_id=url, source_url=url,
            file_type="photo", status="duplicate",
        )
        # failed/duplicate — файл можно добавить заново
        assert await posts_repo.find_gelbooru_existing(777, url, "e" * 32) is None

    run_with_db(tmp_path, body)


# ===========================================================================
# gelbooru_subs.add_seen_post: статус sent + post_pk сразу
# ===========================================================================


def test_add_seen_post_with_sent_status(tmp_path):
    async def body():
        from app.repositories import gelbooru_subs as gs_repo

        sub_id, _ = await _make_user_and_sub(tmp_path)
        rid = await gs_repo.add_seen_post(
            subscription_id=sub_id, post_id=9001,
            file_unique_id="a" * 32, source_url="https://x/y.jpg",
            status="sent", post_pk=42,
        )
        assert rid is not None
        seen = await gs_repo.get_seen_post(rid)
        assert seen["status"] == "sent"
        assert seen["post_pk"] == 42
        assert seen["reviewed_at"] is not None
        # «новым» не показывается
        assert await gs_repo.count_new_posts(sub_id) == 0
        assert await gs_repo.list_new_posts(sub_id) == []
        # дефолт по-прежнему 'new'
        rid2 = await gs_repo.add_seen_post(subscription_id=sub_id, post_id=9002)
        assert (await gs_repo.get_seen_post(rid2))["status"] == "new"

    run_with_db(tmp_path, body)


# ===========================================================================
# _ingest_posts: подавление постов, уже отправленных из расширения
# ===========================================================================


def test_ingest_suppresses_extension_post(tmp_path):
    """Пост отправлен с сайта gelbooru (расширение) ДО чека подписки —
    подписка находит тот же файл, но НЕ показывает его «новым»."""
    async def body():
        from app.repositories import gelbooru_subs as gs_repo
        from app.repositories import posts as posts_repo
        from app.services.gelbooru_subscriptions import _ingest_posts

        sub_id, _ = await _make_user_and_sub(tmp_path)

        # расширение отправило пост (source_type='gelbooru.com', file_url в source_id/url)
        ext_url = "https://img3.gelbooru.com/images/aa/" + "a" * 32 + ".jpg"
        post_pk = await posts_repo.create_post(
            source_type="gelbooru.com", source_id=ext_url, source_url=ext_url,
            file_type="photo", status="new",
        )

        new_count = await _ingest_posts(sub_id, [_api_post(post_id=9001, md5="a" * 32, file_url=ext_url)])
        assert new_count == 0  # не показываем
        assert await gs_repo.count_new_posts_all() == 0

        # seen-строка создана сразу 'sent' со ссылкой на пост расширения
        seen = await gs_repo.find_by_post_and_subscription(sub_id, 9001)
        assert seen is not None
        assert seen["status"] == "sent"
        assert seen["post_pk"] == post_pk

    run_with_db(tmp_path, body)


def test_ingest_new_post_without_existing(tmp_path):
    """Поста нет в системе — обычное поведение: добавляется как 'new'."""
    async def body():
        from app.repositories import gelbooru_subs as gs_repo
        from app.services.gelbooru_subscriptions import _ingest_posts

        sub_id, _ = await _make_user_and_sub(tmp_path)
        new_count = await _ingest_posts(sub_id, [_api_post(post_id=9002, md5="f" * 32)])
        assert new_count == 1
        assert await gs_repo.count_new_posts(sub_id) == 1

    run_with_db(tmp_path, body)


def test_ingest_failed_post_shows_again(tmp_path):
    """posts-строка failed — файл можно добавить заново, подписка показывает."""
    async def body():
        from app.repositories import posts as posts_repo
        from app.services.gelbooru_subscriptions import _ingest_posts

        sub_id, _ = await _make_user_and_sub(tmp_path)
        url = "https://img3.gelbooru.com/images/aa/" + "a" * 32 + ".jpg"
        await posts_repo.create_post(
            source_type="gelbooru.com", source_id=url, source_url=url,
            file_type="photo", status="failed",
        )
        new_count = await _ingest_posts(sub_id, [_api_post(post_id=9001, md5="a" * 32, file_url=url)])
        assert new_count == 1

    run_with_db(tmp_path, body)


# ===========================================================================
# Сценарий пользователя: удалённая подписка → новая пересекающаяся подписка
# ===========================================================================


def test_deleted_subscription_dedup(tmp_path):
    """Пост загружался через подписку A (теги 1+2), отправлен в очередь,
    подписка A удалена (seen ушли CASCADE), создана подписка B (теги 3+4) —
    пост с тегами 1/2/3/4 НЕ показывается в B как новый."""
    async def body():
        from app.repositories import gelbooru_subs as gs_repo
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import _ingest_posts, send_seen_post_to_queue

        md5 = "a" * 32
        url = f"https://img3.gelbooru.com/images/aa/{md5}.jpg"

        # --- подписка A: пост найден и отправлен в очередь ---
        sub_a, _ = await _make_user_and_sub(tmp_path, tags=["tag_1", "tag_2"])
        assert await _ingest_posts(sub_a, [_api_post(post_id=9001, md5=md5, file_url=url)]) == 1
        seen = await gs_repo.find_by_post_and_subscription(sub_a, 9001)
        assert seen["status"] == "new"
        post_pk = await send_seen_post_to_queue(seen["id"], queue_id=None)
        assert post_pk is not None  # posts-пост создан (Входящие)

        # --- подписка A удалена: seen-строчки ушли CASCADE ---
        assert await subs_repo.remove_subscription(sub_a) is True
        assert await gs_repo.find_by_post_and_subscription(sub_a, 9001) is None

        # --- новая подписка B с ПЕРЕСЕКАЮЩИМИСЯ тегами (3+4) ---
        sub_b, _ = await _make_user_and_sub(tmp_path, tags=["tag_3", "tag_4"])
        new_count = await _ingest_posts(sub_b, [_api_post(post_id=9001, md5=md5, file_url=url)])
        assert new_count == 0, "пост уже в очереди — во второй подписке показывать нельзя"
        assert await gs_repo.count_new_posts(sub_b) == 0

        # seen-строка B связана с существующим постом (история + md5-дедуп)
        seen_b = await gs_repo.find_by_post_and_subscription(sub_b, 9001)
        assert seen_b["status"] == "sent"
        assert seen_b["post_pk"] == post_pk

    run_with_db(tmp_path, body)


def test_two_live_subscriptions_dedup_still_works(tmp_path):
    """Регресс: обе подписки живы — md5-дедуп seen_posts работает как раньше."""
    async def body():
        from app.repositories import gelbooru_subs as gs_repo
        from app.services.gelbooru_subscriptions import _ingest_posts

        sub_a, _ = await _make_user_and_sub(tmp_path, tags=["tag_1"])
        sub_b, _ = await _make_user_and_sub(tmp_path, tags=["tag_3"])
        post = _api_post(post_id=9001, md5="a" * 32)

        assert await _ingest_posts(sub_a, [post]) == 1
        # тот же md5 в другой подписке — не добавляется вообще
        assert await _ingest_posts(sub_b, [post]) == 0
        assert await gs_repo.find_by_post_and_subscription(sub_b, 9001) is None

    run_with_db(tmp_path, body)


# ===========================================================================
# Веб-редиректы: per_page + фильтр подписки сохраняются
# ===========================================================================


def test_web_batch_skip_keeps_per_page_and_sub(tmp_path):
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import gelbooru_subs as gs_repo
        from app.web.router import router

        sub_id, _ = await _make_user_and_sub(tmp_path)
        rid = await gs_repo.add_seen_post(subscription_id=sub_id, post_id=9001)

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            r = client.post(
                "/web/gelbooru/seen/batch-skip",
                data={
                    "seen_ids": [str(rid)],
                    "per_page": "100",
                    "back_sub_id": str(sub_id),
                },
                follow_redirects=False,
            )
            assert r.status_code == 303, r.text
            loc = r.headers["location"]
            assert "tab=new" in loc
            assert "per_page=100" in loc, f"per_page потерялся: {loc}"
            assert f"sub_id={sub_id}" in loc, f"фильтр подписки потерялся: {loc}"

            # мусорный per_page → дефолт 50, пачка не падает
            r2 = client.post(
                "/web/gelbooru/seen/batch-skip",
                data={"seen_ids": ["999999"], "per_page": "abc"},
                follow_redirects=False,
            )
            assert r2.status_code == 303
            assert "per_page=50" in r2.headers["location"]

    run_with_db(tmp_path, body)


def test_web_sub_more_keeps_per_page(tmp_path):
    async def body():
        from unittest.mock import AsyncMock, patch

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web.router import router

        app = FastAPI()
        app.include_router(router)
        fake = AsyncMock(return_value={
            "added": 0, "fetched": 0, "pages_loaded": 0, "empty": True, "error": None,
        })
        with patch("app.services.gelbooru_subscriptions.load_more_posts", new=fake):
            with TestClient(app) as client:
                r = client.post(
                    "/web/gelbooru/subs/7/more",
                    data={"pages": "1", "back_to": "new", "per_page": "75"},
                    follow_redirects=False,
                )
                assert r.status_code == 303, r.text
                loc = r.headers["location"]
                assert "tab=new" in loc
                assert "per_page=75" in loc, f"per_page потерялся: {loc}"
                assert "sub_id=7" in loc

    run_with_db(tmp_path, body)


def test_web_gelbooru_new_tab_has_load_more_select(tmp_path):
    """Карточка «Загрузить ещё» содержит селект подписки (v0.4.80): догружается
    выбранная подписка, «Все подписки» — отдельный явный пункт."""
    async def body():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.repositories import gelbooru_subs as gs_repo
        from app.web.router import router

        sub1, _ = await _make_user_and_sub(tmp_path, tags=["tag_1"])
        sub2, _ = await _make_user_and_sub(tmp_path, tags=["tag_2"])
        await gs_repo.add_seen_post(subscription_id=sub1, post_id=9001)
        await gs_repo.add_seen_post(subscription_id=sub2, post_id=9002)

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            html = client.get("/gelbooru?tab=new&per_page=50").text
            assert 'id="gb-more-sub"' in html, "селект подписки в «Загрузить ещё» отсутствует"
            assert "Все подписки" in html
            # action формы по умолчанию — первая активная подписка, не 0 (все)
            assert f'action="/web/gelbooru/subs/{sub1}/more"' in html
            # тулбар прилипает к верху
            assert "tgq-sticky-bar" in html

    run_with_db(tmp_path, body)
