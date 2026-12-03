"""Routine provider acquisition against real native history ownership and storage."""

from __future__ import annotations

import asyncio
import json
import threading
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.beestat_statistics import (
    hourly_history_runtime,
    hourly_history_writer,
)
from custom_components.beestat_statistics.api import (
    BeestatRawReadError,
    BeestatReadAttempt,
)
from custom_components.beestat_statistics.config_model import ConfiguredSensor
from custom_components.beestat_statistics.hourly_history_root import sealed
from custom_components.beestat_statistics.hourly_history_runtime import (
    async_refresh_history,
)
from custom_components.beestat_statistics.hourly_import import HourlyImportManager
from custom_components.beestat_statistics.hourly_import_core import HourlyImportError
from tests.hourly_history_support import (
    END,
    NOW,
    QUANTITY,
    START,
    _adopted,
    _content,
    _finish,
    _logical_hour,
    _objects,
    _provider,
    _response,
)
from tests.real_time_wait import wait_for_event, wait_within


async def _refresh(runtime, *, days=1):
    async with runtime.importer._lock:
        return await async_refresh_history(
            runtime.importer,
            runtime.importer._history_context(),
            lookback_days=days,
        )


@pytest.mark.usefixtures("unload_entries")
@pytest.mark.parametrize("provider_rows", ["identical", "shorter", "empty"])
async def test_unchanged_or_shorter_capture_preserves_claims_without_source_objects(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path, provider_rows
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    rows = json.loads(_content())
    if provider_rows == "shorter":
        rows = rows[:5]
    elif provider_rows == "empty":
        rows = []
    read = _provider(runtime, monkeypatch, rows=rows)
    before = await runtime.store.async_load()
    objects = _objects(runtime)
    writes = runtime.write.call_count
    result = await _refresh(runtime)
    assert result == {"status": "unchanged", "changed_rows": 0}
    assert await runtime.store.async_load() == before
    assert _objects(runtime) == objects
    assert runtime.write.call_count == writes
    assert (await _logical_hour(runtime))["value"] == 0.25
    read.assert_awaited_once()
    assert read.await_args.args == (
        1,
        (END - timedelta(days=1)).isoformat(),
        NOW.replace(microsecond=0).isoformat(),
    )
    assert read.await_args.kwargs["raw_response"] is True
    runtime.client.async_read_runtime_sensor.assert_not_called()
    runtime.coordinator.async_refresh_runtime.assert_not_called()


@pytest.mark.usefixtures("unload_entries")
async def test_capture_resolves_the_thermostat_row_like_the_coordinator(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    # Identity admits any decimal spelling of the configured id.
    for row in runtime.coordinator.data.thermostat_rows:
        row["id"] = "01"
    _provider(runtime, monkeypatch, rows=json.loads(_content()))
    assert await _refresh(runtime) == {"status": "unchanged", "changed_rows": 0}


@pytest.mark.usefixtures("unload_entries")
async def test_capture_names_a_missing_parent_row(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    _provider(runtime, monkeypatch, rows=json.loads(_content()))
    # Identity validation already proved the row, so only the parent lookup
    # inside capture is made to miss it.
    monkeypatch.setattr(hourly_history_runtime, "row_resource_id", lambda *_a: None)
    with pytest.raises(ValueError, match="history_routine_source_horizon_unavailable"):
        await _refresh(runtime)


@pytest.mark.usefixtures("unload_entries")
async def test_correction_seals_only_delta_and_keeps_current_hour_provisional(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    rows = json.loads(_content())
    rows[0]["fan"] = 150
    rows.append({"thermostat_id": 1, "timestamp": END.isoformat(), "fan": 75})

    async def later_response(*_args, **_kwargs):
        freezer.move_to(NOW + timedelta(seconds=2))
        return _response(rows)

    _provider(runtime, monkeypatch, side_effect=later_response)
    before = await runtime.store.async_load()
    originals = _objects(runtime)
    accepted = await _refresh(runtime)
    assert accepted["status"] == "accepted", accepted
    current = await runtime.store.async_load()
    operation = json.loads(
        await runtime.store.async_read_object(
            "operation", current["operation"]["object"]
        )
    )
    assert operation["request"]["end"] == (END + timedelta(hours=1)).isoformat()
    assert operation["request"]["evaluated_at"] == NOW.isoformat()
    new_source_paths = set(_objects(runtime)) - set(originals)
    sources = [path for path in new_source_paths if path.startswith("source/")]
    assert len(sources) == 1
    delta = json.loads(
        await runtime.store.async_read_object("source", Path(sources[0]).name)
    )
    assert delta["format"] == "integration_delta_v1"
    assert delta["rows"] == [rows[0], rows[-1]]
    assert delta["acquisition"]["original_bytes_retained"] is False
    assert (
        delta["acquisition"]["evaluated_at"] == (NOW + timedelta(seconds=2)).isoformat()
    )
    assert delta["baseline_source_revision"] == before["history"]["source_revision"]
    await _finish(runtime)
    bucket = await _logical_hour(runtime)
    assert bucket["reason"] == "ready"
    assert bucket["value"] == pytest.approx((150 + 11 * 75) / 3600)
    provisional = await runtime.importer.async_get_hourly_history(
        {
            "config_entry_id": runtime.entry.entry_id,
            "contract_version": 3,
            "quantity_ids": [QUANTITY],
            "start": END.isoformat(),
            "end": (END + timedelta(hours=1)).isoformat(),
        }
    )
    assert provisional["series"][0]["buckets"][0]["reason"] == "provisional"
    assert provisional["series"][0]["buckets"][0]["value"] is None
    assert runtime.write.call_count == 2


@pytest.mark.usefixtures("unload_entries")
async def test_acquisition_crossing_hour_keeps_full_policy_window_and_fixed_evaluation(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    first_completed_at = NOW + timedelta(seconds=1)
    completed_at = END + timedelta(hours=1, seconds=1)
    rows = json.loads(_content())
    rows[0]["fan"] = 150
    calls = 0

    async def crossed_hour(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        freezer.move_to(first_completed_at if calls == 1 else completed_at)
        return _response([] if calls == 1 else rows)

    read = _provider(runtime, monkeypatch, side_effect=crossed_hour)
    exports = []
    native_read = hourly_history_runtime.async_read_raw_points

    async def retain_original_export(*args, **kwargs):
        response = await native_read(*args, **kwargs)
        exports.append(deepcopy(response))
        return response

    monkeypatch.setattr(
        hourly_history_runtime, "async_read_raw_points", retain_original_export
    )
    originals = _objects(runtime)
    accepted = await _refresh(runtime, days=45)
    assert accepted["status"] == "accepted", accepted
    current = await runtime.store.async_load()
    operation = json.loads(
        await runtime.store.async_read_object(
            "operation", current["operation"]["object"]
        )
    )
    assert operation["request"]["start"] == (END - timedelta(days=45)).isoformat()
    assert operation["request"]["end"] == (END + timedelta(hours=1)).isoformat()
    assert operation["request"]["evaluated_at"] == NOW.isoformat()
    assert read.await_count == 2
    assert read.await_args_list[0].args[1] == (END - timedelta(days=45)).isoformat()
    assert read.await_args_list[0].args[2] == read.await_args_list[1].args[1]
    assert read.await_args_list[-1].args[2] == NOW.isoformat()
    sources = [
        path
        for path in set(_objects(runtime)) - set(originals)
        if path.startswith("source/")
    ]
    assert len(sources) == 1
    delta = json.loads(
        await runtime.store.async_read_object("source", Path(sources[0]).name)
    )
    assert delta["acquisition"]["evaluated_at"] == completed_at.isoformat()
    assert delta["acquisition"]["bounds"]["end"] == NOW.isoformat()
    original_chunks = delta["acquisition"]["original_chunks"]
    assert len(original_chunks) == 2
    assert {chunk["manifest"]["acquired_at"] for chunk in original_chunks} == {
        completed_at.isoformat()
    }
    assert [chunk["manifest"]["chunk_index"] for chunk in original_chunks] == [0, 1]
    assert {chunk["manifest"]["chunk_count"] for chunk in original_chunks} == {2}
    assert [export["started_at"] for export in exports] == [
        NOW.isoformat(),
        first_completed_at.isoformat(),
    ]
    assert [export["finished_at"] for export in exports] == [
        first_completed_at.isoformat(),
        completed_at.isoformat(),
    ]
    for chunk, export in zip(original_chunks, exports, strict=True):
        content = json.dumps(
            export, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        assert (
            chunk["sha256"]
            == chunk["manifest"]["original_sha256"]
            == (sha256(content).hexdigest())
        )
        assert (
            chunk["byte_count"]
            == chunk["manifest"]["original_byte_count"]
            == len(content)
        )
        assert chunk["row_count"] == export["row_count"]
        assert chunk["manifest"]["start"] == export["request"]["start"]
        assert chunk["manifest"]["end"] == export["request"]["end"]
    await _finish(runtime)
    assert (await _logical_hour(runtime))["value"] == pytest.approx(
        (150 + 11 * 75) / 3600
    )


@pytest.mark.usefixtures("unload_entries")
async def test_retained_complete_points_close_without_staging_unchanged_source(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    freezer.move_to(END + timedelta(minutes=59))
    data = runtime.coordinator.data
    runtime.coordinator.data = replace(
        data,
        thermostat_rows=tuple(
            {**row, "data_end": (END + timedelta(minutes=55)).isoformat()}
            for row in data.thermostat_rows
        ),
    )
    rows = [
        {
            "thermostat_id": 1,
            "timestamp": (END + timedelta(minutes=5 * i)).isoformat(),
            "fan": 75,
        }
        for i in range(12)
    ]
    read = _provider(runtime, monkeypatch, rows=rows)
    accepted = await _refresh(runtime)
    assert accepted["status"] == "accepted", accepted
    await _finish(runtime)
    assert (await _logical_hour(runtime, start=END, end=END + timedelta(hours=1)))[
        "reason"
    ] == "provisional"
    sources = {
        path: checksum
        for path, checksum in _objects(runtime).items()
        if path.startswith("source/")
    }
    writes = runtime.write.call_count
    freezer.move_to(END + timedelta(hours=1, minutes=1))
    accepted = await _refresh(runtime)
    assert accepted["status"] == "accepted", accepted
    await _finish(runtime)
    assert {
        path: checksum
        for path, checksum in _objects(runtime).items()
        if path.startswith("source/")
    } == sources
    closed = await _logical_hour(runtime, start=END, end=END + timedelta(hours=1))
    assert closed["reason"] == "ready"
    assert closed["value"] == 0.25
    assert runtime.write.call_count > writes
    assert read.await_count == 2


@pytest.mark.usefixtures("unload_entries")
async def test_overlapping_provider_windows_resolve_final_rows_before_delta_staging(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    # A 31-day refresh has an inclusive 30-day boundary at the adopted first row.
    # The later chunk restores that row, so the earlier correction has no effect.
    later = NOW + timedelta(hours=23)
    freezer.move_to(later)
    rows = json.loads(_content())
    intermediate = {**rows[0], "fan": 150}
    read = _provider(
        runtime,
        monkeypatch,
        side_effect=[_response([intermediate]), _response(rows)],
    )
    before = await runtime.store.async_load()
    objects = _objects(runtime)
    result = await _refresh(runtime, days=31)
    assert result == {"status": "unchanged", "changed_rows": 0}
    assert await runtime.store.async_load() == before
    assert _objects(runtime) == objects
    assert read.await_count == 2
    first, second = read.await_args_list
    assert first.args[2] == second.args[1] == START.isoformat()
    assert second.args[2] == later.isoformat()
    assert (await _logical_hour(runtime))["value"] == 0.25
    runtime.write.assert_called_once()
    runtime.client.async_read_runtime_sensor.assert_not_called()


@pytest.mark.usefixtures("unload_entries")
async def test_adopted_detailed_quantity_refreshes_after_recent_activity_disappears(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(
        hass, hass_admin_user, freezer, monkeypatch, tmp_path, detailed=True
    )
    quantity = "thermostat:1:humidifier_runtime_hours"
    assert runtime.importer.hourly.history_quantity_ids() == (quantity,)
    runtime.coordinator.data = replace(runtime.coordinator.data, summary_rows=())
    read = _provider(
        runtime,
        monkeypatch,
        rows=[
            {**row, "accessory_type": "off", "accessory": 0}
            for row in json.loads(_content())
        ],
    )
    context = runtime.importer._history_context()
    descriptor = next(
        item for item in context["descriptors"] if item["quantity_id"] == quantity
    )
    assert descriptor["admission"] == "eligible"
    accepted = await _refresh(runtime)
    assert accepted["status"] == "accepted", accepted
    await _finish(runtime)
    closed = await _logical_hour(runtime, quantity=quantity)
    assert closed["reason"] == "ready"
    assert closed["value"] == 0.0
    read.assert_awaited_once()
    runtime.client.async_read_runtime_sensor.assert_not_called()


@pytest.mark.usefixtures("unload_entries")
async def test_provider_failure_preserves_committed_source_and_native_claims(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    read = _provider(
        runtime,
        monkeypatch,
        side_effect=BeestatRawReadError(
            "Bounded fixture acquisition failed",
            (BeestatReadAttempt(1, 503, 0, "transport_failed"),),
        ),
    )
    before = await runtime.store.async_load()
    objects = _objects(runtime)
    writes = runtime.write.call_count
    with pytest.raises(ValueError, match="history_routine_acquisition_unavailable"):
        await _refresh(runtime)
    assert await runtime.store.async_load() == before
    assert _objects(runtime) == objects
    assert runtime.write.call_count == writes
    assert (await _logical_hour(runtime))["value"] == 0.25
    read.assert_awaited_once()
    async with runtime.importer._lock:
        reason = await runtime.importer._async_refresh_hourly_history(
            lookback_days=1, rebuilding=False
        )
    assert reason == "history_refresh_unverified"
    assert await runtime.store.async_load() == before
    assert runtime.write.call_count == writes
    assert read.await_count == 2


@pytest.mark.usefixtures("unload_entries")
async def test_pending_accepted_operation_blocks_capture_without_recovery_or_replay(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(
        hass, hass_admin_user, freezer, monkeypatch, tmp_path, finish=False
    )
    read = _provider(runtime, monkeypatch)
    before = await runtime.store.async_load()
    objects = _objects(runtime)
    with pytest.raises(HourlyImportError, match="history_source_baseline_uncommitted"):
        await _refresh(runtime)
    assert await runtime.store.async_load() == before
    assert _objects(runtime) == objects
    read.assert_not_called()
    runtime.write.assert_not_called()
    assert runtime.importer.hourly.has_pending_history


@pytest.mark.usefixtures("unload_entries")
async def test_importer_wrapper_resumes_pending_intent_but_rebuild_requires_plan(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(
        hass, hass_admin_user, freezer, monkeypatch, tmp_path, finish=False
    )
    read = _provider(runtime, monkeypatch)
    accepted = await runtime.store.async_load()
    async with runtime.importer._lock:
        reason = await runtime.importer._async_refresh_hourly_history(
            lookback_days=1, rebuilding=False
        )
    assert reason == "history_operation_pending"
    await runtime.importer._history_worker
    completed = await runtime.store.async_load()
    assert completed["operation"]["status"] == "completed"
    assert completed["operation"]["plan_digest"] == accepted["operation"]["plan_digest"]
    async with runtime.importer._lock:
        reason = await runtime.importer._async_refresh_hourly_history(
            lookback_days=1, rebuilding=True
        )
    assert reason == "history_rebuild_requires_plan"
    assert await runtime.store.async_load() == completed
    runtime.write.assert_called_once()
    read.assert_not_called()


@pytest.mark.usefixtures("unload_entries")
async def test_thermostat_rebuild_skips_other_adopted_source(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    data = runtime.coordinator.data
    target = replace(
        data.config.thermostats[0], thermostat_id=2, slug="zone_b", name="Zone B"
    )
    runtime.coordinator.data = replace(
        data,
        config=replace(data.config, thermostats=(*data.config.thermostats, target)),
        thermostat_rows=(*data.thermostat_rows, {"id": 2, "name": "Zone B"}),
    )
    runtime.coordinator.async_refresh_runtime = AsyncMock(
        return_value=runtime.coordinator.data
    )
    monkeypatch.setattr(
        runtime.importer, "_async_import_legacy", AsyncMock(return_value=None)
    )
    read = _provider(runtime, monkeypatch)
    await hass.services.async_call(
        "beestat_statistics",
        "rebuild_statistics",
        {"thermostat_id": 2, "skip_sync": True},
        blocking=True,
    )
    read.assert_not_awaited()


@pytest.mark.usefixtures("unload_entries")
async def test_importer_wrapper_finishes_the_routine_correction_it_accepts(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    rows = json.loads(_content())
    rows[0]["fan"] = 150
    _provider(runtime, monkeypatch, rows=rows)
    async with runtime.importer._lock:
        reason = await runtime.importer._async_refresh_hourly_history(
            lookback_days=1, rebuilding=False
        )
    assert reason is None
    assert runtime.importer._history_worker is None
    assert runtime.importer.hourly.history_status()["status"] == "completed"
    assert not runtime.importer.hourly.has_pending_history
    assert (await _logical_hour(runtime))["value"] == pytest.approx(
        (150 + 11 * 75) / 3600
    )


@pytest.mark.usefixtures("unload_entries")
async def test_failed_routine_advance_holds_the_operation_without_aborting_import(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    rows = json.loads(_content())
    rows[0]["fan"] = 150
    read = _provider(runtime, monkeypatch, rows=rows)
    monkeypatch.setattr(
        hourly_history_writer.HistoryWriter,
        "_advance",
        AsyncMock(side_effect=OSError("fixture write failure")),
    )
    for _attempt in range(2):
        async with runtime.importer._lock:
            reason = await runtime.importer._async_refresh_hourly_history(
                lookback_days=1, rebuilding=False
            )
        assert reason == "history_operation_blocked"
        assert runtime.importer.hourly.history_status()["status"] == "blocked"
        assert not runtime.importer.hourly.has_pending_history
    # The held operation is reported, not reacquired or retried.
    read.assert_awaited_once()


@pytest.mark.usefixtures("unload_entries")
async def test_durable_baseline_change_during_capture_cannot_accept_stale_delta(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    before = await runtime.store.async_load()
    changed = deepcopy(before)
    changed["revision"] += 1
    changed["history"]["source_revision"] = sha256(b"new-baseline-fixture").hexdigest()
    changed = sealed(changed)
    rows = json.loads(_content())
    rows[0]["fan"] = 150

    async def concurrent_native_change(*_args, **_kwargs):
        # Simulate an independently changed, valid native owner while network I/O
        # is suspended. No second fake importer or alternate journal is involved.
        await runtime.store.async_save(changed)
        return _response(rows)

    _provider(runtime, monkeypatch, side_effect=concurrent_native_change)
    writes = runtime.write.call_count
    with pytest.raises((HourlyImportError, ValueError), match="baseline"):
        await _refresh(runtime)
    assert await runtime.store.async_load() == changed
    assert runtime.write.call_count == writes
    assert changed["operation"] == before["operation"]
    assert changed["pending"] is None


@pytest.mark.parametrize("interruption", ["configuration", "unload", "cancel"])
async def test_detached_serialization_cannot_publish_after_context_or_task_ends(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path, interruption
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    rows = json.loads(_content())
    rows[0]["fan"] = 150
    _provider(runtime, monkeypatch, rows=rows)
    before = await runtime.store.async_load()
    objects = _objects(runtime)
    writes = runtime.write.call_count
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started, finished = asyncio.Event(), asyncio.Event()
    proceed = threading.Event()
    original = hourly_history_runtime._serialize_capture
    worker_threads = []

    def paused_capture(response):
        worker_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(started.set)
        try:
            wait_for_event(proceed, 5)
            return original(response)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(hourly_history_runtime, "_serialize_capture", paused_capture)
    task = asyncio.create_task(_refresh(runtime))
    try:
        await wait_within(started.wait(), 2)
        assert worker_threads != [loop_thread]
        if interruption == "configuration":
            data = runtime.coordinator.data
            runtime.coordinator.data = replace(
                data, config=replace(data.config, thermostats=())
            )
        elif interruption == "unload":
            await runtime.entry._async_process_on_unload(hass)
        else:
            task.cancel()
        proceed.set()
        if interruption == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ValueError, match="history_context_changed"):
                await task
    finally:
        proceed.set()
        await wait_within(finished.wait(), 2)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert await runtime.store.async_load() == before
    assert _objects(runtime) == objects
    assert runtime.write.call_count == writes
    if interruption != "unload":
        await runtime.entry._async_process_on_unload(hass)


@pytest.mark.usefixtures("unload_entries")
async def test_cold_adoption_keeps_unmapped_unselected_sensor_on_daily_writer(
    hass, hass_admin_user, freezer, monkeypatch, tmp_path
):
    runtime = await _adopted(hass, hass_admin_user, freezer, monkeypatch, tmp_path)
    data = runtime.coordinator.data
    runtime.coordinator.data = replace(
        data,
        config=replace(
            data.config,
            sensors=(
                *data.config.sensors,
                ConfiguredSensor(
                    11, "unmapped", "Unmapped", None, None, True, False, False, False
                ),
            ),
        ),
        sensor_rows=(*data.sensor_rows, {"id": 11}),
    )
    runtime.importer.hourly = HourlyImportManager(
        hass, runtime.entry, store=runtime.store, recorder=runtime.recorder
    )
    runtime.client.async_read_runtime_thermostat = AsyncMock(
        side_effect=lambda *_args, raw_response=False, **_kwargs: (
            _response(json.loads(_content()))
            if raw_response
            else json.loads(_content())
        )
    )
    runtime.coordinator.async_refresh_runtime = AsyncMock(
        side_effect=lambda **_: runtime.coordinator.data
    )
    runtime.client.async_read_runtime_sensor = AsyncMock(
        return_value=[
            {"sensor_id": 11, "timestamp": START.isoformat(), "temperature": 72},
        ]
    )
    monkeypatch.setattr(
        runtime.importer,
        "_async_existing_detailed_statistic_ids",
        AsyncMock(return_value=frozenset()),
    )
    writes = Mock()
    monkeypatch.setattr(
        "custom_components.beestat_statistics.importer.async_add_external_statistics",
        writes,
    )
    result = await runtime.importer.async_import_statistics(
        skip_sync=True, force_full_summary=True
    )
    assert result.hourly_blocked_reason is None
    assert "beestat:unmapped_temperature" in {
        call.args[1]["statistic_id"] for call in writes.call_args_list
    }
    assert "beestat:zone_a_fan_runtime_hours" not in {
        call.args[1]["statistic_id"] for call in writes.call_args_list
    }
    context = runtime.importer._history_context()
    assert all(item["sensor_id"] != 11 for item in context["descriptors"])
    assert any(item["quantity_id"] == QUANTITY for item in context["descriptors"])
    configuration = runtime.importer.history_configuration()
    assert all(item["sensor_id"] != 11 for item in configuration["quantities"])
    assert (await _logical_hour(runtime))["value"] == 0.25
