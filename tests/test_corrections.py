"""Тесты словаря правок метаданных."""

from __future__ import annotations

from pathlib import Path

import pytest

from ynison_scrobbler.trackers.corrections import (
    MATCH_TITLE_ARTIST,
    MATCH_TITLE_ARTIST_ALBUM,
    CorrectionsStore,
    normalize,
)


def test_normalize_case_spaces_yo() -> None:
    assert normalize("  Ёжик   и  пёс ") == "ежик и пес"
    assert normalize("AC/DC") == "ac/dc"
    assert normalize(None) == ""
    assert normalize("") == ""


def test_apply_by_title_and_artist(tmp_path: Path) -> None:
    store = CorrectionsStore(tmp_path / "c.json")
    rule, replaced = store.add(
        match=MATCH_TITLE_ARTIST,
        title="Song (Remastered)",
        artist="The Band",
        new_title="Song",
        new_artist="Band",
    )
    assert rule.id == 1
    assert replaced is False

    # Регистр, пробелы и ё/е не важны.
    assert store.apply("  song (REMASTERED) ", "the   band", "Some Album") == (
        "Song",
        "Band",
        "Some Album",
    )
    # Несовпадение — без изменений.
    assert store.apply("Other", "The Band", None) == ("Other", "The Band", None)


def test_album_match_overrides_artist_only(tmp_path: Path) -> None:
    store = CorrectionsStore(tmp_path / "c.json")
    store.add(
        match=MATCH_TITLE_ARTIST,
        title="Song",
        artist="Artist",
        new_album="Default Album",
    )
    album_rule, _ = store.add(
        match=MATCH_TITLE_ARTIST_ALBUM,
        title="Song",
        artist="Artist",
        album="Special Edition",
        new_album="Special Album",
    )
    assert album_rule.id == 2

    # С альбомом срабатывает более специфичное правило.
    assert store.apply("Song", "Artist", "Special Edition") == ("Song", "Artist", "Special Album")
    # Без альбома (или с другим) — правило title+artist.
    assert store.apply("Song", "Artist", "Other") == ("Song", "Artist", "Default Album")
    assert store.apply("Song", "Artist", None) == ("Song", "Artist", "Default Album")
    assert store.find("Song", "Artist", "special   edition").id == 2


def test_add_same_key_replaces(tmp_path: Path) -> None:
    store = CorrectionsStore(tmp_path / "c.json")
    first, _ = store.add(
        match=MATCH_TITLE_ARTIST, title="T", artist="A", new_title="T1"
    )
    second, replaced = store.add(
        match=MATCH_TITLE_ARTIST_ALBUM, title="t", artist="a", album="X", new_title="T2"
    )
    assert replaced is False
    assert second.id == 2
    # Тот же ключ, что и у первого -> заменяет.
    third, replaced = store.add(
        match=MATCH_TITLE_ARTIST, title="T", artist="A", new_title="T3"
    )
    assert replaced is True
    assert third.id == first.id
    assert len(store) == 2


def test_validation_errors(tmp_path: Path) -> None:
    store = CorrectionsStore(tmp_path / "c.json")
    with pytest.raises(ValueError):
        store.add(match=MATCH_TITLE_ARTIST, title="T", artist="A")
    with pytest.raises(ValueError):
        store.add(match=MATCH_TITLE_ARTIST_ALBUM, title="T", artist="A", new_title="X")
    with pytest.raises(ValueError):
        store.add(match=MATCH_TITLE_ARTIST, title="", artist="A", new_title="X")
    with pytest.raises(ValueError):
        store.add(match="bogus", title="T", artist="A", new_title="X")


def test_persistence_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state.corrections.json"
    store = CorrectionsStore(path)
    store.add(match=MATCH_TITLE_ARTIST, title="T1", artist="A1", new_title="N1")
    store.add(
        match=MATCH_TITLE_ARTIST_ALBUM,
        title="T2", artist="A2", album="Alb", new_artist="NA2",
    )
    assert path.exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    loaded = CorrectionsStore(path)
    loaded.load()
    rules = loaded.rules()
    assert [r.id for r in rules] == [1, 2]
    assert loaded.apply("T1", "A1")[0] == "N1"
    assert loaded.apply("T2", "A2", "Alb")[1] == "NA2"
    # Новый id не пересекается со старыми.
    new_rule, _ = loaded.add(match=MATCH_TITLE_ARTIST, title="T3", artist="A3", new_title="N3")
    assert new_rule.id == 3


def test_delete_and_corrupted_file(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    path.write_text("{not json", encoding="utf-8")
    store = CorrectionsStore(path)
    store.load()  # не падаем на битом файле
    assert len(store) == 0
    rule, _ = store.add(match=MATCH_TITLE_ARTIST, title="T", artist="A", new_title="N")
    removed = store.delete(rule.id)
    assert removed is not None
    assert store.delete(rule.id) is None
    assert len(store) == 0


def test_describe_and_json(tmp_path: Path) -> None:
    store = CorrectionsStore(tmp_path / "c.json")
    rule, _ = store.add(
        match=MATCH_TITLE_ARTIST_ALBUM,
        title="T",
        artist="A",
        album="Alb",
        new_title="NT",
        new_artist="NA",
        new_album="NAlb",
    )
    text = rule.describe()
    assert "#1" in text
    assert "название+артист+альбом" in text
    assert "NT" in text and "NA" in text and "NAlb" in text

    data = store.to_json_bytes().decode("utf-8")
    assert '"match": "title_artist_album"' in data
    assert "NT" in data
