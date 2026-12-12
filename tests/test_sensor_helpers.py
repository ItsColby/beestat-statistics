"""Tests for native sensor helper logic."""

from __future__ import annotations

import types
import unittest
from datetime import UTC, date, datetime

from custom_components.beestat_statistics import (
    config_model,
    entity,
    profile,
    sensor,
    thermostat_settings,
)


class SensorHelpersTest(unittest.TestCase):
    """Validate dependency-light sensor helper behavior."""

    def setUp(self) -> None:
        self.profile = profile

    def test_mapping_summary_counts_homekit_backed_and_fallback_devices(self) -> None:
        data = types.SimpleNamespace(
            config=config_model.BeestatConfig(
                thermostats=(
                    config_model.ConfiguredThermostat(
                        thermostat_id=1,
                        slug="mapped",
                        name="Mapped",
                        device_id="thermostat-device-id",
                    ),
                    config_model.ConfiguredThermostat(
                        thermostat_id=2,
                        slug="fallback",
                        name="Fallback",
                    ),
                ),
                sensors=(
                    config_model.ConfiguredSensor(
                        sensor_id=10,
                        slug="mapped_room",
                        name="Mapped Room",
                        thermostat_id=1,
                        thermostat_slug="mapped",
                        include_temperature=True,
                        include_air_quality=False,
                        include_co2=False,
                        include_voc=False,
                        device_id="sensor-device-id",
                    ),
                    config_model.ConfiguredSensor(
                        sensor_id=11,
                        slug="fallback_room",
                        name="Fallback Room",
                        thermostat_id=2,
                        thermostat_slug="fallback",
                        include_temperature=True,
                        include_air_quality=False,
                        include_co2=False,
                        include_voc=False,
                    ),
                ),
            )
        )

        self.assertEqual(
            entity.mapping_summary(data),
            {
                "thermostat_count": 2,
                "mapped_thermostat_count": 1,
                "unmapped_thermostat_count": 1,
                "local_thermostat_count": 0,
                "room_sensor_count": 2,
                "mapped_room_sensor_count": 1,
                "unmapped_room_sensor_count": 1,
                "local_room_sensor_count": 0,
            },
        )

    def test_mapping_summary_uses_none_when_runtime_data_is_not_ready(self) -> None:
        self.assertEqual(
            entity.mapping_summary(None),
            {
                "thermostat_count": None,
                "mapped_thermostat_count": None,
                "unmapped_thermostat_count": None,
                "local_thermostat_count": None,
                "room_sensor_count": None,
                "mapped_room_sensor_count": None,
                "unmapped_room_sensor_count": None,
                "local_room_sensor_count": None,
            },
        )

    def test_profile_numeric_fields_reject_booleans_and_fractional_minutes(
        self,
    ) -> None:
        program = {
            "climates": [
                {
                    "climateRef": "home",
                    "heatTemp": True,
                    "coolTemp": False,
                    "ventilatorMinOnTime": 2.5,
                }
            ]
        }
        profile = self.profile.schedule_profiles_by_ref(program)["home"]
        self.assertIsNone(profile.heat_temperature)
        self.assertIsNone(profile.cool_temperature)
        self.assertIsNone(profile.ventilator_min_on_time)
        for value, expected in ((True, None), (2.0, 2), ("3", 3), (-1, None)):
            with self.subTest(value=value):
                program["climates"][0]["ventilatorMinOnTime"] = value
                profile = self.profile.schedule_profiles_by_ref(program)["home"]
                self.assertEqual(profile.ventilator_min_on_time, expected)

    def test_profile_payload_keeps_sensor_identifiers_private(self) -> None:
        profile = self.profile.schedule_profiles_by_ref(
            {
                "climates": [
                    {
                        "climateRef": "home",
                        "sensors": [
                            {"id": "rs:11:1", "name": "Same Room"},
                            {"id": "rs:12:1", "name": "Same Room"},
                            {"id": "rs:13:1"},
                        ],
                    }
                ]
            }
        )["home"]
        for include_none in (True, False):
            with self.subTest(include_none=include_none):
                payload = self.profile.schedule_profile_payload(
                    profile, include_none=include_none
                )
                self.assertEqual(payload["sensors"], ["Same Room", "Same Room"])
                self.assertNotIn("sensor_references", payload)
                self.assertNotIn("rs:", str(payload))

    def test_entity_surface_keeps_primary_entities_and_classifies_details(self) -> None:
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="zone_a",
            name="Zone A",
        )
        descriptions = {
            description.translation_key: description
            for description in sensor._thermostat_sensor_descriptions(
                thermostat=thermostat
            )
        }

        active_count = descriptions["active_sensor_count"]
        unknown_count = types.SimpleNamespace(
            data=types.SimpleNamespace(
                thermostat_metadata={
                    1: types.SimpleNamespace(active_sensor_count=None),
                }
            )
        )
        self.assertTrue(active_count.available_fn(unknown_count))
        self.assertIsNone(active_count.value_fn(unknown_count))
        unknown_count.data.thermostat_metadata[1].active_sensor_count = 0
        self.assertTrue(active_count.available_fn(unknown_count))
        unknown_count.data.thermostat_metadata = {}
        self.assertFalse(active_count.available_fn(unknown_count))

        self.assertTrue(
            descriptions["runtime_summary_lag_days"].entity_registry_enabled_default
        )

    def test_selected_settings_are_typed_and_disabled_values_are_unavailable(
        self,
    ) -> None:
        snapshot = thermostat_settings.ThermostatSettingsSnapshot(
            source_details={},
            settings={
                "tempCorrection": -5,
                "humidityHighAlert": 70,
                "humidityLowAlert": -1,
                "lastServiceDate": "2026-06-18",
            },
            audio={"playbackVolume": 55},
        )
        coordinator = types.SimpleNamespace(
            data=types.SimpleNamespace(thermostat_settings={1: snapshot})
        )

        self.assertEqual(
            -0.5,
            sensor._thermostat_setting_value(
                coordinator,
                1,
                "tempCorrection",
                thermostat_settings.temperature_fahrenheit,
            ),
        )
        self.assertEqual(
            70,
            sensor._thermostat_setting_value(
                coordinator,
                1,
                "humidityHighAlert",
                thermostat_settings.nonnegative_integer_setting,
            ),
        )
        self.assertIsNone(
            sensor._thermostat_setting_value(
                coordinator,
                1,
                "humidityLowAlert",
                thermostat_settings.nonnegative_integer_setting,
            )
        )
        self.assertEqual(
            date(2026, 6, 18),
            sensor._thermostat_setting_value(
                coordinator, 1, "lastServiceDate", thermostat_settings.date_setting
            ),
        )
        self.assertEqual(
            55,
            sensor._thermostat_setting_value(
                coordinator,
                1,
                "playbackVolume",
                thermostat_settings.audio_integer_setting,
            ),
        )

    def test_absolute_setting_sensors_reject_impossible_values_and_recover(
        self,
    ) -> None:
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1, slug="zone_a", name="Zone A"
        )
        descriptions = {
            item.translation_key: item
            for item in sensor._thermostat_sensor_descriptions(thermostat=thermostat)
        }
        snapshot = thermostat_settings.ThermostatSettingsSnapshot(
            source_details={},
            settings={
                "tempCorrection": -5000,
                "heatCoolMinDelta": -5000,
                "stage1HeatingDifferentialTemp": -5000,
                "stage1CoolingDifferentialTemp": -5000,
            },
            audio={},
        )
        coordinator = types.SimpleNamespace(
            data=types.SimpleNamespace(thermostat_settings={1: snapshot})
        )
        for key, source_key in (
            ("compressor_minimum_outdoor_temperature", "compressorProtectionMinTemp"),
            ("hot_temperature_alert", "hotTempAlert"),
            ("cold_temperature_alert", "coldTempAlert"),
        ):
            for raw, expected in (
                (-4600, None),
                (-400, -40),
                (-4597, -459.7),
            ):
                with self.subTest(key=key, raw=raw):
                    snapshot.settings[source_key] = raw
                    value = descriptions[key].value_fn(coordinator)
                    if expected is None:
                        self.assertIsNone(value)
                    else:
                        self.assertAlmostEqual(value, expected)
                    self.assertEqual(
                        descriptions[key].available_fn(coordinator),
                        expected is not None,
                    )
        for key in (
            "temperature_correction",
            "heat_cool_minimum_delta",
            "heating_differential",
            "cooling_differential",
        ):
            self.assertEqual(descriptions[key].value_fn(coordinator), -500)

    def test_spread_attributes_name_configured_membership_without_breaking_legacy(
        self,
    ) -> None:
        projection = types.SimpleNamespace(
            participating_sensor_count=2,
            valid_sensor_count=2,
            participating_sensor_names=("Bedroom", "Office"),
            unavailable_sensor_names=(),
            hottest_sensor_name="Office",
            coldest_sensor_name="Bedroom",
        )
        coordinator = types.SimpleNamespace(
            data=types.SimpleNamespace(
                room_temperature_spreads={1: projection},
                thermostat_metadata={
                    1: types.SimpleNamespace(
                        current_climate_name="Home", current_climate_ref="home"
                    )
                },
                metadata_sync_success_at=datetime(2026, 7, 5, 12, tzinfo=UTC),
            )
        )

        attributes = sensor._room_temperature_spread_attributes(coordinator, 1)
        self.assertEqual(2, attributes["configured_sensor_count"])
        self.assertEqual(["Bedroom", "Office"], attributes["configured_sensor_names"])
        self.assertEqual(2, attributes["participating_sensor_count"])
        self.assertEqual("Home", attributes["profile_name"])
        self.assertEqual("home", attributes["profile_ref"])
        self.assertEqual("2026-07-05T12:00:00+00:00", attributes["metadata_synced_at"])

    def test_spread_missing_metadata_does_not_claim_profile_or_coverage(self) -> None:
        coordinator = types.SimpleNamespace(data=None)
        self.assertIsNone(sensor._room_temperature_spread_attributes(coordinator, 1))
        coordinator.data = types.SimpleNamespace(
            room_temperature_spreads={},
            thermostat_metadata={},
            metadata_sync_success_at=None,
        )
        self.assertIsNone(sensor._room_temperature_spread_attributes(coordinator, 1))

    def test_active_alert_examples_are_bounded_for_entity_state(self) -> None:
        alerts = tuple(
            {
                "code": "3137" if index == 0 else str(index),
                "type": "t" * 200 if index == 0 else "thermostat",
                "severity": "low",
                "timestamp": f"2026-07-0{index + 1} 12:00:00",
                "text": (
                    "Replace private filter"
                    if index == 0
                    else f"Private room detail {index}"
                ),
                "guid": f"private-alert-guid-{index}",
            }
            for index in range(5)
        )

        self.assertEqual(
            sensor.active_alert_examples(alerts),
            [
                {
                    "category": "maintenance",
                    "code": "3137",
                    "type": "t" * 96,
                    "severity": "low",
                    "timestamp": "2026-07-01 12:00:00",
                },
                {
                    "category": "unknown",
                    "code": "1",
                    "type": "thermostat",
                    "severity": "low",
                    "timestamp": "2026-07-02 12:00:00",
                },
                {
                    "category": "unknown",
                    "code": "2",
                    "type": "thermostat",
                    "severity": "low",
                    "timestamp": "2026-07-03 12:00:00",
                },
            ],
        )
