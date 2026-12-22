"""Тесты history-fallback: парсер /contexts, HistoryTracker, ScrobbleLedger."""

from __future__ import annotations

from pathlib import Path

from ynison_scrobbler.config import Settings
from ynison_scrobbler.trackers.history import HistoryTracker
from ynison_scrobbler.trackers.ledger import ScrobbleLedger
from ynison_scrobbler.trackers.playback import NowPlaying, Scrobble
from ynison_scrobbler.yandex.history import (
    HistoryEvent,
    parse_contexts,
    parse_iso_timestamp,
)

TS0 = 1_700_000_000.0  # условный старт


def make_settings(**overrides) -> Settings:
    base = dict(
        lastfm_api_key="k",
        lastfm_api_secret="s",
        db_path=Path("data/test.db"),
        min_listen_ms=30_000,
        scrobble_percent=50,
        long_track_cutoff_ms=240_000,
    )
    base.update(overrides)
    return Settings(**base)


def event(
    track_id="100",
    started_at=TS0,
    client="alice",
    context="radio",
    item="user:onyourwave",
) -> HistoryEvent:
    return HistoryEvent(
        track_id=track_id,
        album_id="200",
        started_at=started_at,
        client=client,
        context=context,
        context_item=item,
    )


def test_parse_iso_timestamp() -> None:
    ts = parse_iso_timestamp("2026-12-22T12:19:48+00:00")
    assert ts is not None
    assert parse_iso_timestamp("not-a-date") is None
    assert parse_iso_timestamp(None) is None


def test_parse_contexts_flattens_and_sorts() -> None:
    payload = {
        "result": {
            "contexts": [
                {
                    "client": "alice",
                    "context": "radio",
                    "contextItem": "user:onyourwave",
                    "tracks": [
                        {"trackId": {"id": 1, "albumId": 10}, "timestamp": "2026-12-22T12:00:00+00:00"},
                    ],
                },
                {
                    "client": "web",
                    "context": "album",
                    "contextItem": "5",
                    "tracks": [
                        {"trackId": {"id": 2}, "timestamp": "2026-12-22T12:05:00+00:00"},
                    ],
                },
            ]
        }
    }
    events = parse_contexts(payload)
    assert len(events) == 2
    # Свежие первыми
    assert events[0].track_id == "2"
    assert events[0].album_id is None
    assert events[0].client == "web"
    assert events[1].track_id == "1"
    assert events[1].album_id == "10"


def test_now_playing_then_scrobble_after_threshold() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([], lambda _t, _a: None)

    # duration 200s -> порог 100s
    durs = {"100": 200_000}
    events = tracker.update([event()], TS0 + 5, lambda t, _a: durs.get(t))
    assert any(isinstance(e, NowPlaying) for e in events)
    assert not any(isinstance(e, Scrobble) for e in events)

    events = tracker.update([event()], TS0 + 101, lambda t, _a: durs.get(t))
    scrobbles = [e for e in events if isinstance(e, Scrobble)]
    assert len(scrobbles) == 1
    assert scrobbles[0].started_at == int(TS0)

    # повторно не шлём
    events = tracker.update([event()], TS0 + 150, lambda t, _a: durs.get(t))
    assert not any(isinstance(e, Scrobble) for e in events)


def test_no_scrobble_if_played_too_short() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([], lambda _t, _a: None)
    durs = {"100": 200_000, "101": 200_000}

    tracker.update([event(track_id="100")], TS0 + 5, lambda t, _a: durs.get(t))
    # Трек сменился через 20 секунд -> не скробблим
    events = tracker.update([event(track_id="101", started_at=TS0 + 20)], TS0 + 25, lambda t, _a: durs.get(t))
    assert not any(isinstance(e, Scrobble) for e in events)
    assert any(isinstance(e, NowPlaying) for e in events)


def test_previous_track_finalized_on_change() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([], lambda _t, _a: None)
    durs = {"100": 200_000, "101": 200_000}
    tracker.update([event(track_id="100")], TS0 + 5, lambda t, _a: durs.get(t))
    # Следующий появился через 120с -> порог 100с набран, должен уйти скроббл
    events = tracker.update(
        [event(track_id="101", started_at=TS0 + 120)],
        TS0 + 125,
        lambda t, _a: durs.get(t),
    )
    scrobbles = [e for e in events if isinstance(e, Scrobble)]
    assert len(scrobbles) == 1
    assert scrobbles[0].track_id == "100"


def test_prime_ignores_pre_existing() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([event()], lambda _t, _a: 200_000)
    # Уже было на старте -> ни Now Playing, ни скроббла
    events = tracker.update([event()], TS0 + 500, lambda _t, _a: 200_000)
    assert events == []


def test_stale_event_is_ignored_completely() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([], lambda _t, _a: None)
    # Трек стартовал час назад и давно закончился: ни Now Playing, ни скроббла —
    # это «хвост» из истории, а не текущее прослушивание.
    events = tracker.update([event(started_at=TS0)], TS0 + 3600, lambda _t, _a: 200_000)
    assert events == []
    # И при следующих опросах он тоже не «досчитает» до порога.
    assert tracker.update([event(started_at=TS0)], TS0 + 3700, lambda _t, _a: 200_000) == []


def test_disabled_tracker_is_noop() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([], lambda _t, _a: None)
    tracker.set_enabled(False)
    assert tracker.update([event()], TS0 + 500, lambda _t, _a: 200_000) == []


def test_ledger_dedupes_within_window() -> None:
    ledger = ScrobbleLedger(window_sec=120)
    ledger.remember("100", TS0)
    assert ledger.is_duplicate("100", TS0 + 3)       # тот же старт ±несколько секунд
    assert ledger.is_duplicate("100", TS0 - 5)
    assert not ledger.is_duplicate("100", TS0 + 500)  # далеко по времени
    assert not ledger.is_duplicate("101", TS0)        # другой трек
