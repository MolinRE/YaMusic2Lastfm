"""Главный демон: подписка на Ynison, скробблинг, уведомления.

Жизненный цикл:
  * обеспечиваем валидный токен Яндекса;
  * держим постоянное соединение Ynison и слушаем on_state;
  * каждый state -> build_snapshot -> PlaybackTracker -> события;
  * события Now Playing / Scrobble уходят в Last.fm (через одну очередь);
  * проблемы (нет авторизации, ошибки Last.fm, долгая тишина) -> Telegram.

Демон рассчитан на 24/7: сам переподключается, а фатальные состояния репортит
через бота и ждёт вмешательства (/reauth).
"""

from __future__ import annotations

import asyncio
import contextlib
import time

from ..config import Settings
from ..lastfm.client import LastfmClient, LastfmError
from ..secrets import SecretStore
from ..telegram.bot import BotService
from ..trackers.corrections import CorrectionsStore
from ..trackers.history import HistoryTracker
from ..trackers.ledger import ScrobbleLedger
from ..trackers.playback import NowPlaying, PlaybackTracker, Scrobble
from ..util.logging import get_logger
from ..yandex.account import AccountSettingsError, YandexAccountSettings
from ..yandex.auth import TokenManager, TrackResolver, YandexAuthError
from ..yandex.history import HistoryFetcher, HistoryFetchError
from ..yandex.ynison_bridge import build_snapshot

log = get_logger(__name__)

# Сколько треков максимум резолвим через REST API за один опрос истории:
# нужны только самые свежие события на контекст, остальное догрузится позже.
_HISTORY_RESOLVE_BUDGET = 5
# Потолок мягкого backoff при обычных (не 429) ошибках истории, секунды.
_HISTORY_SOFT_BACKOFF_MAX_SEC = 120.0

# Коды ошибок Last.fm, о которых стоит сообщать в Telegram.
_LASTFM_ALERT_CODES = {
    4: "Неверная подпись запроса (проверь LASTFM_API_SECRET)",
    9: "Неверный session key — нужна повторная авторизация (ynison-scrobbler auth-lastfm)",
    10: "Неверный API key",
    11: "Сервис Last.fm временно недоступен",
    13: "Неверная подпись запроса",
    26: "Заблокировано из-за спама",
    29: "Превышен лимит запросов Last.fm",
}


