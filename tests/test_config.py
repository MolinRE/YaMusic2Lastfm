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
