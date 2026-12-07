"""Desktop-авторизация Last.fm: получение session_key.

Сценарий используется один раз при настройке (или при протухании).
Last.fm использует "desktop application auth": получаем токен, даём
пользователю ссылку для подтверждения, затем обмениваем токен на session_key.
https://www.last.fm/api/desktopauth
"""

from __future__ import annotations

from typing import Any

import httpx

from ..util.logging import get_logger
from .client import API_ROOT, LastfmClient, api_signature

log = get_logger(__name__)


async def get_auth_token(client: LastfmClient) -> str:
    data = await client._call("auth.getToken", {})
    token = data.get("token")
    if not token:
        raise RuntimeError(f"Last.fm auth.getToken вернул неожиданный ответ: {data}")
    return str(token)


def build_auth_url(api_key: str, token: str) -> str:
    return f"https://www.last.fm/api/auth/?api_key={api_key}&token={token}"


async def fetch_session(client: LastfmClient, token: str) -> dict[str, Any]:
    data = await client._call("auth.getSession", {"token": token})
    session = data.get("session")
    if not session or not session.get("key"):
        raise RuntimeError(f"Last.fm auth.getSession вернул неожиданный ответ: {data}")
    return session


__all__ = ["API_ROOT", "api_signature", "build_auth_url", "fetch_session", "get_auth_token", "httpx"]
