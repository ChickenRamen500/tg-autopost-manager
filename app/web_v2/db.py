"""Read-only доступ к общей SQLite-БД (data/bot.db).

Принципы:
- Отдельное соединение на запрос (для SQLite это дёшево) + busy_timeout.
- PRAGMA query_only=ON — процесс v2 ФИЗИЧЕСКИ не может писать в БД,
  единственным писателем остаётся процесс бота (single-writer SQLite).
- Соединение открывается в обычном режиме (не mode=ro): WAL-файлы (-shm/-wal)
  должны быть доступны на чтение/создание — иначе read-only соединение падает
  на «unable to open database file», когда WAL только что создан ботом.
- Регистрируем SQL-функцию source_group_key — группировка по источнику
  считается тем же кодом, что и в старом интерфейсе.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Callable

from app.web_v2 import config
from app.web_v2.source_groups import sqlite_source_group_key


class DBUnavailable(Exception):
    """БД недоступна (файла нет / бот ещё не создал)."""


def connect() -> sqlite3.Connection:
    if not config.DB_PATH.is_file():
        raise DBUnavailable(str(config.DB_PATH))
    conn = sqlite3.connect(str(config.DB_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA query_only=ON")
    conn.create_function("source_group_key", 2, sqlite_source_group_key)
    return conn


def fetch_all(sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    conn = connect()
    try:
        cur = conn.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def fetch_one(sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
    conn = connect()
    try:
        cur = conn.execute(sql, params)
        row = cur.fetchone()
        cur.close()
        return dict(row) if row else None
    finally:
        conn.close()


def run(fn: Callable, *args, **kwargs):
    """Выполнить функцию запросов (grouped-запросы с несколькими statement)."""
    return fn(*args, **kwargs)
