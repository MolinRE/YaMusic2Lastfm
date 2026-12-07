"""CLI: настройка авторизаций и запуск демона.

  ynison-scrobbler auth-yandex   — Device Flow Яндекса (сессия в файл)
  ynison-scrobbler auth-lastfm   — desktop-auth Last.fm (session_key)
  ynison-scrobbler probe         — показать, что сейчас играет (проверка Ynison)
  ynison-scrobbler run           — запустить демон
  ynison-scrobbler status        — краткий статус по локальным данным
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


async def _probe() -> int:
    from yandex_music.ynison import YnisonClient

    settings = load_settings()
    store = SecretStore(settings.yandex_session_file)
    from .yandex.auth import TokenManager

    token = await TokenManager(settings, store).ensure_valid()
    print("Подключаюсь к Ynison, жду первое состояние…")

    with YnisonClient(token).session() as client:
        device = client.active_device
        track = client.current_playable
        status = client.state.player_state.status
        print(f"Устройство : {device.info.title if device else '(нет активного)'}")
        print(f"Трек       : {track.title if track else '-'}")
        print(f"Пауза      : {status.paused}")
        print(f"Прогресс   : {status.progress_ms}/{status.duration_ms} мс")
        print("\nТеперь включи что-нибудь на Станции и запусти снова, чтобы проверить.")
    return 0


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
        choices=["auth-yandex", "auth-lastfm", "probe", "run", "status"],
        help="команда",
    )
    args = parser.parse_args(argv)

    setup_logging(load_settings().log_level)

    if args.command == "auth-yandex":
        return asyncio.run(_auth_yandex())
    if args.command == "auth-lastfm":
        return asyncio.run(_auth_lastfm())
    if args.command == "probe":
        return asyncio.run(_probe())
    if args.command == "run":
        return asyncio.run(_run())
    return _status()


if __name__ == "__main__":
    raise SystemExit(main())
