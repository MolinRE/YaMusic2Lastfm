"""Загрузка и валидация конфигурации из переменных окружения / .env."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Все настройки приложения. Значения берутся из окружения и .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Yandex Music ---------------------------------------------------------
    yandex_token: str | None = None
    yandex_refresh_token: str | None = None
    yandex_session_file: Path = Path("data/yandex_session.json")
    yandex_device_name: str = "Ynison Scrobbler"

    # Last.fm --------------------------------------------------------------
    lastfm_api_key: str = ""
    lastfm_api_secret: str = ""
    lastfm_session_key: str | None = None

    # Telegram -------------------------------------------------------------
    telegram_bot_token: str | None = None
    telegram_chat_id: int | None = None

    # Behavior -------------------------------------------------------------
    db_path: Path = Path("data/state.db")
    # Словарь правок метаданных (title/artist/album) перед отправкой в Last.fm.
    # None -> рядом с db_path: state.corrections.json.
    corrections_file: Path | None = None

    min_listen_ms: int = 30_000
    scrobble_percent: int = 50
    long_track_cutoff_ms: int = 240_000
    skip_local_tracks: bool = True
    # NoDecode: значение из .env — это CSV-строка, а не JSON (пустое значение допустимо).
    devices_allowlist: Annotated[list[str], NoDecode] = Field(default_factory=list)
    scrobble_infinite: bool = True

    # History fallback (для Станции/Алисы, которых нет в Ynison) ------------
    use_history_fallback: bool = True
    history_poll_interval_sec: int = 15
    history_context_count: int = 50
    history_track_count: int = 10
    # Потолок паузы между опросами истории при 429/ошибках (секунды).
    history_backoff_max_sec: int = 300

    # Защита от дублей: выключать нативный скробблинг Яндекс.Музыки в Last.fm
    # (флаг lastFmScrobblingEnabled в /account/settings), иначе Яндекс шлёт
    # свой скроббл на каждый трек параллельно с демоном.
    disable_yandex_native_scrobbling: bool = True

    # Diagnostics ----------------------------------------------------------
    log_level: str = "info"
    healthcheck_interval_sec: int = 300

    @field_validator("devices_allowlist", mode="before")
    @classmethod
    def _split_allowlist(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("telegram_chat_id", mode="before")
    @classmethod
    def _empty_chat_id_to_none(cls, value: object) -> object:
        # В .env.example строка TELEGRAM_CHAT_ID= пуста -> трактуем как «не задан».
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("corrections_file", mode="before")
    @classmethod
    def _empty_corrections_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("scrobble_percent")
    @classmethod
    def _check_percent(cls, value: int) -> int:
        if not 1 <= value <= 100:
            raise ValueError("SCROBBLE_PERCENT must be within 1..100")
        return value

    @property
    def corrections_path(self) -> Path:
        """Путь к файлу словаря правок."""
        if self.corrections_file is not None:
            return self.corrections_file
        return self.db_path.with_suffix(".corrections.json")

    def device_allowed(self, device_title: str) -> bool:
        """Разрешено ли скробблить с этого устройства."""
        if not self.devices_allowlist:
            return True
        lowered = {item.lower() for item in self.devices_allowlist}
        return device_title.lower() in lowered


def load_settings() -> Settings:
    """Единая точка загрузки настроек."""
    return Settings()
