"""Тесты конечного автомата прослушивания."""

from __future__ import annotations

from pathlib import Path

from ynison_scrobbler.config import Settings
from ynison_scrobbler.trackers.playback import (
    NowPlaying,
    PlayableSnapshot,
    PlaybackTracker,
    Scrobble,
)


def make_settings(**overrides) -> Settings:
    base = dict(
        lastfm_api_key="k",
        lastfm_api_secret="s",
        db_path=Path("data/test.db"),
        min_listen_ms=30_000,
        scrobble_percent=50,
        long_track_cutoff_ms=240_000,
        skip_local_tracks=True,
        scrobble_infinite=True,
    )
    base.update(overrides)
    return Settings(**base)


def snap(**overrides) -> PlayableSnapshot:
    base = dict(
        key="a1",
        track_id="123",
        album_id="456",
        title="Song",
        duration_ms=200_000,
        progress_ms=0,
        paused=False,
        playable_type="track",
        device_title="Station",
        now_epoch=1_000_000.0,
    )
    base.update(overrides)
    return PlayableSnapshot(**base)


def test_now_playing_emitted_once() -> None:
    tracker = PlaybackTracker(make_settings())
    events = tracker.update(snap(progress_ms=0))
    assert any(isinstance(e, NowPlaying) for e in events)
    events2 = tracker.update(snap(progress_ms=5_000))
    assert not any(isinstance(e, NowPlaying) for e in events2)


def test_scrobble_after_half_duration() -> None:
    tracker = PlaybackTracker(make_settings())
    tracker.update(snap(progress_ms=0))
    # 200s duration -> threshold 100s
    events = tracker.update(snap(progress_ms=101_000))
    assert any(isinstance(e, Scrobble) for e in events)
    # повторно не шлём
    events2 = tracker.update(snap(progress_ms=150_000))
    assert not any(isinstance(e, Scrobble) for e in events2)


def test_short_track_not_scrobbled() -> None:
    tracker = PlaybackTracker(make_settings())
    tracker.update(snap(duration_ms=20_000, progress_ms=0))
    events = tracker.update(snap(duration_ms=20_000, progress_ms=19_000))
    # 50% = 10s, но min_listen = 30s не достигнут
    assert not any(isinstance(e, Scrobble) for e in events)


def test_long_track_capped_at_cutoff() -> None:
    tracker = PlaybackTracker(make_settings())
    # 20 минут -> порог должен быть 4 минуты (cutoff), а не 10 минут
    tracker.update(snap(duration_ms=1_200_000, progress_ms=0))
    events = tracker.update(snap(duration_ms=1_200_000, progress_ms=241_000))
    assert any(isinstance(e, Scrobble) for e in events)


def test_paused_does_not_scrobble() -> None:
    tracker = PlaybackTracker(make_settings())
    tracker.update(snap(progress_ms=0))
    events = tracker.update(snap(progress_ms=120_000, paused=True))
    assert not any(isinstance(e, Scrobble) for e in events)


def test_local_track_skipped() -> None:
    tracker = PlaybackTracker(make_settings())
    events = tracker.update(snap(playable_type="local", duration_ms=200_000))
    assert events == []


def test_device_allowlist() -> None:
    settings = make_settings(devices_allowlist=["Station"])
    tracker = PlaybackTracker(settings)
    assert tracker.update(snap(device_title="Station", progress_ms=0))
    events = tracker.update(snap(key="b2", device_title="Phone", progress_ms=0))
    assert events == []


def test_infinite_scrobbled_by_min_listen() -> None:
    tracker = PlaybackTracker(make_settings())
    tracker.update(snap(playable_type="infinite", duration_ms=0, progress_ms=0))
    events = tracker.update(snap(playable_type="infinite", duration_ms=0, progress_ms=31_000))
    assert any(isinstance(e, Scrobble) for e in events)


def test_track_change_finalizes_previous() -> None:
    tracker = PlaybackTracker(make_settings())
    tracker.update(snap(key="a", duration_ms=200_000, progress_ms=0))
    tracker.update(snap(key="a", duration_ms=200_000, progress_ms=101_000))  # scrobbled already
    events = tracker.update(snap(key="b", track_id="999", duration_ms=200_000, progress_ms=0))
    # Новый трек: должен быть NowPlaying, а предыдущий уже заскробблен
    assert any(isinstance(e, NowPlaying) for e in events)


def test_disabled_tracker_emits_nothing() -> None:
    tracker = PlaybackTracker(make_settings())
    tracker.set_enabled(False)
    events = tracker.update(snap(progress_ms=150_000, key="a"))
    assert events == []
    # После включения начинаем отслеживать с чистого листа.
    tracker.set_enabled(True)
    events = tracker.update(snap(progress_ms=0, key="b"))
    assert any(isinstance(e, NowPlaying) for e in events)


def test_tick_scrobbles_between_frames() -> None:
    tracker = PlaybackTracker(make_settings())
    # Один фрейм в начале трека (200s), больше фреймов нет.
    tracker.update(snap(duration_ms=200_000, progress_ms=0, now_epoch=1000.0))
    # Через 101 с тик должен заскробблить (порог 100 с), не дожидаясь нового фрейма.
    events = tracker.tick(1000.0 + 101.0)
    scrobbles = [e for e in events if isinstance(e, Scrobble)]
    assert len(scrobbles) == 1
    assert scrobbles[0].started_at == 1000
    # Повторный тик не шлёт дубль
    assert tracker.tick(1000.0 + 150.0) == []


def test_tick_ignores_paused_track() -> None:
    tracker = PlaybackTracker(make_settings())
    tracker.update(snap(duration_ms=200_000, progress_ms=0, paused=True, now_epoch=1000.0))
    assert tracker.tick(1000.0 + 200.0) == []


def test_repeat_one_scrbbles_again_on_progress_reset() -> None:
    tracker = PlaybackTracker(make_settings())
    # Первый проход: дошли до 150s -> скроббл.
    tracker.update(snap(key="a", duration_ms=200_000, progress_ms=0))
    first = tracker.update(snap(key="a", duration_ms=200_000, progress_ms=150_000))
    assert any(isinstance(e, Scrobble) for e in first)

    # Повтор с тем же action_id: прогресс упал к началу -> начинаем заново.
    second_start = tracker.update(snap(key="a", duration_ms=200_000, progress_ms=1_000))
    assert any(isinstance(e, NowPlaying) for e in second_start)

    second = tracker.update(snap(key="a", duration_ms=200_000, progress_ms=150_000))
    scrobbles = [e for e in second if isinstance(e, Scrobble)]
    assert len(scrobbles) == 1
