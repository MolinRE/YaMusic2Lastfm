"""Словарь правок метаданных перед отправкой в Last.fm.

Яндекс.Музыка нередко отдаёт «грязные» названия/исполнителей (фиты, ремиксы,
разные написания одного артиста). Словарь позволяет подменить название трека,
исполнителя и/или альбом перед отправкой в Last.fm.

Совпадение ищется по данным из Яндекса двумя способами:
  * ``title_artist``        — название трека + исполнитель;
  * ``title_artist_album``  — название трека + исполнитель + альбом.

Правило с альбомом считается более специфичным и имеет приоритет. Сравнение
нечувствительно к регистру, лишним пробелам, ``ё``/``е`` и вариантам Unicode.

Хранилище — JSON-файл рядом с остальным состоянием (``state.corrections.json``),
переживает рестарт контейнера. Управляется из Telegram-бота (/fix, /fixes, /unfix).
"""

from __future__ import annotations

import json
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..util.logging import get_logger

log = get_logger(__name__)

MATCH_TITLE_ARTIST = "title_artist"
MATCH_TITLE_ARTIST_ALBUM = "title_artist_album"
MATCH_KINDS = (MATCH_TITLE_ARTIST, MATCH_TITLE_ARTIST_ALBUM)

_FORMAT_VERSION = 1


def normalize(value: str | None) -> str:
    """Нормализовать строку для сравнения совпадений."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(text.split())


def _clean(value: str | None) -> str | None:
    """Обрезать пробелы; пустую строку превратить в ``None``."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


@dataclass(frozen=True)
class CorrectionRule:
    """Одно правило словаря: что искать в Яндексе -> что отправить в Last.fm."""

    id: int
    match: str
    title: str
    artist: str
    album: str | None = None
    new_title: str | None = None
    new_artist: str | None = None
    new_album: str | None = None

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (
            self.match,
            normalize(self.title),
            normalize(self.artist),
            normalize(self.album) if self.match == MATCH_TITLE_ARTIST_ALBUM else "",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "match": self.match,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "new_title": self.new_title,
            "new_artist": self.new_artist,
            "new_album": self.new_album,
        }

    @classmethod
    def from_dict(cls, raw: object) -> CorrectionRule | None:
        if not isinstance(raw, dict):
            return None
        try:
            rule_id = int(raw["id"])
        except (KeyError, TypeError, ValueError):
            return None
        match = raw.get("match")
        title = _clean(raw.get("title") if isinstance(raw.get("title"), str) else None)
        artist = _clean(raw.get("artist") if isinstance(raw.get("artist"), str) else None)
        if match not in MATCH_KINDS or not title or not artist:
            return None
        album = _clean(raw.get("album") if isinstance(raw.get("album"), str) else None)
        if match == MATCH_TITLE_ARTIST_ALBUM and not album:
            return None
        new_title = _clean(raw.get("new_title") if isinstance(raw.get("new_title"), str) else None)
        new_artist = _clean(raw.get("new_artist") if isinstance(raw.get("new_artist"), str) else None)
        new_album = _clean(raw.get("new_album") if isinstance(raw.get("new_album"), str) else None)
        if not (new_title or new_artist or new_album):
            return None
        return cls(
            id=rule_id,
            match=match,
            title=title,
            artist=artist,
            album=album if match == MATCH_TITLE_ARTIST_ALBUM else None,
            new_title=new_title,
            new_artist=new_artist,
            new_album=new_album,
        )

    def source_label(self) -> str:
        """Короткая подпись исходных данных (для кнопок/логов)."""
        label = f"{self.artist} — {self.title}"
        if self.album:
            label += f" [{self.album}]"
        return label

    def describe(self) -> str:
        """Человекочитаемое описание правила для Telegram."""
        kind = "название+артист" if self.match == MATCH_TITLE_ARTIST else "название+артист+альбом"
        fixes: list[str] = []
        if self.new_title:
            fixes.append(f"название → «{self.new_title}»")
        if self.new_artist:
            fixes.append(f"артист → {self.new_artist}")
        if self.new_album:
            fixes.append(f"альбом → {self.new_album}")
        return f"#{self.id} ({kind}): {self.source_label()} ⇒ " + ", ".join(fixes)


