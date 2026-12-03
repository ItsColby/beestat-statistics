"""Native Beestat comfort-profile binary sensors."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .alerts import active_alert_examples, classify_active_alerts
from .config_model import ConfiguredSensor, ConfiguredThermostat
from .config_rows import isoformat_or_none
from .const import (
    sensor_entity_unique_id,
    thermostat_entity_unique_id,
)
from .coordinator import (
    BeestatRuntimeData,
    BeestatRuntimeDataCoordinator,
    SensorMetadata,
    ThermostatMetadata,
    ThermostatRuntimeSummary,
)
from .entity import (
    async_add_new_entities,
    link_entity_to_device,
    mapping_summary,
    room_sensor_device_info,
    service_device_info,
    thermostat_device_info,
)
from .filter_forecast import FilterForecast, build_filter_forecast
from .runtime import BeestatStatisticsConfigEntry
from .thermostat_settings import audio_boolean_setting, boolean_setting

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.helpers.device_registry import DeviceInfo

    from .thermostat_settings import ThermostatSettingsSnapshot

PARALLEL_UPDATES = 0

_THERMOSTAT_SETTING_BINARY_SENSORS: tuple[tuple[str, str, bool], ...] = (
    ("auto_away_enabled", "autoAway", False),
    ("follow_me_enabled", "followMeComfort", False),
    (
        "smart_circulation_enabled",
        "smartCirculation",
        False,
    ),
    ("preheating_enabled", "disablePreHeating", True),
    ("precooling_enabled", "disablePreCooling", True),
    (
        "hot_temperature_alert_enabled",
        "hotTempAlertEnabled",
        False,
    ),
    (
        "cold_temperature_alert_enabled",
        "coldTempAlertEnabled",
        False,
    ),
    (
        "wifi_offline_alert_enabled",
        "wifiOfflineAlert",
        False,
    ),
    ("service_reminder_enabled", "serviceRemindMe", False),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BeestatStatisticsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Beestat comfort-profile binary sensors from a config entry."""

    async_add_new_entities(entry, async_add_entities, _build_entities)


def _build_entities(
    coordinator: BeestatRuntimeDataCoordinator,
) -> list[BinarySensorEntity]:
    data = coordinator.data
    if data is None:
        return []
    entities: list[BinarySensorEntity] = [
        BeestatImportPartialProblemBinarySensor(coordinator),
        BeestatHomeKitMappingIncompleteProblemBinarySensor(coordinator),
    ]
    entities.extend(
        BeestatSensorInUseBinarySensor(coordinator, sensor)
        for sensor in data.config.sensors
    )
    entities.extend(
        BeestatThermostatAlertProblemBinarySensor(
            coordinator,
            thermostat,
        )
        for thermostat in data.config.thermostats
    )
    entities.extend(
        BeestatEquipmentAlertProblemBinarySensor(coordinator, thermostat)
        for thermostat in data.config.thermostats
    )
    entities.extend(
        BeestatFilterDueProblemBinarySensor(coordinator, thermostat)
        for thermostat in data.config.thermostats
    )
    entities.extend(
        BeestatFilterDueSoonProblemBinarySensor(coordinator, thermostat)
        for thermostat in data.config.thermostats
    )
    entities.extend(
        BeestatRuntimeStaleProblemBinarySensor(coordinator, thermostat)
        for thermostat in data.config.thermostats
    )
    entities.extend(
        BeestatCloudDataStaleProblemBinarySensor(coordinator, thermostat)
        for thermostat in data.config.thermostats
    )
    entities.extend(
        BeestatThermostatSettingBinarySensor(
            coordinator,
            thermostat,
            translation_key=key,
            setting_key=setting_key,
            inverted=inverted,
            read_setting=boolean_setting,
        )
        for thermostat in data.config.thermostats
        for key, setting_key, inverted in _THERMOSTAT_SETTING_BINARY_SENSORS
    )
    entities.extend(
        BeestatThermostatSettingBinarySensor(
            coordinator,
            thermostat,
            translation_key="microphone_enabled",
            setting_key="microphoneEnabled",
            inverted=False,
            read_setting=audio_boolean_setting,
        )
        for thermostat in data.config.thermostats
    )
    return entities


