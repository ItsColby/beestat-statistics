"""Tests for shared Beestat entity helpers."""

from __future__ import annotations

import types
import unittest
from dataclasses import dataclass, replace
from unittest.mock import patch

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import UNDEFINED

from custom_components.beestat_statistics import config_model, entity


@dataclass
class FakeEntity:
    unique_id: str | None


class FakeDeviceEntry(types.SimpleNamespace):
    """Admitted ordinary device entry, separate from child/unknown records."""

    def __init__(self, **fields):
        fields.setdefault("is_composite_device", False)
        super().__init__(**fields)


class FakeCoordinator:
    def __init__(self) -> None:
        self.entities = [FakeEntity("one"), FakeEntity("two")]
        self.listeners = []

    def async_add_listener(self, listener):
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)


def _device_field(info, key):
    """Read a DeviceInfo field whether Core exposes a TypedDict or a dataclass."""
    value = info.get(key) if isinstance(info, dict) else getattr(info, key, None)
    return None if value is UNDEFINED else value


class EntityHelpersTest(unittest.TestCase):
    """Validate shared Home Assistant entity helpers with lightweight stubs."""

    def setUp(self) -> None:
        self.config_model = config_model
        self.entity = entity

        def async_get(_hass):
            return types.SimpleNamespace(
                async_get=lambda device_id: types.SimpleNamespace(id=device_id),
            )

        self.enterContext(patch.object(dr, "async_get", async_get))
        self.enterContext(patch.object(dr, "DeviceEntry", FakeDeviceEntry))

    def test_dynamic_entity_adds_only_new_unique_ids(self) -> None:
        coordinator = FakeCoordinator()
        added: list[str | None] = []
        unload_callbacks = []
        entry = types.SimpleNamespace(
            runtime_data=types.SimpleNamespace(coordinator=coordinator),
            async_on_unload=unload_callbacks.append,
        )

        self.entity.async_add_new_entities(
            entry,
            lambda entities: added.extend(entity.unique_id for entity in entities),
            lambda item: item.entities,
        )
        self.assertEqual(added, ["one", "two"])
        self.assertEqual(len(coordinator.listeners), 1)

        coordinator.entities = [FakeEntity("two"), FakeEntity("three")]
        coordinator.listeners[0]()

        self.assertEqual(added, ["one", "two", "three"])

        [remove_listener] = unload_callbacks
        remove_listener()
        self.assertEqual(coordinator.listeners, [])

    def test_fallback_device_info_and_mapped_device_linking(self) -> None:
        thermostat = self.config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="main",
            name="Main",
        )
        sensor = self.config_model.ConfiguredSensor(
            sensor_id=2,
            slug="room_sensor_c",
            name="Room Sensor C",
            thermostat_id=1,
            thermostat_slug="main",
            include_temperature=True,
            include_air_quality=False,
            include_co2=False,
            include_voc=False,
        )

        thermostat_info = self.entity.thermostat_device_info(thermostat)
        sensor_info = self.entity.room_sensor_device_info(sensor)
        self.assertEqual(
            _device_field(thermostat_info, "identifiers"),
            {("beestat_statistics", "thermostat_1")},
        )
        self.assertEqual(
            _device_field(sensor_info, "identifiers"),
            {("beestat_statistics", "sensor_2")},
        )
        self.assertIsNone(_device_field(thermostat_info, "via_device"))
        self.assertIsNone(_device_field(sensor_info, "via_device"))

        self.assertIsNone(
            self.entity.thermostat_device_info(
                replace(thermostat, device_id="thermostat-device-id")
            )
        )
        self.assertIsNone(
            self.entity.room_sensor_device_info(
                replace(sensor, device_id="sensor-device-id")
            )
        )

        target = types.SimpleNamespace(device_entry=None)
        self.entity.link_entity_to_device(
            target,
            object(),
            "thermostat-device-id",
        )
        self.assertEqual(target.device_entry.id, "thermostat-device-id")

    def test_unowned_and_unrecognized_devices_are_unsafe_to_remove(self) -> None:
        fields = {
            "config_entry_id": "entry-1",
            "identifiers": {("beestat_statistics", "thermostat_1")},
            "connections": set(),
        }
        foreign = {("homekit_controller", "source-device")}
        cases = (
            ("unowned", FakeDeviceEntry(**(fields | {"config_entry_id": None}))),
            ("no identifiers", FakeDeviceEntry(**(fields | {"identifiers": set()}))),
            ("foreign IDs", FakeDeviceEntry(**(fields | {"identifiers": foreign}))),
            ("lookalike", types.SimpleNamespace(**fields)),
            ("unknown type", object()),
        )
        for case, device in cases:
            with self.subTest(case=case):
                self.assertFalse(self.entity.is_beestat_only_device(device, "entry-1"))

    def test_device_ownership_cleanup_removes_helper_devices_once_per_source(
        self,
    ) -> None:
        calls = []
        self.enterContext(
            patch.object(
                self.entity,
                "helper_integration",
                types.SimpleNamespace(
                    async_remove_helper_devices=lambda hass, **kwargs: calls.append(
                        (hass, kwargs)
                    ),
                ),
            )
        )
        hass = object()

        self.entity.async_remove_cross_integration_device_ownership(
            hass,
            "entry-1",
            ("device-2", None, "device-1", "device-2"),
        )

        self.assertCountEqual(
            calls,
            [
                (
                    hass,
                    {
                        "helper_config_entry_id": "entry-1",
                        "source_device_id": device_id,
                    },
                )
                for device_id in ("device-1", "device-2")
            ],
        )
