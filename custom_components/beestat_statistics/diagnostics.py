"""Diagnostics for Beestat Statistics."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant

from .config_model import ConfiguredThermostat
from .config_rows import isoformat_or_none
from .const import (
    CONF_ACCOUNT_FINGERPRINT,
    CONF_API_BASE,
    CONF_CLIMATE_ENTITY_ID,
    CONF_FILTER_CHANGED_DATE,
    CONF_MOTION_ENTITY_ID,
    CONF_OCCUPANCY_ENTITY_ID,
    CONF_OVERRIDE_NAME,
    CONF_POINT_LOOKBACK_DAYS,
    CONF_SCAN_INTERVAL_SECONDS,
    CONF_SENSORS,
    CONF_SLUG,
    CONF_TEMPERATURE_ENTITY_ID,
    CONF_THERMOSTATS,
)
from .coordinator import BeestatRuntimeData, ThermostatRuntimeSummary
from .import_status import ImportRecord, dismiss_attributes, import_status_attributes
from .runtime import (
    BeestatStatisticsConfigEntry,
    BeestatStatisticsRuntime,
    entry_point_lookback_days,
    entry_scan_interval_seconds,
)

TO_REDACT = {
    CONF_API_KEY,
    CONF_API_BASE,
    CONF_ACCOUNT_FINGERPRINT,
    "id",
    "identifier",
    CONF_OVERRIDE_NAME,
    CONF_SLUG,
    "sensor_id",
    "thermostat_id",
    "thermostat_slug",
    "last_filter_alert_dismiss_thermostat_id",
    CONF_FILTER_CHANGED_DATE,
    CONF_CLIMATE_ENTITY_ID,
    CONF_TEMPERATURE_ENTITY_ID,
    CONF_OCCUPANCY_ENTITY_ID,
    CONF_MOTION_ENTITY_ID,
    "current_profile",
    "scheduled_profile",
    "next_scheduled_profile",
    "next_scheduled_at",
}


def _coordinator_diagnostics(
    runtime: BeestatStatisticsRuntime | None,
    redaction_values: tuple[str, ...],
) -> dict[str, Any]:
    """Return coordinator status fields, or their defaults when not loaded."""

    coordinator = runtime.coordinator if runtime else None
    record = coordinator.import_record if coordinator else ImportRecord()
    imports = import_status_attributes(record)
    imports.pop("last_import_hourly_blocked_reason")
    writers = imports["last_import_writers"]
    if writers is not None:
        imports["last_import_writers"] = {
            key: _redacted_text(item, redaction_values)
            if isinstance(item, str)
            else item
            for key, item in writers.items()
        }
    dismiss = dismiss_attributes(
        coordinator.last_filter_alert_dismiss if coordinator else None
    )
    dismiss["last_filter_alert_dismiss_error"] = _redacted_text(
        dismiss["last_filter_alert_dismiss_error"], redaction_values
    )
    return {
        "status": coordinator.status if coordinator else "not_loaded",
        "last_error": _redacted_text(
            coordinator.last_error if coordinator else None, redaction_values
        ),
        "last_error_at": isoformat_or_none(
            coordinator.last_error_at if coordinator else None
        ),
        **imports,
        "hourly_history_status": coordinator.hourly_history_status
        if coordinator
        else None,
        "hourly_history_revision": coordinator.hourly_history_revision
        if coordinator
        else None,
        **dismiss,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: BeestatStatisticsConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a Beestat Statistics config entry."""

    runtime: BeestatStatisticsRuntime | None = getattr(entry, "runtime_data", None)
    data = runtime.coordinator.data if runtime else None
    redaction_values = _redaction_values(entry.data)
    diagnostics = {
        "entry": _entry_diagnostics(entry),
        "coordinator": _coordinator_diagnostics(runtime, redaction_values),
        "beestat_data": {
            "fetched_at": isoformat_or_none(data.fetched_at) if data else None,
            "sync_success_at": isoformat_or_none(data.sync_success_at)
            if data
            else None,
            "metadata_sync_success_at": isoformat_or_none(data.metadata_sync_success_at)
            if data
            else None,
            "summary_row_count": len(data.summary_rows) if data else None,
            "thermostat_row_count": len(data.thermostat_rows) if data else None,
            "thermostat_settings_count": (
                len(data.thermostat_settings) if data else None
            ),
            "room_temperature_spread_count": (
                len(data.room_temperature_spreads) if data else None
            ),
            "sensor_row_count": len(data.sensor_rows) if data else None,
            "thermostats": _thermostat_diagnostics(data) if data else [],
            "sensors": [
                {
                    "sensor_id": sensor.sensor_id,
                    "thermostat_slug": sensor.thermostat_slug,
                    "temperature_entity_id": sensor.temperature_entity_id,
                    "occupancy_entity_id": sensor.occupancy_entity_id,
                    "motion_entity_id": sensor.motion_entity_id,
                    "imports_temperature": sensor.include_temperature,
                    "imports_air_quality": sensor.include_air_quality,
                    "imports_co2": sensor.include_co2,
                    "imports_voc": sensor.include_voc,
                }
                for sensor in data.config.sensors
            ]
            if data
            else [],
        },
    }
    return async_redact_data(diagnostics, TO_REDACT)


