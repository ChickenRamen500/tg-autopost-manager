"""Тесты v0.4.78: порядок выделения, batch-skip, размер страницы «Новых постов».

Покрытие:
- posts.get_next_pending: тайбрейкер id ASC при одинаковом created_at — пачка
  постов, созданная в одну секунду, уходит в порядке создания (= порядка
  выделения на странице), а не в произвольном порядке
- веб-роут /web/gelbooru/seen/batch-skip: массовый скип выбранных, идемпотентность,
  мусорные id, пустой выбор
- страница /gelbooru?tab=new: per_page 50/75/100 (мусорное значение → 50),
  пагинация сохраняет per_page
- рендер v0.4.78: бейджи-номера у чекбоксов, кнопка «Пропустить выбранные»,
  жёлтая кнопка «Пропустить» на карточке, выбор очереди/«Отправить» с карточек
  убраны, миниатюры object-fit: contain (не обрезаются), селект размера страницы
"""
from __future__ import annotations

from urllib.parse import unquote

# ===========================================================================
# Helper: пользователь + подписка + seen-посты (как в test_gelbooru_batch.py)
# ===========================================================================

FILE_URL = "https://img3.gelbooru.com/images/ab/ab12cd34ef56ab12cd34ef56ab12cd34.png"


async def _make_user_and_sub(tmp_path, tags=None):
    from app.repositories import subscriptions as subs_repo
    from app.repositories import users as users_repo

    user_id = await users_repo.add_user(tg_id=111222333, username="tester", role="admin")
    sub_id = await subs_repo.create_subscription(
        user_id=user_id,
        site="gelbooru",
        tags=tags or ["1girl", "solo"],
    )
    return sub_id, user_id


async def _add_seen(sub_id, gelbooru_post_id, *, source_url=None):
    from app.repositories import gelbooru_subs as gs_repo

    return await gs_repo.add_seen_post(
        sub_id,
        gelbooru_post_id,
        file_unique_id=f"{gelbooru_post_id:032x}",
        source_url=source_url or f"{FILE_URL}?v={gelbooru_post_id}",
        tags="1girl",
        rating="safe",
    )


async def _make_app():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web.router import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


# ===========================================================================
# Порядок очереди: тайбрейкер id ASC при одинаковом created_at
# ===========================================================================

def test_get_next_pending_tiebreaks_same_created_at(tmp_path):
    """Пачка постов с ОДИНАКОВЫМ created_at уходит строго по id (порядок создания).

    SQLite CURRENT_TIMESTAMP имеет разрешение до секунды — batch-send из 50
    постов получает один created_at. Без тайбрейкера id ASC порядок выдачи
    внутри пачки не определён, и посты уходили бы не в порядке выделения.
    """
    from conftest import run_with_db

    async def body():
        from app.db import get_db
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-1001111222344, "TieCh")
        qid = await queues_repo.create_queue(ch, "TieQ")
        pids = [
            await posts_repo.create_post(
                source_type="gelbooru", file_type="photo", queue_id=qid,
                status="pending", source_url=f"{FILE_URL}?p={i}",
            )
            for i in range(4)
        ]

        # Форсируем одинаковый created_at (как при реальном batch-create)
        db = get_db()
        cur = await db.execute(
            "UPDATE posts SET created_at = '2026-12-13 10:00:00' WHERE id IN "
            "(?, ?, ?, ?)",
            tuple(pids),
        )
        await db.commit()
        await cur.close()

        got = []
        for _ in range(4):
            p = await posts_repo.get_next_pending(qid)
            assert p is not None, "посты закончились раньше времени"
            got.append(p["id"])
            await posts_repo.update_status(p["id"], "sent")
        assert got == pids, f"порядок должен быть по id (созданию): {got} != {pids}"

    run_with_db(tmp_path, body)


# ===========================================================================
# Веб-роут /web/gelbooru/seen/batch-skip
# ===========================================================================

