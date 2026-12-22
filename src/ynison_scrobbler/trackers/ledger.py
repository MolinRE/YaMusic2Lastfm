"""Реестр уже отправленных скробблов — защита от дублей.

Один и тот же трек может прийти двумя путями:
  * из Ynison (реальное состояние плеера, timestamp — расчётный старт);
  * из истории /contexts (timestamp = момент окончания, старт оценивается
    по предыдущей записи контекста).

Оба пути считают момент старта с точностью до пары секунд, поэтому
дедупликация — по ``track_id`` и окну времени вокруг момента старта.

Окна разные в зависимости от источника:
  * один и тот же источник (двойная доставка, повтор события) — узкое окно
    (``same_source_window_sec``), чтобы не подавить repeat-one короткого трека;
  * разные источники (Ynison ↔ история) — широкое окно
    (``cross_source_window_sec``), т.к. оценки старта могут расходиться.

Реестр можно сохранять на диск (``load``/``save``), чтобы защита переживала
рестарт контейнера.
"""

from __future__ import annotations

import json
import os
import time
from collections import deque
from pathlib import Path

from ..util.logging import get_logger

log = get_logger(__name__)


class ScrobbleLedger:
    def __init__(
        self,
        same_source_window_sec: float = 5.0,
        cross_source_window_sec: float = 60.0,
        max_entries: int = 2000,
        path: Path | None = None,
    ) -> None:
        self.same_source_window_sec = same_source_window_sec
        self.cross_source_window_sec = cross_source_window_sec
        self._entries: deque[tuple[str, float, str]] = deque(maxlen=max_entries)
        self.path = path

    def is_duplicate(self, track_id: str, started_at: float, source: str = "ynison") -> bool:
        for seen_id, seen_ts, seen_source in self._entries:
            if seen_id != track_id:
                continue
            window = (
                self.same_source_window_sec
                if seen_source == source
                else self.cross_source_window_sec
            )
            if abs(seen_ts - started_at) <= window:
                return True
        return False

    def remember(self, track_id: str, started_at: float, source: str = "ynison") -> None:
        if not self.is_duplicate(track_id, started_at, source):
            self._entries.append((track_id, float(started_at), source))
            self._persist()

    # ── персистентность ─────────────────────────────────────────────────────
    def load(self) -> None:
        """Подтянуть сохранённые записи (если файл есть)."""
        if self.path is None or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Не удалось прочитать реестр скробблов %s: %s", self.path, exc)
            return
        cutoff = time.time() - 7 * 86_400  # старше недели не нужны
        for item in raw if isinstance(raw, list) else []:
            try:
                track_id = str(item[0])
                started_at = float(item[1])
                source = str(item[2]) if len(item) > 2 else "ynison"
            except (IndexError, TypeError, ValueError):
                continue
            if started_at >= cutoff:
                self._entries.append((track_id, started_at, source))

    def _persist(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps([[tid, ts, src] for tid, ts, src in self._entries]),
                encoding="utf-8",
            )
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)
        except OSError as exc:  # персистентность не должна ронять скробблинг
            log.warning("Не удалось сохранить реестр скробблов: %s", exc)

    def __len__(self) -> int:
        return len(self._entries)
