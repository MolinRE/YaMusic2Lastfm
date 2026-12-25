"""Интеграция с Яндекс.Музыкой: OAuth Device Flow, refresh, чтение метаданных.

Ynison-подписку и трекер реализуют другие модули; здесь только авторизация,
токен-менеджмент и резолв артиста/названия по track_id через REST.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable

import httpx

from ..config import Settings
from ..secrets import Secrets, SecretStore
from ..util.logging import get_logger
from .throttle import yandex_request_slot

__all__ = [
    "TokenManager",
    "TrackResolver",
    "YandexAuthError",
]

log = get_logger(__name__)

OAUTH_TOKEN_URL = "https://oauth.yandex.ru/token"  # noqa: S105
# Публичные креды Android-приложения Яндекс.Музыки (те же, что в yandex-music-api).
_CLIENT_ID = "23cabbbdc6cd418abb4b39c32c41195d"
_CLIENT_SECRET = "53bc75238f0c4d08a118e51fe9203300"  # noqa: S105


class YandexAuthError(Exception):
    """Не удалось получить/обновить токен."""


class TokenManager:
    """Держит актуальный access_token, умеет refresh и полный Device Flow."""

    def __init__(self, settings: Settings, store: SecretStore) -> None:
        self.settings = settings
        self.store = store
        self.secrets: Secrets = store.load()
        # Перекрываем token из окружения, если в файле пусто.
        if not self.secrets.yandex_access_token and settings.yandex_token:
            self.secrets.yandex_access_token = settings.yandex_token
            self.secrets.yandex_refresh_token = settings.yandex_refresh_token

    @property
    def access_token(self) -> str | None:
        return self.secrets.yandex_access_token

    def save(self) -> None:
        self.store.save(self.secrets)

    def _apply_token(self, data: dict) -> str:
        access = data.get("access_token")
        if not access:
            raise YandexAuthError(f"Ответ OAuth без access_token: {data}")
        self.secrets.yandex_access_token = access
        if data.get("refresh_token"):
            self.secrets.yandex_refresh_token = data["refresh_token"]
        expires_in = data.get("expires_in")
        self.secrets.yandex_expires_at = time.time() + int(expires_in) if expires_in else None
        self.save()
        return access

    async def refresh(self) -> str:
        """Обновить access_token по refresh_token."""
        if not self.secrets.yandex_refresh_token:
            raise YandexAuthError("Нет refresh_token — нужна полная переавторизация (/reauth)")
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                OAUTH_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self.secrets.yandex_refresh_token,
                    "client_id": _CLIENT_ID,
                    "client_secret": _CLIENT_SECRET,
                },
            )
        if resp.status_code != 200:
            raise YandexAuthError(f"refresh failed: HTTP {resp.status_code} {resp.text}")
        log.info("Токен Яндекса обновлён")
        return self._apply_token(resp.json())

    async def ensure_valid(self) -> str:
        """Вернуть рабочий токен, при необходимости обновив."""
        if self.secrets.yandex_token_fresh():
            return self.secrets.yandex_access_token  # type: ignore[return-value]
        if self.secrets.yandex_refresh_token:
            try:
                return await self.refresh()
            except YandexAuthError as exc:
                log.warning("refresh не удался: %s", exc)
        if self.secrets.yandex_access_token:
            # срок неизвестен/истёк, но токен есть — попробуем как есть
            return self.secrets.yandex_access_token
        raise YandexAuthError("Нет валидного токена Яндекса — нужна авторизация")

    async def device_flow(
        self,
        on_code: Callable[[str, str], None],
        *,
        timeout: float = 300.0,
        poll_interval: float = 5.0,
    ) -> str:
        """Полный OAuth Device Flow. on_code(verification_url, user_code)."""
        device_name = self.settings.yandex_device_name
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://oauth.yandex.ru/device/code",
                data={"client_id": _CLIENT_ID, "device_name": device_name},
            )
            if resp.status_code != 200:
                raise YandexAuthError(f"device/code failed: HTTP {resp.status_code} {resp.text}")
            code = resp.json()
            on_code(code.get("verification_url", ""), code.get("user_code", ""))
            device_code = code["device_code"]
            interval = float(code.get("interval", poll_interval))
            deadline = time.monotonic() + timeout

            while time.monotonic() < deadline:
                await asyncio.sleep(interval)
                tok = await client.post(
                    OAUTH_TOKEN_URL,
                    data={
                        "grant_type": "device_code",
                        "code": device_code,
                        "client_id": _CLIENT_ID,
                        "client_secret": _CLIENT_SECRET,
                    },
                )
                if tok.status_code == 200:
                    log.info("Яндекс: Device Flow успешно завершён")
                    return self._apply_token(tok.json())
                body = tok.text
                if "authorization_pending" in body:
                    continue
                raise YandexAuthError(f"device_flow token error: HTTP {tok.status_code} {body}")
        raise YandexAuthError("device_flow: истекло время ожидания подтверждения")


class TrackResolver:
    """Резолвит track_id -> (artist, title, album, duration_ms) с LRU-кэшем.

    Ynison НЕ содержит имени исполнителя, поэтому нужен REST-запрос.
    """

    def __init__(self, token_provider: Callable[[], str | None], *, cache_size: int = 2048) -> None:
        self._token_provider = token_provider
        self._cache: OrderedDict[tuple[str, str], dict] = OrderedDict()
        self._cache_size = cache_size

    def _remember(self, key: tuple[str, str], value: dict) -> dict:
        self._cache[key] = value
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return value

    def get_cached(self, track_id: str, album_id: str | None) -> dict | None:
        """Синхронно достать метаданные из кэша (без сети)."""
        cached = self._cache.get((track_id, album_id or ""))
        if cached is not None:
            self._cache.move_to_end((track_id, album_id or ""))
        return cached

    async def resolve(self, track_id: str, album_id: str | None) -> dict | None:
        key = (track_id, album_id or "")
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached

        token = self._token_provider()
        if not token:
            return None
        async with httpx.AsyncClient(timeout=20.0) as client:
            async with yandex_request_slot():
                resp = await client.get(
                    "https://api.music.yandex.net/tracks",
                    params={"track-ids": track_id if album_id is None else f"{track_id}:{album_id}"},
                    headers={"Authorization": f"OAuth {token}"},
                )
        if resp.status_code != 200:
            log.warning("resolve %s:%s -> HTTP %s", track_id, album_id, resp.status_code)
            return None
        result = resp.json().get("result") or []
        if not result:
            return None
        track = result[0]
        artists = ", ".join(a.get("name", "") for a in track.get("artists", []) if a.get("name"))
        meta = {
            "artist": artists or "Unknown",
            "title": track.get("title", ""),
            "album": (track.get("albums") or [{}])[0].get("title"),
            # REST API Яндекса отдаёт durationMs (camelCase); duration_ms — на всякий случай.
            "duration_ms": track.get("durationMs", track.get("duration_ms")),
        }
        return self._remember(key, meta)
