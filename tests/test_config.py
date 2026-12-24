"""Тесты конфигурации."""

from pathlib import Path

from ynison_scrobbler.config import Settings


def test_allowlist_from_csv_string() -> None:
    settings = Settings(devices_allowlist="Station, Phone", lastfm_api_key="k", db_path=Path("x.db"))
    assert settings.devices_allowlist == ["Station", "Phone"]
    assert settings.device_allowed("station")
    assert not settings.device_allowed("TV")


def test_empty_allowlist_allows_all() -> None:
    settings = Settings(devices_allowlist=[], lastfm_api_key="k", db_path=Path("x.db"))
    assert settings.device_allowed("Anything")


def test_loads_example_env_file_with_blank_values() -> None:
    """Пустые значения в .env (LASTFM_API_KEY=, TELEGRAM_CHAT_ID=, DEVICES_ALLOWLIST=)
    не должны ронять загрузку конфига."""
    example = Path(__file__).resolve().parent.parent / ".env.example"
    settings = Settings(_env_file=example)
    assert settings.devices_allowlist == []
    assert settings.telegram_chat_id is None
    assert settings.lastfm_api_key == ""
    assert settings.use_history_fallback is True
    assert settings.corrections_file is None
    assert settings.corrections_path == settings.db_path.with_suffix(".corrections.json")
