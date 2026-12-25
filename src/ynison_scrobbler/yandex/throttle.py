"""Общий троттл REST-запросов к api.music.yandex.net.

Яндекс отвечает ``HTTP 429: Concurrency limit exceeded``, если к API
одновременно идёт слишком много запросов. Демон ходит туда из нескольких
независимых мест (поллер истории, резолв метаданных, проверка настроек
аккаунта) — общий семафор гарантирует, что одновременно выполняется не больше
одного запроса.
"""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from collections.abc import AsyncIterator

_limits: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _limits.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _limits[loop] = sem
    return sem


@contextlib.asynccontextmanager
async def yandex_request_slot() -> AsyncIterator[None]:
    """Занять единственный слот для запроса к API Яндекса."""
    async with _semaphore():
        yield
