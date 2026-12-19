"""Тесты регрессии v0.4.81: архивация постов из ЛС/форвардов по tg_file_id.

Баг (репорт пользователя): «Пересланные посты из каналов в личку не
отправляются в канал архив».

Причина — регрессия v0.4.72: ingest_archive и archive_post_after_processing
требовали file_path, а медиа из ЛС/форвардов НЕ скачивается при приёме
(стратегия file_id: пост создаётся только с tg_file_id, файл не качается).
Оба хелпера молча выходили → пост вообще никогда не архивировался: scheduler
отправляет такие посты в целевой канал по file_id, file_path не появляется.

До v0.4.72 одиночные посты архивировались на ингесте по file_id — фикс
восстанавливает это: архивируем, если есть file_path ИЛИ tg_file_id.

Покрытие:
  - ingest_archive: форвард из канала (tg_file_id, без file_path) → архивируется
  - ingest_archive: пост из ЛС после «Нет» (skipped) → archive_post_after_processing
  - guard'ы сохранены: нет ни file_path ни tg_file_id → пропуск;
    awaiting_processing → пропуск (v0.4.72, оригинал не архивируется)
  - внешний пост воркера (file_path) → архивируется как раньше
  - _do_album_archive_check: альбом из tg_file_id-постов считается готовым
"""
from __future__ import annotations

import asyncio


def _mk_post(posts_repo, **kw):
    """Хелпер создания поста с дефолтами «форвард из канала в личку»."""
    defaults = dict(
        source_type="telegram_channel",
        source_id="-1001234567890",
        file_type="photo",
        status="pending",
    )
    defaults.update(kw)
    return posts_repo.create_post(**defaults)


# ---------------------------------------------------------------------------
# ingest_archive
# ---------------------------------------------------------------------------


def test_ingest_archive_forwarded_no_filepath(tmp_path, monkeypatch):
    """РЕПОРТ: пересланный из канала пост (tg_file_id, file_path=None)
    архивируется по file_id, а не молча пропускается."""
    from conftest import run_with_db

    async def body():
        from app.repositories import posts as posts_repo
        from app.services import archive

        pid = await _mk_post(
            posts_repo, tg_file_id="AgACAgIAAx fwd", file_unique_id="u_fwd_1",
        )
        assert pid > 0

        calls: list[tuple] = []

        async def fake_archive_post(post, target_channel_id, all_types=None):
            calls.append((post["id"], target_channel_id, all_types))
            return True

        monkeypatch.setattr(archive, "archive_post", fake_archive_post)
        await archive.ingest_archive(pid)

        assert len(calls) == 1, (
            f"Форвард без file_path должен архивироваться по tg_file_id, "
            f"archive_post вызовов: {len(calls)}"
        )
        assert calls[0][0] == pid
        assert calls[0][2] == ["photo"]

    run_with_db(tmp_path, body)


def test_ingest_archive_dm_answer_no(tmp_path, monkeypatch):
    """Пост из ЛС после ответа «Нет» (skipped): archive_post_after_processing
    архивирует по tg_file_id (раньше guard file_path молча пропускал)."""
    from conftest import run_with_db

    async def body():
        from app.repositories import posts as posts_repo
        from app.services import archive

        pid = await _mk_post(
            posts_repo,
            source_type="telegram_direct",
            file_type="video",
            tg_file_id="BAACAgQAx video",
            file_unique_id="u_dm_no",
            needs_processing=False,
            processing_status="skipped",
        )

        calls: list[tuple] = []

        async def fake_archive_post(post, target_channel_id, all_types=None):
            calls.append((post["id"], target_channel_id, all_types))
            return True

        monkeypatch.setattr(archive, "archive_post", fake_archive_post)
        await archive.archive_post_after_processing(pid)

        assert len(calls) == 1, (
            f"«Нет» без обработки: пост должен архивироваться по tg_file_id, "
            f"archive_post вызовов: {len(calls)}"
        )
        assert calls[0][0] == pid
        assert calls[0][2] == ["video"]

    run_with_db(tmp_path, body)