def test_batch_skip_endpoint_skips_selected(tmp_path):
    """3 валидных id + мусор → все 3 ignored, msg «Пропущено 3 из 3»."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        from app.repositories import gelbooru_subs as gs_repo

        ids = [await _add_seen(sub_id, 700 + i) for i in range(3)]
        client = await _make_app()
        resp = client.post(
            "/web/gelbooru/seen/batch-skip",
            data={"seen_ids": [str(ids[0]), "мусор", str(ids[1]), str(ids[2])]},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        loc = unquote(resp.headers["location"])
        assert "Пропущено 3 из 3" in loc
        assert await gs_repo.count_new_posts(sub_id) == 0

        # Повтор — идемпотентность: уже ignored, ничего нового не скипнуто
        resp2 = client.post(
            "/web/gelbooru/seen/batch-skip",
            data={"seen_ids": [str(i) for i in ids]},
            follow_redirects=False,
        )
        assert resp2.status_code == 303
        assert "Пропущено 0 из 3" in unquote(resp2.headers["location"])

    run_with_db(tmp_path, body)


def test_batch_skip_endpoint_garbage_and_empty(tmp_path):
    """Только мусорные id → «Ничего не выбрано», ничего не упало."""
    from conftest import run_with_db

    async def body():
        client = await _make_app()
        resp = client.post(
            "/web/gelbooru/seen/batch-skip",
            data={"seen_ids": ["abc", "", "12x"]},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "Ничего не выбрано" in unquote(resp.headers["location"])

    run_with_db(tmp_path, body)


# ===========================================================================
# Страница /gelbooru?tab=new: per_page (50/75/100)
# ===========================================================================

def test_gelbooru_page_per_page(tmp_path):
    """60 постов: дефолт 50 (2 страницы), per_page=75 — все на одной, мусор → 50."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        for i in range(60):
            await _add_seen(sub_id, 1000 + i)
        client = await _make_app()

        # Дефолт — 50 на странице, вторая страница существует.
        # Считаем data-for= — по одному бейджу на карточку (CSS/JS не считаются)
        r = client.get("/gelbooru?tab=new")
        assert r.status_code == 200
        assert r.text.count('class="tgq-gb-check-badge" data-for=') == 50
        assert "per_page=50&amp;page=2" in r.text  # пагинация сохраняет размер

        # 75 — все 60 на одной странице
        r75 = client.get("/gelbooru?tab=new&per_page=75")
        assert r75.status_code == 200
        assert r75.text.count('class="tgq-gb-check-badge" data-for=') == 60
        assert "per_page=75&amp;page=2" not in r75.text

        # 100 — тоже все
        r100 = client.get("/gelbooru?tab=new&per_page=100")
        assert r100.status_code == 200
        assert r100.text.count('class="tgq-gb-check-badge" data-for=') == 60

        # Мусорное значение → дефолт 50
        rbad = client.get("/gelbooru?tab=new&per_page=999")
        assert rbad.status_code == 200
        assert rbad.text.count('class="tgq-gb-check-badge" data-for=') == 50

        # Селект с тремя вариантами, текущий отмечен
        assert 'id="gb-per-page"' in r75.text
        assert '<option value="75" selected>75</option>' in r75.text

    run_with_db(tmp_path, body)


def test_gelbooru_page_sub_filter_keeps_per_page(tmp_path):
    """Фильтр по подписке: sub_id + per_page сохраняются в ссылках пагинации."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        for i in range(60):
            await _add_seen(sub_id, 2000 + i)
        client = await _make_app()
        r = client.get(f"/gelbooru?tab=new&sub_id={sub_id}&per_page=75")
        assert r.status_code == 200
        # Ссылка «Подписка #N» на карточке сохраняет и фильтр, и размер страницы
        assert f"sub_id={sub_id}&amp;per_page=75" in r.text

    run_with_db(tmp_path, body)


# ===========================================================================
# Рендер v0.4.78: карточки, тулбар, миниатюры
# ===========================================================================

def test_gelbooru_page_ui_v078(tmp_path):
    """Карточки: бейдж-номер, жёлтый скип, БЕЗ выбора очереди/«Отправить»;
    тулбар: «Пропустить выбранные»; миниатюры object-fit: contain."""
    from conftest import run_with_db

    async def body():
        sub_id, _ = await _make_user_and_sub(tmp_path)
        seen_id = await _add_seen(sub_id, 700)
        client = await _make_app()
        r = client.get("/gelbooru?tab=new")
        assert r.status_code == 200
        html = r.text

        # Порядок выделения: бейдж с data-for у каждого чекбокса
        assert f'class="tgq-gb-check-badge" data-for="{seen_id}"' in html
        # Миниатюры вписаны целиком, не обрезаны
        assert "object-fit: contain" in html
        assert "object-fit: cover" not in html
        # Массовый скип в тулбаре
        assert 'id="gb-batch-skip"' in html
        assert "/web/gelbooru/seen/batch-skip" in html
        assert 'id="gb-skip-count"' in html
        # Скип на карточке — заметная жёлтая кнопка на всю ширину
        assert "btn-warning w-100" in html
        # Выбор очереди и «Отправить» с карточек убраны (это в тулбаре сверху)
        assert '<select name="queue_id"' not in html
        assert f'action="/web/gelbooru/seen/{seen_id}/send"' not in html
        # Одиночный скип на карточке остался
        assert f'action="/web/gelbooru/seen/{seen_id}/skip"' in html
        # Подсказка про порядок выделения
        assert "порядковый номер выделения" in html

    run_with_db(tmp_path, body)
