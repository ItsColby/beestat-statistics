"""Exact-Core tests for Beestat entity state and action boundaries."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import attr
import pytest
from homeassistant.const import (
    CONF_API_KEY,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import frame
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.typing import UNDEFINED
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed_exact,
)

from custom_components.beestat_statistics import async_remove_config_entry_device
from custom_components.beestat_statistics import binary_sensor as binary_sensor_platform
from custom_components.beestat_statistics import button as button_platform
from custom_components.beestat_statistics import date as date_platform
from custom_components.beestat_statistics import sensor as sensor_platform
from custom_components.beestat_statistics.api import (
    BeestatApiError,
    BeestatAuthError,
    BeestatClient,
)
from custom_components.beestat_statistics.binary_sensor import (
    BeestatFilterDueProblemBinarySensor,
    BeestatFilterDueSoonProblemBinarySensor,
)
from custom_components.beestat_statistics.button import (
    BUTTON_DESCRIPTIONS,
    BeestatButton,
    BeestatFilterChangedButton,
)
from custom_components.beestat_statistics.const import API_BASE, CONF_API_BASE, DOMAIN
from custom_components.beestat_statistics.coordinator import (
    BeestatRuntimeDataCoordinator,
    RoomTemperatureSpread,
)
from custom_components.beestat_statistics.date import BeestatFilterChangedDate
from custom_components.beestat_statistics.entity import (
    async_register_service_device,
    is_beestat_only_device,
)
from custom_components.beestat_statistics.migrations import (
    _is_current_resource_fallback,
)
from custom_components.beestat_statistics.runtime import BeestatStatisticsRuntime
from custom_components.beestat_statistics.sensor import (
    BeestatSensor,
    _thermostat_sensor_descriptions,
)
from custom_components.beestat_statistics.tracking import (
    _async_track_room_temperature_sources,
)

_LOGGER = logging.getLogger(__name__)


@pytest.mark.parametrize(
    ("case", "expected_owned", "expected_fallback"),
    [
        ("owned", True, True),
        ("different_resource", True, False),
        ("foreign_owner", False, False),
        ("mixed_identifiers", False, False),
        ("external_connection", False, False),
        ("missing_device", False, False),
    ],
)
async def test_fallback_ownership_uses_native_device_metadata(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    case: str,
    expected_owned: bool,
    expected_fallback: bool,
) -> None:
    """The actual fallback consumer retains exclusive identity and connection guards."""

    entry = MockConfigEntry(domain=DOMAIN)
    foreign_entry = MockConfigEntry(domain="homekit_controller")
    entry.add_to_hass(hass)
    foreign_entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    identifiers = {(DOMAIN, "thermostat_1")}
    if case == "mixed_identifiers":
        identifiers.add(("homekit_controller", "foreign-device"))
    device = devices.async_get_or_create(
        config_entry_id=(
            foreign_entry.entry_id if case == "foreign_owner" else entry.entry_id
        ),
        identifiers=identifiers,
        connections=(
            {("mac", "00:11:22:33:44:55")} if case == "external_connection" else set()
        ),
    )
    device_id = "missing-device" if case == "missing_device" else device.id
    assert (
        is_beestat_only_device(devices.async_get(device_id), entry.entry_id)
        is expected_owned
    )
    resource_id = "2" if case == "different_resource" else "1"
    assert (
        _is_current_resource_fallback(
            devices, device_id, entry.entry_id, ("thermostat", resource_id)
        )
        is expected_fallback
    )
    assert devices.async_get(device.id) is device
    assert "config_entries" not in caplog.text


async def test_service_device_is_registered_once_in_the_real_registry(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The service device registers idempotently without dict-style DeviceInfo use."""

    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)

    # Core reports each deprecated call site once per process; start clean so an
    # earlier test cannot hide the report.
    with patch.object(frame, "_REPORTED_INTEGRATIONS", set()):
        async_register_service_device(hass, entry)
        async_register_service_device(hass, entry)

    assert "DeviceInfo" not in caplog.text
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [
        (
            device.identifiers,
            device.name,
            device.manufacturer,
            device.entry_type,
            device.configuration_url,
        )
        for device in devices
    ] == [
        (
            {(DOMAIN, "service")},
            "Beestat Statistics",
            "Beestat",
            dr.DeviceEntryType.SERVICE,
            "https://app.beestat.io/",
        )
    ]


