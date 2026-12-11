"""Registry migrations and device reconciliation for Beestat Statistics."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .const import CONF_HOURLY_HISTORY, CONF_HOURLY_HISTORY_ADOPTION, DOMAIN
from .coordinator import BeestatRuntimeData
from .entity import is_beestat_only_device
from .runtime import BeestatStatisticsConfigEntry

_LOGGER = logging.getLogger(__name__)

# Entry-data key the retired hourly journal used to bind its version.
_LEGACY_MARKER = "hourly_import_contract"


async def async_migrate_hourly_history(
    hass: HomeAssistant, entry: ConfigEntry, minor_version: int
) -> bool:
    """Carry adopted quantities of the retired hourly journal into entry options.

    The old journal and object folder are read-only inputs here and stay in
    place; no Recorder row changes. Return False, changing nothing, when the
    journal cannot be loaded now, so the next start retries.
    """

    data = dict(entry.data)
    options = dict(entry.options)
    if data.pop(_LEGACY_MARKER, None) is not None:
        try:
            saved = await Store[dict[str, Any]](
                hass,
                1,
                f"beestat_statistics.{entry.entry_id}.hourly_import",
                private=True,
                minor_version=1,
            ).async_load()
        except HomeAssistantError:
            _LOGGER.warning(
                "Hourly history journal of %s could not be loaded; "
                "migration will retry at the next start",
                entry.title,
            )
            return False
        try:
            selections = saved["history"]["selections"] if saved else {}
            adopted = {
                identifier: {
                    "timezone": selection["timezone"],
                    "adopted_at": selection["adopted_at"],
                    "statistic_id": selection["descriptor"]["statistic_id"],
                    "legacy_statistic_ids": list(
                        selection["descriptor"]["legacy_statistic_ids"]
                    ),
                }
                for identifier, selection in selections.items()
                if selection["descriptor"]["writer_status"] == "adopted"
            }
        except KeyError, TypeError:
            adopted = {}
        if adopted:
            options[CONF_HOURLY_HISTORY] = True
            options[CONF_HOURLY_HISTORY_ADOPTION] = adopted
        else:
            _LOGGER.warning(
                "Hourly history of %s was not carried over; its saved journal "
                "is missing, unreadable or has no adopted quantity. Enable "
                "hourly history in the options to restart it",
                entry.title,
            )
    hass.config_entries.async_update_entry(
        entry, data=data, options=options, minor_version=minor_version
    )
    return True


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
