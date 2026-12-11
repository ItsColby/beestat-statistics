"""Behavior of independent v3 mean rows and stable physical bindings."""

from __future__ import annotations

import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from custom_components.beestat_statistics import config_model
from custom_components.beestat_statistics import hourly_history_values as values
from custom_components.beestat_statistics import hourly_statistics as hourly
from custom_components.beestat_statistics.hourly_history_contract import (
    DESCRIPTOR_KEYS,
    REPRESENTATION_KEYS,
)
from custom_components.beestat_statistics.hourly_rows import finite_number


class HourlyHistoryValuesTest(unittest.TestCase):
    """Convert real builder output without changing source validity rules."""

    def setUp(self):
        self.start = datetime(2026, 7, 1, tzinfo=UTC)
        self.end = self.start + timedelta(hours=1)
        self.config = config_model.BeestatConfig(
            thermostats=(config_model.ConfiguredThermostat(1, "zone", "Zone"),),
            sensors=(
                config_model.ConfiguredSensor(
                    sensor_id=10,
                    slug="room",
                    name="Room",
                    thermostat_id=1,
                    thermostat_slug="zone",
                    include_temperature=True,
                    include_air_quality=True,
                    include_co2=True,
                    include_voc=True,
                    occupancy_entity_id="binary_sensor.room_occupancy",
                ),
            ),
        )

    def thermostat_rows(self, *, start=None, thermostat_id=1, **changes):
        return [
            {
                "timestamp": (
                    (start or self.start) + timedelta(minutes=5 * i)
                ).isoformat(),
                "thermostat_id": thermostat_id,
                "compressor_mode": "cool",
                "compressor_1": 90,
                "compressor_2": 0,
                "auxiliary_heat_1": 30,
                "auxiliary_heat_2": 0,
                "fan": 150,
                "accessory_type": "off",
                "accessory": 0,
                "indoor_humidity": 45,
                "outdoor_humidity": 60,
                "outdoor_temperature": 89,
                "setpoint_heat": 68,
                "setpoint_cool": 74,
                **changes,
            }
            for i in range(12)
        ]

    def sensor_rows(self, *, sensor_id=10, **changes):
        return [
            {
                "timestamp": (self.start + timedelta(minutes=5 * i)).isoformat(),
                "sensor_id": sensor_id,
                "temperature": 70 + i,
                "occupancy": i % 2 == 0,
                "air_quality": 30,
                "co2_concentration": 600,
                "voc_concentration": 75,
                **changes,
            }
            for i in range(12)
        ]

    def build(self, *, rows=None, sensors=None, end=None, config=None):
        config = config or self.config
        end = end or self.end
        result = hourly.build_hourly_statistics(
            {1: self.thermostat_rows()} if rows is None else rows,
            {10: self.sensor_rows()} if sensors is None else sensors,
            config,
            start=self.start,
            end=end,
            evaluated_at=end,
            source_end_by_thermostat={
                item.thermostat_id: end - timedelta(minutes=5)
                for item in config.thermostats
            },
        )
        resources = {}
        for item in result:
            base = item.statistic_id
            thermostat = next(
                (
                    item
                    for item in config.thermostats
                    if base.startswith(f"beestat:{item.slug}_")
                ),
                None,
            )
            if thermostat is not None:
                resources[item.statistic_id] = {
                    "thermostat_id": thermostat.thermostat_id,
                    "sensor_id": None,
                    "quantity": base.removeprefix(f"beestat:{thermostat.slug}_"),
                }
            else:
                sensor = next(
                    item
                    for item in config.sensors
                    if base.startswith(f"beestat:{item.slug}_")
                )
                resources[item.statistic_id] = {
                    "thermostat_id": sensor.thermostat_id,
                    "sensor_id": sensor.sensor_id,
                    "quantity": base.removeprefix(f"beestat:{sensor.slug}_"),
                }
        return result, resources

    def convert(self, **kwargs):
        series, resources = self.build(**kwargs)
        return values.build_history_series(series, resources)

    def item(self, result, quantity, *, sensor=False):
        return next(
            item
            for item in result
            if item.descriptor["quantity"] == quantity
            and (item.descriptor["sensor_id"] is not None) == sensor
        )

    def test_first_ready_hour_after_gap_has_its_own_amount_without_predecessor(self):
        rows = self.thermostat_rows()[:-1] + self.thermostat_rows(start=self.end)
        item = self.item(
            self.convert(rows={1: rows}, end=self.end + timedelta(hours=1)),
            "fan_runtime_hours",
        )
        self.assertEqual(
            [bucket.reason for bucket in item.hours], ["missing_slots", "ready"]
        )
        self.assertIsNone(item.hours[0].values)
        self.assertEqual(item.hours[1].values, {"mean": 50.0})
        self.assertEqual(
            item.hours[1].values["mean"]
            * item.descriptor["representation"]["logical_multiplier"],
            0.5,
        )

    def test_heat_can_exceed_one_hour_and_zero_is_a_valid_observation(self):
        result = self.convert(
            rows={
                1: self.thermostat_rows(
                    compressor_mode="heat",
                    compressor_1=300,
                    auxiliary_heat_1=150,
                    fan=0,
                )
            }
        )
        heat = self.item(result, "heat_runtime_hours")
        self.assertEqual(heat.hours[0].values, {"mean": 150.0})
        self.assertEqual(heat.statistic_id, "beestat:zone_heat_runtime_rate_hourly_v3")
        self.assertEqual(heat.metadata["unit_of_measurement"], "%")
        self.assertEqual(heat.metadata["unit_class"], "unitless")
        self.assertEqual(
            self.item(result, "fan_runtime_hours").hours[0].values, {"mean": 0.0}
        )
        self.assertEqual(
            self.item(result, "cool_runtime_hours").hours[0].values, {"mean": 0.0}
        )

    def test_temperature_departure_is_delta_and_degree_day_math_is_unchanged(self):
        for temperature, quantity, departure in (
            (89, "cooling_degree_days", 24),
            (41, "heating_degree_days", 24),
            (65, "heating_degree_days", 0),
        ):
            with self.subTest(temperature=temperature):
                source, resources = self.build(
                    rows={1: self.thermostat_rows(outdoor_temperature=temperature)}
                )
                converted = self.item(
                    values.build_history_series(source, resources), quantity
                )
                before = next(
                    item
                    for item in source
                    if item.statistic_id.endswith(f"_{quantity}")
                )
                self.assertEqual(converted.hours[0].values, {"mean": departure})
                self.assertEqual(converted.metadata["unit_class"], "temperature_delta")
                self.assertEqual(converted.metadata["unit_of_measurement"], "°F")
                self.assertEqual(converted.descriptor["logical_unit"], "°F·day")
                self.assertAlmostEqual(
                    converted.hours[0].values["mean"] / 24,
                    before.hours[0].values["increment"],
                )
                self.assertTrue(
                    converted.statistic_id.endswith("_temperature_departure_hourly_v3")
                )

    def test_measurement_extrema_and_quantity_specific_invalidity_are_preserved(self):
        rows = self.thermostat_rows()
        rows[-1]["fan"] = True
        result = self.convert(rows={1: rows})
        self.assertEqual(
            self.item(result, "temperature", sensor=True).hours[0].values,
            {"mean": 75.5, "min": 70.0, "max": 81.0},
        )
        fan = self.item(result, "fan_runtime_hours").hours[0]
        self.assertEqual(
            (fan.valid_slots, fan.invalid_slots, fan.reason), (11, 1, "invalid_slots")
        )
        self.assertIsNone(fan.values)
        self.assertEqual(
            self.item(result, "cool_runtime_hours").hours[0].reason, "ready"
        )

    def test_quantity_denominator_includes_voc_and_keeps_optional_rules_unchanged(
        self,
    ):
        config = config_model.BeestatConfig(
            thermostats=tuple(
                config_model.ConfiguredThermostat(i, f"zone{i}", f"Zone {i}")
                for i in (1, 2)
            ),
            sensors=tuple(
                config_model.ConfiguredSensor(
                    sensor_id=i,
                    slug=f"room{i}",
                    name=f"Room {i}",
                    thermostat_id=1 if i < 14 else 2,
                    thermostat_slug="zone1" if i < 14 else "zone2",
                    include_temperature=True,
                    include_air_quality=i == 10,
                    include_co2=i == 10,
                    include_voc=i == 10,
                    occupancy_entity_id=f"binary_sensor.room{i}_occupancy",
                )
                for i in range(10, 17)
            ),
        )
        source, resources = self.build(
            config=config,
            rows={i: self.thermostat_rows(thermostat_id=i) for i in (1, 2)},
            sensors={i: self.sensor_rows(sensor_id=i) for i in range(10, 17)},
        )
        preimage = deepcopy(source)
        result = values.build_history_series(source, resources)
        voc = self.item(result, "voc_concentration", sensor=True)
        self.assertEqual(voc.hours[0].values, {"mean": 75, "min": 75, "max": 75})
        self.assertIsNone(voc.blocked_reason)
        for item in result:
            self.assertEqual(set(item.descriptor), DESCRIPTOR_KEYS)
            self.assertEqual(
                set(item.descriptor["representation"]), REPRESENTATION_KEYS
            )
        self.assertTrue(
            all(
                not item.metadata["has_sum"] and item.metadata["mean_type"] == 1
                for item in result
            )
        )
        self.assertEqual(source, preimage)
        self.assertFalse(
            any(
                item.descriptor["quantity"] == "cool_stage_2_runtime_hours"
                for item in result
            )
        )

    def test_unmapped_daily_exception_does_not_accept_malformed_sensor_identity(self):
        source, resources = self.build()
        for malformed in (
            {"sensor_id": True, "thermostat_id": None, "quantity": "temperature"},
            {"sensor_id": 10, "quantity": "temperature"},
        ):
            changed = deepcopy(resources)
            changed["beestat:room_temperature"] = malformed
            with (
                self.subTest(resource=malformed),
                self.assertRaisesRegex(ValueError, "quantity_identity_invalid"),
            ):
                values.build_history_series(source, changed)

    def test_duplicate_physical_identity_fails_closed(self):
        source, resources = self.build()
        with self.assertRaisesRegex(ValueError, "identity_ambiguous"):
            values.build_history_series((source[0], source[0]), resources)

    def test_finite_number_accepts_only_finite_real_numbers(self):
        self.assertEqual(finite_number(3), 3.0)
        self.assertEqual(finite_number(-1.5), -1.5)
        for value in (True, "1", None, float("nan"), float("inf"), 10**400):
            with self.subTest(value=value):
                self.assertIsNone(finite_number(value))
