"""Тесты подписи Last.fm."""

from ynison_scrobbler.lastfm.client import api_signature


def test_signature_is_stable_and_excludes_volatile_keys() -> None:
    params = {
        "method": "track.scrobble",
        "api_key": "KEY",
        "artist": "Nirvana",
        "track": "Smells Like Teen Spirit",
        "timestamp": 1680000000,
        "format": "json",  # должен быть исключён
        "api_sig": "ignored",  # должен быть исключён
    }
    sig = api_signature(params, "SECRET")
    # MD5-хеш 32 символа, детерминирован
    assert len(sig) == 32
    assert sig == api_signature(params, "SECRET")
    # 'format' и 'api_sig' не влияют
    params2 = {**params, "format": "xml", "api_sig": "other"}
    assert api_signature(params2, "SECRET") == sig


def test_signature_changes_with_secret() -> None:
    params = {"method": "auth.getToken", "api_key": "K"}
    assert api_signature(params, "A") != api_signature(params, "B")
