"""Shared entity helpers for Beestat Statistics."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, overload

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import helper_integration
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .config_model import ConfiguredSensor, ConfiguredThermostat
from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .coordinator import BeestatRuntimeData, BeestatRuntimeDataCoordinator
    from .runtime import BeestatStatisticsConfigEntry

SERVICE_IDENTIFIER = (DOMAIN, "service")
SERVICE_NAME = "Beestat Statistics"
CONFIGURATION_URL = "https://app.beestat.io/"


def async_add_new_entities(
    entry: BeestatStatisticsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    build_entities: Callable[[BeestatRuntimeDataCoordinator], Iterable[Entity]],
) -> None:
    """Add current entities and subscribe for entities discovered later."""

    coordinator = entry.runtime_data.coordinator
    known_unique_ids: set[str] = set()

    def add_new_entities() -> None:
        entities: list[Entity] = []
        for entity in build_entities(coordinator):
            unique_id = entity.unique_id
            if unique_id is not None and unique_id in known_unique_ids:
                continue
            entities.append(entity)
        if not entities:
            return
        known_unique_ids.update(
            entity.unique_id for entity in entities if entity.unique_id is not None
        )
        async_add_entities(entities)

    add_new_entities()
    entry.async_on_unload(coordinator.async_add_listener(add_new_entities))


def async_register_service_device(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Register the Beestat service device before child devices reference it."""

    registry = dr.async_get(hass)
    registry.async_get_or_create_from_info(
        config_entry_id=entry.entry_id,
        device_info=service_device_info(),
    )


def is_beestat_only_device(device_entry: object, entry_id: str) -> bool:
    """Return whether a device can be safely managed as Beestat-owned."""

    # The registry can return child devices on newer Core versions. Beestat
    # creates ordinary fallback devices; children lack connection metadata and
    # must not be admitted through their deprecated DeviceEntry compatibility shim.
    if not isinstance(device_entry, dr.DeviceEntry):
        return False

    # A stored device has exactly one owner, config_entry_id. A synthesized
    # pre-migration composite reuses its former primary owner's config_entry_id
    # while merging every split owner, so it never proves exclusive ownership.
    return (
        device_entry.config_entry_id == entry_id
        and not device_entry.is_composite_device
        and bool(device_entry.identifiers)
        and all(identifier[0] == DOMAIN for identifier in device_entry.identifiers)
        and not device_entry.connections
    )


def async_remove_cross_integration_device_ownership(
    hass: HomeAssistant,
    entry_id: str,
    device_ids: Iterable[str | None],
) -> None:
    """Remove legacy helper ownership of mapped source devices."""

    mapped_device_ids = {device_id for device_id in device_ids if device_id is not None}
    for device_id in mapped_device_ids:
        helper_integration.async_remove_helper_devices(
            hass,
            helper_config_entry_id=entry_id,
            source_device_id=device_id,
        )


def service_device_info() -> DeviceInfo:
    """Return the Beestat service device info."""

    return DeviceInfo(
        identifiers={SERVICE_IDENTIFIER},
        name=SERVICE_NAME,
        manufacturer="Beestat",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=CONFIGURATION_URL,
    )


def link_entity_to_device(
    entity: Entity,
    hass: HomeAssistant,
    device_id: str | None,
) -> None:
    """Link an enrichment entity to an existing device without co-owning it."""

    if device_id is None:
        return
    device_entry = dr.async_get(hass).async_get(device_id)
    if device_entry is not None:
        entity.device_entry = device_entry


def thermostat_device_info(thermostat: ConfiguredThermostat) -> DeviceInfo | None:
    """Return device info for a thermostat enrichment entity."""

    if thermostat.device_id is not None:
        return None
    return DeviceInfo(
        identifiers={(DOMAIN, f"thermostat_{thermostat.thermostat_id}")},
        name=thermostat.name,
        manufacturer="Ecobee",
        model="Thermostat via Beestat",
        configuration_url=CONFIGURATION_URL,
    )


def room_sensor_device_info(sensor: ConfiguredSensor) -> DeviceInfo | None:
    """Return device info for a room-sensor enrichment entity."""

    if sensor.device_id is not None:
        return None
    return DeviceInfo(
        identifiers={(DOMAIN, f"sensor_{sensor.sensor_id}")},
        name=sensor.name,
        manufacturer="Ecobee",
        model="Room sensor via Beestat",
        configuration_url=CONFIGURATION_URL,
    )


_MAPPING_SUMMARY_KEYS = (
    "thermostat_count",
    "mapped_thermostat_count",
    "unmapped_thermostat_count",
    "local_thermostat_count",
    "room_sensor_count",
    "mapped_room_sensor_count",
    "unmapped_room_sensor_count",
    "local_room_sensor_count",
)


@overload
def mapping_summary(data: BeestatRuntimeData) -> dict[str, int]: ...


@overload
def mapping_summary(data: None) -> dict[str, None]: ...


def mapping_summary(data: BeestatRuntimeData | None) -> dict[str, Any]:
    """Return the shared entity-state counts for HomeKit device mappings.

    Every count is None until runtime data is ready.
    """

    if data is None:
        return dict.fromkeys(_MAPPING_SUMMARY_KEYS)
    thermostat_count = len(data.config.thermostats)
    mapped_thermostat_count = sum(
        1 for thermostat in data.config.thermostats if thermostat.device_id is not None
    )
    room_sensor_count = len(data.config.sensors)
    mapped_room_sensor_count = sum(
        1 for sensor in data.config.sensors if sensor.device_id is not None
    )
    return dict(
        zip(
            _MAPPING_SUMMARY_KEYS,
            (
                thermostat_count,
                mapped_thermostat_count,
                thermostat_count - mapped_thermostat_count,
                data.config.local_thermostat_count,
                room_sensor_count,
                mapped_room_sensor_count,
                room_sensor_count - mapped_room_sensor_count,
                data.config.local_room_sensor_count,
            ),
            strict=True,
        )
    )
