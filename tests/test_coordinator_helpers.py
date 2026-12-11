"""Tests for Beestat coordinator interpretation helpers."""

from __future__ import annotations

import types
import unittest
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
)

from custom_components.beestat_statistics import config_model, config_rows, coordinator
from custom_components.beestat_statistics.filter_runtime import parse_source_datetime
from custom_components.beestat_statistics.import_status import ImportRecord


def _sensor(sensor_id, slug, name, **fields):
    return config_model.ConfiguredSensor(
        sensor_id=sensor_id,
        slug=slug,
        name=name,
        **{
            "thermostat_id": 1,
            "include_temperature": True,
            "include_air_quality": False,
            "include_co2": False,
            "include_voc": False,
            **fields,
        },
    )


def _sensor_metadata(sensor_id, name, identifier, **fields):
    return coordinator.SensorMetadata(
        sensor_id=sensor_id,
        name=name,
        identifier=identifier,
        **{
            "thermostat_id": 1,
            "sensor_type": "ecobee3_remote_sensor",
            "in_use": True,
            "inactive": False,
            "deleted": False,
            **fields,
        },
    )


class CoordinatorHelpersTest(unittest.TestCase):
    """Validate pure coordinator helpers without a Home Assistant runtime."""

    def setUp(self) -> None:
        self.coordinator = coordinator

    def test_latest_iso_date_ignores_bad_dates(self) -> None:
        rows = [
            {"date": "2026-07-01", "sum_fan": 3600},
            {"date": "bad", "sum_fan": 9999},
            {"date": "2026-07-03", "sum_fan": 1800},
        ]

        self.assertEqual(config_rows.latest_iso_date(rows), date(2026, 7, 3))

    def test_profile_room_spread_uses_mapped_local_values_and_rejects_unknown(
        self,
    ) -> None:
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="zone_a",
            name="Zone A",
            temperature_entity_id="sensor.zone_a_temperature",
        )
        sensors = (
            _sensor(
                10,
                "zone_a_sensor",
                "Zone A (HomeKit)",
                thermostat_slug="zone_a",
                temperature_entity_id="sensor.zone_a_temperature",
            ),
            _sensor(
                11,
                "room_a",
                "Room A (HomeKit)",
                thermostat_slug="zone_a",
                temperature_entity_id="sensor.room_a_temperature",
            ),
            _sensor(
                12,
                "room_b",
                "Room B",
                thermostat_slug="zone_a",
                temperature_entity_id="sensor.room_b_temperature",
            ),
        )
        state_values = {
            "sensor.zone_a_temperature": types.SimpleNamespace(
                state="76",
                attributes={"unit_of_measurement": "°F"},
            ),
            "sensor.room_a_temperature": types.SimpleNamespace(
                state="24",
                attributes={"unit_of_measurement": "°C"},
            ),
            "sensor.room_b_temperature": types.SimpleNamespace(
                state="unknown",
                attributes={"unit_of_measurement": "°F"},
            ),
        }
        hass = types.SimpleNamespace(
            states=types.SimpleNamespace(get=state_values.get),
            config=types.SimpleNamespace(
                units=types.SimpleNamespace(temperature_unit="°F")
            ),
        )
        metadata = {
            1: types.SimpleNamespace(
                current_profile_sensors=(
                    self.coordinator.ProfileSensorReference("ei:0:1", "Zone A"),
                    self.coordinator.ProfileSensorReference("rs:101:1", "Room A"),
                    self.coordinator.ProfileSensorReference("rs:101:1", "Renamed"),
                    self.coordinator.ProfileSensorReference("rs:102:1", "Room B"),
                )
            )
        }
        sensor_metadata = {
            10: _sensor_metadata(10, "Zone A", "ei:0", sensor_type="thermostat"),
            11: _sensor_metadata(11, "Room A", "rs:101"),
            12: _sensor_metadata(12, "Room B", "rs:102", in_use=False),
        }

        projections = self.coordinator._build_room_temperature_spreads(
            hass,
            config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=sensors,
            ),
            metadata,
            sensor_metadata,
        )

        projection = projections[1]
        self.assertEqual(projection.value, 0.8)
        self.assertEqual(projection.valid_sensor_count, 2)
        self.assertEqual(projection.participating_sensor_count, 3)
        self.assertEqual(projection.unavailable_sensor_names, ("Room B",))
        self.assertEqual(projection.hottest_sensor_name, "Zone A (HomeKit)")
        self.assertEqual(projection.coldest_sensor_name, "Room A (HomeKit)")
        self.assertEqual(
            projection.participating_sensor_names,
            ("Zone A (HomeKit)", "Room A (HomeKit)", "Room B"),
        )

        for device_class in ("temperature_delta", "humidity", None, ""):
            with self.subTest(device_class=device_class):
                state_values["sensor.room_b_temperature"] = types.SimpleNamespace(
                    state="3",
                    attributes={
                        "device_class": device_class,
                        "unit_of_measurement": "°C",
                    },
                )
                invalid_class = self.coordinator._build_room_temperature_spreads(
                    hass,
                    config_model.BeestatConfig(
                        thermostats=(thermostat,),
                        sensors=sensors,
                    ),
                    metadata,
                    sensor_metadata,
                )[1]
                self.assertEqual(invalid_class, projection)

        state_values["sensor.room_b_temperature"] = types.SimpleNamespace(
            state="78",
            attributes={"unit_of_measurement": "°F"},
        )
        recovered = self.coordinator._build_room_temperature_spreads(
            hass,
            config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=sensors,
            ),
            metadata,
            sensor_metadata,
        )[1]
        self.assertEqual(recovered.value, 2.8)
        self.assertEqual(recovered.valid_sensor_count, 3)
        self.assertEqual(recovered.unavailable_sensor_names, ())

    def test_temperature_state_accepts_absolute_and_classless_supported_units(
        self,
    ) -> None:
        for value, source_unit, target_unit, expected in (
            (22, "°C", "°F", 71.6),
            (71.6, "°F", "°C", 22),
            (295.15, "K", "°C", 22),
        ):
            for class_attributes in ({}, {"device_class": "temperature"}):
                with self.subTest(unit=source_unit, attributes=class_attributes):
                    state = types.SimpleNamespace(
                        state=str(value),
                        attributes={
                            **class_attributes,
                            "unit_of_measurement": source_unit,
                        },
                    )
                    reading = self.coordinator._temperature_state_value(
                        state, target_unit
                    )
                    self.assertIsNotNone(reading)
                    self.assertAlmostEqual(reading[0], expected)
                    self.assertEqual(reading[1], target_unit)

    def test_temperature_state_rejects_overflow_after_unit_conversion(self) -> None:
        state = types.SimpleNamespace(
            state="1e308",
            attributes={"unit_of_measurement": "°C"},
        )

        self.assertIsNone(self.coordinator._temperature_state_value(state, "°F"))

    def test_absolute_temperature_bounds_preserve_roundoff_and_valid_extremes(
        self,
    ) -> None:
        for unit, zero, negative in (
            ("K", 0.0, None),
            ("°C", -273.15, -40),
            ("°F", -459.67, -40),
        ):
            for value in (zero, zero - 5e-10, zero + 5e-10, negative, 1e308):
                if value is None:
                    continue
                with self.subTest(unit=unit, valid=value):
                    state = types.SimpleNamespace(
                        state=str(value), attributes={"unit_of_measurement": unit}
                    )
                    self.assertEqual(
                        self.coordinator._temperature_state_value(state, unit),
                        (value, unit),
                    )
            for value in (zero - 1, zero - 1e-8, float("inf"), float("nan")):
                with self.subTest(unit=unit, invalid=value):
                    state = types.SimpleNamespace(
                        state=str(value), attributes={"unit_of_measurement": unit}
                    )
                    self.assertIsNone(
                        self.coordinator._temperature_state_value(state, "°F")
                    )
        state = types.SimpleNamespace(
            state="-459.7", attributes={"unit_of_measurement": "°F"}
        )
        self.assertIsNone(self.coordinator._temperature_state_value(state, "°F"))

    def test_profile_room_spread_preserves_equal_names_and_fails_ambiguous_identity(
        self,
    ) -> None:
        sensors = tuple(
            _sensor(
                sensor_id,
                f"room_{sensor_id}",
                "Shared name",
                thermostat_slug="zone",
                temperature_entity_id=f"sensor.room_{sensor_id}",
            )
            for sensor_id in (10, 11)
        )
        state_values = {
            "sensor.room_10": types.SimpleNamespace(
                state="70",
                attributes={"unit_of_measurement": "°F"},
            ),
            "sensor.room_11": types.SimpleNamespace(
                state="74",
                attributes={"unit_of_measurement": "°F"},
            ),
        }
        hass = types.SimpleNamespace(
            states=types.SimpleNamespace(get=state_values.get),
            config=types.SimpleNamespace(
                units=types.SimpleNamespace(temperature_unit="°F")
            ),
        )
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="zone",
            name="Zone",
        )
        thermostat_metadata = {
            1: types.SimpleNamespace(
                current_profile_sensors=(
                    self.coordinator.ProfileSensorReference("rs:10:1", "First"),
                    self.coordinator.ProfileSensorReference("rs:11:1", "Second"),
                )
            )
        }
        sensor_metadata = {
            sensor_id: _sensor_metadata(sensor_id, "Shared name", f"rs:{sensor_id}")
            for sensor_id in (10, 11)
        }

        projection = self.coordinator._build_room_temperature_spreads(
            hass,
            config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=sensors,
            ),
            thermostat_metadata,
            sensor_metadata,
        )[1]

        self.assertEqual(projection.value, 4)
        self.assertEqual(projection.participating_sensor_count, 2)
        self.assertEqual(projection.valid_sensor_count, 2)

        state_values["sensor.room_10"].state = "-1e308"
        state_values["sensor.room_11"].state = "1e308"
        invalid_temperature = self.coordinator._build_room_temperature_spreads(
            hass,
            config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=sensors,
            ),
            thermostat_metadata,
            sensor_metadata,
        )[1]
        self.assertEqual(invalid_temperature.valid_sensor_count, 1)
        self.assertEqual(invalid_temperature.unavailable_sensor_names, ("Shared name",))
        self.assertIsNone(invalid_temperature.value)
        state_values["sensor.room_10"].state = "70"
        state_values["sensor.room_11"].state = "74"

        sensor_metadata[20] = _sensor_metadata(
            20, "Other thermostat room", "rs:10", thermostat_id=2
        )
        cross_thermostat_collision = self.coordinator._build_room_temperature_spreads(
            hass,
            config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=sensors,
            ),
            thermostat_metadata,
            sensor_metadata,
        )[1]
        self.assertEqual(cross_thermostat_collision.value, 4)
        self.assertEqual(cross_thermostat_collision.valid_sensor_count, 2)

        sensor_metadata[12] = _sensor_metadata(12, "Ambiguous", "rs:10")
        ambiguous = self.coordinator._build_room_temperature_spreads(
            hass,
            config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=sensors,
            ),
            thermostat_metadata,
            sensor_metadata,
        )[1]
        self.assertEqual(ambiguous.valid_sensor_count, 1)
        self.assertIsNone(ambiguous.value)
        self.assertEqual(ambiguous.unavailable_sensor_names, ("First",))

    def test_cached_rows_use_one_last_effective_identity(self) -> None:
        """Duplicate cloud identities cannot create duplicate entities or totals."""

        thermostat_rows = self.coordinator._effective_resource_rows(
            [
                {"id": 1, "name": "Old"},
                {"id": "invalid", "name": "Ignored"},
                {"id": float("inf"), "name": "Unrepresentable"},
                {"id": 1, "name": "Current"},
                {"id": 2, "name": "Removed"},
                {"id": 2, "deleted": True},
                {"id": 3, "deleted": True},
                {"id": 3, "name": "Restored"},
            ],
            "thermostat_id",
            "id",
        )
        summary_rows = self.coordinator._effective_summary_rows(
            [
                {"thermostat_id": 1, "date": "2026-07-01", "sum_fan": 3600},
                {"thermostat_id": 1, "date": "2026-07-01", "sum_fan": 7200},
                {"thermostat_id": 2, "date": "2026-07-01", "sum_fan": 3600},
                {"thermostat_id": 2, "date": "2026-07-01", "deleted": True},
                {"thermostat_id": 3, "date": "2026-07-01", "deleted": True},
                {"thermostat_id": 3, "date": "2026-07-01", "sum_fan": 1800},
                {"thermostat_id": 1, "date": "invalid", "sum_fan": 9999},
            ]
        )

        self.assertEqual(
            thermostat_rows,
            ({"id": 1, "name": "Current"}, {"id": 3, "name": "Restored"}),
        )
        self.assertEqual(
            summary_rows,
            (
                {"thermostat_id": 1, "date": "2026-07-01", "sum_fan": 7200},
                {"thermostat_id": 3, "date": "2026-07-01", "sum_fan": 1800},
            ),
        )

    def test_malformed_source_ids_cannot_replace_real_resource_rows(self) -> None:
        rows = [{"id": 1, "name": "Real"}]
        rows.extend({"id": value, "name": "Malformed"} for value in (True, 1.5, 0, -1))
        self.assertEqual(
            self.coordinator._effective_resource_rows(rows, "id"),
            ({"id": 1, "name": "Real"},),
        )

    def test_projection_change_ignores_local_date_without_sensitive_state(self) -> None:
        projected_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
        config = config_model.BeestatConfig(thermostats=(), sensors=())
        current = types.SimpleNamespace(
            config=config,
            thermostats={},
            thermostat_metadata={},
            projected_at=projected_at,
        )
        projected = types.SimpleNamespace(
            config=config,
            thermostats={},
            thermostat_metadata={},
            projected_at=projected_at,
        )

        self.assertFalse(
            self.coordinator._projection_changed(
                current, projected, ZoneInfo("America/New_York")
            )
        )

    def test_projection_change_compares_filter_forecasts_across_dates(self) -> None:
        projected_at = datetime(2026, 7, 1, 1, tzinfo=UTC)
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="zone_a",
            name="Zone A",
            filter_changed_date=date(2026, 6, 1),
            filter_max_age_days=30,
        )
        config = config_model.BeestatConfig(
            thermostats=(thermostat,),
            sensors=(),
        )
        summary = self.coordinator.ThermostatRuntimeSummary(
            latest_date=None,
            lag_days=None,
            filter_changed_date=date(2026, 6, 1),
            filter_changed_source="home_assistant",
            filter_runtime_hours=0.0,
            recent_runtime_hours_per_day=None,
        )
        current = types.SimpleNamespace(
            config=config,
            thermostats={1: summary},
            thermostat_metadata={},
            projected_at=projected_at,
        )

        projected = types.SimpleNamespace(
            config=config,
            thermostats={1: summary},
            thermostat_metadata={},
            projected_at=projected_at + timedelta(hours=4),
        )

        self.assertTrue(
            self.coordinator._projection_changed(
                current, projected, ZoneInfo("America/New_York")
            )
        )

    def test_unrepresentable_utc_timestamps_do_not_break_source_projection(
        self,
    ) -> None:
        for value in (
            "0001-01-01T00:00:00+01:00",
            "9999-12-31T23:59:59-01:00",
        ):
            with self.subTest(value=value):
                self.assertIsNone(parse_source_datetime(value))

    def test_invalid_timezone_keys_use_configured_fallback(self) -> None:
        fallback = ZoneInfo("America/New_York")
        for value in ("/etc/localtime", "../UTC", "missing/timezone", "UTC/../UTC"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.coordinator._row_timezone({"timezone": value}, fallback),
                    fallback,
                )

    def test_exact_boundary_date_tracks_timezone_without_mutating_saved_date(
        self,
    ) -> None:
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="zone",
            name="Zone",
            filter_changed_date=date(2026, 7, 4),
            filter_changed_at=datetime(2026, 7, 5, 1, tzinfo=UTC),
        )
        coordinator = types.SimpleNamespace(_local_tz=ZoneInfo("Asia/Tokyo"))
        self.assertEqual(
            self.coordinator.BeestatRuntimeDataCoordinator._filter_changed_date(
                coordinator, thermostat, {}
            ),
            (date(2026, 7, 5), "home_assistant"),
        )
        self.assertEqual(thermostat.filter_changed_date, date(2026, 7, 4))

    def test_filter_boundary_fast_retry_window_is_bounded(self) -> None:
        now = datetime.fromisoformat("2026-07-06T03:00:00+00:00")
        for changed_at, expected in (
            (now - timedelta(hours=5, minutes=59), True),
            (now - timedelta(hours=6, minutes=1), False),
            (now + timedelta(minutes=1), False),
        ):
            with self.subTest(changed_at=changed_at):
                self.assertEqual(
                    self.coordinator._filter_boundary_fast_retry_due(changed_at, now),
                    expected,
                )

    def test_filter_changed_date_walks_nested_filter_payloads(self) -> None:
        self.assertEqual(
            self.coordinator._beestat_filter_changed_date(
                {
                    "filters": {
                        "primary": {"changed": "2026-06-01"},
                        "secondary": [{"last_changed": "2026-07-02 12:00:00"}],
                    }
                }
            ),
            date(2026, 7, 2),
        )

    def test_home_assistant_filter_changed_date_overrides_helper_and_beestat(
        self,
    ) -> None:
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="main",
            name="Main",
            filter_changed_entity_id="input_datetime.main_hvac_filter_changed",
            filter_changed_date=date(2026, 7, 5),
        )
        coordinator = types.SimpleNamespace(
            hass=types.SimpleNamespace(
                states=types.SimpleNamespace(
                    get=lambda _entity_id: types.SimpleNamespace(state="2026-06-18")
                )
            )
        )

        changed_date, source = (
            self.coordinator.BeestatRuntimeDataCoordinator._filter_changed_date(
                coordinator,
                thermostat,
                {"filters": {"primary": {"changed": "2026-06-01"}}},
            )
        )

        self.assertEqual(changed_date, date(2026, 7, 5))
        self.assertEqual(source, "home_assistant")

    def test_current_profile_uses_ecobee_program_sensor_identity(self) -> None:
        current_ref, current_name, sensors = self.coordinator._current_profile(
            {
                "program": {
                    "currentClimateRef": "home",
                    "climates": [
                        {"climateRef": "away", "name": "Away"},
                        {
                            "climateRef": "home",
                            "name": "Home",
                            "sensors": [
                                {"id": "rs:103:1", "name": "Room Sensor C"},
                                {"id": "rs:104:1", "name": "Room Sensor B"},
                            ],
                        },
                    ],
                }
            }
        )

        self.assertEqual(current_ref, "home")
        self.assertEqual(current_name, "Home")
        self.assertEqual(
            sensors,
            (
                self.coordinator.ProfileSensorReference("rs:103:1", "Room Sensor C"),
                self.coordinator.ProfileSensorReference("rs:104:1", "Room Sensor B"),
            ),
        )

    def test_schedule_snapshot_finds_current_and_next_profile(self) -> None:
        schedule = [["sleep"] * 48 for _ in range(7)]
        schedule[2][20] = "home"
        snapshot = self.coordinator._schedule_snapshot(
            {
                "timezone": "America/New_York",
                "program": {
                    "climates": [
                        {
                            "climateRef": "sleep",
                            "name": "Sleep",
                            "isOccupied": False,
                            "heatTemp": 67.0,
                            "coolTemp": 74.0,
                            "heatFan": "on",
                            "coolFan": "auto",
                            "isOptimized": True,
                            "sensors": [{"name": "Bedroom"}],
                        },
                        {"climateRef": "home", "name": "Home", "isOccupied": True},
                    ],
                    "schedule": schedule,
                },
            },
            datetime(2026, 7, 1, 13, 15, tzinfo=UTC),
            ZoneInfo("America/New_York"),
        )

        self.assertEqual(snapshot["scheduled_ref"], "sleep")
        self.assertEqual(snapshot["scheduled_name"], "Sleep")
        self.assertEqual(snapshot["next_ref"], "home")
        self.assertEqual(snapshot["next_name"], "Home")
        self.assertEqual(snapshot["next_at"].isoformat(), "2026-07-01T14:00:00+00:00")
        self.assertEqual(
            [
                (profile.ref, profile.name, profile.is_occupied)
                for profile in snapshot["profiles"]
            ],
            [("sleep", "Sleep", False), ("home", "Home", True)],
        )
        sleep = snapshot["profiles"][0]
        self.assertEqual(sleep.heat_temperature, 67.0)
        self.assertEqual(sleep.cool_temperature, 74.0)
        self.assertEqual(sleep.heat_fan, "on")
        self.assertEqual(sleep.cool_fan, "auto")
        self.assertTrue(sleep.is_optimized)
        self.assertEqual(sleep.sensors, ("Bedroom",))

    def test_duplicate_profiles_share_last_row_for_current_and_schedule(self) -> None:
        profiles = [
            {
                "climateRef": "home",
                "name": "Earlier Home",
                "sensors": [{"id": "rs:10:1", "name": "Earlier Room"}],
            },
            {
                "climateRef": "home",
                "name": "Later Home",
                "sensors": [
                    {"id": "rs:11:1", "name": "Same Room"},
                    {"id": "rs:12:1", "name": "Same Room"},
                    {"id": "rs:13:1"},
                    {"name": "Named Room"},
                    {},
                    None,
                ],
            },
        ]
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1, slug="zone_a", name="Zone A"
        )
        for climates in (profiles, list(reversed(profiles))):
            winner = climates[-1]
            with self.subTest(winner=winner["name"]):
                row = {
                    "thermostat_id": 1,
                    "program": {
                        "currentClimateRef": "home",
                        "climates": [None, {}, *climates],
                        "schedule": [["home"] * 48 for _ in range(7)],
                    },
                }
                metadata = self.coordinator._build_thermostat_metadata(
                    (row,),
                    {},
                    datetime(2026, 7, 1, 13, 15, tzinfo=UTC),
                    ZoneInfo("UTC"),
                    (thermostat,),
                )[1]
                expected_sensors = tuple(
                    self.coordinator.ProfileSensorReference(
                        sensor.get("id"), sensor.get("name")
                    )
                    for sensor in winner["sensors"]
                    if isinstance(sensor, dict) and sensor
                )
                self.assertEqual(metadata.current_climate_name, winner["name"])
                self.assertEqual(metadata.scheduled_climate_name, winner["name"])
                self.assertEqual(metadata.current_profile_sensors, expected_sensors)
                self.assertEqual(len(metadata.schedule_profiles), 1)
                self.assertEqual(
                    metadata.schedule_profiles[0].sensor_references, expected_sensors
                )
                self.assertEqual(
                    metadata.schedule_profiles[0].sensors,
                    tuple(sensor.name for sensor in expected_sensors if sensor.name),
                )

    def test_current_profile_preserves_unknown_reference_fallback(self) -> None:
        for program in (
            {"currentClimateRef": "unavailable"},
            {"currentClimateRef": "unavailable", "climates": []},
            {"currentClimateRef": "unavailable", "climates": [None, {}]},
        ):
            with self.subTest(program=program):
                self.assertEqual(
                    self.coordinator._current_profile({"program": program}),
                    ("unavailable", "unavailable", ()),
                )

    def test_schedule_snapshot_skips_phantom_dst_transitions(self) -> None:
        cases = (
            (
                "spring-forward",
                {4: "home", 5: "home", 8: "away"},
                datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
                "sleep",
                datetime(2026, 3, 8, 8, tzinfo=UTC),
            ),
            (
                "fall-back",
                {2: "home", 3: "home", 4: "away"},
                datetime(2026, 11, 1, 5, 15, tzinfo=UTC),
                "home",
                datetime(2026, 11, 1, 7, tzinfo=UTC),
            ),
        )
        for case, slots, now, current_ref, next_at in cases:
            with self.subTest(case=case):
                schedule = [["sleep"] * 48 for _ in range(7)]
                for slot, ref in slots.items():
                    schedule[6][slot] = ref
                snapshot = self.coordinator._schedule_snapshot(
                    {
                        "timezone": "America/New_York",
                        "program": {
                            "climates": [
                                {"climateRef": "sleep", "name": "Sleep"},
                                {"climateRef": "home", "name": "Home"},
                                {"climateRef": "away", "name": "Away"},
                            ],
                            "schedule": schedule,
                        },
                    },
                    now,
                    ZoneInfo("America/New_York"),
                )
                self.assertEqual(snapshot["scheduled_ref"], current_ref)
                self.assertEqual(snapshot["next_ref"], "away")
                self.assertEqual(snapshot["next_at"], next_at)

    def test_schedule_boundaries_use_actual_instants_across_offsets_and_folds(self):
        cases = (
            (
                "America/New_York",
                datetime(2026, 11, 1, 5, 45, tzinfo=UTC),
                2,
                datetime(2026, 11, 1, 6, tzinfo=UTC),
            ),
            (
                "Australia/Lord_Howe",
                datetime(2026, 10, 3, 15, 15, tzinfo=UTC),
                5,
                datetime(2026, 10, 3, 15, 30, tzinfo=UTC),
            ),
            (
                "Asia/Kathmandu",
                datetime(2026, 6, 1, 6, 30, tzinfo=UTC),
                25,
                datetime(2026, 6, 1, 6, 45, tzinfo=UTC),
            ),
            (
                "Asia/Kathmandu",
                datetime(2026, 6, 1, 6, 45, tzinfo=UTC),
                26,
                datetime(2026, 6, 1, 7, 15, tzinfo=UTC),
            ),
        )
        for zone, instant, slot, expected in cases:
            with self.subTest(zone=zone, instant=instant):
                schedule = [["sleep"] * 48 for _ in range(7)]
                schedule[expected.astimezone(ZoneInfo(zone)).weekday()][slot] = "home"
                ref, at = self.coordinator._next_schedule_transition(
                    schedule, instant.astimezone(ZoneInfo(zone)), "sleep"
                )
                self.assertEqual(ref, "home")
                self.assertEqual(at.astimezone(UTC), expected)

    def test_constant_schedule_has_no_transition_and_reads_only_boundaries(self):
        for zone in ("America/New_York", "Australia/Lord_Howe", "Asia/Kathmandu"):
            with (
                self.subTest(zone=zone),
                patch.object(
                    self.coordinator,
                    "_schedule_ref",
                    wraps=self.coordinator._schedule_ref,
                ) as read,
            ):
                self.assertEqual(
                    self.coordinator._next_schedule_transition(
                        [["home"] * 48 for _ in range(7)],
                        datetime(2026, 11, 1, 5, 15, tzinfo=UTC).astimezone(
                            ZoneInfo(zone)
                        ),
                        "home",
                    ),
                    (None, None),
                )
                self.assertLessEqual(read.call_count, 386)

    def test_cloud_stale_rounding_boundary_is_exact(self) -> None:
        data_end = datetime(2026, 7, 1, 12, tzinfo=UTC)
        threshold = timedelta(minutes=120, seconds=30)

        self.assertEqual(
            self.coordinator._lag_minutes(data_end + threshold, data_end),
            120,
        )
        self.assertEqual(
            self.coordinator._lag_minutes(
                data_end + threshold + timedelta(microseconds=1), data_end
            ),
            121,
        )
        self.assertEqual(
            self.coordinator._cloud_data_stale_deadline(data_end, 120),
            data_end + threshold + timedelta(microseconds=1),
        )

        self.assertEqual(
            self.coordinator.cloud_data_stale_threshold_minutes(21600),
            420,
        )
        self.assertEqual(
            self.coordinator.cloud_data_stale_threshold_minutes(300),
            120,
        )

    def test_extreme_future_source_timestamp_cannot_overflow_stale_deadline(self):
        self.assertEqual(
            self.coordinator._cloud_data_stale_deadline(
                datetime.max.replace(tzinfo=UTC), 120
            ),
            datetime.max.replace(tzinfo=UTC),
        )

    def test_next_local_midnight_tracks_dst_day_lengths(self) -> None:
        local_tz = ZoneInfo("America/New_York")

        before_spring = datetime(2026, 3, 8, 5, tzinfo=UTC)
        before_fall = datetime(2026, 11, 1, 4, tzinfo=UTC)

        self.assertEqual(
            self.coordinator._next_local_midnight(before_spring, local_tz),
            datetime(2026, 3, 9, 4, tzinfo=UTC),
        )
        self.assertEqual(
            self.coordinator._next_local_midnight(before_fall, local_tz),
            datetime(2026, 11, 2, 5, tzinfo=UTC),
        )

    def test_next_local_midnight_uses_first_valid_instant_after_midnight_gap(
        self,
    ) -> None:
        local_tz = ZoneInfo("Africa/Cairo")

        boundary = self.coordinator._next_local_midnight(
            datetime(2026, 4, 23, 12, tzinfo=UTC),
            local_tz,
        )

        self.assertEqual(boundary, datetime(2026, 4, 23, 22, tzinfo=UTC))
        self.assertEqual(
            boundary.astimezone(local_tz),
            datetime(2026, 4, 24, 1, tzinfo=local_tz),
        )

    def test_thermostat_metadata_filters_inactive_deleted_sensors_and_alerts(
        self,
    ) -> None:
        sensor_metadata = {
            10: _sensor_metadata(10, "Room Sensor B", "room_sensor_b"),
            11: _sensor_metadata(11, "Room Sensor C", "room_sensor_c", inactive=True),
            12: _sensor_metadata(12, "Room Sensor D", "room_sensor_d", deleted=True),
        }
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="main",
            name="Main",
        )

        metadata = self.coordinator._build_thermostat_metadata(
            (
                {
                    "id": 1,
                    "data_begin": "2026-07-01 00:00:00",
                    "data_end": "2026-07-01 12:00:00",
                    "alerts": [
                        {
                            "code": "filter",
                            "notificationType": "maintenance",
                            "severity": "low",
                            "text": "Replace filter",
                        },
                        {"code": "dismissed", "dismissed": True},
                    ],
                },
            ),
            sensor_metadata,
            datetime(2026, 7, 1, 13, 0, tzinfo=UTC),
            ZoneInfo("America/New_York"),
            (thermostat,),
        )[1]

        self.assertEqual(metadata.active_sensor_count, 1)
        self.assertEqual(metadata.data_lag_minutes, 60)
        self.assertEqual(metadata.active_alert_count, 1)
        self.assertEqual(metadata.active_alerts[0]["code"], "filter")

    def test_in_use_metadata_fails_closed_when_missing_or_invalid(self) -> None:
        sensor_metadata = self.coordinator._build_sensor_metadata(
            (
                {
                    "id": 10,
                    "thermostat_id": 1,
                    "name": "Room Sensor A",
                    "in_use": "not-a-boolean",
                },
                {
                    "id": 11,
                    "thermostat_id": 1,
                    "name": "Room Sensor B",
                    "in_use": "false",
                },
            )
        )
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="main",
            name="Main",
        )

        metadata = self.coordinator._build_thermostat_metadata(
            ({"id": 1},),
            sensor_metadata,
            datetime(2026, 7, 1, 13, 0, tzinfo=UTC),
            ZoneInfo("America/New_York"),
            (thermostat,),
        )[1]

        self.assertIsNone(sensor_metadata[10].in_use)
        self.assertFalse(sensor_metadata[11].in_use)
        self.assertIsNone(metadata.active_sensor_count)

        empty_snapshot = self.coordinator._build_thermostat_metadata(
            ({"id": 1},),
            {},
            datetime(2026, 7, 1, 13, 0, tzinfo=UTC),
            ZoneInfo("America/New_York"),
            (thermostat,),
        )[1]
        self.assertEqual(0, empty_snapshot.active_sensor_count)

    def test_filter_alert_guids_selects_active_filter_alerts_only(self) -> None:
        row = {
            "alerts": [
                {"guid": "main", "text": "Replace filter"},
                {"guid": "dismissed", "text": "Replace filter", "dismissed": True},
                {"guid": "maintenance", "text": "Schedule tune up"},
                {"guid": "equipment", "text": "Heating not working, check filter"},
                {"guid": "unknown", "code": "9999", "text": "Filter sensor fault"},
                {"guid": "code", "alertNumber": 3137, "text": "Reminder"},
                {"guid": "main", "text": "Replace filter"},
                {"text": "Replace filter"},
            ]
        }

        self.assertEqual(
            self.coordinator._filter_alert_guids(row),
            ("main", "code"),
        )

    def test_summary_window_start_covers_recent_runtime_and_filter_change(self) -> None:
        config = config_model.BeestatConfig(
            thermostats=(
                config_model.ConfiguredThermostat(
                    thermostat_id=1,
                    slug="main",
                    name="Main",
                ),
            ),
            sensors=(),
        )

        def filter_changed_date(_thermostat, _row):
            return date(2026, 6, 1), "beestat"

        coordinator = types.SimpleNamespace(_filter_changed_date=filter_changed_date)

        start = self.coordinator.BeestatRuntimeDataCoordinator._summary_window_start(
            coordinator,
            config,
            ({"id": 1},),
            date(2026, 7, 5),
        )

        self.assertEqual(start, date(2026, 6, 1))

    def test_import_error_marks_summary_attempt_failed(self) -> None:
        coordinator = types.SimpleNamespace(
            _client=types.SimpleNamespace(redact_error=lambda err: str(err)),
            async_update_listeners=lambda: None,
            _operation_errors={},
            _refresh_error_exc=None,
            import_record=ImportRecord(),
        )
        coordinator._publish_operation_errors = lambda: (
            self.coordinator.BeestatRuntimeDataCoordinator._publish_operation_errors(
                coordinator
            )
        )
        coordinator._async_record_error = lambda err, operation="refresh": (
            self.coordinator.BeestatRuntimeDataCoordinator._async_record_error(
                coordinator,
                err,
                operation,
            )
        )

        self.coordinator.BeestatRuntimeDataCoordinator.async_record_import_error(
            coordinator,
            RuntimeError("boom"),
        )

        self.assertEqual(coordinator.last_error, "boom")
        self.assertTrue(coordinator.import_record.failed)