def _entry_diagnostics(entry: BeestatStatisticsConfigEntry) -> dict[str, Any]:
    """Return an allow-listed aggregate of the saved config-entry payload."""

    return {
        "version": entry.version,
        "minor_version": entry.minor_version,
        "connection": {
            "api_key_configured": bool(entry.data.get(CONF_API_KEY)),
            "api_base_configured": bool(entry.data.get(CONF_API_BASE)),
            "account_fingerprint_configured": bool(
                entry.data.get(CONF_ACCOUNT_FINGERPRINT)
            ),
        },
        "timing": {
            CONF_POINT_LOOKBACK_DAYS: entry_point_lookback_days(entry),
            CONF_SCAN_INTERVAL_SECONDS: entry_scan_interval_seconds(entry),
        },
        "saved_overrides": {
            CONF_THERMOSTATS: _override_summary(entry, CONF_THERMOSTATS),
            CONF_SENSORS: _override_summary(entry, CONF_SENSORS),
        },
    }


def _override_summary(
    entry: BeestatStatisticsConfigEntry,
    key: str,
) -> dict[str, int]:
    """Return the row count for one saved override collection."""

    value = entry.options.get(key)
    count = (
        sum(1 for item in value if isinstance(item, Mapping))
        if isinstance(value, list | tuple)
        else 0
    )
    return {"count": count}


def _thermostat_diagnostics(data: BeestatRuntimeData) -> list[dict[str, Any]]:
    """Return thermostat diagnostics without using room names as dictionary keys."""

    diagnostics: list[dict[str, Any]] = []
    for thermostat in data.config.thermostats:
        summary = data.thermostats.get(thermostat.thermostat_id)
        if summary is None:
            continue
        diagnostics.append(_thermostat_summary_diagnostics(data, thermostat, summary))
    return diagnostics


def _thermostat_summary_diagnostics(
    data: BeestatRuntimeData,
    thermostat: ConfiguredThermostat,
    summary: ThermostatRuntimeSummary,
) -> dict[str, Any]:
    metadata = data.thermostat_metadata.get(thermostat.thermostat_id)
    return {
        "thermostat_id": thermostat.thermostat_id,
        "latest_date": str(summary.latest_date) if summary.latest_date else None,
        "lag_days": summary.lag_days,
        "filter_runtime_hours": summary.filter_forecast.runtime_hours,
        "recent_runtime_hours_per_day": summary.filter_forecast.recent_runtime_hours_per_day,
        "current_profile": metadata.current_climate_name if metadata else None,
        "scheduled_profile": metadata.scheduled_climate_name if metadata else None,
        "next_scheduled_profile": (
            metadata.next_scheduled_climate_name if metadata else None
        ),
        "next_scheduled_at": isoformat_or_none(
            metadata.next_scheduled_at if metadata else None
        ),
        "current_profile_sensor_count": (
            len(metadata.current_profile_sensor_names) if metadata else None
        ),
        "cloud_data_lag_minutes": metadata.data_lag_minutes if metadata else None,
        "active_alert_count": metadata.active_alert_count if metadata else None,
        "climate_entity_id": thermostat.climate_entity_id,
        "temperature_entity_id": thermostat.temperature_entity_id,
    }


def _redaction_values(data: Mapping[str, Any]) -> tuple[str, ...]:
    values: list[str] = []
    for key in (CONF_API_KEY, CONF_API_BASE):
        value = data.get(key)
        if value in (None, ""):
            continue
        text = str(value)
        values.append(text)
        if key == CONF_API_BASE:
            values.append(text.rstrip("/"))
    return tuple(dict.fromkeys(value for value in values if value))


def _redacted_text(value: str | None, redaction_values: tuple[str, ...]) -> str | None:
    if value is None:
        return None
    redacted = value
    for text in redaction_values:
        redacted = redacted.replace(text, "REDACTED")
    return redacted
