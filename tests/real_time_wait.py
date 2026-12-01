"""Bounded waits whose timeout names the real-time cause, for all test kinds."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Iterable
from contextlib import asynccontextmanager
from typing import Any

LOAD_NOTE = (
    "this real-time bound may fail under load. "
    "Rerun the test when the host is less busy."
)


@asynccontextmanager
async def within(timeout: float, what: str = "block") -> AsyncIterator[None]:
    """Bound a block; label only this deadline's own expiry as load-sensitive."""

    try:
        async with asyncio.timeout(timeout) as bound:
            yield
    except TimeoutError as err:
        if not bound.expired():
            raise
        raise TimeoutError(
            f"The {what} did not finish within {timeout} seconds; {LOAD_NOTE}"
        ) from err


async def wait_within(awaitable: Awaitable[Any], timeout: float) -> Any:
    """Await with a real-time bound and say that load can break it."""

    async with within(timeout, repr(awaitable)):
        return await awaitable


async def wait_any(
    tasks: Iterable[asyncio.Future[Any]], timeout: float
) -> set[asyncio.Future[Any]]:
    """Return the first finished tasks, or raise the labelled timeout."""

    done, _ = await asyncio.wait(
        tuple(tasks), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
    )
    if not done:
        raise TimeoutError(f"No task finished within {timeout} seconds; {LOAD_NOTE}")
    return done


def wait_for_event(event: threading.Event, timeout: float) -> None:
    """Block a worker thread on an event with the same labelled bound."""

    if not event.wait(timeout):
        raise TimeoutError(f"Event was not set within {timeout} seconds; {LOAD_NOTE}")
