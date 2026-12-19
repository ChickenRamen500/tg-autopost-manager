"""Тесты регрессии v0.4.82: fallback на document при «can't use file of
type Document as Photo».

Баг (репорт пользователя): «Постоянно ошибки: Telegram server says - Bad
Request: can't use file of type Document as Photo — на постах с картинками
большого размера, сжатие перестало работать?»

Причина: большую картинку в ЛС пользователь отправляет ФАЙЛОМ (иначе клиент
Telegram пережмёт). Приём классифицирует её как file_type="photo" (по mime
image/*), но tg_file_id ссылается на ДОКУМЕНТ. При отправке send_photo по
такому file_id Telegram отвечает «can't use file of type Document as Photo».
Существующий fallback матчил только «too big for a photo» /
PHOTO_INVALID_DIMENSIONS → пост фейлился после 3 ретраев.

Сжатие (compress_photo_for_telegram) работает только для постов с файлом на
диске (стратегия 2: gelbooru/расширение/парсеры). Для file_id-постов файла
нет — пережать невозможно; правильное поведение: отправить file_id как
document (без перекодирования, качество не теряется).

Покрытие:
  - маркеры fallback-ошибки (scheduler + archive хелперы)
  - _send_one_post стратегия 1: document-file_id фото → send_document
  - _send_album_group: группа отклонена → посты по одному → document
  - archive_post: document-file_id фото → send_document в архив
  - archive_album: группа отклонена → по одному через archive_post
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

BAD_DOC_AS_PHOTO = "Telegram server says - Bad Request: can't use file of type Document as Photo"


# ---------------------------------------------------------------------------
# Хелперы
# ---------------------------------------------------------------------------


def _make_bot(**overrides):
    """Мок бота: все send_* — AsyncMock. overrides: side_effect'ы."""
    bot = MagicMock()
    for m in ("send_photo", "send_document", "send_video", "send_animation",
              "send_audio", "send_voice", "send_media_group", "send_message"):
        setattr(bot, m, AsyncMock(return_value=MagicMock()))
    for name, val in overrides.items():
        getattr(bot, name).side_effect = val
    return bot


# ---------------------------------------------------------------------------
# Маркеры ошибки
# ---------------------------------------------------------------------------


def test_scheduler_photo_fallback_markers():
    from app.scheduler import _is_photo_fallback_error

    # Репорт пользователя
    assert _is_photo_fallback_error(Exception(BAD_DOC_AS_PHOTO)) is True
    # Вариации текста
    assert _is_photo_fallback_error(Exception("can't use file of type document as photo")) is True
    # Прежние маркеры сохранены
    assert _is_photo_fallback_error(
        Exception("Bad Request: file of size 31457280 bytes is too big for a photo; "
                  "the maximum size is 10485760 bytes")
    ) is True
    assert _is_photo_fallback_error(Exception("PHOTO_INVALID_DIMENSIONS")) is True
    # Чужие ошибки НЕ матчатся
    assert _is_photo_fallback_error(Exception("chat not found")) is False
    assert _is_photo_fallback_error(Exception("can't use file of type Photo as Video")) is False


def test_archive_photo_fallback_markers():
    from app.services.archive import _is_photo_fallback_error

    assert _is_photo_fallback_error(BAD_DOC_AS_PHOTO) is True
    assert _is_photo_fallback_error("too big for a photo") is True
    assert _is_photo_fallback_error("PHOTO_INVALID_DIMENSIONS") is True
    assert _is_photo_fallback_error("chat not found") is False


# ---------------------------------------------------------------------------
# scheduler._send_one_post: стратегия 1 (file_id)
# ---------------------------------------------------------------------------


def test_send_one_post_document_fileid_photo(tmp_path):
    """РЕПОРТ: пост с file_type=photo, но file_id ДОКУМЕНТА (большая картинка
    из ЛС отправлена файлом) → send_photo падает «Document as Photo» →
    fallback на send_document с тем же file_id, пост отправлен."""
    from conftest import run_with_db

    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.repositories import queues as queues_repo
        from app.scheduler import _send_one_post

        ch_id = await channels_repo.create_channel(-1000000000030, "DocPhotoCh")
        qid = await queues_repo.create_queue(ch_id, "DocPhotoQ")
        pid = await posts_repo.create_post(
            source_type="telegram_direct",
            file_type="photo",
            tg_file_id="doc_fileid_big_photo",
            file_unique_id="u_docphoto_1",
            queue_id=qid,
        )
        post = await posts_repo.get_post(pid)
        channel = await channels_repo.get_channel(ch_id)

        bot = _make_bot(send_photo=Exception(BAD_DOC_AS_PHOTO))
        with patch("app.bot.runtime.get_bot", return_value=bot):
            await _send_one_post(post, channel)

        bot.send_photo.assert_awaited_once()
        bot.send_document.assert_awaited_once()
        args, kwargs = bot.send_document.await_args
        assert kwargs.get("document") == "doc_fileid_big_photo" or (
            args and args[1] == "doc_fileid_big_photo"
        ), "document-fallback должен использовать тот же file_id"

    run_with_db(tmp_path, body)


