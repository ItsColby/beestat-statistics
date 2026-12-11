"""Tests for native binary sensor helper logic."""

from __future__ import annotations

import types
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from custom_components.beestat_statistics import (
    binary_sensor,
    config_model,
    coordinator,
    entity,
)
from custom_components.beestat_statistics.import_status import (
    ImportRecord,
    ImportResult,
)


class BinarySensorHelpersTest(unittest.TestCase):
    """Validate dependency-light binary sensor behavior."""

    def setUp(self) -> None:
        self.enterContext(
            patch.object(
                entity.dr,
                "async_get",
                return_value=types.SimpleNamespace(
                    async_get=lambda device_id: types.SimpleNamespace(id=device_id)
                ),
            )
        )

    def test_binary_sensors_separate_advisory_and_problem_states(self) -> None:
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="main",
            name="Main",
            device_id="thermostat-device-id",
            filter_lifetime_runtime_hours=250,
            filter_max_age_days=90,
            filter_notice_days=7,
        )
        sensor = config_model.ConfiguredSensor(
            sensor_id=10,
            slug="room_sensor_c",
            name="Room Sensor C",
            thermostat_id=1,
            thermostat_slug="main",
            include_temperature=True,
            include_air_quality=False,
            include_co2=False,
            include_voc=False,
            device_id="sensor-device-id",
        )
        data = coordinator.BeestatRuntimeData(
            config=config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=(sensor,),
            ),
            fetched_at=datetime(2026, 7, 5, tzinfo=UTC),
            projected_at=datetime(2026, 7, 5, tzinfo=UTC),
            sync_success_at=None,
            metadata_sync_success_at=None,
            summary_rows=(),
            summary_rows_full=True,
            summary_window_start=None,
            summary_window_end=None,
            thermostat_rows=(),
            sensor_rows=(),
            thermostats={
                1: coordinator.ThermostatRuntimeSummary(
                    latest_date=date(2026, 7, 3),
                    lag_days=2,
                    filter_changed_date=date(2026, 6, 18),
                    filter_changed_source="native",
                    filter_runtime_hours=200,
                    recent_runtime_hours_per_day=10,
                )
            },
            thermostat_metadata={
                1: coordinator.ThermostatMetadata(
                    data_begin=None,
                    data_end=datetime(2026, 7, 5, 11, tzinfo=UTC),
                    data_lag_minutes=480,
                    current_climate_ref=None,
                    current_climate_name=None,
                    scheduled_climate_ref=None,
                    scheduled_climate_name=None,
                    next_scheduled_climate_ref=None,
                    next_scheduled_climate_name=None,
                    next_scheduled_at=None,
                    schedule_profiles=(),
                    active_sensor_count=1,
                    current_profile_sensors=(
                        coordinator.ProfileSensorReference("rs:1:1", "Room Sensor C"),
                    ),
                    active_alert_count=1,
                    active_alerts=(
                        {
                            "code": "filter",
                            "type": "thermostat",
                            "severity": None,
                            "text": "Replace your filter",
                        },
                    ),
                )
            },
            sensor_metadata={
                10: coordinator.SensorMetadata(
                    sensor_id=10,
                    thermostat_id=1,
                    name="Room Sensor C",
                    identifier=None,
                    sensor_type="ecobee_remote_sensor",
                    in_use=True,
                    inactive=False,
                    deleted=False,
                )
            },
            thermostat_settings={
                1: coordinator.ThermostatSettingsSnapshot(
                    source_details={},
                    settings={
                        "autoAway": True,
                        "followMeComfort": False,
                        "smartCirculation": True,
                        "disablePreHeating": False,
                        "disablePreCooling": True,
                        "hotTempAlertEnabled": True,
                        "coldTempAlertEnabled": False,
                        "wifiOfflineAlert": True,
                        "serviceRemindMe": True,
                    },
                    audio={"microphoneEnabled": False},
                )
            },
        )
        fake_coordinator = _FakeCoordinator(data)
        import_result = ImportResult(
            imported_series=1,
            imported_rows=2,
            source_rows=3,
            skipped_windows=1,
            skipped_runtime_thermostat_windows=0,
            skipped_runtime_sensor_windows=1,
            skipped_window_examples=(
                {
                    "resource": "runtime_sensor",
                    "start": "2026-07-01 00:00:00",
                    "end": "2026-07-02 00:00:00",
                },
            ),
            summary_mode="full",
            summary_window_start=None,
            summary_window_end=None,
            summary_overlap_days=None,
            summary_fallback_reason=None,
            cumulative_seed_count=0,
            hourly_blocked_reason="pending",
            coverage_incomplete=True,
        )
        fake_coordinator.import_record = ImportRecord(result=import_result)

        entities = binary_sensor._build_entities(fake_coordinator)
        by_key = {
            entity._attr_translation_key: entity
            for entity in entities
            if getattr(entity, "_attr_translation_key", None)
        }

        self.assertTrue(by_key["active_alert"].is_on)
        self.assertFalse(by_key["equipment_alert"].is_on)
        metadata = data.thermostat_metadata[1]
        for active_alerts, equipment_on in (
            (({"code": "1028"},), False),
            (({"code": "1029"},), False),
            (({"code": "1028"}, {"code": "9999"}), True),
            (
                ({"code": "1028"}, {"code": "1006", "text": "Problem with cooling"}),
                True,
            ),
        ):
            with self.subTest(active_alerts=active_alerts):
                data.thermostat_metadata[1] = replace(
                    metadata,
                    active_alert_count=len(active_alerts),
                    active_alerts=active_alerts,
                )
                self.assertTrue(by_key["active_alert"].is_on)
                self.assertEqual(by_key["equipment_alert"].is_on, equipment_on)
        data.thermostat_metadata[1] = metadata
        self.assertFalse(by_key["filter_due"].is_on)
        self.assertTrue(by_key["filter_due_soon"].is_on)
        self.assertTrue(by_key["runtime_summary_stale"].is_on)
        cloud_stale = by_key["cloud_data_stale"]
        self.assertTrue(cloud_stale.is_on)
        self.assertEqual(
            cloud_stale.extra_state_attributes,
            {"lag_minutes": 480, "threshold_minutes": 420},
        )
        for lag, stale in ((420, False), (421, True)):
            with self.subTest(lag=lag):
                fake_coordinator.data = replace(
                    data,
                    thermostat_metadata={1: replace(metadata, data_lag_minutes=lag)},
                )
                self.assertEqual(cloud_stale.is_on, stale)
        self.assertFalse(by_key["homekit_mapping_incomplete"].is_on)
        self.assertTrue(by_key["auto_away_enabled"].is_on)
        self.assertFalse(by_key["follow_me_enabled"].is_on)
        self.assertTrue(by_key["smart_circulation_enabled"].is_on)
        self.assertTrue(by_key["preheating_enabled"].is_on)
        self.assertFalse(by_key["precooling_enabled"].is_on)
        self.assertTrue(by_key["hot_temperature_alert_enabled"].is_on)
        self.assertFalse(by_key["cold_temperature_alert_enabled"].is_on)
        self.assertTrue(by_key["wifi_offline_alert_enabled"].is_on)
        self.assertTrue(by_key["service_reminder_enabled"].is_on)
        self.assertFalse(by_key["microphone_enabled"].is_on)
        sensor_in_use = by_key["sensor_in_use"]
        self.assertTrue(sensor_in_use.available)
        self.assertTrue(sensor_in_use.is_on)
        fake_coordinator.data = replace(
            data,
            sensor_metadata={
                10: replace(data.sensor_metadata[10], in_use=None),
            },
        )
        self.assertTrue(sensor_in_use.available)
        self.assertIsNone(sensor_in_use.is_on)
        sensor_metadata = data.sensor_metadata[10]
        for rows in (
            {},
            {10: replace(sensor_metadata, inactive=True)},
            {10: replace(sensor_metadata, deleted=True)},
        ):
            with self.subTest(rows=rows):
                fake_coordinator.data = replace(data, sensor_metadata=rows)
                self.assertFalse(sensor_in_use.available)
        fake_coordinator.data = data
        self.assertEqual(
            by_key["statistics_import_partial"].extra_state_attributes[
                "last_import_skipped_window_examples"
            ],
            [
                {
                    "resource": "runtime_sensor",
                    "start": "2026-07-01 00:00:00",
                    "end": "2026-07-02 00:00:00",
                }
            ],
        )

        partial = by_key["statistics_import_partial"]
        self.assertTrue(partial.is_on)
        self.assertTrue(
            partial.extra_state_attributes["last_import_hourly_coverage_incomplete"]
        )
        self.assertEqual(
            partial.extra_state_attributes["last_import_hourly_blocked_reason"],
            "pending",
        )
        fake_coordinator.import_record = ImportRecord(
            result=replace(import_result, hourly_blocked_reason=None)
        )
        self.assertIsNone(
            partial.extra_state_attributes["last_import_hourly_blocked_reason"]
        )

    def test_filter_due_sensor_uses_latest_thermostat_options(self) -> None:
        old = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="main",
            name="Main",
            filter_lifetime_runtime_hours=1000,
            filter_max_age_days=1,
        )
        summary = coordinator.ThermostatRuntimeSummary(
            latest_date=date(2026, 7, 5),
            lag_days=0,
            filter_changed_date=date(2026, 7, 3),
            filter_changed_source="native",
            filter_runtime_hours=10,
            recent_runtime_hours_per_day=1,
        )
        now = datetime(2026, 7, 5, tzinfo=UTC)
        fake_coordinator, entity = self._filter_due_entity(
            old,
            summary,
            fetched_at=now,
            projected_at=now,
        )
        self.assertTrue(entity.is_on)

        current = replace(old, filter_max_age_days=90)
        fake_coordinator.data = replace(
            fake_coordinator.data,
            config=config_model.BeestatConfig(
                thermostats=(current,),
                sensors=(),
            ),
        )

        self.assertFalse(entity.is_on)

    def test_filter_due_sensor_uses_local_projection_date(self) -> None:
        thermostat = config_model.ConfiguredThermostat(
            thermostat_id=1,
            slug="zone_a",
            name="Zone A",
            filter_max_age_days=1,
        )
        summary = coordinator.ThermostatRuntimeSummary(
            latest_date=date(2026, 7, 5),
            lag_days=1,
            filter_changed_date=date(2026, 7, 5),
            filter_changed_source="native",
            filter_runtime_hours=0,
            recent_runtime_hours_per_day=1,
        )
        fake_coordinator, entity = self._filter_due_entity(
            thermostat,
            summary,
            fetched_at=datetime(2026, 7, 5, 12, tzinfo=UTC),
            projected_at=datetime(2026, 7, 6, 3, tzinfo=UTC),
        )

        self.assertFalse(entity.is_on)
        fake_coordinator.data = replace(
            fake_coordinator.data, projected_at=datetime(2026, 7, 6, 4, tzinfo=UTC)
        )
        self.assertTrue(entity.is_on)

    def _filter_due_entity(
        self, thermostat, summary, *, fetched_at: datetime, projected_at: datetime
    ):
        data = coordinator.BeestatRuntimeData(
            config=config_model.BeestatConfig(
                thermostats=(thermostat,),
                sensors=(),
            ),
            fetched_at=fetched_at,
            projected_at=projected_at,
            sync_success_at=None,
            metadata_sync_success_at=None,
            summary_rows=(),
            summary_rows_full=True,
            summary_window_start=None,
            summary_window_end=None,
            thermostat_rows=(),
            sensor_rows=(),
            thermostats={1: summary},
            thermostat_metadata={},
            sensor_metadata={},
        )
        fake_coordinator = _FakeCoordinator(data)
        entity = binary_sensor.BeestatFilterDueProblemBinarySensor(
            fake_coordinator,
            thermostat,
        )
        return fake_coordinator, entity


class _FakeCoordinator:
    def __init__(self, data) -> None:
        self.data = data
        self.hass = object()
        self.last_update_success = True
        self.local_tz = ZoneInfo("America/New_York")
        self.cloud_data_stale_threshold_minutes = 420
        self.import_record = ImportRecord()