class _ThermostatBinarySensor(
    CoordinatorEntity[BeestatRuntimeDataCoordinator],
    BinarySensorEntity,
):
    """Attach thermostat binary diagnostics to their configured device."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # The translation key is also the persisted unique-ID suffix: renaming it
    # orphans the registry entry (see the persisted-ID test).
    _attr_translation_key: str

    def __init__(
        self,
        coordinator: BeestatRuntimeDataCoordinator,
        thermostat: ConfiguredThermostat,
    ) -> None:
        super().__init__(coordinator)
        link_entity_to_device(self, coordinator.hass, thermostat.device_id)
        self._thermostat = thermostat
        self._attr_unique_id = thermostat_entity_unique_id(
            thermostat.thermostat_id, self._attr_translation_key
        )

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return the Beestat thermostat device."""

        return thermostat_device_info(self._thermostat)


class BeestatThermostatSettingBinarySensor(_ThermostatBinarySensor):
    """Expose one useful read-only Ecobee setting without making it routine UI."""

    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: BeestatRuntimeDataCoordinator,
        thermostat: ConfiguredThermostat,
        *,
        translation_key: str,
        setting_key: str,
        inverted: bool,
        read_setting: Callable[[ThermostatSettingsSnapshot, str], bool | None],
    ) -> None:
        self._attr_translation_key = translation_key
        super().__init__(coordinator, thermostat)
        self._setting_key = setting_key
        self._inverted = inverted
        self._read_setting = read_setting

    @property
    def available(self) -> bool:
        """Return whether the exact boolean is in the allow-listed snapshot."""

        return super().available and self._source_value is not None

    @property
    def is_on(self) -> bool | None:
        """Return the effective enabled state, inverting disable flags."""

        value = self._source_value
        if value is None:
            return None
        return not value if self._inverted else value

    @property
    def _source_value(self) -> bool | None:
        data = self.coordinator.data
        if (
            data is None
            or (
                snapshot := data.thermostat_settings.get(self._thermostat.thermostat_id)
            )
            is None
        ):
            return None
        return self._read_setting(snapshot, self._setting_key)


