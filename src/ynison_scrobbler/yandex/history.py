"""История прослушиваний через REST API Яндекса (fallback для умных колонок).

Умная колонка (Яндекс Станция / Алиса) не участвует в Ynison-сессии: её нет
в списке устройств, ``active_device_id`` пуст, а состояние очереди застывает.
Поэтому для неё источник истины — эндпоинт
``GET /users/{uid}/contexts``, который отдаёт недавние прослушивания по
контекстам (radio/album/artist/playlist/...) с:

* ISO-таймстемпом ``timestamp`` — это момент **окончания** трека (запись
  появляется, когда трек доиграл или его переключили, и timestamp совпадает
  с моментом смены);
* клиентом-источником (``client``: ``alice``, ``android``, ``web``);
* идентификатором трека и альбома.

Зная момент окончания и предыдущую запись в том же контексте (её timestamp =
момент старта текущего трека), можно оценить, сколько трека реально прослушано,
и применить стандартные правила скробблинга Last.fm.
"""

from __future__ import annotations

import asyncio
import datetime
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from ..util.logging import get_logger
from .throttle import yandex_request_slot

log = get_logger(__name__)

API_BASE = "https://api.music.yandex.net"
_CONTEXTS_PATH = "/users/{uid}/contexts"
_ACCOUNT_STATUS_PATH = "/account/status"

# Паузы перед быстрым повтором запроса, если Яндекс ответил 429
# (кратковременный «Concurrency limit exceeded» обычно проходит за секунды).
_RATE_LIMIT_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.5)


class HistoryFetchError(Exception):
    """Не удалось получить историю (HTTP-ошибка или кривой ответ)."""

    def __init__(
        self, status_code: int, message: str = "", *, retry_after: float | None = None
    ) -> None:
        text = f"HTTP {status_code}" + (f": {message}" if message else "")
        super().__init__(text)
        self.status_code = status_code
        self.message = message
        self.retry_after = retry_after


def parse_retry_after(value: object) -> float | None:
    """Retry-After в секундах (число); прочие форматы игнорируем."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds > 0 else None


@dataclass(frozen=True)
class HistoryEvent:
    """Запись о прослушивании из /contexts."""

    track_id: str
    album_id: str | None
    # unix seconds из поля timestamp = момент ОКОНЧАНИЯ трека (запись в истории)
    recorded_at: float
    client: str                # alice | android | web | ...
    context: str               # radio | album | artist | playlist | search | other
    context_item: str

    @property
    def key(self) -> str:
        return f"{self.track_id}:{int(self.recorded_at)}"


def parse_iso_timestamp(value: object) -> float | None:
    """ISO-8601 -> unix seconds (UTC). Возвращает None при ошибке."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt.timestamp()


def parse_contexts(payload: dict) -> list[HistoryEvent]:
    """Разобрать ответ /users/{uid}/contexts в плоский список событий.

    События дедуплицируются по (track_id, timestamp) и сортируются по времени
    по убыванию (свежие первыми).
    """
    contexts = ((payload or {}).get("result") or {}).get("contexts") or []
    events: dict[tuple[str, float], HistoryEvent] = {}
    for ctx in contexts:
        if not isinstance(ctx, dict):
            continue
        client = str(ctx.get("client") or "")
        context = str(ctx.get("context") or "")
        context_item = str(ctx.get("contextItem") or "")
        for track in ctx.get("tracks") or []:
            if not isinstance(track, dict):
                continue
            recorded_at = parse_iso_timestamp(track.get("timestamp"))
            if recorded_at is None:
                continue
            track_ref = track.get("trackId") or {}
            if not isinstance(track_ref, dict):
                continue
            track_id = track_ref.get("id")
            if track_id is None:
                continue
            track_id_str = str(track_id)
            album_ref = track_ref.get("albumId")
            album_id = str(album_ref) if album_ref not in (None, "") else None
            key = (track_id_str, recorded_at)
            if key in events:
                continue
            events[key] = HistoryEvent(
                track_id=track_id_str,
                album_id=album_id,
                recorded_at=recorded_at,
                client=client,
                context=context,
                context_item=context_item,
            )
    return sorted(events.values(), key=lambda e: e.recorded_at, reverse=True)


class HistoryFetcher:
    """Тянет последние прослушивания из /users/{uid}/contexts."""

    def __init__(
        self,
        token_provider: Callable[[], str | None],
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._client = client
        self._owns_client = client is None
        self._uid: int | None = None

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0)
        return self._client

    def _headers(self) -> dict[str, str] | None:
        token = self._token_provider()
        if not token:
            return None
        return {"Authorization": f"OAuth {token}"}

    async def get_uid(self) -> int:
        """Узнать uid аккаунта (кэшируется)."""
        if self._uid is not None:
            return self._uid
        headers = self._headers()
        if headers is None:
            raise HistoryFetchError(401, "нет токена Яндекса")
        http = await self._http()
        async with yandex_request_slot():
            resp = await http.get(f"{API_BASE}{_ACCOUNT_STATUS_PATH}", headers=headers)
        if resp.status_code != 200:
            raise HistoryFetchError(resp.status_code, resp.text[:200])
        try:
            uid = resp.json()["result"]["account"]["uid"]
        except (KeyError, TypeError, ValueError) as exc:
            raise HistoryFetchError(resp.status_code, "неожиданный ответ account/status") from exc
        self._uid = int(uid)
        return self._uid

    async def fetch(self, *, context_count: int = 50, track_count: int = 10) -> list[HistoryEvent]:
        """Вернуть свежие прослушивания (свежие первыми).

        При HTTP 429 делает пару быстрых повторов с короткими паузами: такие
        отказы Яндекса часто мимолётны и проходят сами через секунды.

        Raises:
            HistoryFetchError: HTTP-ошибка или некорректный ответ.
        """
        headers = self._headers()
        if headers is None:
            raise HistoryFetchError(401, "нет токена Яндекса")
        uid = await self.get_uid()
        http = await self._http()
        url = f"{API_BASE}{_CONTEXTS_PATH.format(uid=uid)}"
        params = {"contextCount": context_count, "trackCount": track_count}

        for attempt in range(len(_RATE_LIMIT_RETRY_DELAYS) + 1):
            # Слот троттла держим только на время запроса, не на паузу между попытками.
            async with yandex_request_slot():
                resp = await http.get(url, params=params, headers=headers)
            if resp.status_code != 429 or attempt == len(_RATE_LIMIT_RETRY_DELAYS):
                break
            delay = _RATE_LIMIT_RETRY_DELAYS[attempt]
            log.info("История: HTTP 429, быстрый повтор через %.1f с", delay)
            await asyncio.sleep(delay)

        if resp.status_code != 200:
            raise HistoryFetchError(
                resp.status_code,
                resp.text[:200],
                retry_after=parse_retry_after(resp.headers.get("Retry-After")),
            )
        try:
            return parse_contexts(resp.json())
        except ValueError as exc:
            raise HistoryFetchError(resp.status_code, "некорректный JSON contexts") from exc
