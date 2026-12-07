"""Главный демон: подписка на Ynison, скробблинг, уведомления.

Жизненный цикл:
  * обеспечиваем валидный токен Яндекса;
  * держим постоянное соединение Ynison и слушаем on_state;
  * каждый state -> build_snapshot -> PlaybackTracker -> события;
  * события Now Playing / Scrobble уходят в Last.fm;
  * проблемы (нет авторизации, ошибки Last.fm, долгая тишина) -> Telegram.

Демон рассчитан на 24/7: сам переподключается, а фатальные состояния репортит
через бота и ждёт вмешательства (/reauth).
"""

from __future__ import annotations

import asyncio
import contextlib

from ..config import Settings
from ..lastfm.client import LastfmClient, LastfmError
from ..secrets import SecretStore
from ..telegram.bot import BotService
from ..trackers.playback import NowPlaying, PlaybackTracker, Scrobble
from ..util.logging import get_logger
from ..yandex.auth import TokenManager, TrackResolver
from ..yandex.ynison_bridge import build_snapshot

log = get_logger(__name__)

# Состояния, которые нельзя просто переподключить — нужна переавторизация.
_FATAL_MARKERS = ("Unauthorized", "unauthorized", "401")


class ScrobblerDaemon:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = SecretStore(settings.yandex_session_file)
        self.tokens = TokenManager(settings, self.store)

        session_key = settings.lastfm_session_key or self.tokens.secrets.lastfm_session_key
        self.lastfm = LastfmClient(settings.lastfm_api_key, settings.lastfm_api_secret, session_key)
        self.resolver = TrackResolver(lambda: self.tokens.access_token)
        self.tracker = PlaybackTracker(settings)

        self.bot: BotService | None = None
        self._stop = asyncio.Event()
        self._last_event_at = asyncio.get_event_loop().time()

    # ── инфраструктура ─────────────────────────────────────────────────────
    async def start_bot(self) -> None:
        if not self.settings.telegram_bot_token or not self.settings.telegram_chat_id:
            log.warning("Telegram не настроен — уведомления отключены")
            return
        self.bot = BotService(
            self.settings.telegram_bot_token,
            self.settings.telegram_chat_id,
            status_provider=self.tracker.describe,
            reauth_handler=self._reauth_via_bot,
            on_pause=lambda: self.tracker.set_enabled(False),
            on_resume=lambda: self.tracker.set_enabled(True),
        )
        await self.bot.start()

    async def notify(self, text: str) -> None:
        log.info("notify: %s", text)
        if self.bot is not None:
            with contextlib.suppress(Exception):
                await self.bot.notify(text)

    async def _reauth_via_bot(self) -> str:
        """Полный перевыпуск сессии Яндекса через Device Flow, результат в чат."""

        async def _run() -> None:
            def on_code(url: str, code: str) -> None:
                if self.bot is not None:
                    self._loop.create_task(
                        self.bot.notify(f"Открой {url} и введи код: <b>{code}</b>")
                    )

            try:
                await self.tokens.device_flow(on_code=on_code)
                await self.notify("✅ Сессия Яндекса обновлена. Переподключение к Ynison…")
                self._stop.set()  # просим Ynison-цикл переподключиться с новым токеном
            except Exception as exc:
                await self.notify(f"❌ Не удалось обновить сессию Яндекса: {exc}")

        self._loop.create_task(_run())
        return "Запросил код у Яндекса — пришлю ссылку в этот чат."

    # ── обработка событий трекера ──────────────────────────────────────────
    async def _handle_events(self, events: list[NowPlaying | Scrobble]) -> None:
        for event in events:
            meta = await self.resolver.resolve(event.track_id, event.album_id)
            if meta is None:
                log.warning("Не удалось резолвить метаданные для %s", event.track_id)
                continue
            try:
                if isinstance(event, NowPlaying):
                    await self.lastfm.update_now_playing(
                        meta["artist"], meta["title"], meta.get("album"), _dur_sec(event.duration_ms)
                    )
                    log.info("Now Playing: %s — %s", meta["artist"], meta["title"])
                elif isinstance(event, Scrobble):
                    await self.lastfm.scrobble(
                        meta["artist"],
                        meta["title"],
                        event.started_at,
                        meta.get("album"),
                        _dur_sec(event.duration_ms),
                    )
                    log.info("Scrobble: %s — %s @ %s", meta["artist"], meta["title"], event.started_at)
            except LastfmError as exc:
                if exc.code in (9, 11, 29):
                    # 9 invalid session key / 11 service offline / 29 rate limit
                    await self.notify(f"⚠️ Last.fm: {exc.message} (code {exc.code})")
                else:
                    log.error("Last.fm error: %s", exc)
            except Exception as exc:
                log.exception("Ошибка отправки события: %s", exc)

    # ── Ynison-цикл ────────────────────────────────────────────────────────
    async def _run_yandex(self) -> None:
        from yandex_music.ynison import YnisonClient

        token = await self.tokens.ensure_valid()
        client = YnisonClient(token)

        @client.on_state
        def _on_state(state) -> None:  # sync-колбэк в потоке клиента
            self._last_event_at = asyncio.get_event_loop().time()
            snap = build_snapshot(state)
            if snap is None:
                return
            events = self.tracker.update(snap)
            if events:
                asyncio.run_coroutine_threadsafe(self._handle_events(events), self._loop)

        @client.on_error
        def _on_error(err) -> None:
            log.warning("Ynison error: %s", err)

        await asyncio.to_thread(client.connect)
        await self._stop.wait()
        with contextlib.suppress(Exception):
            client.disconnect()

    async def _healthcheck_loop(self) -> None:
        interval = self.settings.healthcheck_interval_sec
        while True:
            await asyncio.sleep(interval)
            idle = asyncio.get_event_loop().time() - self._last_event_at
            if idle > interval * 3:
                await self.notify(
                    f"⚠️ Больше {int(idle // 60)} мин не было событий Ynison. "
                    "Возможно, потеряно соединение или сессия Яндекса протухла (/reauth)."
                )

    # ── публичный запуск/остановка ─────────────────────────────────────────
    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        await self.start_bot()
        await self.notify("🚀 Ynison Scrobbler запущен.")
        tasks = [
            asyncio.create_task(self._run_yandex(), name="yandex"),
            asyncio.create_task(self._healthcheck_loop(), name="healthcheck"),
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            with contextlib.suppress(Exception):
                await self.lastfm.aclose()
            if self.bot is not None:
                await self.bot.stop()

    def stop(self) -> None:
        self._stop.set()


def _dur_sec(duration_ms: int) -> int | None:
    return int(duration_ms / 1000) if duration_ms > 0 else None
