"""Точка входа веб-интерфейса v2 (порт 8002).

Запуск (в docker-compose, сервис web-v2):
    python -m uvicorn app.web_v2.main:app --host 0.0.0.0 --port 8002

Локальная разработка:
    V2_UPSTREAM_URL=http://localhost:8000 python -m uvicorn app.web_v2.main:app --port 8002
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.web_v2 import config, routes_actions, routes_api, routes_pages
from app.web_v2.db import DBUnavailable

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("web_v2")

_STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="TG Autopost Web v2", version=config.APP_VERSION, docs_url=None, redoc_url=None)

app.include_router(routes_pages.router)
app.include_router(routes_actions.router)
app.include_router(routes_api.router)
app.include_router(routes_api.health_router)
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.exception_handler(DBUnavailable)
async def db_unavailable_handler(request: Request, exc: DBUnavailable) -> HTMLResponse:
    log.error("БД недоступна: %s", exc)
    return HTMLResponse(
        """
        <!doctype html><html lang="ru"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>База данных недоступна</title>
        <style>
          body{font-family:system-ui,sans-serif;background:#F1F5F9;color:#0F172A;
               display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
          .box{background:#fff;border:1px solid #E2E8F0;border-radius:14px;padding:36px 40px;
               max-width:520px;box-shadow:0 1px 2px rgba(15,23,42,.06)}
          h1{font-size:19px;margin:0 0 10px} p{color:#64748B;line-height:1.55;margin:0 0 14px}
          code{background:#F1F5F9;border-radius:6px;padding:2px 6px;font-size:13px}
        </style></head><body><div class="box">
          <h1>База данных недоступна</h1>
          <p>Не найден файл <code>data/bot.db</code>. Он создаётся основным
          приложением (сервис <code>bot</code>) при первом запуске —
          подождите, пока бот стартует, и обновите страницу.</p>
          <p>Файл, который искали: <code>{path}</code></p>
        </div></body></html>
        """.replace("{path}", str(config.DB_PATH)),
        status_code=503,
    )
