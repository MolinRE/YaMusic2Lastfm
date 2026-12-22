"""Тесты моста Ynison -> PlayableSnapshot и probe-форматирования."""

from __future__ import annotations

from typing import Any

from yandex_music.ynison.models import ynison_state as ys

from ynison_scrobbler.yandex.probe import describe_state, fmt_duration, summarize_frame
from ynison_scrobbler.yandex.ynison_bridge import build_snapshot

_NOW_MS = 1_700_000_000_000


def make_state(
    *,
    playable_type: int = 1,
    title: str = "Song",
    progress_ms: int = 60_000,
    duration_ms: int = 200_000,
    paused: bool = False,
    action_id: str | None = "act-1",
    active_device: str | None = "d1",
    devices: list[dict[str, Any]] | None = None,
    inject: dict[str, Any] | None = None,
) -> ys.PutYnisonStateResponse:
    playable: dict[str, Any] = {
        "playable_id": "333",
        "album_id_optional": "444",
        "playable_type": playable_type,
        "from": "web",
        "title": title,
    }
    if action_id is not None:
        playable["playback_action_id_optional"] = action_id

    player_state: dict[str, Any] = {
        "status": {
            "progress_ms": progress_ms,
            "duration_ms": duration_ms,
            "paused": paused,
            "playback_speed": 1.0,
            "version": {"device_id": "d1", "version": 5, "timestamp_ms": _NOW_MS},
        },
        "player_queue": {
            "current_playable_index": 0,
            "playable_list": [playable],
        },
    }
    if inject is not None:
        player_state["player_queue_inject_optional"] = inject

    raw: dict[str, Any] = {
        "player_state": player_state,
        "devices": devices if devices is not None else [
            {"info": {"device_id": "d1", "title": "Station Mini", "type": 4}},
        ],
        "timestamp_ms": _NOW_MS,
        "rid": "r1",
    }
    if active_device is not None:
        raw["active_device_id_optional"] = active_device
    return ys.PutYnisonStateResponse().from_dict(raw)


def test_build_snapshot_uses_action_id_and_station() -> None:
    state = make_state()
    snap = build_snapshot(state, now_epoch=_NOW_MS / 1000.0 + 10.0)
    assert snap is not None
    # ключ = track_id + action_id (action_id не уникален между треками)
    assert snap.key == "333:act-1"
    assert snap.track_id == "333"
    assert snap.album_id == "444"
    assert snap.title == "Song"
    assert snap.playable_type == "track"
    assert snap.device_title == "Station Mini"
    assert snap.duration_ms == 200_000
    # progress_ms во фрейме уже актуальный — не раздувается прошедшим временем
    assert snap.progress_ms == 60_000


def test_build_snapshot_extrapolates_progress_from_receipt_time() -> None:
    state = make_state(progress_ms=60_000, duration_ms=200_000)
    received = _NOW_MS / 1000.0
    # спустя 10 с после получения фрейма прогресс должен дорасти на 10 с
    snap = build_snapshot(state, now_epoch=received + 10.0, received_at=received)
    assert snap is not None
    assert snap.progress_ms == 70_000


def test_build_snapshot_paused_does_not_extrapolate() -> None:
    state = make_state(progress_ms=60_000, paused=True)
    received = _NOW_MS / 1000.0
    snap = build_snapshot(state, now_epoch=received + 10.0, received_at=received)
    assert snap is not None
    assert snap.progress_ms == 60_000


def test_build_snapshot_does_not_double_count_stale_version_timestamp() -> None:
    # version.timestamp_ms очень старый (час назад) — раньше это раздувало прогресс
    state = make_state(progress_ms=60_000, duration_ms=200_000)
    snap = build_snapshot(state, now_epoch=_NOW_MS / 1000.0 + 3600.0)
    assert snap is not None
    assert snap.progress_ms == 60_000


def test_build_snapshot_without_action_id_falls_back_to_track_and_start() -> None:
    state = make_state(action_id=None, progress_ms=30_000)
    now = _NOW_MS / 1000.0
    snap = build_snapshot(state, now_epoch=now)
    assert snap is not None
    start = now - 30.0
    assert snap.key == f"333:{int(start)}"


def test_build_snapshot_returns_none_for_ad_inject() -> None:
    ad = {
        "playing_status": {"progress_ms": 100, "duration_ms": 15_000, "paused": False},
        "playable": {"playable_id": "ad-1", "playable_type": 2, "title": "Реклама"},
    }
    state = make_state(inject=ad)
    assert build_snapshot(state, now_epoch=_NOW_MS / 1000.0) is None


def test_build_snapshot_returns_none_when_queue_empty() -> None:
    raw = {
        "player_state": {
            "status": {"progress_ms": 0, "duration_ms": 0, "paused": True},
            "player_queue": {"current_playable_index": 0, "playable_list": []},
        },
        "devices": [],
    }
    state = ys.PutYnisonStateResponse().from_dict(raw)
    assert build_snapshot(state) is None


def test_playable_types_mapping() -> None:
    for code, expected in [(1, "track"), (2, "local"), (3, "infinite"), (4, "video")]:
        snap = build_snapshot(make_state(playable_type=code), now_epoch=_NOW_MS / 1000.0)
        assert snap is not None and snap.playable_type == expected


def test_fmt_duration() -> None:
    assert fmt_duration(0) == "0:00"
    assert fmt_duration(61_000) == "1:01"
    assert fmt_duration(3_600_000) == "60:00"


def test_describe_state_mentions_active_speaker_and_track() -> None:
    state = make_state()
    text = describe_state(state, token=None, resolve_meta=False)
    assert "Активное устройство: Station Mini" in text
    assert "[SMART_SPEAKER]" in text
    assert "← активное" in text
    assert "Song" in text
    assert "▶ играет" in text
    assert "1:00/3:20" in text


def test_describe_state_marks_ad_inject() -> None:
    ad = {
        "playing_status": {"progress_ms": 100, "duration_ms": 15_000},
        "playable": {"playable_id": "ad-1", "playable_type": 2, "title": "Реклама"},
    }
    text = describe_state(make_state(inject=ad), resolve_meta=False)
    assert "Инжект" in text
    assert "AD" in text


def test_summarize_frame() -> None:
    line = summarize_frame(make_state())
    assert "Station Mini" in line
    assert "▶" in line
    assert "'Song'" in line
    assert "TRACK" in line
    assert "1:00/3:20" in line
