"""Last.fm Web Services API: подпись, now-playing, scrobble.

Реализовано на httpx напрямую, потому что библиотеки-обёртки тянут лишнее и
плохо управляют ретраями. Подпись — md5 от отсортированных параметров + secret,
как описано на https://www.last.fm/api/authspec
"""

from __future__ import annotations

import hashlib
from typing import Any

import httpx

from ..util.logging import get_logger

log = get_logger(__name__)

API_ROOT = "https://ws.audioscrobbler.com/2.0/"


class LastfmError(Exception):
    """Ошибка Last.fm API (код + сообщение)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Last.fm error {code}: {message}")
        self.code = code
        self.message = message


def api_signature(params: dict[str, Any], secret: str) -> str:
    """Подпись запроса Last.fm (api_sig)."""
    filtered = {
        key: value
        for key, value in params.items()
        if key not in {"format", "callback", "api_sig"} and value is not None
    }
    pieces = "".join(f"{key}{filtered[key]}" for key in sorted(filtered))
    return hashlib.md5((pieces + secret).encode("utf-8")).hexdigest()


class LastfmClient:
    """Тонкий клиент Last.fm с повторными попытками."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        session_key: str | None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.session_key = session_key
        self._client = client or httpx.AsyncClient(timeout=20.0)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _call(self, method: str, params: dict[str, Any], *, signed: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {"method": method, "api_key": self.api_key, "format": "json"}
        payload.update({k: v for k, v in params.items() if v is not None})
        if self.session_key:
            payload["sk"] = self.session_key
        if signed:
            payload["api_sig"] = api_signature(payload, self.api_secret)

        response = await self._client.post(API_ROOT, data=payload)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and "error" in data:
            raise LastfmError(int(data["error"]), str(data.get("message", "")))
        return data

    async def update_now_playing(
        self,
        artist: str,
        title: str,
        album: str | None = None,
        duration: int | None = None,
    ) -> None:
        await self._call(
            "track.updateNowPlaying",
            {"artist": artist, "track": title, "album": album, "duration": duration},
        )

    async def scrobble(
        self,
        artist: str,
        title: str,
        timestamp: int,
        album: str | None = None,
        duration: int | None = None,
    ) -> dict[str, Any]:
        return await self._call(
            "track.scrobble",
            {
                "artist": artist,
                "track": title,
                "timestamp": timestamp,
                "album": album,
                "duration": duration,
            },
        )
