"""Тесты v0.4.84 (запрос пользователя, 2 части):

1. «На вкладках Посты/архив/входящие/в очередях добавить фильтры по статусу,
   но не список, а чекбоксы» — несколько статусов сразу (?status=a&status=b),
   выпадающий список на «Постах» заменён панелью чекбоксов; на «Архиве»
   чекбоксы ДОПОЛНЯЮТ стандартный вид (sent) другими статусами; во «Входящих»
   чекбокс «Отправлен» не показывается (отправленных там не бывает).
2. «добавить сортировку-группировку по очереди/источникам/типу/когда
   отправлен-добавлен» — group=queue|source|type (секции с заголовками),
   sort=created|sent + dir=asc|desc (при sent неотправленные всегда в конце);
   пагинация сохраняет все фильтры.

Плюс: старые одиночные ссылки ?status=new работают как раньше.
"""
from __future__ import annotations

from conftest import run_with_db


async def _set_sent_at(post_id: int, value: str) -> None:
    """Прямой UPDATE sent_at — в тесте нужны РАЗНЫЕ даты отправки."""
    from app.db import get_db

    db = get_db()
    await db.execute("UPDATE posts SET sent_at = ? WHERE id = ?", (value, post_id))
    await db.commit()


# ---------------------------------------------------------------------------
# 1. Репозиторий: мульти-статусы, группировки, сортировки
# ---------------------------------------------------------------------------


def test_list_all_multiple_statuses_and_count(tmp_path):
    """list_all/count_all: statuses=[new, failed] — оба статуса сразу (IN).

    Старый одиночный параметр status= продолжает работать (совместимость).
    """
    async def body():
        from app.repositories import posts as posts_repo

        for i in range(2):
            await posts_repo.create_post(source_type="xcom", file_type="photo", status="new")
        for i in range(3):
            await posts_repo.create_post(source_type="xcom", file_type="photo", status="pending")
        await posts_repo.create_post(source_type="xcom", file_type="photo", status="failed")

        both = await posts_repo.list_all(statuses=["new", "failed"])
        assert len(both) == 3
        assert {p["status"] for p in both} == {"new", "failed"}

        assert await posts_repo.count_all(statuses=["new", "failed"]) == 3
        assert await posts_repo.count_all(statuses=[]) == 6
        # Мусорные значения отбрасываются → фильтр не применяется
        assert await posts_repo.count_all(statuses=["trash"]) == 6

        # Совместимость со старым одиночным status=
        assert await posts_repo.count_all("pending") == 3
        legacy = await posts_repo.list_all(status="pending")
        assert len(legacy) == 3 and all(p["status"] == "pending" for p in legacy)

    run_with_db(tmp_path, body)


def test_list_all_sort_created_dir(tmp_path):
    """list_all: sort_dir=asc — старые сверху; по умолчанию свежие (desc)."""
    async def body():
        from app.repositories import posts as posts_repo

        ids = []
        for i in range(5):
            ids.append(await posts_repo.create_post(
                source_type="xcom", file_type="photo", status="pending"))

        fresh_first = await posts_repo.list_all()
        assert [p["id"] for p in fresh_first] == sorted(ids, reverse=True)

        old_first = await posts_repo.list_all(sort_by="created", sort_dir="asc")
        assert [p["id"] for p in old_first] == ids

    run_with_db(tmp_path, body)


def test_list_all_sort_sent_nulls_last(tmp_path):
    """list_all sort=sent: неотправленные (sent_at IS NULL) всегда в КОНЦЕ —
    и при desc (свежие отправленные сверху), и при asc (старые сверху)."""
    async def body():
        from app.repositories import posts as posts_repo

        p1 = await posts_repo.create_post(source_type="xcom", file_type="photo", status="pending")
        p2 = await posts_repo.create_post(source_type="xcom", file_type="photo", status="pending")
        p3 = await posts_repo.create_post(source_type="xcom", file_type="photo", status="pending")
        await posts_repo.update_status(p2, "sent")
        await posts_repo.update_status(p3, "sent")
        await _set_sent_at(p2, "2026-01-01 10:00:00")
        await _set_sent_at(p3, "2026-01-02 10:00:00")

        desc = await posts_repo.list_all(sort_by="sent", sort_dir="desc")
        assert [p["id"] for p in desc] == [p3, p2, p1]  # свежий sent, старый sent, потом NULL

        asc = await posts_repo.list_all(sort_by="sent", sort_dir="asc")
        assert [p["id"] for p in asc] == [p2, p3, p1]  # старый sent, свежий sent, потом NULL

    run_with_db(tmp_path, body)