async def test_native_child_device_is_not_an_ordinary_beestat_fallback(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Core's child return type is rejected without using its connection shim."""

    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    parent = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "service")},
    )
    child = devices.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "thermostat_1")},
        parent_device_id=parent.id,
    )
    assert not is_beestat_only_device(child, entry.entry_id)
    assert not _is_current_resource_fallback(
        devices, child.id, entry.entry_id, ("thermostat", "1")
    )
    assert "ChildDeviceEntry.connections" not in caplog.text
    assert devices.async_get(parent.id) is parent
    assert devices.async_get(child.id) is child


async def test_native_shared_composite_is_not_owned_fallback_or_removable(
    hass: HomeAssistant, coordinator: BeestatRuntimeDataCoordinator
) -> None:
    """A composite's primary entry does not own every split behind its old ID."""

    entry = coordinator.beestat_config_entry
    entry.runtime_data = Mock(coordinator=coordinator)
    foreign_entry = MockConfigEntry(domain="homekit_controller")
    foreign_entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    identifiers = {(DOMAIN, "thermostat_99")}
    owned = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers=identifiers
    )
    foreign = devices.async_get_or_create(
        config_entry_id=foreign_entry.entry_id, identifiers=identifiers
    )
    composite_id = "former-shared-fallback-device"
    # Mirror Core's migration-split fixture. Core itself must synthesize the
    # composite returned by async_get; do not fake its ownership properties.
    registry_items = getattr(devices, "_devices", None)
    if registry_items is None:
        registry_items = devices.devices
    for device in (owned, foreign):
        registry_items[device.id] = attr.evolve(
            device,
            composite_device_id=composite_id,
            composite_primary_config_entry=entry.entry_id,
        )
    composite = devices.async_get(composite_id)
    assert isinstance(composite, dr.DeviceEntry)
    assert composite.config_entry_id == entry.entry_id
    assert composite.is_composite_device
    assert composite.id == composite_id
    assert composite.identifiers == identifiers
    assert composite.connections == set()
    owned_after = devices.async_get(owned.id)
    foreign_after = devices.async_get(foreign.id)

    assert is_beestat_only_device(owned_after, entry.entry_id)
    assert not is_beestat_only_device(foreign_after, entry.entry_id)
    assert not is_beestat_only_device(composite, entry.entry_id)
    assert not _is_current_resource_fallback(
        devices, composite_id, entry.entry_id, ("thermostat", "99")
    )
    assert not await async_remove_config_entry_device(hass, entry, composite)
    assert devices.async_get(owned.id) is owned_after
    assert devices.async_get(foreign.id) is foreign_after


@pytest.fixture
async def coordinator(
    hass: HomeAssistant, freezer: Any
) -> AsyncIterator[BeestatRuntimeDataCoordinator]:
    """Keep source and projection clocks coherent and always cancel owned timers."""

    now = datetime(2026, 7, 5, 12, tzinfo=UTC)
    freezer.move_to(now)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "test-key", CONF_API_BASE: API_BASE},
    )
    entry.add_to_hass(hass)
    coordinator = BeestatRuntimeDataCoordinator(
        hass, entry, Mock(spec=BeestatClient), local_tz=ZoneInfo("UTC")
    )
    coordinator.data = coordinator._build_runtime_data(
        [],
        [{"id": 1, "name": "Zone A"}],
        [],
        now,
        now,
        True,
        None,
        None,
        evaluated_at=now,
        fetched_at=now,
    )
    try:
        yield coordinator
    finally:
        await entry._async_process_on_unload(hass)


