"""Тесты backfill старых постов Gelbooru («⬇ Загрузить ещё», v0.4.76).

Покрытие:
- subscriptions.set_backfill_pid: запись счётчика, кламп отрицательных
- gelbooru_subscriptions.load_more_posts: догрузка страниц pid >= backfill_pid,
  дедупликация, пустая страница (pid не двигается), ошибка API, кламп pages
- gelbooru_subscriptions.load_more_all_subscriptions: по всем активным подпискам
- keyboards: кнопка «⬇ Загрузить старые посты» в карточке подписки,
  «⬇ Загрузить ещё посты» в списке новых (gb:loadmore:<sub_id> / gb:loadmore:0)
"""
from __future__ import annotations

# ===========================================================================
# Helper: создать пользователя + подписку
# ===========================================================================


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


# ===========================================================================
# subscriptions.py: set_backfill_pid
# ===========================================================================


def test_set_backfill_pid_saves_value(tmp_path):
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import subscriptions as subs_repo

        # По умолчанию 0
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == 0

        changed = await subs_repo.set_backfill_pid(sub_id, 5)
        assert changed is True
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == 5

    run_with_db(tmp_path, body)


def test_set_backfill_pid_clamps_negative(tmp_path):
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import subscriptions as subs_repo

        await subs_repo.set_backfill_pid(sub_id, -3)
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == 0  # кламп в 0

    run_with_db(tmp_path, body)


# ===========================================================================
# gelbooru_subscriptions.load_more_posts
# ===========================================================================


def test_load_more_posts_adds_old_posts(tmp_path, monkeypatch):
    """Первый вызов: pid=0 → 2 поста добавлены, backfill_pid → 1."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path, tags=["1girl"])
        from app.repositories import gelbooru_subs as gs_repo
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import load_more_posts

        calls: list[tuple[int, int]] = []

        async def fake_search(query, pid=0, limit=50):
            calls.append((pid, limit))
            assert "1girl" in query
            assert limit == 100  # backfill всегда 100/страницу
            return [
                {"id": 200, "md5": "md5_200", "file_url": "https://x/200.jpg", "tags": "1girl", "rating": "safe"},
                {"id": 201, "md5": "md5_201", "file_url": "https://x/201.jpg", "tags": "1girl", "rating": "safe"},
            ]

        from app.services.parsers.gelbooru import client as gclient

        monkeypatch.setattr(gclient.gelbooru_client, "search_posts", fake_search)

        sub = await subs_repo.get_subscription(sub_id)
        r = await load_more_posts(sub, pages=1)

        assert r["error"] is None
        assert r["empty"] is False
        assert r["fetched"] == 2
        assert r["added"] == 2
        assert r["pages_loaded"] == 1
        assert calls == [(0, 100)]

        # Посты в seen_posts, счётчик pid сдвинулся
        assert await gs_repo.count_new_posts(sub_id) == 2
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == 1

    run_with_db(tmp_path, body)


def test_load_more_posts_dedup_known_posts(tmp_path, monkeypatch):
    """Страница из уже известных постов: added=0, но pid всё равно двигается."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path, tags=["1girl"])
        from app.repositories import gelbooru_subs as gs_repo
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import load_more_posts

        await gs_repo.add_seen_post(sub_id, 300, file_unique_id="md5_300")

        async def fake_search(query, pid=0, limit=50):
            return [{"id": 300, "md5": "md5_300", "file_url": "https://x/300.jpg"}]

        from app.services.parsers.gelbooru import client as gclient

        monkeypatch.setattr(gclient.gelbooru_client, "search_posts", fake_search)

        sub = await subs_repo.get_subscription(sub_id)
        r = await load_more_posts(sub, pages=1)

        assert r["added"] == 0
        assert r["fetched"] == 1
        assert r["pages_loaded"] == 1  # страница прогружена, пост дедупнут
        assert r["empty"] is False
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == 1

    run_with_db(tmp_path, body)


def test_load_more_posts_empty_page_keeps_pid(tmp_path, monkeypatch):
    """Пустая страница → empty=True, pid НЕ двигается (не пропускать страницу)."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path, tags=["1girl"])
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import load_more_posts

        async def fake_search(query, pid=0, limit=50):
            return []

        from app.services.parsers.gelbooru import client as gclient

        monkeypatch.setattr(gclient.gelbooru_client, "search_posts", fake_search)

        sub = await subs_repo.get_subscription(sub_id)
        r = await load_more_posts(sub, pages=2)

        assert r["empty"] is True
        assert r["added"] == 0
        assert r["pages_loaded"] == 0
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == 0  # не сдвинулся

    run_with_db(tmp_path, body)


def test_load_more_posts_api_error(tmp_path, monkeypatch):
    """Ошибка gelbooru API → result.error, вызывающий не падает."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path, tags=["1girl"])
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import load_more_posts

        async def fake_search(query, pid=0, limit=50):
            raise RuntimeError("api down")

        from app.services.parsers.gelbooru import client as gclient

        monkeypatch.setattr(gclient.gelbooru_client, "search_posts", fake_search)

        sub = await subs_repo.get_subscription(sub_id)
        r = await load_more_posts(sub, pages=1)

        assert r["error"] is not None
        assert r["added"] == 0
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == 0

    run_with_db(tmp_path, body)