def test_send_one_post_real_error_still_raised(tmp_path):
    """Чужая ошибка send_photo (не photo-fallback) — пробрасывается для
    retry-логики, document-fallback не включается."""
    from conftest import run_with_db

    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.scheduler import _send_one_post

        ch_id = await channels_repo.create_channel(-1000000000031, "ErrCh")
        pid = await posts_repo.create_post(
            source_type="telegram_direct",
            file_type="photo",
            tg_file_id="photo_xyz",
            file_unique_id="u_err_1",
        )
        post = await posts_repo.get_post(pid)
        channel = await channels_repo.get_channel(ch_id)

        bot = _make_bot(send_photo=Exception("Bad Request: chat not found"))
        with patch("app.bot.runtime.get_bot", return_value=bot):
            try:
                await _send_one_post(post, channel)
                raise AssertionError("ошибка должна была проброситься")
            except Exception as e:
                assert "chat not found" in str(e)

        bot.send_document.assert_not_awaited()

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# scheduler._send_album_group: группа отклонена → по одному
# ---------------------------------------------------------------------------


def test_album_group_document_photo_falls_back_single(tmp_path):
    """Альбом, где фото — документы по file_id: send_media_group падает
    «Document as Photo» → посты отправляются по одному, каждый с
    document-fallback."""
    from conftest import run_with_db

    async def body():
        from app.repositories import channels as channels_repo
        from app.repositories import posts as posts_repo
        from app.scheduler import _send_album_group

        ch_id = await channels_repo.create_channel(-1000000000032, "AlbumDocCh")
        channel = await channels_repo.get_channel(ch_id)
        mgid = "album_docphoto"
        posts = []
        for i in range(2):
            pid = await posts_repo.create_post(
                source_type="telegram_direct",
                file_type="photo",
                tg_file_id=f"doc_fid_album_{i}",
                file_unique_id=f"u_albdoc_{i}",
                media_group_id=mgid,
            )
            posts.append(await posts_repo.get_post(pid))

        # send_media_group — type mismatch; send_photo — то же; send_document — ок
        bot = _make_bot(
            send_media_group=Exception(BAD_DOC_AS_PHOTO),
            send_photo=Exception(BAD_DOC_AS_PHOTO),
        )
        with patch("app.bot.runtime.get_bot", return_value=bot):
            await _send_album_group(posts, channel)

        bot.send_media_group.assert_awaited_once()
        assert bot.send_photo.await_count == 2, "каждый пост уходит отдельно"
        assert bot.send_document.await_count == 2, "каждый пост — document-fallback"

    run_with_db(tmp_path, body)


# ---------------------------------------------------------------------------
# archive.archive_post / archive_album
# ---------------------------------------------------------------------------


def test_archive_post_document_fileid_photo(tmp_path):
    """Архив: фото-документ по file_id → send_photo падает → send_document
    fallback в служебный канал."""
    from conftest import run_with_db

    async def body():
        from app.repositories import app_settings as app_settings_repo
        from app.repositories import posts as posts_repo
        from app.services.archive import archive_post

        await app_settings_repo.set_archive_channel_id(-1000000000040)
        pid = await posts_repo.create_post(
            source_type="telegram_direct",
            file_type="photo",
            tg_file_id="doc_fid_archive",
            file_unique_id="u_arch_1",
        )
        post = await posts_repo.get_post(pid)

        bot = _make_bot(send_photo=Exception(BAD_DOC_AS_PHOTO))
        with patch("app.bot.runtime.get_bot", return_value=bot):
            ok = await archive_post(post, -1000000000099)

        assert ok is True
        bot.send_photo.assert_awaited_once()
        bot.send_document.assert_awaited_once()

    run_with_db(tmp_path, body)


def test_archive_album_document_photo_falls_back_single(tmp_path):
    """Архив альбома: send_media_group падает «Document as Photo» → посты
    архивируются по одному (каждый со своим document-fallback)."""
    from conftest import run_with_db

    async def body():
        from app.repositories import app_settings as app_settings_repo
        from app.repositories import posts as posts_repo
        from app.services.archive import archive_album

        await app_settings_repo.set_archive_channel_id(-1000000000041)
        mgid = "album_arch_docphoto"
        posts = []
        for i in range(2):
            pid = await posts_repo.create_post(
                source_type="telegram_direct",
                file_type="photo",
                tg_file_id=f"doc_fid_arch_album_{i}",
                file_unique_id=f"u_arch_alb_{i}",
                media_group_id=mgid,
            )
            posts.append(await posts_repo.get_post(pid))

        bot = _make_bot(
            send_media_group=Exception(BAD_DOC_AS_PHOTO),
            send_photo=Exception(BAD_DOC_AS_PHOTO),
        )
        with patch("app.bot.runtime.get_bot", return_value=bot):
            ok = await archive_album(posts, -1000000000099)

        assert ok is True
        bot.send_media_group.assert_awaited_once()
        assert bot.send_document.await_count == 2

    run_with_db(tmp_path, body)