class BeestatImportPartialProblemBinarySensor(
    CoordinatorEntity[BeestatRuntimeDataCoordinator],
    BinarySensorEntity,
):
    """Expose partial Recorder import passes as a native diagnostic problem."""

    _attr_has_entity_name = True
    _attr_translation_key = "statistics_import_partial"
    _attr_unique_id = "statistics_import_partial"
    _attr_device_class: BinarySensorDeviceClass | None = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset(
        {
            "last_import_hourly_blocked_reason",
            "last_import_hourly_coverage_incomplete",
            "last_import_skipped_runtime_sensor_windows",
            "last_import_skipped_runtime_thermostat_windows",
            "last_import_skipped_windows",
            "last_import_skipped_window_examples",
        }
    )

    @property
    def device_info(self) -> DeviceInfo:
        """Return the Beestat service device."""

        return service_device_info()

    @property
    def available(self) -> bool:
        """Return if an import result has been recorded."""

        return self.coordinator.last_import_partial is not None

    @property
    def is_on(self) -> bool | None:
        """Return true when the last import skipped windows or hourly coverage."""

        return self.coordinator.last_import_partial

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Return the skipped-window and hourly-coverage causes of the last import."""

        writers = self.coordinator.last_import_writers or {}
        return {
            "last_import_hourly_coverage_incomplete": (
                self.coordinator.last_import_hourly_coverage_incomplete
            ),
            "last_import_hourly_blocked_reason": writers.get("hourly_blocked_reason"),
            "last_import_skipped_windows": (
                self.coordinator.last_import_skipped_windows
            ),
            "last_import_skipped_runtime_thermostat_windows": (
                self.coordinator.last_import_skipped_runtime_thermostat_windows
            ),
            "last_import_skipped_runtime_sensor_windows": (
                self.coordinator.last_import_skipped_runtime_sensor_windows
            ),
            "last_import_skipped_window_examples": list(
                self.coordinator.last_import_skipped_window_examples
            ),
        }


class BeestatHomeKitMappingIncompleteProblemBinarySensor(
    CoordinatorEntity[BeestatRuntimeDataCoordinator],
    BinarySensorEntity,
):
    """Expose whether any discovered Beestat devices are not HomeKit-backed."""

    _attr_has_entity_name = True
    _attr_translation_key = "homekit_mapping_incomplete"
    _attr_unique_id = "homekit_mapping_incomplete"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset(
        {
            "local_room_sensor_count",
            "local_thermostat_count",
            "mapped_room_sensor_count",
            "mapped_thermostat_count",
            "room_sensor_count",
            "thermostat_count",
            "unmapped_room_sensor_count",
            "unmapped_thermostat_count",
        }
    )

    @property
    def device_info(self) -> DeviceInfo:
        """Return the Beestat service device."""

        return service_device_info()

    @property
    def available(self) -> bool:
        """Return if Beestat runtime data is currently available."""

        return super().available and self.coordinator.data is not None

    @property
    def is_on(self) -> bool | None:
        """Return true when at least one Beestat device lacks a local mapping."""

        data = self.coordinator.data
        if data is None:
            return None
        summary = mapping_summary(data)
        return bool(
            summary["unmapped_thermostat_count"]
            or summary["unmapped_room_sensor_count"]
        )

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        """Return compact HomeKit mapping counts."""

        data = self.coordinator.data
        if data is None:
            return None
        return mapping_summary(data)


class BeestatSensorInUseBinarySensor(
    CoordinatorEntity[BeestatRuntimeDataCoordinator],
    BinarySensorEntity,
):
    """Expose Beestat's per-sensor in-use metadata without reinterpreting it."""

    _attr_has_entity_name = True
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset(
        {
            "beestat_name",
            "sensor_type",
        }
    )

    def __init__(
        self,
        coordinator: BeestatRuntimeDataCoordinator,
        sensor: ConfiguredSensor,
    ) -> None:
        super().__init__(coordinator)
        link_entity_to_device(self, coordinator.hass, sensor.device_id)
        self._sensor = sensor
        self._attr_translation_key = "sensor_in_use"
        self._attr_unique_id = sensor_entity_unique_id(
            sensor.sensor_id, "sensor_in_use"
        )
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return the Beestat room-sensor device."""

        return room_sensor_device_info(self._sensor)

    @property
    def available(self) -> bool:
        """Return if the sensor metadata is currently available."""

        metadata = self._metadata
        return (
            super().available
            and metadata is not None
            and not metadata.deleted
            and not metadata.inactive
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether Beestat reports this sensor as in use."""

        metadata = self._metadata
        if metadata is None or metadata.in_use is None:
            return None
        return metadata.in_use and not metadata.deleted and not metadata.inactive

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return compact Beestat source metadata."""

        metadata = self._metadata
        if metadata is None:
            return None
        return {
            "beestat_name": metadata.name,
            "sensor_type": metadata.sensor_type,
        }

    @property
    def _metadata(self) -> SensorMetadata | None:
        data = self.coordinator.data
        if data is None:
            return None
        return data.sensor_metadata.get(self._sensor.sensor_id)


class _ThermostatMetadataBinarySensor(_ThermostatBinarySensor):
    """Expose a diagnostic based on cached thermostat metadata."""

    @property
    def available(self) -> bool:
        """Return if Beestat thermostat metadata is available."""

        return super().available and self._metadata is not None

    @property
    def _metadata(self) -> ThermostatMetadata | None:
        data: BeestatRuntimeData | None = self.coordinator.data
        if data is None:
            return None
        return data.thermostat_metadata.get(self._thermostat.thermostat_id)


class BeestatThermostatAlertProblemBinarySensor(_ThermostatMetadataBinarySensor):
    """Expose whether Beestat/Ecobee reports any active thermostat alert."""

    _attr_translation_key = "active_alert"
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset(
        {
            "active_alert_count",
            "active_alerts",
            "alert_category",
        }
    )

    @property
    def is_on(self) -> bool | None:
        """Return true when Beestat reports any active thermostat alert."""

        metadata = self._metadata
        if metadata is None:
            return None
        return metadata.active_alert_count > 0

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Return active Beestat alert details."""

        metadata = self._metadata
        if metadata is None:
            return None
        return {
            "active_alert_count": metadata.active_alert_count,
            "alert_category": classify_active_alerts(metadata.active_alerts),
            "active_alerts": active_alert_examples(metadata.active_alerts),
        }


class BeestatEquipmentAlertProblemBinarySensor(
    BeestatThermostatAlertProblemBinarySensor
):
    """Expose equipment-looking Beestat/Ecobee alerts as HA problems."""

    _attr_translation_key = "equipment_alert"
    _attr_device_class: BinarySensorDeviceClass | None = BinarySensorDeviceClass.PROBLEM
    _attr_entity_registry_enabled_default = True

    @property
    def is_on(self) -> bool | None:
        """Return true when an active alert looks equipment-related."""

        metadata = self._metadata
        if metadata is None:
            return None
        return classify_active_alerts(metadata.active_alerts) in {
            "equipment",
            "unknown",
        }