@asynccontextmanager
async def _entity_platform(
    coordinator: BeestatRuntimeDataCoordinator, domain: str
) -> AsyncIterator[EntityPlatform]:
    """Register entities under their real config-entry owner and always remove them."""

    platform = EntityPlatform(
        hass=coordinator.hass,
        logger=_LOGGER,
        domain=domain,
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = coordinator.beestat_config_entry
    try:
        yield platform
    finally:
        await platform.async_reset()


async def test_spread_recovers_and_changes_native_unit_with_its_value(
    hass: HomeAssistant,
    coordinator: BeestatRuntimeDataCoordinator,
) -> None:
    """A late projection and later unit changes must retain valid numeric state."""

    thermostat = coordinator.data.config.thermostats[0]
    description = next(
        description
        for description in _thermostat_sensor_descriptions(thermostat=thermostat)
        if description.translation_key == "current_profile_room_temperature_spread"
    )
    # Registered disabled by default; exercise the state a user enables.
    description = replace(description, entity_registry_enabled_default=True)
    entity = BeestatSensor(coordinator, description, None)
    entity.entity_id = "sensor.profile_spread"
    assert entity.native_unit_of_measurement is None
    assert not entity.available
    async with _entity_platform(coordinator, "sensor") as platform:
        await platform.async_add_entities([entity])
        assert hass.states.get(entity.entity_id).state == STATE_UNAVAILABLE

        for unit, value in (("°C", 2.0), ("°F", 3.6)):
            projection = RoomTemperatureSpread(
                value=value,
                unit=unit,
                participating_sensor_count=2,
                valid_sensor_count=2,
                participating_sensor_names=("Bedroom", "Office"),
                unavailable_sensor_names=(),
                hottest_sensor_name="Office",
                coldest_sensor_name="Bedroom",
            )
            coordinator.async_set_updated_data(
                replace(coordinator.data, room_temperature_spreads={1: projection})
            )
            await hass.async_block_till_done()
            state = hass.states.get(entity.entity_id)
            assert entity.native_unit_of_measurement == unit
            assert entity.native_value == value
            assert entity.available
            # HA may retain the display unit while converting the new native unit.
            assert state.attributes["unit_of_measurement"] in {"°C", "°F"}
            expected = 2.0 if state.attributes["unit_of_measurement"] == "°C" else 3.6
            assert float(state.state) == pytest.approx(expected)


async def test_filter_notice_remains_independent_of_due_uncertainty(
    hass: HomeAssistant,
    coordinator: BeestatRuntimeDataCoordinator,
) -> None:
    """Missing exposure preserves unknown due while the calendar notice is usable."""

    now = coordinator.data.projected_at
    entry = coordinator.beestat_config_entry

    def rebuild(*, maximum_days: int, notice_days: int):
        hass.config_entries.async_update_entry(
            entry,
            options={
                "thermostats": [
                    {
                        "id": 1,
                        "filter_changed_date": (
                            now.date() - timedelta(days=83)
                        ).isoformat(),
                        "filter_max_age_days": maximum_days,
                        "filter_notice_days": notice_days,
                    }
                ]
            },
        )
        return coordinator._build_runtime_data(
            [],
            [{"id": 1, "name": "Zone A"}],
            [],
            now,
            now,
            True,
            None,
            None,
            evaluated_at=now,
            fetched_at=now,
        )

    coordinator.async_set_updated_data(rebuild(maximum_days=90, notice_days=7))
    thermostat = coordinator.data.config.thermostats[0]
    due = BeestatFilterDueProblemBinarySensor(coordinator, thermostat)
    notice = BeestatFilterDueSoonProblemBinarySensor(coordinator, thermostat)
    due.entity_id = "binary_sensor.filter_due"
    notice.entity_id = "binary_sensor.filter_notice"
    due._attr_entity_registry_enabled_default = True
    notice._attr_entity_registry_enabled_default = True
    async with _entity_platform(coordinator, "binary_sensor") as platform:
        await platform.async_add_entities([due, notice])
        assert hass.states.get(due.entity_id).state == STATE_UNKNOWN
        assert hass.states.get(notice.entity_id).state == STATE_ON

        coordinator.async_set_updated_data(rebuild(maximum_days=90, notice_days=0))
        await hass.async_block_till_done()
        assert hass.states.get(due.entity_id).state == STATE_UNKNOWN
        assert hass.states.get(notice.entity_id).state == STATE_OFF

        coordinator.async_set_updated_data(rebuild(maximum_days=83, notice_days=0))
        await hass.async_block_till_done()
        assert hass.states.get(due.entity_id).state == STATE_ON
        assert hass.states.get(notice.entity_id).state == STATE_ON

        good_data = coordinator.data
        coordinator.async_set_update_error(UpdateFailed("Synthetic source failure"))
        await hass.async_block_till_done()
        assert hass.states.get(due.entity_id).state == STATE_UNAVAILABLE
        assert hass.states.get(notice.entity_id).state == STATE_UNAVAILABLE

        coordinator.async_set_updated_data(
            replace(good_data, config=replace(good_data.config, thermostats=()))
        )
        await hass.async_block_till_done()
        assert hass.states.get(due.entity_id).state == STATE_UNAVAILABLE
        assert hass.states.get(notice.entity_id).state == STATE_UNAVAILABLE


async def test_temperature_listener_updates_filter_uncertainty_without_revision_churn(
    hass: HomeAssistant,
    coordinator: BeestatRuntimeDataCoordinator,
    freezer: Any,
) -> None:
    """An unrelated mapped-temperature report must not look like new filter evidence."""

    now = coordinator.data.projected_at
    changed = datetime(2026, 7, 4, tzinfo=UTC)
    source_end = datetime(2026, 7, 4, 23, 55, tzinfo=UTC)
    entry = coordinator.beestat_config_entry
    hass.states.async_set("sensor.zone_temperature", 20, {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    options = {
        "thermostats": [
            {
                "id": 1,
                "temperature_entity_id": "sensor.zone_temperature",
                "filter_changed_at": changed.isoformat(),
                "filter_changed_date": changed.date().isoformat(),
            }
        ]
    }
    hass.config_entries.async_update_entry(entry, options=options)
    coordinator._filter_day_cache[1] = (
        (changed, "UTC"),
        tuple(
            {
                "timestamp": (changed + timedelta(minutes=5 * index)).isoformat(),
                "fan": 0,
            }
            for index in range(288)
        ),
    )
    coordinator.data = coordinator._build_runtime_data(
        [],
        [{"id": 1, "name": "Zone A", "data_end": source_end.isoformat()}],
        [],
        now,
        now,
        True,
        None,
        None,
        evaluated_at=now,
        fetched_at=now,
    )
    entry.runtime_data = BeestatStatisticsRuntime(
        coordinator._client, coordinator, Mock()
    )
    _async_track_room_temperature_sources(hass, entry)
    thermostat = coordinator.data.config.thermostats[0]
    description = next(
        description
        for description in _thermostat_sensor_descriptions(thermostat=thermostat)
        if description.translation_key == "filter_due_date"
    )
    entity = BeestatSensor(coordinator, description, None)
    entity.entity_id = "sensor.filter_due_date"
    async with _entity_platform(coordinator, "sensor") as platform:
        await platform.async_add_entities([entity])
        before = hass.states.get(entity.entity_id)
        assert before.attributes["runtime_unknown_interval_minutes"] == 720
        assert before.attributes["runtime_threshold_reached"] is False

        for seconds in (15, 30, 60):
            freezer.move_to(now + timedelta(seconds=seconds))
            hass.states.async_set(
                "sensor.zone_temperature", 20 + seconds, {"unit_of_measurement": "°C"}
            )
            await hass.async_block_till_done()
            after = hass.states.get(entity.entity_id)
            assert coordinator.data.projected_at == now + timedelta(seconds=seconds)
            assert after.state == before.state
            assert (
                after.attributes["forecast_revision"]
                == before.attributes["forecast_revision"]
            )
            assert after.attributes["runtime_unknown_interval_minutes"] == (
                720 + seconds / 60
            )
            assert after.attributes["changed_at"] == changed.isoformat()
            assert after.attributes["runtime_source_data_end"] == source_end.isoformat()

        assert entry.options == options
        assert coordinator.data.fetched_at == now
        assert not coordinator._client.mock_calls


async def test_spread_context_tracks_cloud_membership_not_local_projection_time(
    hass: HomeAssistant,
    coordinator: BeestatRuntimeDataCoordinator,
    freezer: Any,
) -> None:
    """Temperature, coverage and schedule changes preserve cloud provenance."""

    names = ("Bedroom", "Office", "Hall")
    sensor_rows = [
        {"id": index, "thermostat_id": 1, "identifier": f"rs:{index}", "name": name}
        for index, name in enumerate(names, 10)
    ]
    hass.config_entries.async_update_entry(
        coordinator.beestat_config_entry,
        options={
            "sensors": [
                {"id": row["id"], "temperature_entity_id": f"sensor.{name.lower()}"}
                for row, name in zip(sensor_rows, names, strict=True)
            ]
        },
    )
    for name, value in zip(names, (20, 22, 24), strict=True):
        hass.states.async_set(
            f"sensor.{name.lower()}", value, {"unit_of_measurement": "°C"}
        )
    profiles = [
        {
            "climateRef": ref,
            "name": ref.title(),
            "sensors": [{"id": f"rs:{index}:1"} for index in members],
        }
        for ref, members in (("home", (10, 11, 12)), ("sleep", (10, 12)))
    ]
    schedule = [["home"] * 26 + ["sleep"] * 22 for _ in range(7)]

    def publish_profile(ref: str | None, synced_at: datetime) -> None:
        coordinator.async_set_updated_data(
            coordinator._build_runtime_data(
                [],
                [
                    {
                        "id": 1,
                        "name": "Zone A",
                        "timezone": "UTC",
                        "program": {
                            "currentClimateRef": ref,
                            "climates": profiles,
                            "schedule": schedule,
                        },
                    }
                ],
                sensor_rows,
                synced_at,
                synced_at,
                True,
                None,
                None,
                evaluated_at=synced_at,
            )
        )

    synced_at = coordinator.data.metadata_sync_success_at
    assert synced_at is not None
    publish_profile("home", synced_at)
    thermostat = coordinator.data.config.thermostats[0]
    description = next(
        description
        for description in _thermostat_sensor_descriptions(thermostat=thermostat)
        if description.translation_key == "current_profile_room_temperature_spread"
    )
    description = replace(description, entity_registry_enabled_default=True)
    entity = BeestatSensor(coordinator, description, None)
    entity.entity_id = "sensor.profile_spread"
    async with _entity_platform(coordinator, "sensor") as platform:
        await platform.async_add_entities([entity])
        state = hass.states.get(entity.entity_id)
        assert float(state.state) == 4
        assert state.attributes["profile_name"] == "Home"
        assert state.attributes["profile_ref"] == "home"
        assert state.attributes["configured_sensor_count"] == 3
        assert state.attributes["valid_sensor_count"] == 3

        freezer.move_to(synced_at + timedelta(minutes=10))
        hass.states.async_set("sensor.office", STATE_UNAVAILABLE)
        hass.states.async_set("sensor.hall", 25, {"unit_of_measurement": "°C"})
        coordinator.async_rebuild_runtime_from_cached_rows()
        await hass.async_block_till_done()
        state = hass.states.get(entity.entity_id)
        assert float(state.state) == 5
        assert state.attributes["configured_sensor_count"] == 3
        assert state.attributes["valid_sensor_count"] == 2
        assert state.attributes["unavailable_sensor_names"] == ["Office"]
        assert state.attributes["metadata_synced_at"] == synced_at.isoformat()

        boundary = synced_at + timedelta(hours=1)
        freezer.move_to(boundary)
        async_fire_time_changed_exact(hass, boundary)
        await hass.async_block_till_done()
        state = hass.states.get(entity.entity_id)
        assert coordinator.data.thermostat_metadata[1].scheduled_climate_ref == "sleep"
        assert state.attributes["profile_ref"] == "home"
        assert state.attributes["metadata_synced_at"] == synced_at.isoformat()
        assert not coordinator._client.mock_calls

        refreshed_at = synced_at + timedelta(hours=2)
        freezer.move_to(refreshed_at)
        publish_profile("sleep", refreshed_at)
        await hass.async_block_till_done()
        state = hass.states.get(entity.entity_id)
        assert float(state.state) == 5
        assert state.attributes["profile_name"] == "Sleep"
        assert state.attributes["profile_ref"] == "sleep"
        assert state.attributes["configured_sensor_count"] == 2
        assert state.attributes["valid_sensor_count"] == 2
        assert state.attributes["unavailable_sensor_names"] == []
        assert state.attributes["metadata_synced_at"] == refreshed_at.isoformat()

        for ref in ("unknown-profile", None):
            publish_profile(ref, refreshed_at)
            await hass.async_block_till_done()
            state = hass.states.get(entity.entity_id)
            assert state.state == STATE_UNAVAILABLE
            assert "profile_ref" not in state.attributes
            assert "profile_name" not in state.attributes
            assert "metadata_synced_at" not in state.attributes
            assert "configured_sensor_count" not in state.attributes


@pytest.mark.parametrize(
    ("error_type", "translation_key", "reauth"),
    [
        (BeestatAuthError, "beestat_auth_failed", True),
        (BeestatApiError, "beestat_request_failed", False),
        (RuntimeError, "beestat_request_failed", False),
    ],
)
async def test_filter_date_errors_are_sanitized_and_auth_starts_reauth(
    coordinator: BeestatRuntimeDataCoordinator,
    caplog: pytest.LogCaptureFixture,
    error_type: type[Exception],
    translation_key: str,
    reauth: bool,
) -> None:
    entity = BeestatFilterChangedDate(
        coordinator, coordinator.data.config.thermostats[0]
    )
    private_detail = "private-unexpected-response-detail"
    with (
        patch(
            "custom_components.beestat_statistics.date.async_set_filter_changed_date",
            new=AsyncMock(side_effect=error_type(private_detail)),
        ),
        patch.object(
            coordinator.beestat_config_entry, "async_start_reauth_if_available"
        ) as start_reauth,
        pytest.raises(HomeAssistantError) as raised,
    ):
        await entity.async_set_value(date(2026, 7, 1))

    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == translation_key
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    assert private_detail not in str(raised.value)
    assert private_detail not in caplog.text
    assert start_reauth.called is reauth


async def test_filter_button_tracks_source_removal_recovery_and_cloud_failure(
    hass: HomeAssistant,
    coordinator: BeestatRuntimeDataCoordinator,
) -> None:
    """The physical-change control updates with source scope and survives cloud loss."""

    initial_data = coordinator.data
    entity = BeestatFilterChangedButton(coordinator, initial_data.config.thermostats[0])
    entity.entity_id = "button.mark_filter_changed"
    async with _entity_platform(coordinator, "button") as platform:
        await platform.async_add_entities([entity])
        entry_id = coordinator.beestat_config_entry.entry_id
        assert entity.registry_entry.config_entry_id == entry_id
        assert entity.device_entry.config_entry_id == entry_id
        assert hass.states.get(entity.entity_id).state != STATE_UNAVAILABLE

        now = initial_data.projected_at
        removed_data = coordinator._build_runtime_data(
            [],
            [],
            [],
            now,
            now,
            True,
            None,
            None,
            evaluated_at=now,
            fetched_at=now,
        )
        assert not removed_data.config.thermostats
        assert not removed_data.thermostat_rows
        coordinator.async_set_updated_data(removed_data)
        await hass.async_block_till_done()
        assert not entity.available
        assert hass.states.get(entity.entity_id).state == STATE_UNAVAILABLE

        coordinator.async_set_updated_data(initial_data)
        coordinator.last_update_success = False
        coordinator.async_update_listeners()
        await hass.async_block_till_done()
        assert entity.available
        assert hass.states.get(entity.entity_id).state != STATE_UNAVAILABLE

    assert not coordinator._listeners


# action key -> (generic failure key, whether failures are recorded as import errors)
BUTTON_ERROR_MAPPING = {
    "refresh_runtime": ("beestat_request_failed", False),
    "import_statistics": ("statistics_import_failed", True),
}


def test_every_button_action_has_an_error_mapping_case() -> None:
    assert {d.key for d in BUTTON_DESCRIPTIONS} == set(BUTTON_ERROR_MAPPING)


@pytest.mark.parametrize("description", BUTTON_DESCRIPTIONS, ids=lambda d: d.key)
@pytest.mark.parametrize(
    ("error", "auth", "api"),
    [
        (RuntimeError("boom"), False, False),
        (BeestatApiError("boom"), False, True),
        (BeestatAuthError("boom"), True, True),
    ],
    ids=["unexpected", "api", "auth"],
)
async def test_button_press_maps_and_records_errors(
    description: Any, error: Exception, auth: bool, api: bool
) -> None:
    generic_key, records = BUTTON_ERROR_MAPPING[description.key]
    coordinator = Mock()
    coordinator.async_refresh_runtime = AsyncMock()
    importer = Mock()
    importer.async_import_statistics = AsyncMock()
    action = (
        coordinator.async_refresh_runtime
        if description.key == "refresh_runtime"
        else importer.async_import_statistics
    )
    action.side_effect = error

    with pytest.raises(HomeAssistantError) as raised:
        await BeestatButton(coordinator, importer, description).async_press()

    expected_key = (
        "beestat_auth_failed"
        if auth
        else "beestat_request_failed"
        if api
        else generic_key
    )
    assert raised.value.translation_key == expected_key
    action.assert_awaited_once()
    if records:
        coordinator.async_record_import_error.assert_called_once_with(error)
    else:
        coordinator.async_record_import_error.assert_not_called()
    reauth = coordinator.beestat_config_entry.async_start_reauth_if_available
    if auth:
        reauth.assert_called_once_with(coordinator.hass)
    else:
        reauth.assert_not_called()


def _entities_by_platform(
    coordinator: BeestatRuntimeDataCoordinator,
) -> dict[str, list[Any]]:
    """Build every entity each platform creates for a thermostat with a sensor."""

    now = coordinator.data.metadata_sync_success_at
    coordinator.async_set_updated_data(
        coordinator._build_runtime_data(
            [],
            [{"id": 1, "name": "Zone A", "timezone": "UTC"}],
            [{"id": 10, "thermostat_id": 1, "identifier": "rs:10", "name": "Hall"}],
            now,
            now,
            True,
            None,
            None,
            evaluated_at=now,
        )
    )
    return {
        "binary_sensor": binary_sensor_platform._build_entities(coordinator),
        "button": button_platform._build_entities(coordinator, Mock()),
        "date": date_platform._build_entities(coordinator),
        "sensor": sensor_platform._build_entities(coordinator),
    }


def _resolved_names(
    entities_by_platform: dict[str, list[Any]], translations: dict[str, str]
) -> dict[tuple[str, str], Any]:
    """Resolve names with Home Assistant's own rule, as platform setup would."""

    names: dict[tuple[str, str], Any] = {}
    for domain, entities in entities_by_platform.items():
        for entity in entities:
            entity.platform_data = SimpleNamespace(platform_name=DOMAIN, domain=domain)
            names[(domain, entity.unique_id)] = entity._name_internal(
                None, translations
            )
    return names


async def test_entity_names_resolve_from_translations_only(
    coordinator: BeestatRuntimeDataCoordinator,
) -> None:
    """Every entity is named by en.json, never by a second code-side copy."""

    strings = json.loads(
        (
            Path(__file__).parents[1]
            / "custom_components/beestat_statistics/translations/en.json"
        ).read_text(encoding="utf-8")
    )
    translations = {
        f"component.{DOMAIN}.entity.{domain}.{key}.name": value["name"]
        for domain, keys in strings["entity"].items()
        for key, value in keys.items()
    }
    entities = _entities_by_platform(coordinator)
    names = _resolved_names(entities, translations)

    assert sum(len(items) for items in entities.values()) > 60
    for domain, items in entities.items():
        for entity in items:
            label = f"{domain}/{entity.unique_id}"
            assert entity.has_entity_name, label
            assert entity.translation_key, label
            assert not hasattr(entity, "_attr_name"), label
            description = getattr(entity, "entity_description", None)
            if description is not None:
                assert description.name is UNDEFINED, label
            assert (
                names[(domain, entity.unique_id)]
                == (strings["entity"][domain][entity.translation_key]["name"])
            ), label


# These unique IDs are persisted in the entity registry. Renaming one orphans the
# entity and its history, so a change here must be a deliberate migration.
_PERSISTED_ENTITY_IDS = [
    ("binary_sensor", "homekit_mapping_incomplete"),
    ("binary_sensor", "sensor_10_sensor_in_use"),
    ("binary_sensor", "statistics_import_partial"),
    ("binary_sensor", "thermostat_1_active_alert"),
    ("binary_sensor", "thermostat_1_auto_away_enabled"),
    ("binary_sensor", "thermostat_1_cloud_data_stale"),
    ("binary_sensor", "thermostat_1_cold_temperature_alert_enabled"),
    ("binary_sensor", "thermostat_1_equipment_alert"),
    ("binary_sensor", "thermostat_1_filter_due"),
    ("binary_sensor", "thermostat_1_filter_due_soon"),
    ("binary_sensor", "thermostat_1_follow_me_enabled"),
    ("binary_sensor", "thermostat_1_hot_temperature_alert_enabled"),
    ("binary_sensor", "thermostat_1_microphone_enabled"),
    ("binary_sensor", "thermostat_1_precooling_enabled"),
    ("binary_sensor", "thermostat_1_preheating_enabled"),
    ("binary_sensor", "thermostat_1_runtime_summary_stale"),
    ("binary_sensor", "thermostat_1_service_reminder_enabled"),
    ("binary_sensor", "thermostat_1_smart_circulation_enabled"),
    ("binary_sensor", "thermostat_1_wifi_offline_alert_enabled"),
    ("button", "import_statistics"),
    ("button", "refresh_runtime"),
    ("button", "thermostat_1_mark_filter_changed"),
    ("date", "thermostat_1_filter_changed_date"),
    ("sensor", "metadata_sync_last_success"),
    ("sensor", "runtime_summary_row_count"),
    ("sensor", "runtime_sync_last_success"),
    ("sensor", "statistics_imported_rows"),
    ("sensor", "statistics_imported_series"),
    ("sensor", "statistics_last_import_success"),
    ("sensor", "statistics_skipped_windows"),
    ("sensor", "statistics_source_rows"),
    ("sensor", "status"),
    ("sensor", "thermostat_1_active_alert_category"),
    ("sensor", "thermostat_1_active_alert_count"),
    ("sensor", "thermostat_1_active_sensor_count"),
    ("sensor", "thermostat_1_cloud_data_end"),
    ("sensor", "thermostat_1_cloud_data_lag_minutes"),
    ("sensor", "thermostat_1_cold_temperature_alert"),
    ("sensor", "thermostat_1_compressor_minimum_off_time"),
    ("sensor", "thermostat_1_compressor_minimum_outdoor_temperature"),
    ("sensor", "thermostat_1_cooling_differential"),
    ("sensor", "thermostat_1_cooling_dissipation_time"),
    ("sensor", "thermostat_1_current_comfort_profile"),
    ("sensor", "thermostat_1_current_profile_room_temperature_spread"),
    ("sensor", "thermostat_1_filter_days_remaining"),
    ("sensor", "thermostat_1_filter_due_date"),
    ("sensor", "thermostat_1_filter_max_age_due_date"),
    ("sensor", "thermostat_1_filter_recent_runtime_hours_per_day"),
    ("sensor", "thermostat_1_filter_remaining_runtime_hours"),
    ("sensor", "thermostat_1_filter_runtime_due_date"),
    ("sensor", "thermostat_1_filter_runtime_hours"),
    ("sensor", "thermostat_1_heat_cool_minimum_delta"),
    ("sensor", "thermostat_1_heating_differential"),
    ("sensor", "thermostat_1_heating_dissipation_time"),
    ("sensor", "thermostat_1_high_humidity_alert"),
    ("sensor", "thermostat_1_hold_action"),
    ("sensor", "thermostat_1_hot_temperature_alert"),
    ("sensor", "thermostat_1_last_service_date"),
    ("sensor", "thermostat_1_low_humidity_alert"),
    ("sensor", "thermostat_1_next_scheduled_comfort_profile_time"),
    ("sensor", "thermostat_1_playback_volume"),
    ("sensor", "thermostat_1_runtime_summary_lag_days"),
    ("sensor", "thermostat_1_runtime_summary_latest_date"),
    ("sensor", "thermostat_1_scheduled_comfort_profile"),
    ("sensor", "thermostat_1_service_reminder_date"),
    ("sensor", "thermostat_1_service_reminder_interval"),
    ("sensor", "thermostat_1_temperature_correction"),
]


async def test_registered_unique_ids_are_the_persisted_set(
    coordinator: BeestatRuntimeDataCoordinator,
) -> None:
    entities = _entities_by_platform(coordinator)

    assert (
        sorted(
            (domain, entity.unique_id)
            for domain, items in entities.items()
            for entity in items
        )
        == _PERSISTED_ENTITY_IDS
    )


async def test_every_built_entity_has_a_name_and_an_icon_entry(
    coordinator: BeestatRuntimeDataCoordinator,
) -> None:
    component = Path(__file__).parents[1] / "custom_components/beestat_statistics"
    strings = json.loads((component / "translations/en.json").read_text("utf-8"))
    icons = json.loads((component / "icons.json").read_text("utf-8"))
    entities = _entities_by_platform(coordinator)

    for domain, items in entities.items():
        for entity in items:
            label = f"{domain}/{entity.unique_id}"
            assert entity.translation_key in icons["entity"][domain], label
    # The fixture builds every entity class, disabled-by-default settings included.
    for domain, keys in strings["entity"].items():
        assert keys.keys() == {e.translation_key for e in entities[domain]}, domain


async def test_state_attributes_are_excluded_from_the_recorder(
    coordinator: BeestatRuntimeDataCoordinator,
) -> None:
    entities = _entities_by_platform(coordinator)

    for domain in ("binary_sensor", "date", "sensor"):
        with_attributes = 0
        for entity in entities[domain]:
            attributes = entity.extra_state_attributes or {}
            with_attributes += bool(attributes)
            assert attributes.keys() <= entity._unrecorded_attributes, (
                f"{domain}/{entity.unique_id}"
            )
        assert with_attributes, f"no {domain} entity exposes attributes"