def test_load_more_posts_pages_clamped_to_max(tmp_path, monkeypatch):
    """pages=99 клампится до BACKFILL_MAX_PAGES (защита от runaway)."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path, tags=["1girl"])
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import BACKFILL_MAX_PAGES, load_more_posts

        async def fake_search(query, pid=0, limit=50):
            return [{"id": 100 + pid, "md5": f"md5_{pid}", "file_url": f"https://x/{pid}.jpg"}]

        from app.services.parsers.gelbooru import client as gclient

        monkeypatch.setattr(gclient.gelbooru_client, "search_posts", fake_search)

        sub = await subs_repo.get_subscription(sub_id)
        r = await load_more_posts(sub, pages=99)

        assert r["pages_loaded"] == BACKFILL_MAX_PAGES
        sub = await subs_repo.get_subscription(sub_id)
        assert sub["backfill_pid"] == BACKFILL_MAX_PAGES

    run_with_db(tmp_path, body)


def test_load_more_posts_continues_from_backfill_pid(tmp_path, monkeypatch):
    """Второй вызов продолжает с сохранённого pid (без повторов страниц)."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path, tags=["1girl"])
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import load_more_posts

        seen_pids: list[int] = []

        async def fake_search(query, pid=0, limit=50):
            seen_pids.append(pid)
            return [{"id": 100 + pid, "md5": f"md5_{pid}", "file_url": f"https://x/{pid}.jpg"}]

        from app.services.parsers.gelbooru import client as gclient

        monkeypatch.setattr(gclient.gelbooru_client, "search_posts", fake_search)

        sub = await subs_repo.get_subscription(sub_id)
        await load_more_posts(sub, pages=1)
        assert seen_pids == [0]

        sub = await subs_repo.get_subscription(sub_id)
        await load_more_posts(sub, pages=1)
        assert seen_pids == [0, 1]  # продолжение, без повтора pid=0

    run_with_db(tmp_path, body)


def test_load_more_all_subscriptions(tmp_path, monkeypatch):
    """load_more_all_subscriptions: по всем АКТИВНЫМ подпискам, сумма added."""
    from conftest import run_with_db

    async def body():
        sub_id1, _ = await _make_user_and_sub(tmp_path, tags=["1girl"])
        sub_id2, _ = await _make_user_and_sub(tmp_path, tags=["solo"])
        from app.repositories import subscriptions as subs_repo
        from app.services.gelbooru_subscriptions import load_more_all_subscriptions

        async def fake_search(query, pid=0, limit=50):
            return [{"id": 400, "md5": f"md5_{query}", "file_url": "https://x/400.jpg"}]

        from app.services.parsers.gelbooru import client as gclient

        monkeypatch.setattr(gclient.gelbooru_client, "search_posts", fake_search)

        r = await load_more_all_subscriptions(pages=1)
        assert r["subs"] == 2
        assert r["added"] == 2
        assert r["errors"] == 0

        # Обе подписки продвинули pid
        for sid in (sub_id1, sub_id2):
            sub = await subs_repo.get_subscription(sid)
            assert sub["backfill_pid"] == 1

    run_with_db(tmp_path, body)


# ===========================================================================
# keyboards: кнопки «⬇ Загрузить ещё»
# ===========================================================================


def test_kb_sub_card_has_load_more_button():
    from app.bot.keyboards import builder as kb

    sub = {
        "id": 42,
        "tags": ["1girl"],
        "check_interval_hours": 6,
        "notify_interval_minutes": 60,
        "is_active": 1,
        "default_queue_id": None,
    }
    markup = kb.gelbooru_sub_card(sub)
    texts = [btn.text for row in markup.inline_keyboard for btn in row]
    callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "⬇ Загрузить старые посты" in texts
    assert "gb:sub:42:more" in callbacks


def test_kb_seen_list_load_more_single_sub():
    """can_load_more + sub_id → кнопка догрузки ЭТОЙ подписки."""
    from app.bot.keyboards import builder as kb

    items = [{"id": 1, "post_id": 10, "subscription_id": 7, "preview_url": "u", "rating": "safe", "tags_json": "[]"}]
    markup = kb.gelbooru_seen_list(items, sub_id=7, can_load_more=True)
    callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "gb:loadmore:7" in callbacks


def test_kb_seen_list_load_more_all_subs():
    """can_load_more без sub_id → gb:loadmore:0 (все активные подписки)."""
    from app.bot.keyboards import builder as kb

    markup = kb.gelbooru_seen_list([], sub_id=None, can_load_more=True)
    callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "gb:loadmore:0" in callbacks


def test_kb_seen_list_no_load_more_by_default():
    """Без can_load_more кнопки догрузки нет (обратная совместимость вызовов)."""
    from app.bot.keyboards import builder as kb

    markup = kb.gelbooru_seen_list([], sub_id=None)
    callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert not any(str(cb).startswith("gb:loadmore") for cb in callbacks)
