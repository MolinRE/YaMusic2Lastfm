"""Трекер прослушиваний по истории (/users/{uid}/contexts).

Нужен как fallback для устройств, не участвующих в Ynison-сессии — в первую
очередь для умной колонки (Яндекс Станция / Алиса). В отличие от Ynison,
``/contexts`` даёт не позицию в реальном времени, а факт старта трека с
ISO-таймстемпом, поэтому «прослушанное время» оценивается по разнице
таймстемпов и ограничивается длительностью трека.

Правила скробблинга те же, что и у Ynison-трекера: >= 50% или 4 минуты,
минимум 30 секунд (см. ``scrobble_threshold_ms``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..config import Settings
from ..yandex.history import HistoryEvent
from .playback import NowPlaying, Scrobble, effective_threshold_ms

DurationLookup = Callable[[str, str | None], int | None]

# Насколько «свежим» должен быть старт трека, чтобы слать Now Playing.
_NOW_PLAYING_MAX_AGE_SEC = 180.0
# Допустимое опоздание обнаружения: трек уже мог закончиться, но не более чем
# на столько seconds. Если событие старше (duration + slack) — считаем его
# устаревшим (например, «хвост» из истории до запуска) и не скробблим.
_STALE_SLACK_SEC = 180.0


@dataclass
class _ContextState:
    event: HistoryEvent
    duration_ms: int | None
    now_playing_sent: bool = False
    scrobbled: bool = False


@dataclass
class HistoryTracker:
    """Превращает поток событий истории в NowPlaying/Scrobble."""

    settings: Settings
    enabled: bool = True
    _contexts: dict[tuple[str, str, str], _ContextState] = field(default_factory=dict)
    _last_np_key: str | None = field(default=None, init=False)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self._contexts.clear()
            self._last_np_key = None

    def _ctx_key(self, event: HistoryEvent) -> tuple[str, str, str]:
        return (event.client, event.context, event.context_item)

    def _threshold(self, duration_ms: int | None) -> int:
        return effective_threshold_ms(duration_ms or 0, self.settings)

    def _is_stale(self, event: HistoryEvent, duration_ms: int | None, now: float) -> bool:
        """Событие настолько старое, что прослушивание уже не подтвердить."""
        if duration_ms and duration_ms > 0:
            limit = duration_ms / 1000.0 + _STALE_SLACK_SEC
        else:
            limit = float(self.settings.min_listen_ms) / 1000.0 + _STALE_SLACK_SEC
        return (now - event.started_at) > limit

    # ── стартовый снапшот ───────────────────────────────────────────────────
    def prime(
        self,
        events: list[HistoryEvent],
        duration_lookup: DurationLookup,
    ) -> None:
        """Запомнить текущее состояние истории при запуске.

        Уже существующие прослушивания не скробблим (они могли быть до нас),
        и они не должны «досчитать» до порога после рестарта.
        """
        self._contexts.clear()
        self._last_np_key = None
        for event in events:
            key = self._ctx_key(event)
            state = self._contexts.get(key)
            if state is not None and state.event.started_at >= event.started_at:
                continue
            self._contexts[key] = _ContextState(
                event=event,
                duration_ms=duration_lookup(event.track_id, event.album_id),
                now_playing_sent=True,
                scrobbled=True,
            )

    # ── обработка ───────────────────────────────────────────────────────────
    def update(
        self,
        events: list[HistoryEvent],
        now: float,
        duration_lookup: DurationLookup,
    ) -> list[NowPlaying | Scrobble]:
        """Скормить свежий список событий истории.

        Args:
            events: События из /contexts (любой порядок; берём самое свежее на контекст).
            now: Текущее unix-время (секунды).
            duration_lookup: Функция (track_id, album_id) -> duration_ms | None.
        """
        if not self.enabled:
            return []

        # Самое свежее событие на каждый контекст.
        fresh: dict[tuple[str, str, str], HistoryEvent] = {}
        for event in events:
            key = self._ctx_key(event)
            if key not in fresh or event.started_at > fresh[key].started_at:
                fresh[key] = event

        # Now Playing шлём только для глобально самого свежего трека.
        latest_event = max(fresh.values(), key=lambda e: e.started_at) if fresh else None

        out: list[NowPlaying | Scrobble] = []
        for ctx_key, event in fresh.items():
            duration_ms = duration_lookup(event.track_id, event.album_id)
            state = self._contexts.get(ctx_key)

            if state is not None and state.event.key != event.key:
                # Если история «откатилась» к более старому событию — игнорируем.
                if event.started_at < state.event.started_at:
                    continue
                out.extend(self._finalize_previous(state, event.started_at))
                state = None

            if state is None:
                state = _ContextState(event=event, duration_ms=duration_ms)
                self._contexts[ctx_key] = state
            elif duration_ms is not None:
                state.duration_ms = duration_ms

            is_latest = latest_event is not None and event.key == latest_event.key
            is_fresh = 0 <= now - event.started_at <= _NOW_PLAYING_MAX_AGE_SEC

            if not state.now_playing_sent:
                state.now_playing_sent = True  # попытка одна, даже если не шлём
                if is_latest and is_fresh and self._last_np_key != event.key:
                    self._last_np_key = event.key
                    out.append(
                        NowPlaying(
                            key=event.key,
                            track_id=event.track_id,
                            album_id=event.album_id,
                            title="",
                            duration_ms=state.duration_ms or 0,
                        )
                    )

            if state.scrobbled:
                continue
            if self._is_stale(event, state.duration_ms, now):
                state.scrobbled = True  # устарело — не скробблим
                continue
            if self._estimate_listened(state, now) >= self._threshold(state.duration_ms):
                state.scrobbled = True
                out.append(self._make_scrobble(state))

        return out

    def _estimate_listened(self, state: _ContextState, now: float) -> int:
        elapsed_ms = int(max(0.0, now - state.event.started_at) * 1000)
        if state.duration_ms and state.duration_ms > 0:
            return min(elapsed_ms, state.duration_ms)
        return elapsed_ms

    def _make_scrobble(self, state: _ContextState) -> Scrobble:
        event = state.event
        return Scrobble(
            key=event.key,
            track_id=event.track_id,
            album_id=event.album_id,
            title="",
            duration_ms=state.duration_ms or 0,
            started_at=int(event.started_at),
        )

    def _finalize_previous(self, state: _ContextState, next_started_at: float) -> list[Scrobble]:
        if state.scrobbled:
            return []
        delta_ms = int(max(0.0, next_started_at - state.event.started_at) * 1000)
        if state.duration_ms and state.duration_ms > 0:
            delta_ms = min(delta_ms, state.duration_ms)
        if delta_ms >= self._threshold(state.duration_ms):
            state.scrobbled = True
            return [self._make_scrobble(state)]
        return []

    def describe(self) -> str:
        if not self.enabled:
            return "История: отключена."
        if not self._contexts:
            return "История: событий пока нет."
        lines = ["История контекстов:"]
        for (client, context, _item), state in list(self._contexts.items())[:5]:
            mark = "✓" if state.scrobbled else "…"
            lines.append(f"  [{mark}] {client}/{context}: id {state.event.track_id}")
        return "\n".join(lines)
