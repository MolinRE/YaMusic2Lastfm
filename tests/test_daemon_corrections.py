"""Тесты применения словаря правок в демоне."""

from __future__ import annotations

from pathlib import Path

from ynison_scrobbler.config import Settings
from ynison_scrobbler.daemon.core import ScrobblerDaemon
from ynison_scrobbler.trackers.corrections import MATCH_TITLE_ARTIST_ALBUM


def make_daemon(tmp_path: Path) -> ScrobblerDaemon:
    settings = Settings(
        lastfm_api_key="k",
        lastfm_api_secret="s",
        db_path=tmp_path / "state.db",
        yandex_session_file=tmp_path / "session.json",
    )
    return ScrobblerDaemon(settings)


def test_daemon_applies_correction(tmp_path: Path) -> None:
    daemon = make_daemon(tmp_path)
    daemon.corrections.add(
        match=MATCH_TITLE_ARTIST_ALBUM,
        title="Track (Remastered)",
        artist="Artist",
        album="Album",
        new_title="Track",
        new_artist="Correct Artist",
    )
    artist, title, album = daemon._apply_corrections(
        {"artist": "Artist", "title": "Track (Remastered)", "album": "Album"}
    )
    assert (artist, title, album) == ("Correct Artist", "Track", "Album")


def test_daemon_without_correction_keeps_meta(tmp_path: Path) -> None:
    daemon = make_daemon(tmp_path)
    assert daemon._apply_corrections(
        {"artist": "A", "title": "T", "album": "Alb"}
    ) == ("A", "T", "Alb")