class CorrectionsStore:
    """Словарь правок с персистентностью в JSON-файл."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._rules: list[CorrectionRule] = []
        self._next_id = 1

    # ── персистентность ─────────────────────────────────────────────────────
    def load(self) -> None:
        self._rules = []
        self._next_id = 1
        if self.path is None or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Не удалось прочитать словарь правок %s: %s", self.path, exc)
            return
        if not isinstance(raw, dict):
            return
        items = raw.get("rules")
        loaded: list[CorrectionRule] = []
        for item in items if isinstance(items, list) else []:
            rule = CorrectionRule.from_dict(item)
            if rule is not None:
                loaded.append(rule)
        self._rules = loaded
        max_id = max((rule.id for rule in loaded), default=0)
        try:
            next_id = int(raw.get("next_id", max_id + 1))
        except (TypeError, ValueError):
            next_id = max_id + 1
        self._next_id = max(next_id, max_id + 1)

    def _persist(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_bytes(self.to_json_bytes())
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)
            os.chmod(self.path, 0o600)
        except OSError as exc:  # персистентность не должна ронять скробблинг
            log.warning("Не удалось сохранить словарь правок: %s", exc)

    def to_json_bytes(self) -> bytes:
        payload = {
            "version": _FORMAT_VERSION,
            "next_id": self._next_id,
            "rules": [rule.to_dict() for rule in self._rules],
        }
        return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    # ── управление правилами ────────────────────────────────────────────────
    def rules(self) -> list[CorrectionRule]:
        return list(self._rules)

    def get(self, rule_id: int) -> CorrectionRule | None:
        for rule in self._rules:
            if rule.id == rule_id:
                return rule
        return None

    def add(
        self,
        *,
        match: str,
        title: str,
        artist: str,
        album: str | None = None,
        new_title: str | None = None,
        new_artist: str | None = None,
        new_album: str | None = None,
    ) -> tuple[CorrectionRule, bool]:
        """Добавить правило (или заменить существующее с тем же ключом).

        Returns:
            ``(rule, replaced)`` — правило и признак того, что заменено старое.
        """
        title_c = _clean(title)
        artist_c = _clean(artist)
        album_c = _clean(album)
        new_title_c = _clean(new_title)
        new_artist_c = _clean(new_artist)
        new_album_c = _clean(new_album)

        if match not in MATCH_KINDS:
            raise ValueError(f"Неизвестный тип совпадения: {match}")
        if not title_c or not artist_c:
            raise ValueError("Нужны и название трека, и исполнитель.")
        if match == MATCH_TITLE_ARTIST_ALBUM and not album_c:
            raise ValueError("Для совпадения с альбомом нужен альбом.")
        if not (new_title_c or new_artist_c or new_album_c):
            raise ValueError("Нужно указать хотя бы одно исправление (название, исполнитель или альбом).")

        candidate = CorrectionRule(
            id=0,
            match=match,
            title=title_c,
            artist=artist_c,
            album=album_c if match == MATCH_TITLE_ARTIST_ALBUM else None,
            new_title=new_title_c,
            new_artist=new_artist_c,
            new_album=new_album_c,
        )
        for index, existing in enumerate(self._rules):
            if existing.key == candidate.key:
                updated = CorrectionRule(
                    id=existing.id,
                    match=candidate.match,
                    title=candidate.title,
                    artist=candidate.artist,
                    album=candidate.album,
                    new_title=candidate.new_title,
                    new_artist=candidate.new_artist,
                    new_album=candidate.new_album,
                )
                self._rules[index] = updated
                self._persist()
                return updated, True

        rule = CorrectionRule(
            id=self._next_id,
            match=candidate.match,
            title=candidate.title,
            artist=candidate.artist,
            album=candidate.album,
            new_title=candidate.new_title,
            new_artist=candidate.new_artist,
            new_album=candidate.new_album,
        )
        self._next_id += 1
        self._rules.append(rule)
        self._persist()
        return rule, False

    def delete(self, rule_id: int) -> CorrectionRule | None:
        for index, rule in enumerate(self._rules):
            if rule.id == rule_id:
                del self._rules[index]
                self._persist()
                return rule
        return None

    # ── применение ──────────────────────────────────────────────────────────
    def find(self, title: str, artist: str, album: str | None = None) -> CorrectionRule | None:
        """Найти подходящее правило (альбомное специфичнее трекового)."""
        n_title = normalize(title)
        n_artist = normalize(artist)
        n_album = normalize(album)
        by_album: CorrectionRule | None = None
        by_track: CorrectionRule | None = None
        for rule in self._rules:
            if normalize(rule.title) != n_title or normalize(rule.artist) != n_artist:
                continue
            if rule.match == MATCH_TITLE_ARTIST_ALBUM:
                if n_album and normalize(rule.album) == n_album:
                    by_album = rule
            elif by_track is None:
                by_track = rule
        return by_album or by_track

    def apply(
        self, title: str, artist: str, album: str | None = None
    ) -> tuple[str, str, str | None]:
        """Применить правку: вернуть (title, artist, album) для Last.fm."""
        rule = self.find(title, artist, album)
        if rule is None:
            return title, artist, album
        return (
            rule.new_title or title,
            rule.new_artist or artist,
            rule.new_album or album,
        )

    def __len__(self) -> int:
        return len(self._rules)