def test_ingest_archive_still_skips_awaiting(tmp_path, monkeypatch):
    """Guard v0.4.72 сохранён: пост «ждёт обработки» не архивируется
    оригиналом — в архив уйдёт обработанная версия после завершения."""
    from conftest import run_with_db

    async def body():
        from app.repositories import posts as posts_repo
        from app.services import archive

        pid = await _mk_post(
            posts_repo,
            source_type="telegram_direct",
            file_type="video",
            tg_file_id="BAACAgQAx await",
            file_unique_id="u_dm_wait",
            needs_processing=True,
            processing_status="awaiting_decision",
        )

        calls: list[tuple] = []

        async def fake_archive_post(post, target_channel_id, all_types=None):
            calls.append((post["id"],))
            return True

        monkeypatch.setattr(archive, "archive_post", fake_archive_post)
        await archive.ingest_archive(pid)
        assert calls == [], "awaiting_processing пост не должен архивироваться на ингесте"

        await archive.archive_post_after_processing(pid)
        assert calls == [], "archive_post_after_processing тоже должен пропускать"

    run_with_db(tmp_path, body)


def test_ingest_archive_no_media_ref_skipped(tmp_path, monkeypatch):
    """Нет ни file_path, ни tg_file_id → архивировать нечего, пропуск."""
    from conftest import run_with_db

    async def body():
        from app.repositories import posts as posts_repo
        from app.services import archive

        pid = await _mk_post(
            posts_repo, file_unique_id="u_bare", status="new",
        )

        calls: list[tuple] = []

        async def fake_archive_post(post, target_channel_id, all_types=None):
            calls.append((post["id"],))
            return True

        monkeypatch.setattr(archive, "archive_post", fake_archive_post)
        await archive.ingest_archive(pid)
        assert calls == []

        await archive.archive_post_after_processing(pid)
        assert calls == []

    run_with_db(tmp_path, body)


def test_ingest_archive_worker_filepath_still_works(tmp_path, monkeypatch):
    """Внешний пост воркера (file_path, без tg_file_id) — прежнее поведение:
    архивируется на ингесте."""
    from conftest import run_with_db

    async def body():
        from app.repositories import posts as posts_repo
        from app.services import archive

        pid = await _mk_post(
            posts_repo,
            source_type="gelbooru",
            file_type="video",
            file_path="/data/media/gelbooru/abc.mp4",
            status="pending",
        )

        calls: list[tuple] = []

        async def fake_archive_post(post, target_channel_id, all_types=None):
            calls.append((post["id"],))
            return True

        monkeypatch.setattr(archive, "archive_post", fake_archive_post)
        await archive.ingest_archive(pid)
        assert len(calls) == 1, "Пост с file_path должен архивироваться как раньше"

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# Альбомы: services-debounce считает tg_file_id-посты готовыми
# ---------------------------------------------------------------------------


def test_album_check_tg_fileid_posts_ready(tmp_path, monkeypatch):
    """_do_album_archive_check: альбом, где посты имеют только tg_file_id
    (ЛС/форварды не скачиваются), считается готовым и архивируется группой,
    а не ждёт вечно несуществующий file_path."""
    from conftest import run_with_db

    async def body():
        from app.repositories import posts as posts_repo
        from app.services import archive

        mgid = "album_fwd_1"
        ids = []
        for i in range(2):
            pid = await _mk_post(
                posts_repo,
                file_type="photo",
                tg_file_id=f"AgAC_fwd_album_{i}",
                file_unique_id=f"u_alb_{i}",
                media_group_id=mgid,
            )
            ids.append(pid)

        calls: list[tuple] = []

        async def fake_archive_album(posts, target_channel_id):
            calls.append(tuple(p["id"] for p in posts))
            return True

        monkeypatch.setattr(archive, "archive_album", fake_archive_album)
        monkeypatch.setattr(archive, "_ALBUM_ARCHIVE_DELAY", 0.05)
        archive._archived_groups.clear()
        archive._album_archiving_now.clear()

        await archive.schedule_album_archive(mgid)
        # Ждём debounce-таймер (он сам удалит свою запись из _album_archive_timers)
        for _ in range(50):
            await asyncio.sleep(0.02)
            if calls:
                break
        assert len(calls) == 1, (
            f"Альбом из tg_file_id-постов должен архивироваться, "
            f"archive_album вызовов: {len(calls)}"
        )
        assert calls[0] == tuple(ids)
        archive._archived_groups.clear()

    run_with_db(tmp_path, body)
