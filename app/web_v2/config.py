"""Конфигурация веб-интерфейса v2 (порт 8002).

Читает ТОЛЬКО переменные окружения (без импортов из app.* — v2 полностью
изолирована от основной кодовой базы и не может её сломать).

В Docker (docker-compose service web-v2) переменные приходят через env_file
.env — те же, что использует бот: SECRET_TOKEN, TIMEZONE и т.д.
"""
from __future__ import annotations

import os
from pathlib import Path

# Корень: app/web_v2/config.py -> repo root (в Docker: /app)
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# --- База данных (только чтение, см. db.py: PRAGMA query_only) ---
DATA_DIR = Path(os.getenv("V2_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = Path(os.getenv("V2_DB_PATH", str(DATA_DIR / "bot.db")))

# --- Авторизация: как в старом интерфейсе (Basic Auth, пароль = SECRET_TOKEN,
#     логин любой). Пусто -> интерфейс открыт (локальная разработка). ---
SECRET_TOKEN = os.getenv("SECRET_TOKEN", "").strip()

# --- Старое приложение (upstream): ВСЕ изменения проксируются туда,
#     поэтому единственный писатель SQLite остаётся процесс бота. ---
UPSTREAM_URL = os.getenv("V2_UPSTREAM_URL", "http://bot:8000").rstrip("/")

# --- Прочее ---
TIMEZONE = os.getenv("TIMEZONE", "Asia/Yekaterinburg")
APP_VERSION = "2.0.0"
APP_NAME = "TG Autopost · v2"

PAGE_SIZE = 50          # постов на странице (как в старом интерфейсе)
GELBOORU_PP = (50, 75, 100)


def upstream_url(path: str) -> str:
    """Полный URL upstream-эндпоинта."""
    return f"{UPSTREAM_URL}{path}"
