"""Конечный автомат одного прослушивания.

Модуль намеренно не делает I/O: на вход — «снимок» состояния плеера (из Ynison),
на выход — список событий (Now Playing / Scrobble / Skip). Так его легко покрыть
юнит-тестами, а интеграцию с Last.fm выносим в демон.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..config import Settings


def scrobble_threshold_ms(duration_ms: int, settings: Settings) -> int | None:
    """Порог прослушивания (мс) по правилам Last.fm.

    >= 50% длительности, но не более cutoff (4 мин) для длинных треков,
    и не менее min_listen (30 с). Для неизвестной длительности (<= 0) — ``None``.
    """
    if duration_ms <= 0:
        return None
    by_percent = int(duration_ms * (settings.scrobble_percent / 100.0))
    return max(settings.min_listen_ms, min(by_percent, settings.long_track_cutoff_ms))


def effective_threshold_ms(duration_ms: int, settings: Settings) -> int:
    """Порог для трекера; для неизвестной длительности — min_listen."""
    threshold = scrobble_threshold_ms(duration_ms, settings)
    return threshold if threshold is not None else settings.min_listen_ms


@dataclass(frozen=True)
class PlayableSnapshot:
    """Нормализованный снимок текущего воспроизведения."""

    key: str                 # уникальный ключ проигрывания (action_id или track:start)
    track_id: str
    album_id: str | None
    title: str
    duration_ms: int
    progress_ms: int
    paused: bool
    playable_type: str       # "track" | "infinite" | "local" | "video" | "unknown"
    device_title: str
    now_epoch: float


@dataclass
class NowPlaying:
    key: str
    track_id: str
    album_id: str | None
    title: str
    duration_ms: int


@dataclass
class Scrobble:
    key: str
    track_id: str
    album_id: str | None
    title: str
    duration_ms: int
    started_at: int          # unix seconds, момент старта
    source: str = "ynison"   # откуда пришёл скроббл: ynison | history


@dataclass
class _Active:
    snapshot: PlayableSnapshot
    listened_ms: int = 0
    last_progress_ms: int = 0
    last_tick_epoch: float = 0.0
    started_at: float = 0.0
    now_playing_sent: bool = False
    scrobbled: bool = False


@dataclass
class PlaybackTracker:
    """Решает, когда слать Now Playing и когда заскробблить.

    Правило Last.fm: скроббл при прослушивании >= 50% длительности, но не более
    «cutoff» (4 минуты) для длинных треков, и минимум «min_listen» секунд.
    Для infinite (радио/нейромьюзика, duration=0) — по факту смены после min_listen.
    """

    settings: Settings
    _active: _Active | None = field(default=None, init=False)
    _seen_keys: set[str] = field(default_factory=set, init=False)
    _enabled: bool = field(default=True, init=False)

    # ── управление ─────────────────────────────────────────────────────────
    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _allowed(self, snap: PlayableSnapshot) -> bool:
        if not self.settings.device_allowed(snap.device_title):
            return False
        if snap.playable_type == "local" and self.settings.skip_local_tracks:
            return False
        if snap.playable_type == "video":
            return False
        if snap.playable_type == "infinite" and not self.settings.scrobble_infinite:
            return False
        return True

    # ── порог скробблинга ──────────────────────────────────────────────────
    def _threshold_ms(self, duration_ms: int) -> int | None:
        return scrobble_threshold_ms(duration_ms, self.settings)

    def _should_scrobble(self, active: _Active) -> bool:
        snap = active.snapshot
        if active.scrobbled or not self._allowed(snap):
            return False
        if snap.duration_ms <= 0:
            # infinite: достаточно min_listen
            return (
                snap.playable_type == "infinite"
                and self.settings.scrobble_infinite
                and active.listened_ms >= self.settings.min_listen_ms
            )
        threshold = self._threshold_ms(snap.duration_ms)
        assert threshold is not None
        return active.listened_ms >= threshold

    # ── основной вход ──────────────────────────────────────────────────────
    def update(self, snap: PlayableSnapshot) -> list[NowPlaying | Scrobble]:
        """Скормить новый снимок, вернуть события для отправки."""
        events: list[NowPlaying | Scrobble] = []

        # Скробблинг приостановлен (/pause) — ничего не отслеживаем.
        if not self._enabled:
            self._active = None
            return events

        # Смена трека -> финализируем предыдущий.
        if self._active is not None and self._active.snapshot.key != snap.key:
            events.extend(self._finalize(self._active))
            self._active = None

        # Тот же ключ, но прогресс сбросился к началу — повтор трека (repeat-one),
        # при котором action_id не меняется. Финализируем и начинаем заново.
        if (
            self._active is not None
            and snap.progress_ms + 5_000 < self._active.last_progress_ms
            and snap.progress_ms < 10_000
        ):
            events.extend(self._finalize(self._active))
            self._active = None

        if not self._allowed(snap):
            # Не отслеживаем, но если сюда пришли — просто игнорируем.
            return events

        if self._active is None:
            started_at = snap.now_epoch - snap.progress_ms / 1000.0
            self._active = _Active(
                snapshot=snap,
                started_at=started_at,
                last_tick_epoch=snap.now_epoch,
            )

        active = self._active
        active.snapshot = snap  # обновляем статус/прогресс
        active.last_progress_ms = snap.progress_ms
        active.last_tick_epoch = snap.now_epoch
        active.listened_ms = max(active.listened_ms, snap.progress_ms)

        # Now Playing — один раз на проигрывание, когда реально играет.
        if not snap.paused and not active.now_playing_sent:
            active.now_playing_sent = True
            events.append(
                NowPlaying(
                    key=snap.key,
                    track_id=snap.track_id,
                    album_id=snap.album_id,
                    title=snap.title,
                    duration_ms=snap.duration_ms,
                )
            )

        # Скроббл по достижении порога.
        if not snap.paused and self._should_scrobble(active):
            events.append(self._make_scrobble(active))
            active.scrobbled = True

        return events

    def tick(self, now_epoch: float) -> list[Scrobble]:
        """Проверить порог между редкими фреймами Ynison.

        Фреймы приходят только на события (смена трека/пауза/подключение),
        поэтому прослушанное время досчитываем по часам от последнего снимка.
        """
        if not self._enabled or self._active is None:
            return []
        active = self._active
        snap = active.snapshot
        if snap.paused or active.scrobbled or not self._allowed(snap):
            return []

        delta_ms = int(max(0.0, now_epoch - active.last_tick_epoch) * 1000)
        listened = active.listened_ms + delta_ms
        if snap.duration_ms > 0:
            listened = min(listened, snap.duration_ms)
        active.listened_ms = listened
        active.last_tick_epoch = now_epoch

        if self._should_scrobble(active):
            active.scrobbled = True
            return [self._make_scrobble(active)]
        return []

    def _make_scrobble(self, active: _Active) -> Scrobble:
        snap = active.snapshot
        return Scrobble(
            key=snap.key,
            track_id=snap.track_id,
            album_id=snap.album_id,
            title=snap.title,
            duration_ms=snap.duration_ms,
            started_at=int(active.started_at),
        )

    def _finalize(self, active: _Active) -> list[Scrobble]:
        if self._should_scrobble(active):
            active.scrobbled = True
            return [self._make_scrobble(active)]
        return []

    def flush(self) -> list[Scrobble]:
        """Финализировать текущий трек (напр., при остановке демона)."""
        if self._active is None:
            return []
        events = self._finalize(self._active)
        self._active = None
        return events

    # ── статус для Telegram ────────────────────────────────────────────────
    def describe(self) -> str:
        if not self._enabled:
            return "Скробблинг приостановлен."
        if self._active is None:
            return "Скробблинг активен. Сейчас ничего не отслеживается."
        snap = self._active.snapshot
        listened_sec = self._active.listened_ms // 1000
        return (
            f"Скробблинг активен.\n"
            f"Сейчас: {snap.title} (id {snap.track_id})\n"
            f"Устройство: {snap.device_title}\n"
            f"Прослушано: {listened_sec}s из {snap.duration_ms // 1000}s"
        )
