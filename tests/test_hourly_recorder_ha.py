"""Native Recorder contracts for qualified hourly history and retained daily rows."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import patch

import pytest
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.helpers.recorder import get_instance
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.beestat_statistics import hourly_recorder
from custom_components.beestat_statistics.hourly_history_contract import MAX_HOURS
from custom_components.beestat_statistics.hourly_history_query import _metadata_agrees
from custom_components.beestat_statistics.hourly_recorder import (
    HourlyRecorder,
    HourlyRecorderError,
)
from custom_components.beestat_statistics.hourly_rows import (
    HourlyStatisticRow,
)
from tests.hourly_support import hourly_metadata, known_beestat_ids
from tests.real_time_wait import wait_for_event, wait_within

pytestmark = pytest.mark.usefixtures("started_recorder")

HOUR = timedelta(hours=1)
START = datetime(2026, 9, 10, 16, tzinfo=UTC)  # New York noon.
MONTH_HOURS = 744
RUNTIME_ID = "beestat:contract_fan_runtime_hours_hourly_v3"
RATE_ID = "beestat:contract_heat_runtime_rate_hourly_v3"


def _counter_rows(start, totals):
    return [
        {"start": start + index * HOUR, "state": total, "sum": total}
        for index, total in enumerate(totals)
    ]


def _rate_metadata(statistic_id=RATE_ID, *, temperature_delta=False):
    return {
        "statistic_id": statistic_id,
        "source": "beestat",
        "name": "Independent hourly rate fixture",
        "unit_of_measurement": "°F" if temperature_delta else "%",
        "unit_class": "temperature_delta" if temperature_delta else "unitless",
        "mean_type": 1,
        "has_sum": False,
    }


async def _read(
    hass, statistic_ids, *, start=START, period="hour", types=None, drain=True
):
    if drain:
        await async_wait_recording_done(hass)
    return await get_instance(hass).async_add_executor_job(
        partial(
            statistics_during_period,
            hass,
            start,
            None,
            set(statistic_ids),
            period,
            None,
            {"state", "sum", "change"} if types is None else set(types),
        )
    )


async def _metadata_readback(hass, statistic_id):
    return await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={statistic_id})
    )


async def test_same_id_reset_cannot_repair_both_ranges(hass):
    resumed = START + 3 * HOUR
    metadata = hourly_metadata(RUNTIME_ID)
    async_add_external_statistics(
        hass,
        metadata,
        [
            *_counter_rows(START, (0.75,)),
            {"start": START + HOUR},
            {"start": START + 2 * HOUR},
            {"start": resumed, "state": 0.25, "sum": 0.25, "last_reset": resumed},
        ],
    )
    types = {"sum", "change", "last_reset"}
    wide = (await _read(hass, {RUNTIME_ID}, types=types))[RUNTIME_ID]
    narrow = (await _read(hass, {RUNTIME_ID}, start=resumed, types=types))[RUNTIME_ID]
    assert wide[-1]["last_reset"] == resumed.timestamp()
    assert wide[-1]["change"] == -0.5
    assert narrow[0]["change"] == 0.25


async def test_bounded_month_snapshot_includes_all_slots_without_predecessor_or_tail(
    hass,
):
    adapter = HourlyRecorder(hass)
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = datetime(2026, 9, 1, tzinfo=UTC)
    missing = await adapter.async_snapshot_range(RATE_ID, start, end)
    assert missing.metadata is None and not missing.rows
    rows = tuple(
        HourlyStatisticRow(start + index * HOUR, mean=125 + index / 10)
        for index in range(-1, MONTH_HOURS + 2)
    )
    adapter.submit(_rate_metadata(), rows)
    original = hourly_recorder.statistics_during_period
    with patch.object(
        hourly_recorder, "statistics_during_period", wraps=original
    ) as read:
        snapshot = await adapter.async_snapshot_range(RATE_ID, start, end)
    assert snapshot.rows == rows[1:-2]
    assert len(snapshot.rows) == MONTH_HOURS
    assert read.call_args.args[1:5] == (start, end, {RATE_ID}, "hour")
    assert read.call_args.args[5:7] == (
        {"unitless": "%"},
        {"mean", "min", "max", "last_reset"},
    )
    assert all(row.min is None and row.max is None for row in snapshot.rows)
    assert all(row.sum is None and row.state is None for row in snapshot.rows)
    empty = await adapter.async_snapshot_range(RATE_ID, end + 2 * HOUR, end + 3 * HOUR)
    assert not empty.rows and empty.metadata == snapshot.metadata


async def test_native_metadata_agrees_with_the_query_contract(hass):
    adapter = HourlyRecorder(hass)
    adapter.submit(_rate_metadata(), (HourlyStatisticRow(START, mean=50.0),))
    snapshot = await adapter.async_snapshot_range(RATE_ID, START, START + HOUR)
    representation = {"unit_of_measurement": "%", "unit_class": "unitless"}
    descriptor = {"statistic_id": RATE_ID, "representation": representation}
    assert snapshot.rows and _metadata_agrees(descriptor, snapshot.metadata)


async def test_mean_only_rate_correction_and_clear_leave_adjacent_hours_unchanged(hass):
    adapter = HourlyRecorder(hass)
    rows = tuple(
        HourlyStatisticRow(START + index * HOUR, mean=value)
        for index, value in enumerate((125.0, 175.0, 50.0))
    )
    metadata = _rate_metadata()
    adapter.submit(metadata, rows)
    initial = await adapter.async_snapshot_range(RATE_ID, START, START + 3 * HOUR)
    assert initial.rows == rows
    for corrected in (
        HourlyStatisticRow(START + HOUR, mean=150),
        HourlyStatisticRow(START + HOUR),
    ):
        adapter.submit(metadata, (corrected,))
        actual = await adapter.async_snapshot_range(RATE_ID, START, START + 3 * HOUR)
        assert actual.rows == (rows[0], corrected, rows[2])
        assert actual.metadata == initial.metadata
        one_hour = await adapter.async_snapshot_range(
            RATE_ID, START + HOUR, START + 2 * HOUR
        )
        assert one_hour.rows == (corrected,)


async def test_temperature_departure_uses_delta_conversion_and_native_mean_only_rows(
    hass,
):
    adapter = HourlyRecorder(hass)
    statistic_id = "beestat:contract_heating_temperature_departure_hourly_v3"
    metadata = _rate_metadata(statistic_id, temperature_delta=True)
    rows = (
        HourlyStatisticRow(START, mean=9),
        HourlyStatisticRow(START + HOUR, mean=18),
    )
    adapter.submit(metadata, rows)
    native = await adapter.async_snapshot_range(statistic_id, START, START + 2 * HOUR)
    assert native.rows == rows
    assert native.metadata["unit_class"] == "temperature_delta"
    assert native.metadata["unit_of_measurement"] == "°F"
    converted = await get_instance(hass).async_add_executor_job(
        partial(
            statistics_during_period,
            hass,
            START,
            START + 2 * HOUR,
            {statistic_id},
            "hour",
            {"temperature_delta": "°C"},
            {"mean", "min", "max"},
        )
    )
    assert [row["mean"] for row in converted[statistic_id]] == pytest.approx([5, 10])
    assert all(
        row["min"] is None and row["max"] is None for row in converted[statistic_id]
    )


@pytest.mark.parametrize(
    ("start", "end", "error"),
    [
        (START, START, "invalid_snapshot_range"),
        (START, START - HOUR, "invalid_snapshot_range"),
        (
            START,
            START + (MAX_HOURS + 1) * HOUR,
            "invalid_snapshot_range",
        ),
        (START + timedelta(minutes=1), START + HOUR, "invalid_statistic_timestamp"),
        (START, START + HOUR + timedelta(minutes=1), "invalid_statistic_timestamp"),
        (START.replace(tzinfo=None), START + HOUR, "invalid_statistic_timestamp"),
    ],
)
async def test_bounded_snapshot_rejects_invalid_bounds_before_native_work(
    hass, start, end, error
):
    adapter = HourlyRecorder(hass)
    with (
        patch.object(adapter, "async_barrier") as barrier,
        pytest.raises(HourlyRecorderError, match=error),
    ):
        await adapter.async_snapshot_range(RATE_ID, start, end)
    barrier.assert_not_called()


async def test_bounded_snapshot_does_not_certify_out_of_range_native_result(hass):
    adapter = HourlyRecorder(hass)
    adapter.submit(_rate_metadata(), (HourlyStatisticRow(START, mean=125),))
    with (
        patch.object(
            hourly_recorder,
            "statistics_during_period",
            return_value={
                RATE_ID: [
                    {
                        "start": (START + HOUR).timestamp(),
                        "mean": 125,
                        "min": None,
                        "max": None,
                        "last_reset": None,
                    }
                ]
            },
        ),
        pytest.raises(HourlyRecorderError, match="out_of_range_recorder_snapshot"),
    ):
        await adapter.async_snapshot_range(RATE_ID, START, START + HOUR)


async def test_bounded_snapshot_rejects_explicit_reset(
    hass,
):
    adapter = HourlyRecorder(hass)
    async_add_external_statistics(
        hass,
        hourly_metadata(RUNTIME_ID),
        [{"start": START, "sum": 2, "state": 2, "last_reset": START}],
    )
    with pytest.raises(HourlyRecorderError, match="unexpected_statistic_reset"):
        await adapter.async_snapshot_range(RUNTIME_ID, START, START + HOUR)


async def test_cancelled_snapshot_does_not_cancel_queued_effect_or_replacement_fence(
    hass,
):
    adapter = HourlyRecorder(hass)
    paused = asyncio.Event()
    release = threading.Event()
    reader = None

    class GateRecorderTask(RecorderTask):
        def run(self, instance):
            instance.hass.loop.call_soon_threadsafe(paused.set)
            wait_for_event(release, 10)

    get_instance(hass).queue_task(GateRecorderTask())
    try:
        await wait_within(paused.wait(), timeout=5)
        adapter.submit(
            _rate_metadata(),
            (HourlyStatisticRow(START, mean=25),),
        )
        reader = asyncio.create_task(
            adapter.async_snapshot_range(RATE_ID, START, START + HOUR)
        )
        await asyncio.sleep(0)
        assert not reader.done()
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
    finally:
        release.set()
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
    replacement = HourlyRecorder(hass)
    snapshot = await replacement.async_snapshot_range(RATE_ID, START, START + HOUR)
    assert snapshot.rows == (HourlyStatisticRow(START, mean=25),)


@pytest.mark.parametrize(
    ("corruption", "error"),
    [
        ("missing_mean", "incomplete_statistics_projection"),
        ("nonfinite", "invalid_statistic_number"),
        ("boolean", "invalid_statistic_number"),
        ("fractional_hour", "invalid_statistic_timestamp"),
        ("duplicate", "unordered_recorder_snapshot"),
        ("before_bound", "unordered_recorder_snapshot"),
        ("unsupported", "unsupported_statistic_projection"),
        ("unexpected_id", "invalid_statistics_projection"),
    ],
)
async def test_incomplete_or_malformed_native_projection_never_becomes_complete(
    hass, corruption, error
):
    adapter = HourlyRecorder(hass)
    adapter.submit(_rate_metadata(), (HourlyStatisticRow(START, mean=25),))
    await adapter.async_barrier()
    original = hourly_recorder.statistics_during_period

    def corrupted(*args, **kwargs):
        native = original(*args, **kwargs)
        row = native[RATE_ID][0]
        if corruption == "missing_mean":
            del row["mean"]
        elif corruption == "nonfinite":
            row["mean"] = float("inf")
        elif corruption == "boolean":
            row["mean"] = True
        elif corruption == "fractional_hour":
            row["start"] += 1
        elif corruption == "duplicate":
            native[RATE_ID].append(dict(row))
        elif corruption == "before_bound":
            row["start"] -= 3600
        elif corruption == "unsupported":
            row["sum"] = 1.0
        elif corruption == "unexpected_id":
            native["beestat:other"] = []
        return native

    with (
        patch.object(
            hourly_recorder, "statistics_during_period", side_effect=corrupted
        ),
        pytest.raises(HourlyRecorderError, match=error),
    ):
        await adapter.async_snapshot_range(RATE_ID, START, START + 2 * HOUR)


async def test_snapshot_bound_rejects_overflow_without_truncation(hass):
    adapter = HourlyRecorder(hass)
    adapter.submit(_rate_metadata(), (HourlyStatisticRow(START, mean=25),))
    await adapter.async_barrier()
    native = {
        RATE_ID: [
            {
                "start": (START + index * HOUR).timestamp(),
                "mean": 25,
                "min": None,
                "max": None,
                "last_reset": None,
            }
            for index in range(MONTH_HOURS + 1)
        ]
    }
    with (
        patch.object(hourly_recorder, "statistics_during_period", return_value=native),
        pytest.raises(HourlyRecorderError, match="recorder_snapshot_too_large"),
    ):
        await adapter.async_snapshot_range(RATE_ID, START, START + MONTH_HOURS * HOUR)


async def test_metadata_change_during_projection_blocks_complete_snapshot(hass):
    adapter = HourlyRecorder(hass)
    adapter.submit(_rate_metadata(), (HourlyStatisticRow(START, mean=25),))
    await adapter.async_barrier()
    original = hourly_recorder.get_metadata
    reads = 0

    def changed(*args, **kwargs):
        nonlocal reads
        native = original(*args, **kwargs)
        reads += 1
        if reads == 2:
            metadata_id, metadata = native[RATE_ID]
            native[RATE_ID] = metadata_id, {**metadata, "unit_of_measurement": "s"}
        return native

    with (
        patch.object(hourly_recorder, "get_metadata", side_effect=changed),
        pytest.raises(HourlyRecorderError, match="metadata_changed_during_snapshot"),
    ):
        await adapter.async_snapshot_range(RATE_ID, START, START + HOUR)


@pytest.mark.parametrize(
    "row",
    [
        HourlyStatisticRow(START + timedelta(minutes=1), mean=25),
        HourlyStatisticRow(START, mean=float("nan")),
        HourlyStatisticRow(START, state=1),
    ],
)
async def test_invalid_submission_has_no_native_effect(hass, row):
    adapter = HourlyRecorder(hass)
    with pytest.raises(HourlyRecorderError):
        adapter.submit(_rate_metadata(), (row,))
    assert await known_beestat_ids(hass, adapter) == set()


async def test_native_read_failure_propagates_without_empty_success(hass):
    adapter = HourlyRecorder(hass)
    with (
        patch.object(
            hourly_recorder,
            "statistics_during_period",
            side_effect=RuntimeError("Synthetic read failure"),
        ),
        pytest.raises(RuntimeError, match="Synthetic read failure"),
    ):
        await adapter.async_snapshot_range(RATE_ID, START, START + HOUR)
