"""Реестр уже отправленных скробблов — защита от дублей.

Один и тот же трек может прийти двумя путями:
  * из Ynison (реальное состояние плеера, timestamp — расчётный старт);
  * из истории /contexts (ISO-таймстемп старта).

Таймстемпы различаются на несколько секунд, поэтому дедупликация — по
``track_id`` и окну времени вокруг момента старта.
"""

from __future__ import annotations

from collections import deque


class ScrobbleLedger:
    def __init__(self, window_sec: float = 120.0, max_entries: int = 2000) -> None:
        self.window_sec = window_sec
        self._entries: deque[tuple[str, float]] = deque(maxlen=max_entries)

    def is_duplicate(self, track_id: str, started_at: float) -> bool:
        return any(
            seen_id == track_id and abs(seen_ts - started_at) <= self.window_sec
            for seen_id, seen_ts in self._entries
        )

    def remember(self, track_id: str, started_at: float) -> None:
        if not self.is_duplicate(track_id, started_at):
            self._entries.append((track_id, float(started_at)))

    def __len__(self) -> int:
        return len(self._entries)