class CoordinatorBoundaryReconcileTest(unittest.IsolatedAsyncioTestCase):
    """Validate pending boundary persistence across the real coordinator method."""

    def setUp(self) -> None:
        self.coordinator = coordinator

    async def test_manual_refresh_sanitizes_unexpected_update_error(self) -> None:
        secret = "private-response-detail"
        recorded_errors: list[Exception] = []

        async def fetch_runtime_data(**_kwargs):
            raise RuntimeError(secret)

        coordinator = types.SimpleNamespace(
            _async_fetch_runtime_data=fetch_runtime_data,
            _client=types.SimpleNamespace(
                redact_error=lambda err: (
                    f"Unexpected integration error ({type(err).__name__})"
                )
            ),
            async_set_update_error=recorded_errors.append,
        )
        update_failed = UpdateFailed

        with self.assertRaises(update_failed) as raised:
            await self.coordinator.BeestatRuntimeDataCoordinator._async_refresh_runtime(
                coordinator,
                skip_sync=False,
                summary_window=False,
            )

        self.assertEqual(raised.exception.translation_domain, "beestat_statistics")
        self.assertEqual(raised.exception.translation_key, "beestat_request_failed")
        self.assertIsNone(raised.exception.__cause__)
        self.assertEqual(recorded_errors, [raised.exception])
        self.assertNotIn(secret, str(recorded_errors[0]))

    async def test_periodic_refresh_translates_failures(self) -> None:
        secret = "private-response-detail"
        cases = (
            (
                self.coordinator.BeestatAuthError,
                ConfigEntryAuthFailed,
                "beestat_auth_failed",
            ),
            (RuntimeError, UpdateFailed, "beestat_request_failed"),
        )
        for source_error, expected_error, key in cases:
            with self.subTest(error=source_error):
                coordinator = types.SimpleNamespace(
                    _async_fetch_runtime_data=AsyncMock(
                        side_effect=source_error(secret)
                    ),
                    _client=types.SimpleNamespace(redact_error=lambda err: str(err)),
                )
                with self.assertRaises(expected_error) as raised:
                    coordinator_class = self.coordinator.BeestatRuntimeDataCoordinator
                    await coordinator_class._async_update_data(coordinator)

                self.assertEqual(
                    raised.exception.translation_domain, "beestat_statistics"
                )
                self.assertEqual(raised.exception.translation_key, key)
                self.assertIsNone(raised.exception.__cause__)
                self.assertNotIn(secret, str(raised.exception))
