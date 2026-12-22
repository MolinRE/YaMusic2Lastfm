"""Тесты YandexAccountSettings: защита от нативного скробблинга Яндекса."""

from __future__ import annotations

import httpx
import pytest
import respx

from ynison_scrobbler.yandex.account import (
    API_BASE,
    AccountSettingsError,
    YandexAccountSettings,
)

SETTINGS_URL = f"{API_BASE}/account/settings"


@respx.mock
async def test_disable_native_scrobbling_when_enabled() -> None:
    respx.get(SETTINGS_URL).mock(
        return_value=httpx.Response(200, json={"result": {"lastFmScrobblingEnabled": True}})
    )
    post_route = respx.post(SETTINGS_URL).mock(
        return_value=httpx.Response(200, json={"result": {"lastFmScrobblingEnabled": False}})
    )

    async with httpx.AsyncClient() as http:
        settings = YandexAccountSettings(lambda: "tok", client=http)
        was_enabled = await settings.disable_native_scrobbling()

    assert was_enabled is True
    assert post_route.called
    assert post_route.calls[0].request.content == b"lastFmScrobblingEnabled=false"


@respx.mock
async def test_disable_native_scrobbling_noop_when_already_disabled() -> None:
    respx.get(SETTINGS_URL).mock(
        return_value=httpx.Response(200, json={"result": {"lastFmScrobblingEnabled": False}})
    )
    post_route = respx.post(SETTINGS_URL).mock(return_value=httpx.Response(200, json={"result": {}}))

    async with httpx.AsyncClient() as http:
        settings = YandexAccountSettings(lambda: "tok", client=http)
        was_enabled = await settings.disable_native_scrobbling()

    assert was_enabled is False
    assert not post_route.called


@respx.mock
async def test_get_settings_error_raises() -> None:
    respx.get(SETTINGS_URL).mock(return_value=httpx.Response(401, text="unauthorized"))

    async with httpx.AsyncClient() as http:
        settings = YandexAccountSettings(lambda: "tok", client=http)
        with pytest.raises(AccountSettingsError) as exc_info:
            await settings.is_native_scrobbling_enabled()

    assert exc_info.value.status_code == 401


async def test_no_token_raises() -> None:
    async with httpx.AsyncClient() as http:
        settings = YandexAccountSettings(lambda: None, client=http)
        with pytest.raises(AccountSettingsError) as exc_info:
            await settings.get_settings()
    assert exc_info.value.status_code == 401