class ScrobblerDaemon:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = SecretStore(settings.yandex_session_file)
        self.tokens = TokenManager(settings, self.store)

        session_key = settings.lastfm_session_key or self.tokens.secrets.lastfm_session_key
        self.lastfm = LastfmClient(settings.lastfm_api_key, settings.lastfm_api_secret, session_key)
        self.resolver = TrackResolver(lambda: self.tokens.access_token)
        self.tracker = PlaybackTracker(settings)

        # Fallback через историю (Станция/Алиса не участвуют в Ynison).
        self.history_fetcher = HistoryFetcher(lambda: self.tokens.access_token)
        self.account_settings = YandexAccountSettings(lambda: self.tokens.access_token)
        self.history_tracker = HistoryTracker(settings)
        self.ledger = ScrobbleLedger(path=settings.db_path.with_suffix(".ledger.json"))
        self.ledger.load()
        self.corrections = CorrectionsStore(settings.corrections_path)
        self.corrections.load()
        self._history_primed = False
        # Текущая пауза между опросами истории (растёт при 429/ошибках).
        self._history_delay_sec = float(settings.history_poll_interval_sec)
        # Длительности треков для history-трекера (track_id:album_id -> ms).
        self._history_durations: dict[tuple[str, str], int | None] = {}
        # Трек -> монотонное время последнего Now Playing (антидубль между путями).
        self._now_playing_at: dict[str, float] = {}

        self.bot: BotService | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = asyncio.Event()
        self._restart = asyncio.Event()
        self._events_queue: asyncio.Queue[list[NowPlaying | Scrobble]] = asyncio.Queue()

        # Монотонные часы для healthcheck (не зависят от системного времени).
        # Обновляются при любом признаке жизни: фрейм Ynison или успешный опрос истории.
        self._last_signal_at = time.monotonic()
        self._idle_notified = False
        # Антиспам для ошибок: ключ -> время последнего уведомления.
        self._last_error_notified: dict[str, float] = {}

    # ── инфраструктура ─────────────────────────────────────────────────────
    async def _start_bot_if_configured(self) -> None:
        if not self.settings.telegram_bot_token or not self.settings.telegram_chat_id:
            log.warning("Telegram не настроен — уведомления отключены")
            return
        if self.bot is not None:
            return
        bot = BotService(
            self.settings.telegram_bot_token,
            self.settings.telegram_chat_id,
            status_provider=self._status_text,
            reauth_handler=self._reauth_via_bot,
            on_pause=self._pause_scrobbling,
            on_resume=self._resume_scrobbling,
            corrections=self.corrections,
        )
        try:
            await bot.start()
        except Exception as exc:
            log.error("Не удалось запустить Telegram-бота: %s", exc)
            return
        self.bot = bot

    async def notify(self, text: str) -> None:
        log.info("notify: %s", text.replace("<b>", "").replace("</b>", ""))
        if self.bot is not None:
            with contextlib.suppress(Exception):
                await self.bot.notify(text)

    async def _notify_error(self, key: str, text: str, *, cooldown_sec: float = 600.0) -> None:
        """Уведомление об ошибке с антиспамом по ключу."""
        now = time.monotonic()
        last = self._last_error_notified.get(key, 0.0)
        if now - last < cooldown_sec:
            return
        self._last_error_notified[key] = now
        await self.notify(text)

    def _pause_scrobbling(self) -> None:
        self.tracker.set_enabled(False)
        self.history_tracker.set_enabled(False)

    def _resume_scrobbling(self) -> None:
        self.tracker.set_enabled(True)
        self.history_tracker.set_enabled(True)

    def _status_text(self) -> str:
        lines = [self.tracker.describe()]
        if self.settings.use_history_fallback:
            lines.append(self.history_tracker.describe())
        if self.tokens.secrets.yandex_refresh_token:
            lines.append("Сессия Яндекса: сохранена (refresh есть).")
        else:
            lines.append("Сессия Яндекса: только access-токен, refresh отсутствует.")
        if not self.lastfm.session_key:
            lines.append("⚠️ Last.fm session key не задан — скробблинг не заработает.")
        lines.append(f"Словарь правок: {len(self.corrections)} правил(о/а).")
        return "\n".join(lines)

    # ── переавторизация через бота ─────────────────────────────────────────
    async def _reauth_via_bot(self) -> str:
        """Полный перевыпуск сессии Яндекса через Device Flow, результат в чат."""

        async def _run() -> None:
            def on_code(url: str, code: str) -> None:
                if self.bot is not None and self._loop is not None:
                    self._loop.create_task(
                        self.bot.notify(
                            f"Открой {url} и введи код: <b>{code}</b>"
                        )
                    )

            try:
                await self.tokens.device_flow(on_code=on_code)
                await self.notify("✅ Сессия Яндекса обновлена. Переподключаюсь к Ynison…")
                # Сигнал Ynison-циклу: пересоздать клиент с новым токеном.
                self._restart.set()
            except Exception as exc:
                await self.notify(f"❌ Не удалось обновить сессию Яндекса: {exc}")

        if self._loop is not None:
            self._loop.create_task(_run())
        return "Запросил код у Яндекса — пришлю ссылку в этот чат."

    # ── обработка событий трекера ──────────────────────────────────────────
    async def _events_worker(self) -> None:
        """Один потребитель событий, чтобы порядок вызовов Last.fm сохранялся."""
        while True:
            events = await self._events_queue.get()
            try:
                await self._handle_events(events)
            except Exception as exc:
                log.exception("Ошибка обработки событий: %s", exc)
            finally:
                self._events_queue.task_done()

    def _apply_corrections(self, meta: dict) -> tuple[str, str, str | None]:
        """Применить словарь правок к метаданным из Яндекса."""
        artist = meta["artist"]
        title = meta["title"]
        album = meta.get("album")
        rule = self.corrections.find(title, artist, album)
        if rule is None:
            return artist, title, album
        new_artist = rule.new_artist or artist
        new_title = rule.new_title or title
        new_album = rule.new_album or album
        log.info(
            "Правка метаданных #%d: %s — %s -> %s — %s",
            rule.id, artist, title, new_artist, new_title,
        )
        return new_artist, new_title, new_album

    async def _handle_events(self, events: list[NowPlaying | Scrobble]) -> None:
        for event in events:
            meta = await self.resolver.resolve(event.track_id, event.album_id)
            if meta is None:
                log.warning("Не удалось резолвить метаданные для %s", event.track_id)
                continue
            artist, title, album = self._apply_corrections(meta)
            try:
                if isinstance(event, NowPlaying):
                    now = time.monotonic()
                    last_np = self._now_playing_at.get(event.track_id)
                    if last_np is not None and now - last_np < 120.0:
                        continue  # тот же трек уже анонсирован (другой путь/повтор фрейма)
                    self._now_playing_at[event.track_id] = now
                    await self.lastfm.update_now_playing(
                        artist, title, album, _dur_sec(event.duration_ms)
                    )
                    log.info("Now Playing: %s — %s", artist, title)
                elif isinstance(event, Scrobble):
                    if self.ledger.is_duplicate(event.track_id, event.started_at, event.source):
                        log.info(
                            "Пропуск дубля скроббла: %s — %s @ %s",
                            artist, title, event.started_at,
                        )
                        continue
                    # Помечаем до отправки: событие от другого источника не должно
                    # превратиться в дубль, даже если Last.fm временно недоступен.
                    self.ledger.remember(event.track_id, event.started_at, event.source)
                    await self.lastfm.scrobble(
                        artist,
                        title,
                        event.started_at,
                        album,
                        _dur_sec(event.duration_ms),
                    )
                    log.info("Scrobble: %s — %s @ %s", artist, title, event.started_at)
            except LastfmError as exc:
                if exc.code in _LASTFM_ALERT_CODES:
                    await self._notify_error(
                        f"lastfm-{exc.code}",
                        f"⚠️ Last.fm: {_LASTFM_ALERT_CODES[exc.code]} (code {exc.code}: {exc.message})",
                    )
                else:
                    log.error("Last.fm error: %s", exc)
                    await self._notify_error(
                        f"lastfm-{exc.code}",
                        f"⚠️ Last.fm error {exc.code}: {exc.message}",
                    )
            except Exception as exc:
                log.exception("Ошибка отправки события: %s", exc)
                await self._notify_error(
                    "lastfm-other",
                    f"⚠️ Ошибка отправки в Last.fm: {type(exc).__name__}: {exc}",
                )

    # ── Ynison-цикл ────────────────────────────────────────────────────────
    def _schedule_events(self, events: list[NowPlaying | Scrobble]) -> None:
        """Из потока Ynison (или из event loop) планируем обработку событий."""
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._events_queue.put_nowait, events)

    async def _wait_restart_or_stop(self) -> str:
        """Ждём либо сигнал перезапуска (после /reauth), либо остановку."""
        stop_task = asyncio.create_task(self._stop.wait())
        restart_task = asyncio.create_task(self._restart.wait())
        try:
            await asyncio.wait({stop_task, restart_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop_task.cancel()
            restart_task.cancel()
        if self._stop.is_set():
            return "stop"
        self._restart.clear()
        return "restart"

    async def _run_yandex_session(self, token: str) -> str:
        """Одна жизнь Ynison-клиента. Возвращает причину выхода: 'restart' | 'terminal'."""
        from yandex_music.exceptions import YnisonDeviceDisplacedError, YnisonUnauthorizedError
        from yandex_music.ynison import YnisonClient, messages

        device_id = messages.generate_device_id(
            seed=f"ynison-scrobbler:{self.settings.yandex_device_name}"
        )
        client = YnisonClient(
            token,
            device_id=device_id,
            device_title=self.settings.yandex_device_name,
        )

        @client.on_state
        def _on_state(state) -> None:
            try:
                self._last_signal_at = time.monotonic()
                self._idle_notified = False
                self._last_error_notified.pop("ynison-connection", None)
                self._last_error_notified.pop("ynison-errors", None)
                snap = build_snapshot(state)
                if snap is None:
                    return
                events = self.tracker.update(snap)
                if events:
                    self._schedule_events(events)
            except Exception:
                log.exception("Ошибка в обработчике состояния Ynison")

        @client.on_error
        def _on_error(err) -> None:
            log.warning("Ynison error: %s", err)

        connect_task = asyncio.create_task(asyncio.to_thread(client.connect), name="ynison-connect")
        restart_task = asyncio.create_task(self._restart.wait(), name="ynison-restart")

        try:
            done, _ = await asyncio.wait(
                {connect_task, restart_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if restart_task in done:
                # /reauth: отключаем старую сессию и выходим на пересоздание клиента.
                client.disconnect()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(connect_task), timeout=5.0)
                self._restart.clear()
                return "restart"

            # connect вернулся сам — значит это терминальная ошибка (или disconnect()).
            exc = connect_task.exception()
            if exc is None:
                return "restart"
            if isinstance(exc, YnisonUnauthorizedError):
                log.warning("Ynison отклонил токен: %s", exc)
                raise exc
            if isinstance(exc, YnisonDeviceDisplacedError):
                log.warning("Ynison: устройство вытеснено: %s", exc)
                raise exc
            raise exc
        finally:
            restart_task.cancel()
            if not connect_task.done():
                client.disconnect()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(connect_task), timeout=5.0)

    async def _yandex_loop(self) -> None:
        """Бесконечный цикл: токен -> Ynison-сессия -> обработка ошибок -> повтор."""
        from yandex_music.exceptions import YnisonDeviceDisplacedError, YnisonUnauthorizedError

        backoff = 5.0
        while not self._stop.is_set():
            try:
                token = await self.tokens.ensure_valid()
            except YandexAuthError as exc:
                log.warning("Нет валидной сессии Яндекса: %s", exc)
                await self._notify_error(
                    "yandex-auth",
                    "🔐 Нет валидной сессии Яндекса — выполни /reauth в этом чате "
                    f"или `ynison-scrobbler auth-yandex`.\n<code>{exc}</code>",
                    cooldown_sec=0.0,
                )
                outcome = await self._wait_restart_or_stop()
                if outcome == "stop":
                    return
                continue

            try:
                outcome = await self._run_yandex_session(token)
                if outcome == "restart":
                    backoff = 5.0
                    if self._stop.is_set():
                        return
                    continue
            except YnisonUnauthorizedError as exc:
                log.warning("Ynison unauthorized: %s", exc)
                # Один раз пробуем обновить токен по refresh_token.
                if self.tokens.secrets.yandex_refresh_token:
                    try:
                        await self.tokens.refresh()
                        continue
                    except YandexAuthError as refresh_exc:
                        log.warning("refresh не помог: %s", refresh_exc)
                await self._notify_error(
                    "ynison-unauthorized",
                    "🔐 Яндекс отклонил токен (сессия протухла). "
                    "Выполни /reauth в этом чате.\n"
                    f"<code>{exc}</code>",
                    cooldown_sec=0.0,
                )
                outcome = await self._wait_restart_or_stop()
                if outcome == "stop":
                    return
                continue
            except YnisonDeviceDisplacedError as exc:
                log.warning("Ynison device displaced: %s", exc)
                await self._notify_error(
                    "ynison-displaced",
                    "⚠️ Ynison-сессию демона вытеснил другой клиент с тем же device_id "
                    f"(возможно, запущен второй экземпляр). Повторю через 60 с.\n<code>{exc}</code>",
                    cooldown_sec=300.0,
                )
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=60.0)
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Ynison-сессия завершилась с ошибкой: %s", exc)
                await self._notify_error(
                    "ynison-errors",
                    f"⚠️ Ошибка соединения с Ynison: {type(exc).__name__}: {exc}. "
                    f"Повторю через {int(backoff)} с.",
                )
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                backoff = min(backoff * 2, 300.0)
                continue

            # Штатный выход цикла сессии без ошибки (например, после restart).
            if self._stop.is_set():
                return

    # ── History-fallback (Станция/Алиса) ───────────────────────────────────
    async def _history_loop(self) -> None:
        """Опрашивает /users/{uid}/contexts и кормит HistoryTracker.

        Умные колонки не участвуют в Ynison-сессии, но их прослушивания видны
        здесь с точными таймстемпами старта.

        При 429 от Яндекса интервал опроса растёт (экспоненциально, с учётом
        Retry-After, но не выше ``history_backoff_max_sec``); после успешного
        опроса возвращается к базовому. На паузе (/pause) история не опрашивается.
        """
        base = float(self.settings.history_poll_interval_sec)
        while not self._stop.is_set():
            if not self.tracker.enabled or not self.history_tracker.enabled:
                # /pause — не тратим лимиты Яндекса впустую.
                self._history_delay_sec = base
                await self._wait_interval(base)
                continue

            next_delay = await self._history_poll_once()
            self._history_delay_sec = next_delay
            await self._wait_interval(next_delay)

    async def _wait_interval(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)

    async def _history_poll_once(self) -> float:
        """Один опрос истории. Возвращает паузу (сек) до следующего опроса."""
        base = float(self.settings.history_poll_interval_sec)
        max_delay = float(self.settings.history_backoff_max_sec)
        try:
            events = await self.history_fetcher.fetch(
                context_count=self.settings.history_context_count,
                track_count=self.settings.history_track_count,
            )
        except HistoryFetchError as exc:
            log.warning("Не удалось получить историю: %s", exc)
            if exc.status_code in (401, 403):
                await self._notify_error(
                    "history-unauthorized",
                    "🔐 Яндекс отклонил токен при чтении истории (сессия протухла). "
                    "Выполни /reauth в этом чате.",
                    cooldown_sec=0.0,
                )
                return base
            await self._notify_error(
                "history-fetch",
                f"⚠️ Не удалось получить историю прослушиваний: {exc}",
            )
            if exc.status_code == 429:
                delay = min(max(self._history_delay_sec, base) * 2.0, max_delay)
                if exc.retry_after is not None:
                    delay = min(max(delay, exc.retry_after), max_delay)
                log.info("История: 429 — следующий опрос через %.0f с", delay)
                return delay
            return min(max(self._history_delay_sec, base) * 2.0, _HISTORY_SOFT_BACKOFF_MAX_SEC)
        except Exception as exc:
            log.exception("Ошибка опроса истории: %s", exc)
            await self._notify_error(
                "history-fetch",
                f"⚠️ Ошибка опроса истории: {type(exc).__name__}: {exc}",
            )
            return min(max(self._history_delay_sec, base) * 2.0, _HISTORY_SOFT_BACKOFF_MAX_SEC)

        self._last_signal_at = time.monotonic()
        self._idle_notified = False
        self._last_error_notified.pop("history-fetch", None)
        self._last_error_notified.pop("history-unauthorized", None)

        if not self._history_primed:
            self.history_tracker.prime(events, lambda tid, aid: self._history_durations.get((tid, aid or "")))
            self._history_primed = True
            log.info("История: стартовый снапшот (%d событий) — старые не скробблим", len(events))
            return base

        if not events:
            return base

        # Длительности нужны трекеру синхронно, а использует трекер только
        # самое свежее событие на контекст. Резолвим именно их (свежие первыми),
        # не более бюджета за опрос — чтобы не устраивать шквал запросов в REST.
        now = time.time()
        budget = _HISTORY_RESOLVE_BUDGET
        for event in self.history_tracker.latest_per_context(events):
            key = (event.track_id, event.album_id or "")
            if key in self._history_durations:
                continue
            if now - event.recorded_at > 86_400:
                self._history_durations[key] = None
                continue
            meta = self.resolver.get_cached(event.track_id, event.album_id)
            if meta is None:
                if budget <= 0:
                    continue  # догрузим на следующих опросах
                budget -= 1
                meta = await self.resolver.resolve(event.track_id, event.album_id)
            duration = (meta or {}).get("duration_ms")
            if duration:
                self._history_durations[key] = duration
            # если не получилось — не кэшируем None, попробуем на следующем опросе

        out = self.history_tracker.update(
            events,
            now,
            lambda tid, aid: self._history_durations.get((tid, aid or "")),
        )
        if out:
            self._schedule_events(out)
        return base

    async def _tick_loop(self) -> None:
        """Периодически проверяет порог скробблинга у Ynison-трекера.

        Фреймы Ynison приходят только на события (смена трека/пауза), поэтому
        между ними прослушанное время досчитывается по часам.
        """
        while not self._stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=10.0)
            if self._stop.is_set():
                return
            events = self.tracker.tick(time.time())
            if events:
                self._schedule_events(events)

    async def _ensure_native_scrobbling_disabled(self) -> None:
        """Выключить нативный скробблинг Яндекс.Музыки в Last.fm, если он включён.

        Иначе Яндекс шлёт свой скроббл параллельно с демоном -> дубли на каждом треке.
        """
        if not self.settings.disable_yandex_native_scrobbling:
            return
        try:
            was_enabled = await self.account_settings.disable_native_scrobbling()
        except AccountSettingsError as exc:
            log.warning("Не удалось проверить настройки скробблинга Яндекса: %s", exc)
            if exc.status_code in (401, 403):
                await self._notify_error(
                    "yandex-settings-auth",
                    "🔐 Яндекс отклонил токен при чтении настроек (сессия протухла). "
                    "Выполни /reauth в этом чате.",
                    cooldown_sec=0.0,
                )
            return
        except Exception as exc:
            log.warning("Ошибка проверки нативных настроек скробблинга: %s", exc)
            return
        if was_enabled:
            await self.notify(
                "⚠️ У Яндекс.Музыки был включён собственный скробблинг в Last.fm "
                "(lastFmScrobblingEnabled) — это давало дубли. Я его отключил."
            )

    async def _healthcheck_loop(self) -> None:
        interval = self.settings.healthcheck_interval_sec
        while not self._stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            if self._stop.is_set():
                return

            # Пытаемся поднять бота, если он не стартовал при запуске.
            if self.bot is None:
                await self._start_bot_if_configured()
                if self.bot is not None:
                    await self.notify("✅ Telegram-бот подключился.")

            # Периодически проверяем, что Яндекс не включил обратно свой скробблинг.
            await self._ensure_native_scrobbling_disabled()

            idle = time.monotonic() - self._last_signal_at
            if idle > interval * 3 and not self._idle_notified:
                self._idle_notified = True
                await self.notify(
                    f"⚠️ Больше {int(idle // 60)} мин не было событий (ни Ynison, ни истории). "
                    "Возможно, потеряно соединение или сессия Яндекса протухла (/reauth)."
                )

    # ── публичный запуск/остановка ─────────────────────────────────────────
    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._last_signal_at = time.monotonic()

        await self._start_bot_if_configured()
        await self._ensure_native_scrobbling_disabled()
        if not self.lastfm.session_key:
            await self.notify(
                "⚠️ Last.fm session key не задан — скробблинг не заработает. "
                "Выполни `ynison-scrobbler auth-lastfm` (или пропиши LASTFM_SESSION_KEY)."
            )
        await self.notify("🚀 Ynison Scrobbler запущен.")

        tasks = [
            asyncio.create_task(self._yandex_loop(), name="yandex"),
            asyncio.create_task(self._events_worker(), name="events"),
            asyncio.create_task(self._healthcheck_loop(), name="healthcheck"),
            asyncio.create_task(self._tick_loop(), name="tick"),
        ]
        if self.settings.use_history_fallback:
            tasks.append(asyncio.create_task(self._history_loop(), name="history"))
        try:
            await self._stop.wait()
        finally:
            log.info("Останавливаюсь…")
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

            # Финализируем текущий трек: если порог набран — шлём скроббл.
            try:
                flushed = self.tracker.flush()
                if flushed:
                    await asyncio.wait_for(self._handle_events(flushed), timeout=15.0)
            except Exception as exc:
                log.warning("Не удалось дослать незавершённые скробблы: %s", exc)

            with contextlib.suppress(Exception):
                await self.lastfm.aclose()
            if self.bot is not None:
                with contextlib.suppress(Exception):
                    await self.bot.stop()

    def stop(self) -> None:
        self._stop.set()


def _dur_sec(duration_ms: int) -> int | None:
    return int(duration_ms / 1000) if duration_ms > 0 else None
