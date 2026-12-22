"""Тесты history-fallback: парсер /contexts, HistoryTracker, ScrobbleLedger.

Семантика /contexts: запись появляется по ОКОНЧАНИИ трека, а её timestamp —
момент окончания (старт следующего трека).
"""

from __future__ import annotations

from pathlib import Path

from ynison_scrobbler.config import Settings
from ynison_scrobbler.trackers.history import HistoryTracker
from ynison_scrobbler.trackers.ledger import ScrobbleLedger
from ynison_scrobbler.trackers.playback import Scrobble
from ynison_scrobbler.yandex.history import (
    HistoryEvent,
    parse_contexts,
    parse_iso_timestamp,
)

TS0 = 1_700_000_000.0  # условный момент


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
    ended_at=TS0,
    client="alice",
    context="radio",
    item="user:onyourwave",
) -> HistoryEvent:
    return HistoryEvent(
        track_id=track_id,
        album_id="200",
        recorded_at=ended_at,  # в API это момент окончания записи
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
    assert events[0].track_id == "2"  # свежие первыми
    assert events[0].album_id is None
    assert events[0].client == "web"
    assert events[1].track_id == "1"
    assert events[1].album_id == "10"


def test_new_record_after_previous_gives_start_and_scrobble() -> None:
    tracker = HistoryTracker(make_settings())
    # В истории уже была предыдущая запись (prev), завершившаяся в TS0.
    tracker.prime([event(track_id="prev", ended_at=TS0)], lambda _t, _a: 200_000)

    durs = {"100": 200_000, "prev": 200_000}
    # Новый трек завершился через 200 с после prev -> прослушан целиком.
    out = tracker.update([event(track_id="100", ended_at=TS0 + 200)], TS0 + 200, lambda t, _a: durs.get(t))
    scrobbles = [e for e in out if isinstance(e, Scrobble)]
    assert len(scrobbles) == 1
    assert scrobbles[0].track_id == "100"
    # Старт = момент окончания предыдущей записи
    assert scrobbles[0].started_at == int(TS0)

    # Тот же список повторно — дубля нет
    out2 = tracker.update([event(track_id="100", ended_at=TS0 + 200)], TS0 + 210, lambda t, _a: durs.get(t))
    assert out2 == []


def test_record_without_previous_uses_duration() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([], lambda _t, _a: None)
    durs = {"100": 200_000}
    out = tracker.update([event(track_id="100", ended_at=TS0 + 300)], TS0 + 300, lambda t, _a: durs.get(t))
    scrobbles = [e for e in out if isinstance(e, Scrobble)]
    assert len(scrobbles) == 1
    # Старт оцениваем как end - duration = TS0 + 100
    assert scrobbles[0].started_at == int(TS0 + 100)


def test_short_skip_is_not_scrobbled() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([event(track_id="prev", ended_at=TS0)], lambda _t, _a: 200_000)
    durs = {"100": 200_000, "prev": 200_000}
    # Трек переключили через 20 секунд -> ниже порога (100 с)
    out = tracker.update([event(track_id="100", ended_at=TS0 + 20)], TS0 + 20, lambda t, _a: durs.get(t))
    assert not any(isinstance(e, Scrobble) for e in out)


def test_long_gap_falls_back_to_duration() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([event(track_id="prev", ended_at=TS0)], lambda _t, _a: 200_000)
    durs = {"100": 200_000, "prev": 200_000}
    # Между записями час — считаем, что трек проигран целиком
    out = tracker.update(
        [event(track_id="100", ended_at=TS0 + 3600)],
        TS0 + 3600,
        lambda t, _a: durs.get(t),
    )
    scrobbles = [e for e in out if isinstance(e, Scrobble)]
    assert len(scrobbles) == 1
    assert scrobbles[0].started_at == int(TS0 + 3600 - 200)


def test_unknown_duration_retried_later() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.prime([event(track_id="prev", ended_at=TS0)], lambda _t, _a: 200_000)
    durs: dict[str, int | None] = {"100": None}
    # Длительность пока неизвестна — не фиксируем состояние, ждём следующий опрос
    out = tracker.update([event(track_id="100", ended_at=TS0 + 200)], TS0 + 200, lambda t, _a: durs.get(t))
    assert out == []
    # Вот теперь длительность появилась
    durs["100"] = 200_000
    out2 = tracker.update([event(track_id="100", ended_at=TS0 + 200)], TS0 + 210, lambda t, _a: durs.get(t))
    assert len([e for e in out2 if isinstance(e, Scrobble)]) == 1


def test_disabled_tracker_is_noop() -> None:
    tracker = HistoryTracker(make_settings())
    tracker.set_enabled(False)
    assert tracker.update([event()], TS0 + 500, lambda _t, _a: 200_000) == []


def test_ledger_dedupes_within_window() -> None:
    ledger = ScrobbleLedger(same_source_window_sec=5, cross_source_window_sec=60)
    ledger.remember("100", TS0)  # source по умолчанию ynison
    assert ledger.is_duplicate("100", TS0 + 3)         # тот же источник, ±пара секунд
    assert ledger.is_duplicate("100", TS0 - 2)
    assert not ledger.is_duplicate("100", TS0 + 500)  # далеко по времени
    assert not ledger.is_duplicate("101", TS0)        # другой трек


def test_ledger_cross_source_wide_window() -> None:
    ledger = ScrobbleLedger(same_source_window_sec=5, cross_source_window_sec=60)
    ledger.remember("100", TS0, "ynison")
    # история пришла с другим (ошибочным в прошлом) стартом — всё равно дубль
    assert ledger.is_duplicate("100", TS0 + 45, "history")
    # а легитимный repeat-one того же источника в узком окне не подавляется
    assert not ledger.is_duplicate("100", TS0 + 45, "ynison")


def test_ledger_persists_across_restart(tmp_path) -> None:
    import time

    path = tmp_path / "ledger.json"
    recent = time.time() - 60
    ledger = ScrobbleLedger(path=path)
    ledger.remember("100", recent, "history")
    assert path.exists()

    # «Рестарт»: новый экземпляр подтягивает сохранённое и помнит скроббл
    # (включая источник — для кросс-дедупликации).
    restarted = ScrobbleLedger(path=path)
    restarted.load()
    assert restarted.is_duplicate("100", recent + 2, "history")
    assert restarted.is_duplicate("100", recent + 30, "ynison")

    # Старые записи (старше недели) не загружаются.
    old = ScrobbleLedger(path=tmp_path / "old.json")
    old.remember("200", TS0)  # TS0 — давно в прошлом
    reloaded = ScrobbleLedger(path=tmp_path / "old.json")
    reloaded.load()
    assert len(reloaded) == 0
