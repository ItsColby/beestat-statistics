"""Power statistics reads: real Recorder rows, and cached day settling."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.beestat_statistics.blower_power import PowerStatisticsCache

LOCAL_TZ = ZoneInfo("America/New_York")
ENTITY = "sensor.furnace_power"
MIDNIGHT = datetime(2026, 7, 2, 4, tzinfo=UTC)  # New York midnight.


def _row(start: datetime, mean: float, low: float, high: float) -> dict:
    return {"start": start.timestamp(), "mean": mean, "min": low, "max": high}


@pytest.mark.usefixtures("started_recorder")
async def test_reads_hourly_statistics_through_the_recorder(hass) -> None:
    async_import_statistics(
        hass,
        {
            "statistic_id": ENTITY,
            "source": "recorder",
            "name": None,
            "unit_of_measurement": "W",
            "unit_class": "power",
            "mean_type": StatisticMeanType.ARITHMETIC,
            "has_sum": False,
        },
        [
            {
                "start": MIDNIGHT + timedelta(hours=index),
                "mean": 7.5 if index < 14 else 82.0,
                "min": 7.5,
                "max": 9.0 if index < 14 else 90.0,
            }
            for index in range(24)
        ],
    )
    await async_wait_recording_done(hass)
    cache = PowerStatisticsCache(hass, LOCAL_TZ)

    await cache.async_refresh({ENTITY: date(2026, 7, 2)}, MIDNIGHT + timedelta(days=2))

    assert cache.blower_hours(ENTITY, 82.0) == {date(2026, 7, 2): pytest.approx(10)}


async def test_only_unsettled_days_are_read_again(hass) -> None:
    cache = PowerStatisticsCache(hass, LOCAL_TZ)
    reader = AsyncMock(return_value=[_row(MIDNIGHT, 82.0, 7.5, 90.0)])
    cache._async_read = reader  # type: ignore[method-assign]
    first = date(2026, 7, 2)

    # July 3, 06:00 local: July 2 is settled, July 3 is still accruing.
    now = datetime(2026, 7, 3, 10, tzinfo=UTC)
    await cache.async_refresh({ENTITY: first}, now)
    await cache.async_refresh({ENTITY: first}, now + timedelta(hours=1))

    starts = [call.args[1] for call in reader.await_args_list]
    assert starts == [MIDNIGHT, MIDNIGHT + timedelta(days=1)]


async def test_recent_day_is_read_again_until_its_last_hour_compiles(hass) -> None:
    cache = PowerStatisticsCache(hass, LOCAL_TZ)
    reader = AsyncMock(return_value=[])
    cache._async_read = reader  # type: ignore[method-assign]
    first = date(2026, 7, 2)

    # 00:30 local on July 3: July 2's final hour may not be compiled yet.
    await cache.async_refresh({ENTITY: first}, datetime(2026, 7, 3, 4, 30, tzinfo=UTC))
    await cache.async_refresh({ENTITY: first}, datetime(2026, 7, 3, 7, tzinfo=UTC))

    assert [call.args[1] for call in reader.await_args_list] == [MIDNIGHT, MIDNIGHT]


async def test_failed_read_keeps_cached_days_and_fabricates_nothing(hass) -> None:
    cache = PowerStatisticsCache(hass, LOCAL_TZ)
    cache._async_read = AsyncMock(  # type: ignore[method-assign]
        return_value=[_row(MIDNIGHT, 82.0, 7.5, 90.0)]
    )
    first = date(2026, 7, 2)
    await cache.async_refresh({ENTITY: first}, datetime(2026, 7, 2, 12, tzinfo=UTC))
    cache._async_read = AsyncMock(side_effect=RuntimeError("recorder down"))  # type: ignore[method-assign]

    await cache.async_refresh({ENTITY: first}, datetime(2026, 7, 2, 18, tzinfo=UTC))
    assert cache.blower_hours(ENTITY, 82.0) == {first: pytest.approx(1)}

    other = PowerStatisticsCache(hass, LOCAL_TZ)
    other._async_read = AsyncMock(side_effect=RuntimeError("recorder down"))  # type: ignore[method-assign]
    await other.async_refresh({ENTITY: first}, datetime(2026, 7, 2, 18, tzinfo=UTC))
    assert other.blower_hours(ENTITY, 82.0) == {}


async def test_earlier_first_day_reads_back_without_rereading_settled_days(
    hass,
) -> None:
    cache = PowerStatisticsCache(hass, LOCAL_TZ)
    reader = AsyncMock(return_value=[])
    cache._async_read = reader  # type: ignore[method-assign]
    now = datetime(2026, 7, 10, 12, tzinfo=UTC)

    await cache.async_refresh({ENTITY: date(2026, 7, 8)}, now)
    await cache.async_refresh({ENTITY: date(2026, 7, 5)}, now)

    starts = [call.args[1] for call in reader.await_args_list]
    assert starts[0] == datetime(2026, 7, 8, 4, tzinfo=UTC)
    assert starts[1] == datetime(2026, 7, 5, 4, tzinfo=UTC)
    assert reader.await_args_list[1].args[2] == now