def test_list_all_group_by_queue_source_type(tmp_path):
    """list_all group_by: очередь (NULL=Входящие первыми), источник
    (телеграм-каналы по @username, остальные по source_type), тип медиа."""
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-100111, "QCh")
        q = await queues_repo.create_queue(ch, "Основная")

        inbox_photo = await posts_repo.create_post(
            source_type="xcom", file_type="photo", status="new")
        await posts_repo.create_post(
            source_type="gelbooru", file_type="video", queue_id=q, status="pending")
        await posts_repo.create_post(
            source_type="gelbooru", file_type="photo", queue_id=q, status="pending")
        await posts_repo.create_post(
            source_type="telegram_channel", file_type="photo", queue_id=q,
            source_channel="@bbb", status="pending")
        await posts_repo.create_post(
            source_type="telegram_channel", file_type="photo", queue_id=q,
            source_channel="@aaa", status="pending")

        # По очереди: queue_id ASC → NULL (Входящие) первым, потом очередь
        by_queue = await posts_repo.list_all(group_by="queue")
        assert by_queue[0]["id"] == inbox_photo
        assert all(p["queue_id"] == q for p in by_queue[1:])

        # По источнику: ключ COALESCE(source_channel, source_type):
        # '@aaa' < '@bbb' < 'gelbooru' < 'xcom' (алфавит)
        by_source = await posts_repo.list_all(group_by="source")
        keys = [(p.get("source_channel") or p["source_type"]) for p in by_source]
        assert keys == sorted(keys)
        assert keys[0] == "@aaa" and keys[-1] == "xcom"

        # По типу: photo < video (алфавит), внутри — свежие сверху
        by_type = await posts_repo.list_all(group_by="type")
        types = [p["file_type"] for p in by_type]
        assert types == sorted(types)

    run_with_db(tmp_path, body)


def test_list_sent_default_and_extra_statuses(tmp_path):
    """list_sent/count_sent: пусто → только sent (стандартный Архив);
    statuses → status IN (...): sent+duplicate, только duplicate и т.п."""
    async def body():
        from app.repositories import posts as posts_repo

        for i in range(3):
            pid = await posts_repo.create_post(source_type="gelbooru", file_type="photo")
            await posts_repo.update_status(pid, "sent")
        for i in range(2):
            await posts_repo.create_post(source_type="gelbooru", file_type="photo", status="duplicate")

        # Стандартный Архив
        assert await posts_repo.count_sent() == 3
        default = await posts_repo.list_sent()
        assert len(default) == 3 and all(p["status"] == "sent" for p in default)

        # sent + duplicate: «что опубликовано и что отброшено»
        both = await posts_repo.list_sent(statuses=["sent", "duplicate"])
        assert len(both) == 5
        assert await posts_repo.count_sent(statuses=["sent", "duplicate"]) == 5

        # только duplicate
        only_dup = await posts_repo.list_sent(statuses=["duplicate"])
        assert len(only_dup) == 2 and all(p["status"] == "duplicate" for p in only_dup)

    run_with_db(tmp_path, body)


def test_list_queue_posts_statuses_group_sort(tmp_path):
    """list_queue_posts/count_queue_posts: чекбоксы статусов + группировка
    по типу + сортировка по дате отправки (NULL в конце). Совместимость
    со старым status= (queue_time)."""
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-100222, "QCh2")
        q = await queues_repo.create_queue(ch, "ОчередьФ")
        q2 = await queues_repo.create_queue(ch, "Другая")

        p_photo_sent = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo", queue_id=q, status="pending")
        p_video = await posts_repo.create_post(
            source_type="gelbooru", file_type="video", queue_id=q, status="pending")
        p_photo_new = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo", queue_id=q, status="new")
        await posts_repo.update_status(p_photo_sent, "sent")
        await _set_sent_at(p_photo_sent, "2026-01-01 09:00:00")
        # Пост ДРУГОЙ очереди — не должен попасть
        await posts_repo.create_post(
            source_type="gelbooru", file_type="photo", queue_id=q2, status="new")

        # Мульти-статусы
        sel = await posts_repo.list_queue_posts(q, statuses=["new", "sent"])
        assert {p["id"] for p in sel} == {p_photo_sent, p_photo_new}
        assert await posts_repo.count_queue_posts(q, statuses=["new", "sent"]) == 2

        # Старый одиночный status= (queue_time.py)
        legacy = await posts_repo.list_queue_posts(q, status="pending", limit=1000)
        assert {p["id"] for p in legacy} == {p_video}

        # Группировка по типу: photo < video; внутри photo sort=sent — sent первый
        grouped = await posts_repo.list_queue_posts(q, group_by="type", sort_by="sent", sort_dir="desc")
        assert [p["file_type"] for p in grouped] == ["photo", "photo", "video"]
        assert grouped[0]["id"] == p_photo_sent  # sent раньше не-отправленных

    run_with_db(tmp_path, body)


