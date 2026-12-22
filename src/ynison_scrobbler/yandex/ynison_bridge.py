"""Мост между моделями Ynison и нашим PlayableSnapshot.

Ynison отдаёт protobuf-модели (yandex_music.ynison.models). Здесь мы извлекаем
нужные поля, нормализуем тип playable и определяем устройство. Слой изолирован,
чтобы тестировать трекер без сети.
"""

from __future__ import annotations

import time
from typing import Any

from ..trackers.playback import PlayableSnapshot

# Значения PlayablePlayableType из yandex_music.ynison.models
_TYPE_MAP = {
    1: "track",
    2: "local",
    3: "infinite",
    4: "video",
}


def _playable_type(value: Any) -> str:
    # value может быть enum (int-совместимым) или int
    try:
        code = int(value)
    except (TypeError, ValueError):
        return "unknown"
    return _TYPE_MAP.get(code, "unknown")


def _current_playable(state: Any) -> Any | None:
    queue = getattr(getattr(state, "player_state", None), "player_queue", None)
    if queue is None:
        return None
    idx = getattr(queue, "current_playable_index", -1)
    playables = getattr(queue, "playable_list", None) or []
    if 0 <= idx < len(playables):
        return playables[idx]
    return None


def _active_device_title(state: Any) -> tuple[str, int | None]:
    active_id = getattr(state, "active_device_id_optional", None)
    if not active_id:
        return ("(нет активного устройства)", None)
    for dev in getattr(state, "devices", None) or []:
        info = getattr(dev, "info", None)
        if info is not None and getattr(info, "device_id", None) == active_id:
            return (getattr(info, "title", "unknown"), int(getattr(info, "type", 0)))
    return ("unknown", None)


def _has_injected(state: Any) -> bool:
    """Играет ли сейчас инжект (реклама/шот Алисы/преролл) вместо музыки."""
    inject = getattr(getattr(state, "player_state", None), "player_queue_inject_optional", None)
    if inject is None:
        return False
    playable = getattr(inject, "playable", None)
    return bool(playable is not None and getattr(playable, "playable_id", ""))


def build_snapshot(state: Any, *, now_epoch: float | None = None) -> PlayableSnapshot | None:
    """Собрать снимок текущего воспроизведения из состояния Ynison.

    Возвращает ``None``, если очередь пуста или сейчас играет инжект
    (реклама/шот Алисы) — такие фреймы не должны попадать в трекер.
    """
    if _has_injected(state):
        return None
    playable = _current_playable(state)
    if playable is None:
        return None

    from yandex_music.ynison import utils as ynison_utils  # локальный импорт: тяжёлая зависимость

    player_state = state.player_state
    status = player_state.status
    now = now_epoch if now_epoch is not None else time.time()
    progress = ynison_utils.get_current_progress_ms(status, now_ms=int(now * 1000))
    device_title, _device_type = _active_device_title(state)

    track_id = str(getattr(playable, "playable_id", ""))
    album_id = getattr(playable, "album_id_optional", None)
    action_id = getattr(playable, "playback_action_id_optional", None)

    # Ключ проигрывания: action_id самый надёжный; иначе — track + момент старта.
    start = now - progress / 1000.0
    key = action_id or f"{track_id}:{int(start)}"

    return PlayableSnapshot(
        key=key,
        track_id=track_id,
        album_id=album_id,
        title=getattr(playable, "title", ""),
        duration_ms=int(getattr(status, "duration_ms", 0) or 0),
        progress_ms=int(progress),
        paused=bool(getattr(status, "paused", False)),
        playable_type=_playable_type(getattr(playable, "playable_type", 0)),
        device_title=device_title,
        now_epoch=now,
    )
