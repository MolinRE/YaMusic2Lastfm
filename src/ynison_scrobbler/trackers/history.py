"""Трекер прослушиваний по истории (/users/{uid}/contexts).

Нужен как fallback для устройств, не участвующих в Ynison-сессии — в первую
очередь для умной колонки (Яндекс Станция / Алиса).

Важная особенность API (проверено на живых данных): запись в ``/contexts``
появляется, когда трек **завершился** (доиграл или его переключили), а её
``timestamp`` — это момент окончания трека. Поэтому:

* старт трека оценивается по времени предыдущей записи в том же контексте
  (для последовательного воспроизведения это момент старта текущего трека);
* если предыдущей записи нет или между треками был большой перерыв —
  считаем, что трек проигран целиком: ``start = end - duration``;
* прослушанное время = ``end - start``, и по нему применяются те же правила
  Last.fm (>= 50% или 4 минуты, минимум 30 секунд).

``Now Playing`` из истории не отправляется: запись описывает уже завершённый
трек, а не то, что играет прямо сейчас.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..config import Settings
from ..yandex.history import HistoryEvent
from .playback import Scrobble, effective_threshold_ms

DurationLookup = Callable[[str, str | None], int | None]

# Насколько «разрыв» между записями может превышать длительность трека,
# прежде чем мы перестанем считать их последовательными (пауза, выключение и т.п.).
_GAP_SLACK_SEC = 60.0


@dataclass
class _ContextState:
    event: HistoryEvent
    duration_ms: int | None


@dataclass
class HistoryTracker:
    """Превращает поток завершённых прослушиваний из истории в Scrobble."""

    settings: Settings
    enabled: bool = True
    _contexts: dict[tuple[str, str, str], _ContextState] = field(default_factory=dict)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self._contexts.clear()

    def _ctx_key(self, event: HistoryEvent) -> tuple[str, str, str]:
        return (event.client, event.context, event.context_item)

    def _threshold(self, duration_ms: int | None) -> int:
        return effective_threshold_ms(duration_ms or 0, self.settings)

    def latest_per_context(self, events: list[HistoryEvent]) -> list[HistoryEvent]:
        """Самое свежее событие на каждый контекст (свежие первыми)."""
        fresh: dict[tuple[str, str, str], HistoryEvent] = {}
        for event in events:
            key = self._ctx_key(event)
            if key not in fresh or event.recorded_at > fresh[key].recorded_at:
                fresh[key] = event
        return sorted(fresh.values(), key=lambda event: event.recorded_at, reverse=True)

    # ── стартовый снапшот ───────────────────────────────────────────────────
    def prime(
        self,
        events: list[HistoryEvent],
        duration_lookup: DurationLookup,
    ) -> None:
        """Запомнить текущее состояние истории при запуске.

        Уже существующие записи не скробблим (они могли быть до нас), но
        сохраняем последнюю запись каждого контекста — от неё будет отсчитываться
        старт следующего трека.
        """
        self._contexts.clear()
        for event in events:
            key = self._ctx_key(event)
            state = self._contexts.get(key)
            if state is not None and state.event.recorded_at >= event.recorded_at:
                continue
            self._contexts[key] = _ContextState(
                event=event,
                duration_ms=duration_lookup(event.track_id, event.album_id),
            )

    # ── обработка ───────────────────────────────────────────────────────────
    def update(
        self,
        events: list[HistoryEvent],
        now: float,
        duration_lookup: DurationLookup,
    ) -> list[Scrobble]:
        """Скормить свежий список событий истории.

        Args:
            events: События из /contexts (любой порядок; берём самое свежее на контекст).
            now: Текущее unix-время (секунды). Оставлен для совместимости сигнатуры.
            duration_lookup: Функция (track_id, album_id) -> duration_ms | None.

        Returns:
            Список скробблов для завершившихся треков.
        """
        if not self.enabled:
            return []

        # Самое свежее событие на каждый контекст.
        fresh = {self._ctx_key(event): event for event in self.latest_per_context(events)}

        out: list[Scrobble] = []
        for ctx_key, event in fresh.items():
            prev_state = self._contexts.get(ctx_key)
            if prev_state is not None and prev_state.event.key == event.key:
                continue  # запись не менялась
            if prev_state is not None and event.recorded_at < prev_state.event.recorded_at:
                continue  # история «откатилась» — игнорируем

            duration_ms = duration_lookup(event.track_id, event.album_id)
            if duration_ms is None or duration_ms <= 0:
                # Длительность пока не узнали — попробуем на следующем опросе.
                continue

            self._contexts[ctx_key] = _ContextState(event=event, duration_ms=duration_ms)

            # event.recorded_at для истории = момент ОКОНЧАНИЯ трека.
            ended_at = event.recorded_at
            duration_sec = duration_ms / 1000.0

            if prev_state is not None:
                gap = ended_at - prev_state.event.recorded_at
                if 0 <= gap <= duration_sec + _GAP_SLACK_SEC:
                    start_at = prev_state.event.recorded_at
                else:
                    start_at = ended_at - duration_sec
            else:
                start_at = ended_at - duration_sec

            listened_ms = int(max(0.0, ended_at - start_at) * 1000)
            listened_ms = min(listened_ms, duration_ms)

            if listened_ms >= self._threshold(duration_ms):
                out.append(
                    Scrobble(
                        key=event.key,
                        track_id=event.track_id,
                        album_id=event.album_id,
                        title="",
                        duration_ms=duration_ms,
                        started_at=int(start_at),
                        source="history",
                    )
                )

        return out

    def describe(self) -> str:
        if not self.enabled:
            return "История: отключена."
        if not self._contexts:
            return "История: событий пока нет."
        lines = ["История (последние записи):"]
        for (client, context, _item), state in list(self._contexts.items())[:5]:
            lines.append(f"  [{client}/{context}] id {state.event.track_id}")
        return "\n".join(lines)