def test_list_inbox_grouped_statuses_and_dir(tmp_path):
    """list_inbox_grouped: фильтр статусов (альбом остаётся группой, в ней —
    только подходящие посты), направление asc — старые группы сверху."""
    async def body():
        from app.repositories import posts as posts_repo

        p_old = await posts_repo.create_post(source_type="xcom", file_type="photo", status="new")
        p_mid = await posts_repo.create_post(source_type="xcom", file_type="photo", status="failed")
        await posts_repo.create_post(source_type="xcom", file_type="photo", status="new")
        # Альбом: один new + один failed
        a1 = await posts_repo.create_post(
            source_type="telegram_channel", file_type="photo",
            media_group_id="mg1", status="new")
        a2 = await posts_repo.create_post(
            source_type="telegram_channel", file_type="photo",
            media_group_id="mg1", status="failed")

        groups, total = await posts_repo.list_inbox_grouped()
        assert total == 4  # 3 сингла + альбом
        anchors_desc = [g["first"]["id"] for g in groups]
        assert anchors_desc[0] == a1  # свежий якорь сверху

        # asc — старые сверху
        groups_asc, _ = await posts_repo.list_inbox_grouped(sort_dir="asc")
        assert [g["first"]["id"] for g in groups_asc][0] == p_old

        # Фильтр по failed: сингл failed + альбом (в альбоме — только failed пост)
        only_failed, total_failed = await posts_repo.list_inbox_grouped(statuses=["failed"])
        assert total_failed == 2
        by_first = {g["first"]["id"]: g for g in only_failed}
        assert p_mid in by_first
        album = by_first[a2]
        assert album["media_group_id"] == "mg1"
        assert [p["id"] for p in album["posts"]] == [a2]

        # Фильтр по new: два сингла new + альбом с одним new
        only_new, total_new = await posts_repo.list_inbox_grouped(statuses=["new"])
        assert total_new == 3

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# 2. Страницы: панель чекбоксов, секции группировки, пагинация с фильтрами
# ---------------------------------------------------------------------------


def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web.router import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_posts_page_checkboxes_multistatus_and_pagination(tmp_path):
    """GET /posts: чекбоксы (несколько статусов сразу, checked у выбранных),
    пагинация сохраняет все отмеченные статусы, группировка по очереди."""
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-100333, "PCh")
        q = await queues_repo.create_queue(ch, "ПостыОчередь")
        for i in range(55):
            await posts_repo.create_post(
                source_type="xcom", file_type="photo",
                queue_id=q if i % 2 == 0 else None,
                status="new" if i % 2 else "pending")

        client = _client()

        # Два статуса сразу: 55 постов (new+pending)
        r = client.get("/posts?status=new&status=pending")
        assert r.status_code == 200
        assert "55 шт." in r.text
        # Чекбоксы выбранных статусов отмечены, невыбранных — нет
        # (нормализуем пробелы: checked идёт после переноса строки в шаблоне)
        flat = " ".join(r.text.split())
        assert 'name="status" value="new" checked' in flat
        assert 'name="status" value="pending" checked' in flat
        assert 'name="status" value="sent" checked' not in flat
        # Пагинация сохраняет ОБА статуса
        assert "status=new&amp;status=pending&amp;page=2" in r.text

        # Один статус (старые ссылки) — работает как раньше
        r1 = client.get("/posts?status=pending")
        assert r1.status_code == 200
        assert "28 шт." in r1.text  # 28 pending

        # Группировка по очереди: секции с заголовками
        r2 = client.get("/posts?group=queue")
        assert r2.status_code == 200
        assert "tgq-group-row" in r2.text
        assert "Входящие (без очереди)" in r2.text
        assert "ПостыОчередь" in r2.text  # имя очереди в заголовке секции

        # Сортировка: старые сверху
        r3 = client.get("/posts?dir=asc")
        assert r3.status_code == 200

    run_with_db(tmp_path, body)


