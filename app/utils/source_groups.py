"""Канонический ключ источника поста — для группировки в веб-списках (v0.4.85).

Проблема (репорт): один и тот же сайт резался на НЕСКОЛЬКО групп —
«xcom · x.com» и «xcom», «pikabu» и «pikabu.ru · pikabu.ru»,
«gelbooru.com · gelbooru.com» и «gelbooru». Причина: разные пути ингеста
пишут разные пары (source_type, source_channel):

  - расширение mode A (quick_add): source_type = нормализованный сайт,
    source_channel = СЫРОЙ домен от расширения («x.com», «gelbooru.com»,
    «pikabu.ru»); при site='gelbooru.com' source_type тоже «gelbooru.com»
    (нормализация знает только x.com-варианты);
  - расширение mode B (quick_add_upload): source_type = нормализованный
    («xcom», «gelbooru», «pikabu»), source_channel = NULL;
  - подписки Gelbooru: source_type = «gelbooru», source_channel = NULL;
  - телеграм-каналы: source_type = «telegram_channel»,
    source_channel = «@username».

А группировка шла по COALESCE(source_channel, source_type) — «gelbooru.com»
(канал) и «gelbooru» (тип) давали РАЗНЫЕ ключи → разные секции.

Решение: одна функция canonical_source_key() — SQL и Python считают ключ
ОДИНАКОВО (в SQL зарегистрирована как custom function source_group_key
в db.database.init_db). Алиасы сводят варианты одного сайта к одному
каноническому имени, телеграм-каналы группируются по @username.
"""
from __future__ import annotations

# Варианты написания одного источника → каноническое имя.
# Дополняется по мере появления новых источников.
_SOURCE_ALIASES: dict[str, str] = {
    # X/Twitter
    "x.com": "x.com",
    "xcom": "x.com",
    "twitter.com": "x.com",
    "twitter": "x.com",
    "mobile.twitter.com": "x.com",
    "m.x.com": "x.com",
    # booru-семейство
    "gelbooru.com": "gelbooru",
    "gelbooru": "gelbooru",
    "danbooru.com": "danbooru",
    "danbooru.donmai.us": "danbooru",
    "danbooru": "danbooru",
    "safebooru.donmai.us": "danbooru",
    "safebooru.org": "safebooru",
    # прочие парсеры
    "pikabu.ru": "pikabu",
    "pikabu": "pikabu",
    "pixiv.net": "pixiv",
    "pixiv": "pixiv",
    # телеграм
    "t.me": "telegram",
    "telegram.me": "telegram",
    "telegram": "telegram",
}


def canonical_source_key(source_channel: str | None, source_type: str | None) -> str:
    """Канонический ключ источника: один сайт → один ключ.

    Правила:
      1. Берём source_channel (если не пустой), иначе source_type —
         телеграм-каналы группируются по @username, остальные — по сайту.
      2. lower + срез схемы/пути/www («https://www.x.com/a» → «x.com»).
      3. Аlias-карта: «xcom»/«twitter.com» → «x.com», «gelbooru.com» →
         «gelbooru», «pikabu.ru» → «pikabu» и т.д.
    Пустые значения обоих полей → «—» (без источника).
    """
    raw = (source_channel or "").strip() or (source_type or "").strip()
    if not raw:
        return "—"
    s = raw.lower()
    # Срез схемы (на всякий случай — вдруг записали полный URL)
    if "://" in s:
        s = s.split("://", 1)[1]
    # Срез пути/гет-параметров — оставляем только хост/@канал
    if not s.startswith("@"):
        for sep in ("/", "?", "#"):
            s = s.split(sep, 1)[0]
    if s.startswith("www."):
        s = s[4:]
    return _SOURCE_ALIASES.get(s, s)


def sqlite_source_group_key(source_channel, source_type) -> str:  # noqa: ANN001
    """Адаптер для SQLite create_function: None-safe + str-коэрсия.

    Регистрируется в init_db() как source_group_key(source_channel, source_type)
    и используется в SQL (ORDER BY / WHERE ... IN) — репозиторий и роутер
    считают ключ одной и той же функцией Python, расхождение исключено.
    """
    ch = source_channel if isinstance(source_channel, str) else (
        source_channel.decode("utf-8", "replace") if isinstance(source_channel, bytes) else None
    )
    st = source_type if isinstance(source_type, str) else (
        source_type.decode("utf-8", "replace") if isinstance(source_type, bytes) else None
    )
    return canonical_source_key(ch, st)
