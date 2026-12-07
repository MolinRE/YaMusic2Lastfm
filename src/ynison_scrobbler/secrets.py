"""Хранилище долговременных секретов (сессии Яндекс/Last.fm).

Секреты не пишутся в git: файл создаётся с правами 600. Хранит OAuth-токены
Яндекса (access + refresh + expiry) и опционально Last.fm session_key, если
она получена уже после первого запуска (через бота).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .util.logging import get_logger

log = get_logger(__name__)


@dataclass
class Secrets:
    """Все долговременные секреты в одном месте."""

    yandex_access_token: str | None = None
    yandex_refresh_token: str | None = None
    yandex_expires_at: float | None = None  # unix time, когда истекает access
    lastfm_session_key: str | None = None
    extra: dict = field(default_factory=dict)

    def yandex_token_fresh(self, skew_sec: int = 60) -> bool:
        if not self.yandex_access_token:
            return False
        if self.yandex_expires_at is None:
            # срок неизвестен — считаем валидным, проверим на практике
            return True
        return time.time() < self.yandex_expires_at - skew_sec


class SecretStore:
    """Чтение/запись файла секретов с правами 600."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> Secrets:
        if not self.path.exists():
            return Secrets()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            known = {k: raw.get(k) for k in Secrets().__dict__ if k in raw}
            return Secrets(**known)
        except (json.JSONDecodeError, TypeError) as exc:  # pragma: no cover - defensive
            log.error("Не удалось прочитать файл секретов %s: %s", self.path, exc)
            return Secrets()

    def save(self, secrets: Secrets) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(secrets), indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        os.chmod(self.path, 0o600)
        log.debug("Секреты сохранены в %s", self.path)
