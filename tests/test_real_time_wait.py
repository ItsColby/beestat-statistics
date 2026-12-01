"""The real-time wait helpers blame load only for their own deadline."""

from __future__ import annotations

import asyncio

import pytest

from tests.real_time_wait import LOAD_NOTE, wait_within, within


async def _raises_its_own_timeout() -> None:
    raise TimeoutError("raised by the task itself")


async def test_task_own_timeout_propagates_unlabelled() -> None:
    with pytest.raises(TimeoutError) as caught:
        await wait_within(_raises_its_own_timeout(), 5)
    assert str(caught.value) == "raised by the task itself"
    with pytest.raises(TimeoutError, match="itself") as block:
        async with within(5):
            await _raises_its_own_timeout()
    assert LOAD_NOTE not in str(block.value)


async def test_deadline_expiry_is_labelled() -> None:
    with pytest.raises(TimeoutError, match="may fail under load"):
        await wait_within(asyncio.Event().wait(), 0.01)
