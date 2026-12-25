"""Тесты backoff опроса истории и резолва самых свежих событий."""

from __future__ import annotations

import time
from pathlib import Path

from ynison_scrobbler.config import Settings
from ynison_scrobbler.daemon.core import ScrobblerDaemon
from ynison_scrobbler.yandex.history import (
    HistoryEvent,
    HistoryFetchError,
    parse_retry_after,
)


def make_daemon(tmp_path: Path, **overrides) -> ScrobblerDaemon:
    base = dict(
        lastfm_api_key="k",
        lastfm_api_secret="s",
        db_path=tmp_path / "state.db",
        yandex_session_file=tmp_path / "session.json",
        history_poll_interval_sec=45,
        history_backoff_max_sec=300,
    )
    base.update(overrides)
    return ScrobblerDaemon(Settings(**base))


def event(track_id: str, ended_at: float) -> HistoryEvent:
    return HistoryEvent(
        track_id=track_id,
        album_id="1",
        recorded_at=ended_at,
        client="alice",
        context="radio",
        context_item="user:wave",
    )


def test_parse_retry_after() -> None:
    assert parse_retry_after("30") == 30.0
    assert parse_retry_after(" 2.5 ") == 2.5
    assert parse_retry_after("0") is None
    assert parse_retry_after("Wed, 21 Oct 2026 07:28:00 GMT") is None
    assert parse_retry_after(None) is None


async def test_429_backoff_grows_and_respects_retry_after(tmp_path: Path) -> None:
    daemon = make_daemon(tmp_path)

    async def fail_429(*, context_count: int, track_count: int):
        raise HistoryFetchError(429, "too-many-requests")

    async def fail_429_retry(*, context_count: int, track_count: int):
        raise HistoryFetchError(429, "too-many-requests", retry_after=90.0)

    daemon.history_fetcher.fetch = fail_429  # type: ignore[method-assign]

    # База 45 -> 90 -> 180 -> ... до потолка 300.
    assert await daemon._history_poll_once() == 90.0
    daemon._history_delay_sec = 90.0
    assert await daemon._history_poll_once() == 180.0
    daemon._history_delay_sec = 200.0
    assert await daemon._history_poll_once() == 300.0

    # Retry-After больше расчётной паузы — берём его (но не выше потолка).
    daemon._history_delay_sec = 45.0
    daemon.history_fetcher.fetch = fail_429_retry  # type: ignore[method-assign]
    assert await daemon._history_poll_once() == 90.0
    daemon.history_fetcher.fetch = lambda **_: (_ for _ in ()).throw(
        HistoryFetchError(429, "x", retry_after=10_000.0)
    )  # type: ignore[method-assign]
    daemon._history_delay_sec = 45.0
    assert await daemon._history_poll_once() == 300.0


async def test_non_429_error_soft_backoff(tmp_path: Path) -> None:
    daemon = make_daemon(tmp_path)

    async def fail_500(*, context_count: int, track_count: int):
        raise HistoryFetchError(500, "oops")

    daemon.history_fetcher.fetch = fail_500  # type: ignore[method-assign]
    assert await daemon._history_poll_once() == 90.0
    daemon._history_delay_sec = 100.0
    assert await daemon._history_poll_once() == 120.0  # мягкий потолок


async def test_success_resets_delay_and_resolves_only_fresh(tmp_path: Path) -> None:
    daemon = make_daemon(tmp_path)
    daemon._history_delay_sec = 300.0
    daemon._history_primed = True

    now = time.time()
    events = [
        event("new", now - 60.0),
        event("old", now - 120.0),
    ]

    async def fake_fetch(*, context_count: int, track_count: int):
        return events

    resolved: list[str] = []

    async def fake_resolve(track_id: str, album_id: str | None):
        resolved.append(track_id)
        return {"duration_ms": 200_000}

    daemon.history_fetcher.fetch = fake_fetch  # type: ignore[method-assign]
    daemon.resolver.resolve = fake_resolve  # type: ignore[method-assign]

    delay = await daemon._history_poll_once()
    assert delay == 45.0
    # Резолвим только самое свежее событие на контекст, старое не трогаем.
    assert resolved == ["new"]


def test_latest_per_context() -> None:
    from ynison_scrobbler.trackers.history import HistoryTracker

    tracker = HistoryTracker(Settings(lastfm_api_key="k", db_path=Path("x.db")))
    a_old = event("a1", 100.0)
    a_new = event("a2", 200.0)
    other_ctx = HistoryEvent(
        track_id="b1",
        album_id="1",
        recorded_at=150.0,
        client="web",
        context="album",
        context_item="5",
    )
    fresh = tracker.latest_per_context([a_old, other_ctx, a_new])
    assert [e.track_id for e in fresh] == ["a2", "b1"]
