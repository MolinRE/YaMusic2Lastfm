"""Диагностика Ynison: что сейчас в эфире, какие устройства видны.

Используется командой `ynison-scrobbler probe`, чтобы подтвердить на боевом
аккаунте, что умная колонка (SMART_SPEAKER) видна в Ynison и состояние приходит
в реальном времени. Отдельный `device_id`, чтобы не вытеснять работающий демон.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

# Текстовые имена типов устройств (ynison_state.DeviceType).
_DEVICE_TYPES = {
    0: "UNSPECIFIED",
    1: "WEB",
    2: "ANDROID",
    3: "IOS",
    4: "SMART_SPEAKER",
    5: "WEB_TV",
    6: "ANDROID_TV",
    7: "APPLE_TV",
    8: "ANDROID_WEAR",
    9: "WEB_DESKTOP",
}

_PLAYABLE_TYPES = {
    0: "UNSPECIFIED",
    1: "TRACK",
    2: "LOCAL_TRACK",
    3: "INFINITE",
    4: "VIDEO_CLIP",
}

_INJECT_TYPES = {
    0: "UNSPECIFIED",
    1: "ALICE_SHOT",
    2: "AD",
    3: "PREROLL",
}


def _enum_name(value: Any, mapping: dict[int, str]) -> str:
    name = getattr(value, "name", None)
    if isinstance(name, str) and name:
        return name
    try:
        return mapping.get(int(value), str(value))
    except (TypeError, ValueError):
        return str(value)


def fmt_duration(ms: int) -> str:
    """Миллисекунды -> «м:сс»."""
    if ms is None:
        return "?"
    seconds = max(0, int(ms) // 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _active_device_id(state: Any) -> str | None:
    active = getattr(state, "active_device_id_optional", None)
    return active or None


def _queue(state: Any) -> Any:
    return getattr(getattr(state, "player_state", None), "player_queue", None)


def _current_playable(state: Any) -> Any | None:
    queue = _queue(state)
    if queue is None:
        return None
    index = getattr(queue, "current_playable_index", -1)
    playables = getattr(queue, "playable_list", None) or []
    if 0 <= index < len(playables):
        return playables[index]
    return None


def _injected(state: Any) -> Any | None:
    inject = getattr(getattr(state, "player_state", None), "player_queue_inject_optional", None)
    if inject is None:
        return None
    playable = getattr(inject, "playable", None)
    if playable is not None and getattr(playable, "playable_id", ""):
        return inject
    return None


def resolve_track_meta(token: str, track_id: str, album_id: str | None) -> dict | None:
    """Синхронно резолвит исполнителя/название/альбом через REST API Яндекса."""
    params = {"track-ids": f"{track_id}:{album_id}" if album_id else str(track_id)}
    try:
        response = httpx.get(
            "https://api.music.yandex.net/tracks",
            params=params,
            headers={"Authorization": f"OAuth {token}"},
            timeout=10.0,
        )
        response.raise_for_status()
        result = response.json().get("result") or []
        if not result:
            return None
        track = result[0]
        artists = ", ".join(a.get("name", "") for a in track.get("artists", []) if a.get("name"))
        album = (track.get("albums") or [{}])[0].get("title")
        duration = track.get("durationMs", track.get("duration_ms"))
        return {
            "artist": artists or "Unknown",
            "title": track.get("title", ""),
            "album": album,
            "duration_ms": duration,
        }
    except (httpx.HTTPError, ValueError):
        return None


def describe_state(
    state: Any,
    *,
    token: str | None = None,
    resolve_meta: bool = True,
) -> str:
    """Человекочитаемое описание состояния Ynison."""
    lines: list[str] = []
    active_id = _active_device_id(state)

    devices = list(getattr(state, "devices", None) or [])
    active_title = None
    for device in devices:
        info = getattr(device, "info", None)
        if info is None:
            continue
        if getattr(info, "device_id", None) == active_id:
            active_title = getattr(info, "title", "unknown")
            break
    lines.append(f"Активное устройство: {active_title or '(нет активного)'}")

    lines.append("Устройства:")
    if not devices:
        lines.append("  (список пуст)")
    for device in devices:
        info = getattr(device, "info", None)
        if info is None:
            continue
        title = getattr(info, "title", "?")
        dtype = _enum_name(getattr(info, "type", 0), _DEVICE_TYPES)
        offline = bool(getattr(device, "is_offline", False))
        state_label = "offline" if offline else "online"
        marker = "  ← активное" if getattr(info, "device_id", None) == active_id else ""
        lines.append(f"  - {title} [{dtype}] ({state_label}){marker}")

    inject = _injected(state)
    if inject is not None:
        inj_playable = inject.playable
        lines.append(
            f"⚡ Инжект (не музыка): {getattr(inj_playable, 'title', '')!r} "
            f"[{_enum_name(getattr(inj_playable, 'playable_type', 0), _INJECT_TYPES)}]"
        )

    playable = _current_playable(state)
    status = getattr(getattr(state, "player_state", None), "status", None)
    if playable is None:
        lines.append("Трек: (очередь пуста)")
    else:
        track_id = str(getattr(playable, "playable_id", ""))
        album_id = getattr(playable, "album_id_optional", None)
        ptype = _enum_name(getattr(playable, "playable_type", 0), _PLAYABLE_TYPES)
        title = getattr(playable, "title", "") or "(без названия)"
        action_id = getattr(playable, "playback_action_id_optional", None)

        title_line = f"Трек: {title}"
        if token and resolve_meta and track_id:
            meta = resolve_track_meta(token, track_id, album_id)
            if meta:
                title_line = f"Трек: {meta['artist']} — {meta['title']}"
        lines.append(title_line)
        lines.append(f"  id={track_id} album={album_id} type={ptype}")
        if action_id:
            lines.append(f"  action_id={action_id}")

    if status is not None:
        paused = bool(getattr(status, "paused", False))
        progress = int(getattr(status, "progress_ms", 0) or 0)
        duration = int(getattr(status, "duration_ms", 0) or 0)
        speed = getattr(status, "playback_speed", 0.0) or 0.0
        lines.append(
            f"Статус: {'⏸ пауза' if paused else '▶ играет'} "
            f"{fmt_duration(progress)}/{fmt_duration(duration)} (speed={speed})"
        )

    return "\n".join(lines)


def summarize_frame(state: Any) -> str:
    """Короткая однострочная сводка фрейма (для режима --listen)."""
    playable = _current_playable(state)
    status = getattr(getattr(state, "player_state", None), "status", None)
    active_id = _active_device_id(state)
    device_title = "?"
    for device in getattr(state, "devices", None) or []:
        info = getattr(device, "info", None)
        if info is not None and getattr(info, "device_id", None) == active_id:
            device_title = getattr(info, "title", "?")
            break
    if _injected(state) is not None:
        return f"устройство={device_title!r} инжект (реклама/шот)"
    if playable is None:
        return f"устройство={device_title!r} очередь пуста"
    paused = bool(getattr(status, "paused", False)) if status is not None else False
    progress = int(getattr(status, "progress_ms", 0) or 0) if status is not None else 0
    duration = int(getattr(status, "duration_ms", 0) or 0) if status is not None else 0
    ptype = _enum_name(getattr(playable, "playable_type", 0), _PLAYABLE_TYPES)
    return (
        f"устройство={device_title!r} {'⏸' if paused else '▶'} "
        f"{getattr(playable, 'title', '')!r} [{ptype}] id={getattr(playable, 'playable_id', '')} "
        f"{fmt_duration(progress)}/{fmt_duration(duration)}"
    )


def _parse_raw_frame(message: str) -> Any:
    """Служебное: разбор сырого JSON-фрейма в модель (для --raw/listen)."""
    from yandex_music.ynison.models import ynison_state

    data = json.loads(message)
    return ynison_state.PutYnisonStateResponse().from_dict(data)


def run_probe(
    token: str,
    *,
    listen_seconds: int = 0,
    raw: bool = False,
    resolve_meta: bool = True,
    device_title: str = "Ynison Scrobbler Probe",
    out: Callable[[str], None] = print,
) -> int:
    """Подключиться к Ynison и вывести состояние.

    Args:
        token: OAuth-токен Яндекс.Музыки.
        listen_seconds: 0 — один снимок; >0 — слушать поток столько секунд.
        raw: печатать сырой JSON состояния.
        resolve_meta: резолвить исполнителя через REST (видно и «artist — title»).

    Returns:
        Код возврата (0 — успех).
    """
    from yandex_music.exceptions import YnisonError
    from yandex_music.ynison import YnisonClient, messages

    client = YnisonClient(
        token,
        device_id=messages.generate_device_id(seed=f"ynison-scrobbler-probe:{token}"),
        device_title=device_title,
    )

    def _emit_state(state: Any) -> None:
        if raw:
            try:
                out(json.dumps(state.to_dict(), ensure_ascii=False, indent=2, default=str))
            except Exception:  # pragma: no cover - defensive
                out(repr(state))
        else:
            out(describe_state(state, token=token, resolve_meta=resolve_meta))

    if listen_seconds <= 0:
        try:
            with client.session(timeout=20.0) as connected:
                _emit_state(connected.state)
        except YnisonError as exc:
            out(f"Ошибка Ynison: {exc}")
            return 1
        return 0

    frame_no = 0

    def _on_state(state: Any) -> None:
        nonlocal frame_no
        frame_no += 1
        stamp = time.strftime("%H:%M:%S")
        out(f"[{stamp}] #{frame_no} {summarize_frame(state)}")

    def _on_error(error: Any) -> None:
        stamp = time.strftime("%H:%M:%S")
        out(f"[{stamp}] ошибка: {error}")

    client.on_state(_on_state)
    client.on_error(_on_error)

    fatal: list[BaseException] = []

    def _connect() -> None:
        try:
            client.connect()
        except BaseException as exc:
            fatal.append(exc)

    thread = threading.Thread(target=_connect, name="ynison-probe", daemon=True)
    thread.start()
    out(
        f"Слушаю Ynison {listen_seconds} с… "
        f"(устройство probe device_id={client.device_id}, Ctrl+C — стоп)"
    )
    try:
        deadline = time.monotonic() + listen_seconds
        while time.monotonic() < deadline and thread.is_alive():
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        client.disconnect()
        thread.join(timeout=5.0)

    if fatal:
        out(f"Соединение прервано: {fatal[0]}")
        return 1
    out(f"Готово, получено фреймов: {frame_no}")
    return 0


__all__ = [
    "describe_state",
    "fmt_duration",
    "resolve_track_meta",
    "run_probe",
    "summarize_frame",
]
