"""Тесты разбора аргументов /fix в Telegram-боте."""

from __future__ import annotations

import pytest

from ynison_scrobbler.telegram.bot import parse_fix_args


def test_parse_fix_pipe_format() -> None:
    parsed = parse_fix_args("artist: The Band | title: Song (Remastered) | new_title: Song")
    assert parsed == {
        "artist": "The Band",
        "title": "Song (Remastered)",
        "new_title": "Song",
    }


def test_parse_fix_multiline_and_album() -> None:
    parsed = parse_fix_args(
        "artist: A\ntitle: T\nalbum: Alb\nnew_artist: NA\nnew_album: NAlb"
    )
    assert parsed["album"] == "Alb"
    assert parsed["new_artist"] == "NA"
    assert parsed["new_album"] == "NAlb"


def test_parse_fix_requires_title_artist_and_new_value() -> None:
    with pytest.raises(ValueError):
        parse_fix_args("title: T")
    with pytest.raises(ValueError):
        parse_fix_args("artist: A | title: T")
    with pytest.raises(ValueError):
        parse_fix_args("artist A | title: T | new_title: X")
    with pytest.raises(ValueError):
        parse_fix_args("artist: A | title: T | unknown: X | new_title: Y")
