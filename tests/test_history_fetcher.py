"""Тесты HistoryFetcher: быстрый повтор при HTTP 429."""

from __future__ import annotations

import httpx
import pytest
import respx

from ynison_scrobbler.yandex import history as history_module
from ynison_scrobbler.yandex.history import API_BASE, HistoryFetcher, HistoryFetchError

STATUS_URL = f"{API_BASE}/account/status"
CONTEXTS_URL = f"{API_BASE}/users/42/contexts"


def _contexts_payload() -> dict:
    return {
        "result": {
            "contexts": [
                {
                    "client": "alice",
                    "context": "radio",
                    "contextItem": "user:wave",
                    "tracks": [
                        {"trackId": {"id": 1, "albumId": 10}, "timestamp": "2026-12-25T10:00:00+00:00"},
                    ],
                }
            ]
        }
    }


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(history_module.asyncio, "sleep", fake_sleep)
    return delays


@respx.mock
async def test_429_is_retried_and_succeeds() -> None:
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"result": {"account": {"uid": 42}}}))
    route = respx.get(CONTEXTS_URL).mock(
        side_effect=[
            httpx.Response(429, text="Concurrency limit exceeded"),
            httpx.Response(429, text="Concurrency limit exceeded"),
            httpx.Response(200, json=_contexts_payload()),
        ]
    )
    async with httpx.AsyncClient() as http:
        fetcher = HistoryFetcher(lambda: "tok", client=http)
        events = await fetcher.fetch(context_count=50, track_count=10)

    assert len(events) == 1
    assert events[0].track_id == "1"
    assert route.call_count == 3


@respx.mock
async def test_429_persistent_raises_after_retries() -> None:
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"result": {"account": {"uid": 42}}}))
    route = respx.get(CONTEXTS_URL).mock(return_value=httpx.Response(429, text="too-many-requests"))
    async with httpx.AsyncClient() as http:
        fetcher = HistoryFetcher(lambda: "tok", client=http)
        with pytest.raises(HistoryFetchError) as exc_info:
            await fetcher.fetch()

    assert exc_info.value.status_code == 429
    assert route.call_count == 3  # первая попытка + два быстрых повтора


@respx.mock
async def test_non_429_error_not_retried() -> None:
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"result": {"account": {"uid": 42}}}))
    route = respx.get(CONTEXTS_URL).mock(return_value=httpx.Response(500, text="oops"))
    async with httpx.AsyncClient() as http:
        fetcher = HistoryFetcher(lambda: "tok", client=http)
        with pytest.raises(HistoryFetchError) as exc_info:
            await fetcher.fetch()

    assert exc_info.value.status_code == 500
    assert route.call_count == 1
