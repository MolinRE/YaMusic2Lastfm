"""CLI: настройка авторизаций и запуск демона.

  ynison-scrobbler auth-yandex   — Device Flow Яндекса (сессия в файл)
  ynison-scrobbler auth-lastfm   — desktop-auth Last.fm (session_key)
  ynison-scrobbler probe         — показать, что сейчас играет (проверка Ynison)
  ynison-scrobbler run           — запустить демон
  ynison-scrobbler status        — краткий статус по локальным данным
  ynison-scrobbler corrections   — показать словарь правок метаданных
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from .config import load_settings
from .secrets import SecretStore
from .util.logging import get_logger, setup_logging

log = get_logger(__name__)


async def _auth_yandex() -> int:
    from .yandex.auth import TokenManager, YandexAuthError

    settings = load_settings()
    store = SecretStore(settings.yandex_session_file)
    tokens = TokenManager(settings, store)

    def on_code(url: str, code: str) -> None:
        print("\nОткрой ссылку и подтверди вход:")
        print(f"  URL : {url}")
        print(f"  Код : {code}\n")

    try:
        await tokens.device_flow(on_code=on_code)
    except YandexAuthError as exc:
        print(f"Ошибка авторизации: {exc}", file=sys.stderr)
        return 1
    print("✅ Сессия Яндекса сохранена.")
    return 0


async def _auth_lastfm() -> int:
    from .lastfm.auth import build_auth_url, fetch_session, get_auth_token
    from .lastfm.client import LastfmClient

    settings = load_settings()
    if not settings.lastfm_api_key or not settings.lastfm_api_secret:
        print("Заполните LASTFM_API_KEY и LASTFM_API_SECRET в .env", file=sys.stderr)
        return 1

    client = LastfmClient(settings.lastfm_api_key, settings.lastfm_api_secret, None)
    try:
        token = await get_auth_token(client)
        print("\n1. Открой ссылку и нажми «Yes, allow access»:")
        print(f"   {build_auth_url(settings.lastfm_api_key, token)}\n")
        # CLI-подсказка для интерактивного сценария; не в горячем async-пути.
        await asyncio.to_thread(input, "2. После подтверждения нажми Enter…")
        session = await fetch_session(client, token)
    finally:
        await client.aclose()

    store = SecretStore(settings.yandex_session_file)
    secrets = store.load()
    secrets.lastfm_session_key = session["key"]
    store.save(secrets)
    print(f"✅ Last.fm session_key получен для {session.get('name')}.")
    print("   (Также положи его в .env как LASTFM_SESSION_KEY при необходимости.)")
    return 0


async def _probe(*, listen: int = 0, raw: bool = False, resolve_meta: bool = True) -> int:
    from .yandex.auth import TokenManager, YandexAuthError
    from .yandex.probe import run_probe

    settings = load_settings()
    store = SecretStore(settings.yandex_session_file)
    try:
        token = await TokenManager(settings, store).ensure_valid()
    except YandexAuthError as exc:
        print(f"Нет валидной сессии Яндекса: {exc}", file=sys.stderr)
        print("Сначала выполни: ynison-scrobbler auth-yandex", file=sys.stderr)
        return 1

    print("Подключаюсь к Ynison…")
    # run_probe синхронный (блокирует поток) — уводим в отдельный поток.
    return await asyncio.to_thread(
        run_probe,
        token,
        listen_seconds=listen,
        raw=raw,
        resolve_meta=resolve_meta,
    )


async def _probe_history(limit: int = 15) -> int:
    """Показать последние прослушивания из /contexts (fallback для Станции)."""
    from .yandex.auth import TokenManager, YandexAuthError
    from .yandex.history import HistoryFetcher, HistoryFetchError

    settings = load_settings()
    store = SecretStore(settings.yandex_session_file)
    try:
        token = await TokenManager(settings, store).ensure_valid()
    except YandexAuthError as exc:
        print(f"Нет валидной сессии Яндекса: {exc}", file=sys.stderr)
        return 1

    fetcher = HistoryFetcher(lambda: token)
    try:
        events = await fetcher.fetch(
            context_count=settings.history_context_count,
            track_count=settings.history_track_count,
        )
    except HistoryFetchError as exc:
        print(f"Ошибка получения истории: {exc}", file=sys.stderr)
        return 1
    finally:
        await fetcher.aclose()

    if not events:
        print("История пуста.")
        return 0

    from .yandex.auth import TrackResolver

    resolver = TrackResolver(lambda: token)
    print(f"Последние прослушивания ({min(limit, len(events))} из {len(events)}):")
    for event in events[:limit]:
        meta = await resolver.resolve(event.track_id, event.album_id)
        title = f"{meta['artist']} — {meta['title']}" if meta else f"track {event.track_id}"
        stamp = _fmt_ts(event.recorded_at)
        print(f"  {stamp}  [{event.client}/{event.context}]  {title}")
    return 0


def _fmt_ts(ts: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


async def _run() -> int:
    from .daemon import ScrobblerDaemon

    settings = load_settings()
    daemon = ScrobblerDaemon(settings)
    try:
        await daemon.run()
    except KeyboardInterrupt:
        daemon.stop()
        print("\nОстановлено.")
    return 0


def _corrections() -> int:
    """Показать словарь правок метаданных."""
    from .trackers.corrections import CorrectionsStore

    settings = load_settings()
    store = CorrectionsStore(settings.corrections_path)
    store.load()
    rules = store.rules()
    if not rules:
        print(f"Словарь правок пуст ({settings.corrections_path}).")
        return 0
    print(f"Словарь правок ({len(rules)}): {settings.corrections_path}")
    for rule in rules:
        print(f"  {rule.describe()}")
    return 0


def _status() -> int:
    settings = load_settings()
    store = SecretStore(settings.yandex_session_file)
    secrets = store.load()
    lastfm_ok = bool(settings.lastfm_api_key and settings.lastfm_api_secret)
    tg_ok = bool(settings.telegram_bot_token and settings.telegram_chat_id)
    print(f"Сессия Яндекса : {'есть' if secrets.yandex_access_token else 'нет'}")
    print(f"Refresh токен  : {'есть' if secrets.yandex_refresh_token else 'нет'}")
    print(f"Last.fm ключ   : {'есть' if lastfm_ok else 'нет'}")
    print(f"Telegram       : {'настроен' if tg_ok else 'нет'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ynison-scrobbler")
    parser.add_argument(
        "command",
        choices=[
            "auth-yandex", "auth-lastfm", "probe", "probe-history", "run", "status", "corrections",
        ],
        help="команда",
    )
    parser.add_argument(
        "--listen",
        type=int,
        default=0,
        metavar="SECONDS",
        help="probe: слушать поток Ynison указанное число секунд (0 — один снимок)",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="probe: печатать сырой JSON состояния",
    )
    parser.add_argument(
        "--no-meta",
        action="store_true",
        help="probe: не резолвить исполнителя через REST (только данные Ynison)",
    )
    args = parser.parse_args(argv)

    setup_logging(load_settings().log_level)

    if args.command == "auth-yandex":
        return asyncio.run(_auth_yandex())
    if args.command == "auth-lastfm":
        return asyncio.run(_auth_lastfm())
    if args.command == "probe":
        return asyncio.run(
            _probe(listen=args.listen, raw=args.raw, resolve_meta=not args.no_meta)
        )
    if args.command == "probe-history":
        return asyncio.run(_probe_history())
    if args.command == "run":
        return asyncio.run(_run())
    if args.command == "corrections":
        return _corrections()
    return _status()


if __name__ == "__main__":
    raise SystemExit(main())
