"""Auth для веб-интерфейса v2 — та же схема, что в старом (app/web/deps.py):
HTTP Basic, логин любой, пароль = SECRET_TOKEN. Пустой SECRET_TOKEN = доступ открыт.
"""
from __future__ import annotations

import secrets

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.web_v2 import config

security = HTTPBasic(auto_error=False)


async def verify_user(
    credentials: HTTPBasicCredentials | None = Depends(security),
) -> str:
    if not config.SECRET_TOKEN:
        return "dev"
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Basic"},
        )
    if not secrets.compare_digest(credentials.password, config.SECRET_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username
