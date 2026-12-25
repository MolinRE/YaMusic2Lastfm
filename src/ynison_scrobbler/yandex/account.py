"""Настройки аккаунта Яндекс.Музыки, влияющие на скробблинг.

У Яндекс.Музыки есть собственный скробблинг в Last.fm (флаг
``lastFmScrobblingEnabled`` в ``/account/settings``). Если он включён, Яндекс
шлёт скроббл на каждый трек — и при работающем демоне получаются дубли.
Демон проверяет флаг и выключает нативный скробблинг.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx

from ..util.logging import get_logger
from .throttle import yandex_request_slot

log = get_logger(__name__)

API_BASE = "https://api.music.yandex.net"
_SETTINGS_PATH = "/account/settings"


class AccountSettingsError(Exception):
    """Не удалось получить/изменить настройки аккаунта."""

    def __init__(self, status_code: int, message: str = "") -> None:
        text = f"HTTP {status_code}" + (f": {message}" if message else "")
        super().__init__(text)
        self.status_code = status_code
        self.message = message


class YandexAccountSettings:
    """Чтение и изменение ``/account/settings`` (флаг нативного скробблинга)."""

    def __init__(
        self,
        token_provider: Callable[[], str | None],
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._client = client
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0)
        return self._client

    def _headers(self) -> dict[str, str]:
        token = self._token_provider()
        if not token:
            raise AccountSettingsError(401, "нет токена Яндекса")
        return {"Authorization": f"OAuth {token}"}

    async def get_settings(self) -> dict:
        http = await self._http()
        async with yandex_request_slot():
            resp = await http.get(f"{API_BASE}{_SETTINGS_PATH}", headers=self._headers())
        if resp.status_code != 200:
            raise AccountSettingsError(resp.status_code, resp.text[:200])
        try:
            data = resp.json().get("result") or {}
        except ValueError as exc:
            raise AccountSettingsError(resp.status_code, "некорректный JSON настроек") from exc
        return data if isinstance(data, dict) else {}

    async def is_native_scrobbling_enabled(self) -> bool:
        settings = await self.get_settings()
        return bool(settings.get("lastFmScrobblingEnabled"))

    async def set_native_scrobbling(self, enabled: bool) -> None:
        http = await self._http()
        async with yandex_request_slot():
            resp = await http.post(
                f"{API_BASE}{_SETTINGS_PATH}",
                data={"lastFmScrobblingEnabled": "true" if enabled else "false"},
                headers=self._headers(),
            )
        if resp.status_code != 200:
            raise AccountSettingsError(resp.status_code, resp.text[:200])
        log.info("Нативный скробблинг Яндекса (lastFmScrobblingEnabled) -> %s", enabled)

    async def disable_native_scrobbling(self) -> bool:
        """Выключить нативный скробблинг, если он включён.

        Returns:
            True, если флаг был включён и его выключили; False — уже был выключен.
        """
        if not await self.is_native_scrobbling_enabled():
            return False
        await self.set_native_scrobbling(False)
        return True