class BeestatFilterDueProblemBinarySensor(_ThermostatBinarySensor):
    """Expose whether the thermostat filter is due now."""

    _attr_translation_key = "filter_due"
    _attr_device_class: BinarySensorDeviceClass | None = BinarySensorDeviceClass.PROBLEM
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset(
        {
            "changed_source",
            "days_remaining",
            "due_date",
            "notice_days",
            "remaining_runtime_hours",
        }
    )

    @property
    def available(self) -> bool:
        """Return if the filter forecast is currently available."""

        forecast = self._forecast
        return super().available and forecast is not None

    @property
    def is_on(self) -> bool | None:
        """Return the observed due state, retaining uncertain exposure as unknown."""

        forecast = self._forecast
        return forecast.due if forecast is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Return filter due context."""

        forecast = self._forecast
        if forecast is None:
            return None
        return {
            "changed_source": forecast.changed_source,
            "days_remaining": forecast.days_remaining,
            "due_date": isoformat_or_none(forecast.due_date),
            "notice_days": forecast.notice_days,
            "remaining_runtime_hours": forecast.remaining_runtime_hours,
        }

    @property
    def _forecast(self) -> FilterForecast | None:
        data: BeestatRuntimeData | None = self.coordinator.data
        if data is None:
            return None
        thermostat = next(
            (
                current
                for current in data.config.thermostats
                if current.thermostat_id == self._thermostat.thermostat_id
            ),
            None,
        )
        if thermostat is None:
            return None
        today = data.projected_at.astimezone(self.coordinator.local_tz).date()
        return build_filter_forecast(
            thermostat,
            data.thermostats.get(self._thermostat.thermostat_id),
            today=today,
        )


class BeestatFilterDueSoonProblemBinarySensor(BeestatFilterDueProblemBinarySensor):
    """Expose when a thermostat filter is inside the notice window."""

    _attr_translation_key = "filter_due_soon"
    _attr_device_class = None

    @property
    def is_on(self) -> bool | None:
        """Return the independent projected notice state, including overdue dates."""

        forecast = self._forecast
        if forecast is None:
            return None
        return forecast.due_soon


class BeestatRuntimeStaleProblemBinarySensor(_ThermostatBinarySensor):
    """Expose stale Beestat runtime summaries as a diagnostic problem."""

    _attr_translation_key = "runtime_summary_stale"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _unrecorded_attributes = frozenset({"lag_days", "threshold_days"})

    @property
    def available(self) -> bool:
        """Return if Beestat runtime summary data is available."""

        return super().available and self._summary is not None

    @property
    def is_on(self) -> bool | None:
        """Return true when the latest summary is more than one day stale."""

        summary = self._summary
        if summary is None or summary.lag_days is None:
            return None
        return summary.lag_days > 1

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Return stale-runtime diagnostic context."""

        summary = self._summary
        if summary is None:
            return None
        return {"lag_days": summary.lag_days, "threshold_days": 1}

    @property
    def _summary(self) -> ThermostatRuntimeSummary | None:
        data: BeestatRuntimeData | None = self.coordinator.data
        if data is None:
            return None
        return data.thermostats.get(self._thermostat.thermostat_id)


class BeestatCloudDataStaleProblemBinarySensor(_ThermostatMetadataBinarySensor):
    """Expose stale Beestat cloud data windows as a diagnostic problem."""

    _attr_translation_key = "cloud_data_stale"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _unrecorded_attributes = frozenset({"lag_minutes", "threshold_minutes"})

    @property
    def is_on(self) -> bool | None:
        """Return true when cloud data exceeds the configured cadence envelope."""

        metadata = self._metadata
        if metadata is None or metadata.data_lag_minutes is None:
            return None
        return (
            metadata.data_lag_minutes
            > self.coordinator.cloud_data_stale_threshold_minutes
        )

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Return cloud-stale diagnostic context."""

        metadata = self._metadata
        if metadata is None:
            return None
        return {
            "lag_minutes": metadata.data_lag_minutes,
            "threshold_minutes": self.coordinator.cloud_data_stale_threshold_minutes,
        }
