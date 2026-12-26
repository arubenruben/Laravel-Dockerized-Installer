"""
Limits on project generation.

A generation runs Composer and npm for a minute or more, so a handful of requests
can take a whole server. Three limits, all set through the environment:

- ``MAX_CONCURRENT_BUILDS`` (2): generations that run at once; more get a ``503``.
- ``GENERATION_RATE_LIMIT`` (0, i.e. no limit; 5 on the Hugging Face Space): generations
  per client and hour; more get a ``429``.
- ``GENERATION_TIMEOUT`` (900): seconds a generation may take in total.

The counts are kept in memory, so they hold per server process.
"""

import asyncio
import ipaddress
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException, Request

HOUR = 3600
# About how long a generation takes, i.e. when a place is likely to be free again.
BUSY_RETRY_AFTER = 60


def _setting(name: str, default: int, minimum: int) -> int:
    """An integer from the environment; unset and empty both mean ``default``."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) < minimum:
        raise ValueError(f"{name} must be a whole number of at least {minimum}, not {raw!r}.")
    return int(raw)


class ClientLeft(Exception):
    """The client closed the connection before its project was ready."""


async def while_connected[T](request: Request, work: Coroutine[Any, Any, T]) -> T:
    """The result of ``work``. Cancels it and raises ``ClientLeft`` when the client leaves first."""
    task = asyncio.create_task(work)
    try:
        while not (await asyncio.wait({task}, timeout=1))[0]:
            if await request.is_disconnected():
                raise ClientLeft
        return task.result()
    finally:
        task.cancel()
        await asyncio.wait({task})


def _client(request: Request) -> str:
    """
    Whom to count a request for.

    ``request.client`` is the connecting address or, if that is a proxy listed in
    uvicorn's ``FORWARDED_ALLOW_IPS``, the one the proxy reports. The header is not
    read here: anyone can send one. An IPv6 client is counted by its /64 network,
    since it can use any address in it.
    """
    host = request.client.host if request.client else "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 6:
        return str(address.ipv4_mapped or ipaddress.ip_network((address, 64), strict=False))
    return host


class GenerationLimiter:
    def __init__(self, *, concurrent: int, per_hour: int):
        self.concurrent = concurrent
        self.per_hour = per_hour
        self._running = 0
        self._started: dict[str, deque[float]] = {}

    @asynccontextmanager
    async def slot(self, request: Request) -> AsyncIterator[None]:
        """Hold a place for one generation, or raise the ``429`` or ``503`` that says to come back."""
        # There is no `await` before the counts are updated, so two requests can't take one place.
        client, now = _client(request), time.monotonic()
        self._forget_old(now)
        started = self._started.get(client, deque())
        if self.per_hour and len(started) >= self.per_hour:
            raise HTTPException(
                status_code=429,
                detail=f"At most {self.per_hour} project generations per hour. Please try again later.",
                headers={"Retry-After": str(int(started[0] + HOUR - now) + 1)},
            )
        if self._running >= self.concurrent:
            # Not counted for the client: nothing was generated.
            raise HTTPException(
                status_code=503,
                detail="The server is generating as many projects as it can. Please try again in a minute.",
                headers={"Retry-After": str(BUSY_RETRY_AFTER)},
            )
        started.append(now)
        self._started[client] = started
        self._running += 1
        try:
            yield
        finally:
            self._running -= 1

    def _forget_old(self, now: float) -> None:
        for client, started in list(self._started.items()):
            while started and started[0] <= now - HOUR:
                started.popleft()
            if not started:
                del self._started[client]


limiter = GenerationLimiter(
    concurrent=_setting("MAX_CONCURRENT_BUILDS", 2, 1),
    per_hour=_setting("GENERATION_RATE_LIMIT", 0, 0),
)

GENERATION_TIMEOUT = _setting("GENERATION_TIMEOUT", 900, 1)
