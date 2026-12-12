"""Registry migrations and device reconciliation for Beestat Statistics."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_FILTER_CHANGED_DATE,
    CONF_SENSORS,
    CONF_THERMOSTATS,
    CONFIG_ENTRY_MINOR_VERSION,
    DOMAIN,
)
from .coordinator import BeestatRuntimeData
from .entity import is_beestat_only_device
from .runtime import BeestatStatisticsConfigEntry

_LOGGER = logging.getLogger(__name__)

_RETIRED_FILTER_FIELDS = {
    "filter_changed_at",
    "filter_change_event",
    "filter_changed_entity_id",
    "filter_change_day_runtime_baseline_seconds",
    "filter_change_boundary_reconciled_at",
    "filter_change_boundary_source_data_end",
}
_RETIRED_FILTER_ENTITY_IDS = {
    "sensor": re.compile(
        r"thermostat_[1-9][0-9]*_filter_(?:runtime_hours|recent_runtime_hours_per_day|"
        r"remaining_runtime_hours|runtime_due_date|max_age_due_date)"
    ),
    "binary_sensor": re.compile(r"thermostat_[1-9][0-9]*_filter_due(?:_soon)?"),
}


@callback
def async_migrate_filter_cycle(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move overrides to options and remove retired filter fields and entities."""

    data = dict(entry.data)
    options = dict(entry.options)
    for key in (CONF_THERMOSTATS, CONF_SENSORS):
        if key in data:
            options.setdefault(key, data.pop(key))

    thermostats = options.get(CONF_THERMOSTATS)
    if isinstance(thermostats, list):
        local_tz = ZoneInfo(str(hass.config.time_zone))
        options[CONF_THERMOSTATS] = [
            _migrate_filter_fields(row, local_tz) if isinstance(row, dict) else row
            for row in thermostats
        ]

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        pattern = _RETIRED_FILTER_ENTITY_IDS.get(entity.domain)
        if (
            entity.platform == DOMAIN
            and pattern
            and pattern.fullmatch(entity.unique_id)
        ):
            registry.async_remove(entity.entity_id)

    hass.config_entries.async_update_entry(
        entry, data=data, options=options, minor_version=CONFIG_ENTRY_MINOR_VERSION
    )


def _migrate_filter_fields(
    row: dict[str, object], local_tz: ZoneInfo
) -> dict[str, object]:
    """Keep the effective change date and drop the fields it replaces."""

    migrated = {
        field: value
        for field, value in row.items()
        if field not in _RETIRED_FILTER_FIELDS
    }
    timestamp = row.get("filter_changed_at")
    if isinstance(timestamp, str):
        try:
            changed_at = datetime.fromisoformat(timestamp)
            if changed_at.tzinfo is not None:
                migrated[CONF_FILTER_CHANGED_DATE] = (
                    changed_at.astimezone(local_tz).date().isoformat()
                )
        except ValueError, OverflowError:
            pass
    return migrated


def _current_beestat_device_identifiers(
    data: BeestatRuntimeData,
) -> set[tuple[str, str]]:
    """Return Beestat-owned fallback identifiers currently present in live data."""

    identifiers = {(DOMAIN, "service")}
    identifiers.update(
        (DOMAIN, f"thermostat_{thermostat.thermostat_id}")
        for thermostat in data.config.thermostats
        if thermostat.device_id is None
    )
    identifiers.update(
        (DOMAIN, f"sensor_{sensor.sensor_id}")
        for sensor in data.config.sensors
        if sensor.device_id is None
    )
    return identifiers


@callback
def _async_migrate_homekit_device_assignments(
    hass: HomeAssistant,
    entry: BeestatStatisticsConfigEntry,
    data: BeestatRuntimeData | None,
) -> None:
    """Move existing Beestat entities to mapped HomeKit devices."""

    if data is None:
        return

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    target_device_ids = _mapped_resource_device_ids(data)
    moved_count = 0
    for entity_entry in er.async_entries_for_config_entry(
        entity_registry,
        entry.entry_id,
    ):
        resource_type, _, resource_suffix = entity_entry.unique_id.partition("_")
        resource_id, suffix_separator, suffix = resource_suffix.partition("_")
        resource_key = (resource_type, resource_id)
        if not suffix_separator or not suffix or resource_key not in target_device_ids:
            continue
        target_device_id = target_device_ids[resource_key]
        if target_device_id is None and _is_current_resource_fallback(
            device_registry,
            entity_entry.device_id,
            entry.entry_id,
            resource_key,
        ):
            continue
        if entity_entry.device_id == target_device_id:
            continue
        entity_registry.async_update_entity(
            entity_entry.entity_id,
            device_id=target_device_id,
        )
        moved_count += 1

    current_fallback_identifiers = _current_beestat_device_identifiers(data)
    removed_count = 0
    for device_entry in dr.async_entries_for_config_entry(
        device_registry,
        entry.entry_id,
    ):
        if not is_beestat_only_device(device_entry, entry.entry_id):
            continue
        beestat_identifiers = set(device_entry.identifiers)
        if not beestat_identifiers.isdisjoint(current_fallback_identifiers):
            continue
        device_registry.async_remove_device(device_entry.id)
        removed_count += 1
    if moved_count or removed_count:
        _LOGGER.info(
            "Reconciled HomeKit/Ecobee device mapping: moved %s entity record(s), "
            "removed %s stale fallback device record(s)",
            moved_count,
            removed_count,
        )


def _mapped_resource_device_ids(
    data: BeestatRuntimeData,
) -> dict[tuple[str, str], str | None]:
    """Return target devices for every stable thermostat and sensor identity."""

    return {
        **{
            ("thermostat", str(thermostat.thermostat_id)): thermostat.device_id
            for thermostat in data.config.thermostats
        },
        **{
            ("sensor", str(sensor.sensor_id)): sensor.device_id
            for sensor in data.config.sensors
        },
    }


def _is_current_resource_fallback(
    registry: dr.DeviceRegistry,
    device_id: str | None,
    entry_id: str,
    resource_key: tuple[str, str],
) -> bool:
    """Preserve only the current resource's exclusively owned fallback device."""

    return (
        device_id is not None
        and (device := registry.async_get(device_id)) is not None
        and is_beestat_only_device(device, entry_id)
        and device.identifiers == {(DOMAIN, "_".join(resource_key))}
    )
