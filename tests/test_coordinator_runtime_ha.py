"""Exact-Core tests for coordinator acquisition and unload ownership."""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock, call, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.beestat_statistics.api import BeestatClient
from custom_components.beestat_statistics.binary_sensor import (
    BeestatEquipmentAlertProblemBinarySensor,
)
from custom_components.beestat_statistics.config_model import (
    BeestatConfig,
    ConfiguredThermostat,
)
from custom_components.beestat_statistics.const import API_BASE, CONF_API_BASE, DOMAIN
from custom_components.beestat_statistics.coordinator import (
    BeestatRuntimeDataCoordinator,
)
from custom_components.beestat_statistics.tracking import (
    _async_track_room_temperature_sources,
)


def _coordinator(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "test-key", CONF_API_BASE: API_BASE},
    )
    entry.add_to_hass(hass)
    client = Mock(spec=BeestatClient)
    client.async_read_id = AsyncMock(return_value=[])
    coordinator = BeestatRuntimeDataCoordinator(
        hass,
        entry,
        client,
        local_tz=ZoneInfo("America/New_York"),
    )
    return entry, coordinator, client


async def test_entry_unload_cancels_running_and_queued_runtime_refreshes(
    hass: HomeAssistant,
) -> None:
    """Old-account refreshes cannot publish or restart after native unload."""

    entry, coordinator, _client = _coordinator(hass)
    started = asyncio.Event()
    calls = 0

    async def fetch(**_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Cancelled acquisition must not resume")

    create_task = entry.async_create_background_task
    created: list[Any] = []

    def track_task(*args: Any, **kwargs: Any) -> Any:
        created.append(create_task(*args, **kwargs))
        return created[-1]

    with (
        patch.object(coordinator, "_async_fetch_runtime_data_locked", new=fetch),
        patch.object(entry, "async_create_background_task", side_effect=track_task),
    ):
        active = asyncio.create_task(coordinator.async_refresh_runtime())
        await started.wait()
        queued = asyncio.create_task(coordinator.async_refresh_runtime())
        await asyncio.sleep(0)
        await entry._async_process_on_unload(hass)
        outcomes = await asyncio.gather(active, queued, return_exceptions=True)

        assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
        assert calls == 1
        assert coordinator.data is None
        assert coordinator.last_error is None
        assert coordinator._cancel_filter_boundary_retry is None
        assert coordinator._cancel_projection_boundary is None
        assert not coordinator._refresh_lock.locked()
        with pytest.raises(asyncio.CancelledError):
            await coordinator.async_refresh_runtime()
        assert len(created) == 2


@pytest.mark.parametrize("first_is_periodic", [False, True])
async def test_manual_and_periodic_refresh_share_acquisition_lock(
    hass: HomeAssistant,
    first_is_periodic: bool,
) -> None:
    """A manual refresh and the framework's periodic one never overlap."""

    entry, coordinator, _client = _coordinator(hass)
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[int] = []
    published: list[int] = []
    created: list[Any] = []
    create_task = entry.async_create_background_task

    def track_task(*args: Any, **kwargs: Any) -> Any:
        created.append(create_task(*args, **kwargs))
        return created[-1]

    async def fetch(**_kwargs: Any) -> int:
        sequence = len(calls) + 1
        calls.append(sequence)
        if sequence == 1:
            started.set()
            await release.wait()
        return sequence

    with (
        patch.object(coordinator, "_async_fetch_runtime_data_locked", new=fetch),
        patch.object(coordinator, "async_set_updated_data", new=published.append),
        patch.object(entry, "async_create_background_task", side_effect=track_task),
    ):
        first = asyncio.create_task(
            coordinator._async_update_data()
            if first_is_periodic
            else coordinator.async_refresh_runtime()
        )
        await started.wait()
        second = asyncio.create_task(
            coordinator.async_refresh_runtime(skip_sync=not first_is_periodic)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        calls_before_release = calls.copy()
        release.set()
        results = await asyncio.gather(first, second)

    assert calls_before_release == [1]
    assert results == [1, 2]
    if not first_is_periodic:
        assert published == [1, 2]
        assert len(created) == 2
    await entry._async_process_on_unload(hass)


async def test_entry_unload_cancels_alert_dismissal_before_next_alert(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """A pending alert command cannot continue against an unloaded account."""

    now = datetime(2026, 7, 1, 16, tzinfo=UTC)
    freezer.move_to(now)
    entry, coordinator, client = _coordinator(hass)
    coordinator.data = coordinator._build_runtime_data(
        [],
        [
            {
                "id": 1,
                "name": "Zone",
                "alerts": [
                    {"guid": "first", "text": "Replace filter"},
                    {"guid": "second", "text": "Replace filter"},
                ],
            }
        ],
        [],
        now,
        now,
        True,
        None,
        None,
    )
    started = asyncio.Event()

    async def dismiss(*_args):
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Cancelled dismissal must not resume")

    client.async_dismiss_alert = AsyncMock(side_effect=dismiss)
    request = asyncio.create_task(coordinator.async_dismiss_filter_alerts(1))
    await started.wait()
    await entry._async_process_on_unload(hass)
    with pytest.raises(asyncio.CancelledError):
        await request
    client.async_dismiss_alert.assert_awaited_once_with(1, "first")
    with pytest.raises(asyncio.CancelledError):
        await coordinator.async_dismiss_filter_alerts(1)


@pytest.mark.usefixtures("unload_entries")
async def test_filter_dismissal_preserves_unknown_alert_aliases(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """Only recognized filter reminders can reach the upstream writer."""

    now = datetime(2026, 7, 1, 16, tzinfo=UTC)
    freezer.move_to(now)
    _entry, coordinator, client = _coordinator(hass)
    client.async_dismiss_alert = AsyncMock()

    for unknown_code, unknown_fields, reminder_code_field in (
        (0, (("code", "source"), ("alertNumber", "notificationType")), "code"),
        (9999, (("alertNumber", "type"),), "alertNumber"),
    ):
        client.async_dismiss_alert.reset_mock()
        unknown_alerts = []
        expected_unknown_alerts = []
        for code_field, type_field in unknown_fields:
            fault_type = f"Filter sensor fault ({type_field})"
            unknown_alerts.append(
                {"guid": type_field, code_field: unknown_code, type_field: fault_type}
            )
            expected_unknown_alerts.append((unknown_code, fault_type))
        coordinator.data = coordinator._build_runtime_data(
            [],
            [
                {
                    "id": 1,
                    "name": "Zone",
                    "alerts": [
                        *unknown_alerts,
                        {
                            "guid": "known",
                            reminder_code_field: 3137,
                            "notificationType": "Reminder",
                        },
                        {"guid": "legacy", "type": "Replace filter"},
                    ],
                }
            ],
            [],
            now,
            now,
            True,
            None,
            None,
        )

        equipment = BeestatEquipmentAlertProblemBinarySensor(
            coordinator, coordinator.data.config.thermostats[0]
        )
        alerts = coordinator.data.thermostat_metadata[1].active_alerts
        assert [(alert["code"], alert["type"]) for alert in alerts] == [
            *expected_unknown_alerts,
            (3137, "Reminder"),
            (None, "Replace filter"),
        ]
        assert await coordinator.async_dismiss_filter_alerts(1) == 2, unknown_code
        assert client.async_dismiss_alert.await_args_list == [
            call(1, "known"),
            call(1, "legacy"),
        ]
        assert equipment.is_on is True, unknown_code


async def test_framework_refresh_starts_cached_projection_scheduler(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """Framework refreshes schedule projections without a manual import first."""

    freezer.move_to(datetime(2026, 7, 1, 16, tzinfo=UTC))
    entry, coordinator, _client = _coordinator(hass)

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.data is not None
    assert coordinator._cancel_projection_boundary is not None

    coordinator._async_cancel_projection_boundary()
    coordinator.last_update_success = False
    coordinator._async_refresh_finished()
    assert coordinator._cancel_projection_boundary is None

    coordinator.last_update_success = True
    await entry._async_process_on_unload(hass)
    assert coordinator._cancel_projection_boundary is None
    coordinator._async_refresh_finished()
    assert coordinator._cancel_projection_boundary is None


async def test_summary_refresh_retries_when_timezone_changes_local_day(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """A timezone change that moves the local day re-reads the summary window."""

    evaluated_at = datetime(2026, 7, 1, 1, 0, tzinfo=UTC)
    freezer.move_to(evaluated_at)
    entry, coordinator, client = _coordinator(hass)
    summary_calls: list[tuple[str, str]] = []
    built: list[tuple[date | None, ZoneInfo, datetime]] = []

    async def read_summary(start: str, end: str) -> list[Any]:
        summary_calls.append((start, end))
        if len(summary_calls) == 1:
            coordinator._local_tz = ZoneInfo("Europe/London")
            coordinator._timezone_revision += 1
        return []

    async def reconcile(_config: Any, *_args: Any) -> None:
        coordinator._local_tz = ZoneInfo("Asia/Tokyo")
        coordinator._timezone_revision += 1

    def build_runtime_data(*args: Any, temporal_context: Any, **_kwargs: Any) -> Any:
        built.append(
            (args[7], temporal_context.local_tz, temporal_context.evaluated_at)
        )
        return types.SimpleNamespace(summary_window_end=args[7])

    client.async_read_runtime_thermostat_summary = read_summary
    with (
        patch.object(
            coordinator, "_async_reconcile_pending_filter_boundaries", new=reconcile
        ),
        patch.object(
            coordinator, "_summary_window_start", side_effect=lambda _c, _r, day: day
        ),
        patch.object(coordinator, "_build_runtime_data", new=build_runtime_data),
    ):
        result = await coordinator._async_fetch_runtime_data(
            skip_sync=True, summary_window=True
        )

    assert summary_calls == [("2026-06-30", "2026-06-30"), ("2026-07-01", "2026-07-01")]
    assert result.summary_window_end == date(2026, 7, 1)
    assert built == [(date(2026, 7, 1), ZoneInfo("Asia/Tokyo"), evaluated_at)]
    await entry._async_process_on_unload(hass)


async def test_filter_boundary_scheduler_skips_expired_pending_click(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    """Only a recent unreconciled filter click earns fast boundary retries."""

    now = datetime(2026, 7, 1, 16, tzinfo=UTC)
    freezer.move_to(now)
    entry, coordinator, _client = _coordinator(hass)

    def config_changed_at(changed_at: datetime) -> BeestatConfig:
        hass.config_entries.async_update_entry(
            entry,
            options={
                "thermostats": [{"id": 1, "filter_changed_at": changed_at.isoformat()}]
            },
        )
        return BeestatConfig(
            thermostats=(
                ConfiguredThermostat(
                    thermostat_id=1,
                    slug="zone_a",
                    name="Zone A",
                    filter_changed_at=changed_at,
                ),
            ),
            sensors=(),
        )

    coordinator.data = types.SimpleNamespace(
        config=config_changed_at(now - timedelta(hours=7))
    )
    coordinator.async_schedule_filter_boundary_reconcile()
    assert coordinator._cancel_filter_boundary_retry is None

    coordinator.async_schedule_filter_boundary_reconcile(
        config_changed_at(now - timedelta(hours=1))
    )
    assert coordinator._cancel_filter_boundary_retry is not None
    await entry._async_process_on_unload(hass)
    assert coordinator._cancel_filter_boundary_retry is None


@pytest.mark.usefixtures("unload_entries")
@pytest.mark.parametrize(
    ("invalid_value", "invalid_class", "invalid_unit"),
    [
        ("22", "temperature_delta", "°C"),
        ("-274.15", "temperature", "°C"),
    ],
    ids=["attribute_only_invalid_class", "invalid_numeric_state"],
)
async def test_room_spread_invalid_observation_and_recovery_without_io(
    hass: HomeAssistant,
    freezer: Any,
    invalid_value: str,
    invalid_class: str,
    invalid_unit: str,
) -> None:
    """Live quantity changes affect coverage without dropping the selected source."""

    now = datetime(2026, 7, 1, 16, tzinfo=UTC)
    freezer.move_to(now)
    entry, coordinator, client = _coordinator(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            "sensors": [
                {"id": 10, "temperature_entity_id": "sensor.room_a_temperature"},
                {"id": 11, "temperature_entity_id": "sensor.room_b_temperature"},
            ]
        },
    )
    attributes = {"device_class": "temperature", "unit_of_measurement": "°C"}
    hass.states.async_set("sensor.room_a_temperature", "21", attributes)
    hass.states.async_set("sensor.room_b_temperature", "22", attributes)
    await hass.async_block_till_done()
    coordinator.data = coordinator._build_runtime_data(
        [],
        [
            {
                "id": 1,
                "name": "Zone",
                "program": {
                    "currentClimateRef": "home",
                    "climates": [
                        {
                            "climateRef": "home",
                            "sensors": [
                                {"id": "rs:10:1", "name": "Room A"},
                                {"id": "rs:11:1", "name": "Room B"},
                            ],
                        }
                    ],
                },
            }
        ],
        [
            {
                "id": sensor_id,
                "thermostat_id": 1,
                "name": name,
                "identifier": f"rs:{sensor_id}",
                "type": "ecobee3_remote_sensor",
            }
            for sensor_id, name in ((10, "Room A"), (11, "Room B"))
        ],
        now,
        now,
        True,
        None,
        None,
    )
    initial = coordinator.data
    spread = initial.room_temperature_spreads[1]
    assert spread.value == 1.0
    assert spread.unit == "°C"
    assert spread.participating_sensor_count == spread.valid_sensor_count == 2
    assert spread.unavailable_sensor_names == ()
    entry.runtime_data = types.SimpleNamespace(coordinator=coordinator)
    _async_track_room_temperature_sources(hass, entry)

    # Class cases keep the numeric state unchanged, exercising attribute-only events.
    hass.states.async_set(
        "sensor.room_b_temperature",
        invalid_value,
        {"device_class": invalid_class, "unit_of_measurement": invalid_unit},
    )
    await hass.async_block_till_done()
    invalid = coordinator.data.room_temperature_spreads[1]
    assert invalid.value is None
    assert invalid.participating_sensor_count == 2
    assert invalid.valid_sensor_count == 1
    assert invalid.participating_sensor_names == ("Room A", "Room B")
    assert invalid.unavailable_sensor_names == ("Room B",)
    assert coordinator.data.config == initial.config
    assert coordinator.data.sensor_metadata == initial.sensor_metadata

    hass.states.async_set("sensor.room_b_temperature", "22", attributes)
    await hass.async_block_till_done()
    assert coordinator.data.room_temperature_spreads[1] == spread
    for unit_attributes, value in (
        ({"unit_of_measurement": "K"}, "295.15"),
        ({"device_class": "temperature", "unit_of_measurement": "°F"}, "71.6"),
    ):
        hass.states.async_set("sensor.room_b_temperature", value, unit_attributes)
        await hass.async_block_till_done()
        assert coordinator.data.room_temperature_spreads[1] == spread
    assert coordinator.data.config == initial.config
    assert coordinator.data.fetched_at == initial.fetched_at
    assert client.mock_calls == []