def test_sent_page_default_sent_and_extra_statuses(tmp_path):
    """GET /sent: по умолчанию только sent (галочка «Отправлен» стоит);
    ?status=duplicate — дубликаты на странице Архива; сброс всех — снова sent."""
    async def body():
        from app.repositories import posts as posts_repo

        sent_ids = []
        for i in range(3):
            pid = await posts_repo.create_post(source_type="gelbooru", file_type="photo")
            await posts_repo.update_status(pid, "sent")
            sent_ids.append(pid)
        for i in range(2):
            await posts_repo.create_post(source_type="gelbooru", file_type="photo", status="duplicate")

        client = _client()

        r = client.get("/sent")
        assert r.status_code == 200
        assert "3 шт." in r.text
        flat = " ".join(r.text.split())
        assert 'name="status" value="sent" checked' in flat
        assert 'name="status" value="duplicate" checked' not in flat
        assert r.text.count('data-confirm="Удалить пост #') == 3

        # sent + duplicate
        r2 = client.get("/sent?status=sent&status=duplicate")
        assert r2.status_code == 200
        assert "5 шт." in r2.text
        assert r2.text.count('data-confirm="Удалить пост #') == 5

        # только duplicate
        r3 = client.get("/sent?status=duplicate")
        assert r3.status_code == 200
        assert "2 шт." in r3.text
        assert "Дубликат" in r3.text

        # снятие всех галочек → стандартный Архив (sent)
        r4 = client.get("/sent?status=")
        assert r4.status_code == 200
        assert "3 шт." in r4.text

    run_with_db(tmp_path, body)


def test_inbox_page_filter_and_grouping(tmp_path):
    """GET /inbox: чекбоксы без «Отправлен», фильтр по статусу, группировка
    по типу, направление asc (старые группы сверху)."""
    async def body():
        from app.repositories import posts as posts_repo

        p_old = await posts_repo.create_post(source_type="xcom", file_type="photo", status="new")
        p_failed = await posts_repo.create_post(source_type="xcom", file_type="video", status="failed")
        p_new = await posts_repo.create_post(source_type="xcom", file_type="photo", status="new")

        client = _client()

        r = client.get("/inbox")
        assert r.status_code == 200
        # Чекбоксы всех статусов КРОМЕ sent
        for s in ("new", "downloading", "pending", "failed", "duplicate", "possible_duplicate"):
            assert f'name="status" value="{s}"' in r.text
        assert 'name="status" value="sent"' not in r.text

        # Фильтр по failed — только одна группа
        r2 = client.get("/inbox?status=failed")
        assert r2.status_code == 200
        assert "1 шт." in r2.text
        assert f"id=\"post-{p_failed}\"" in r2.text
        assert f"id=\"post-{p_new}\"" not in r2.text

        # Группировка по типу: заголовки секций
        r3 = client.get("/inbox?group=type")
        assert r3.status_code == 200
        assert "tgq-group-row" in r3.text
        assert ">photo<" in r3.text or "photo" in r3.text
        assert "video" in r3.text

        # asc: старая группа (p_old) сверху
        r4 = client.get("/inbox?dir=asc")
        assert r4.status_code == 200
        first_id = r4.text.find('id="post-')
        assert f'id="post-{p_old}"' in r4.text[first_id:first_id + 60]

    run_with_db(tmp_path, body)


def test_queue_detail_page_filters(tmp_path):
    """GET /queues/{id}: чекбоксы статусов, группировка по типу, sort=sent
    (отправленные раньше неотправленных), пагинация с фильтрами."""
    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo

        ch = await channels_repo.create_channel(-100444, "QDCh")
        q = await queues_repo.create_queue(ch, "ДеталиОчередь")

        p_sent = await posts_repo.create_post(
            source_type="gelbooru", file_type="video", queue_id=q, status="pending")
        p_pending = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo", queue_id=q, status="pending")
        p_new = await posts_repo.create_post(
            source_type="gelbooru", file_type="photo", queue_id=q, status="new")
        await posts_repo.update_status(p_sent, "sent")

        client = _client()

        r = client.get(f"/queues/{q}")
        assert r.status_code == 200
        assert "Посты очереди (3" in r.text
        assert 'name="status" value="new"' in r.text

        # Фильтр по new
        r2 = client.get(f"/queues/{q}?status=new")
        assert r2.status_code == 200
        assert "Посты очереди (1" in r2.text
        assert f'id="post-{p_new}"' in r2.text
        assert f'id="post-{p_pending}"' not in r2.text

        # Группировка по типу
        r3 = client.get(f"/queues/{q}?group=type")
        assert r3.status_code == 200
        assert "tgq-group-row" in r3.text

        # sort=sent&dir=desc: отправленный первым, остальные (NULL) в конце
        r4 = client.get(f"/queues/{q}?sort=sent&dir=desc")
        assert r4.status_code == 200
        pos_sent = r4.text.find(f'id="post-{p_sent}"')
        pos_pending = r4.text.find(f'id="post-{p_pending}"')
        assert 0 < pos_sent < pos_pending

        # Пагинация с фильтром (много постов)
        for i in range(60):
            await posts_repo.create_post(
                source_type="gelbooru", file_type="photo", queue_id=q, status="new")
        r5 = client.get(f"/queues/{q}?status=new")
        assert r5.status_code == 200
        assert "status=new&amp;page=2" in r5.text

    run_with_db(tmp_path, body)
