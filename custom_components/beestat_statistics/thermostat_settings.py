"""Privacy-safe Ecobee settings projection from Beestat-owned source rows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from .config_rows import (
    as_bool,
    exact_int_or_none,
    finite_float_or_none,
    parse_iso_date_prefix,
    positive_resource_id,
    row_resource_id,
    safe_mapping,
)
from .temperature import absolute_temperature_value

# These fields are deliberately explicit. The upstream ecobee_thermostat row also
# contains account, location, billing, utility, management, device-identifier, and
# access-code data. None of those broad/private objects may cross this boundary.
_SETTING_GROUPS: dict[str, tuple[str, ...]] = {
    "comfort_and_schedule": (
        "autoAway",
        "autoHeatCoolFeatureEnabled",
        "disablePreCooling",
        "disablePreHeating",
        "fanMinOnTime",
        "fanSpeed",
        "followMeComfort",
        "holdAction",
        "hvacMode",
        "maxSetBack",
        "maxSetForward",
        "quickSaveSetBack",
        "quickSaveSetForward",
        "smartCirculation",
    ),
    "temperature_and_staging": (
        "auxMaxOutdoorTemp",
        "compressorProtectionMinTemp",
        "compressorProtectionMinTime",
        "coolMaxTemp",
        "coolMinTemp",
        "coolRangeHigh",
        "coolRangeLow",
        "coolStages",
        "coolingLockout",
        "heatCoolMinDelta",
        "heatMaxTemp",
        "heatMinTemp",
        "heatRangeHigh",
        "heatRangeLow",
        "heatStages",
        "randomStartDelayCool",
        "randomStartDelayHeat",
        "stage1CoolingDifferentialTemp",
        "stage1CoolingDissipationTime",
        "stage1HeatingDifferentialTemp",
        "stage1HeatingDissipationTime",
        "tempCorrection",
    ),
    "humidity_and_ventilation": (
        "condensationAvoid",
        "dehumidifierLevel",
        "dehumidifierMode",
        "dehumidifyOvercoolOffset",
        "dehumidifyWhenHeating",
        "dehumidifyWithAC",
        "humidifierMode",
        "humidity",
        "isVentilatorTimerOn",
        "vent",
        "ventilatorDehumidify",
        "ventilatorFreeCooling",
        "ventilatorMinOnTime",
        "ventilatorMinOnTimeAway",
        "ventilatorMinOnTimeHome",
        "ventilatorOffDateTime",
        "ventilatorType",
    ),
    "equipment": (
        "fanControlRequired",
        "hasBoiler",
        "hasDehumidifier",
        "hasElectric",
        "hasErv",
        "hasForcedAir",
        "hasHeatPump",
        "hasHrv",
        "hasHumidifier",
        "hasUVFilter",
        "heatPumpGroundWater",
        "heatPumpReversalOnCool",
        "useZoneController",
    ),
    "alerts_and_reminders": (
        "auxOutdoorTempAlert",
        "auxOutdoorTempAlertNotify",
        "auxOutdoorTempAlertNotifyTechnician",
        "auxRuntimeAlert",
        "auxRuntimeAlertNotify",
        "auxRuntimeAlertNotifyTechnician",
        "coldTempAlert",
        "coldTempAlertEnabled",
        "disableAlertsOnIdt",
        "disableHeatPumpAlerts",
        "hotTempAlert",
        "hotTempAlertEnabled",
        "humidityAlertNotify",
        "humidityAlertNotifyTechnician",
        "humidityHighAlert",
        "humidityLowAlert",
        "lastServiceDate",
        "monthsBetweenService",
        "remindMeDate",
        "serviceRemindMe",
        "serviceRemindTechnician",
        "tempAlertNotify",
        "tempAlertNotifyTechnician",
        "wifiOfflineAlert",
    ),
    "display_and_access": (
        "backlightOffDuringSleep",
        "backlightOffTime",
        "backlightOnIntensity",
        "backlightSleepIntensity",
        "displayAirQuality",
        "drAccept",
        "firstRunComplete",
        "installerCodeRequired",
        "isRentalProperty",
        "locale",
        "soundAlertVolume",
        "soundTickVolume",
        "useCelsius",
        "useTimeFormat12",
        "userAccessSetting",
    ),
}

_SETTING_FIELDS = tuple(key for keys in _SETTING_GROUPS.values() for key in keys)

_AUDIO_FIELDS = (
    "microphoneEnabled",
    "playbackVolume",
    "soundAlertVolume",
    "soundTickVolume",
)

_TENTHS_FAHRENHEIT_FIELDS = frozenset(
    {
        "auxMaxOutdoorTemp",
        "auxOutdoorTempAlert",
        "coldTempAlert",
        "compressorProtectionMinTemp",
        "coolMaxTemp",
        "coolMinTemp",
        "coolRangeHigh",
        "coolRangeLow",
        "dehumidifyOvercoolOffset",
        "heatCoolMinDelta",
        "heatMaxTemp",
        "heatMinTemp",
        "heatRangeHigh",
        "heatRangeLow",
        "hotTempAlert",
        "maxSetBack",
        "maxSetForward",
        "quickSaveSetBack",
        "quickSaveSetForward",
        "stage1CoolingDifferentialTemp",
        "stage1HeatingDifferentialTemp",
        "tempCorrection",
    }
)

_SECOND_FIELDS = frozenset(
    {
        "backlightOffTime",
        "compressorProtectionMinTime",
        "stage1CoolingDissipationTime",
        "stage1HeatingDissipationTime",
    }
)

_MINUTE_FIELDS = frozenset(
    {
        "fanMinOnTime",
        "ventilatorMinOnTime",
        "ventilatorMinOnTimeAway",
        "ventilatorMinOnTimeHome",
    }
)

_PERCENT_FIELDS = frozenset(
    {
        "dehumidifierLevel",
        "humidity",
        "humidityHighAlert",
        "humidityLowAlert",
        "playbackVolume",
    }
)


@dataclass(frozen=True, slots=True)
class ThermostatSettingsSnapshot:
    """One strictly allow-listed settings snapshot keyed to a Beestat thermostat."""

    source_details: dict[str, Any]
    settings: dict[str, Any]
    audio: dict[str, Any]

    def setting(self, key: str) -> Any:
        """Return one source setting without exposing an arbitrary row lookup."""

        return self.settings.get(key)


def build_thermostat_settings_snapshots(
    thermostat_rows: tuple[dict[str, Any], ...],
    ecobee_thermostat_rows: list[dict[str, Any]],
) -> dict[int, ThermostatSettingsSnapshot]:
    """Map Beestat thermostats to privacy-safe raw Ecobee configuration."""

    raw_by_id = {
        row_id: row
        for row in ecobee_thermostat_rows
        if isinstance(row, dict)
        if (row_id := row_resource_id(row, "ecobee_thermostat_id", "id")) is not None
    }
    snapshots: dict[int, ThermostatSettingsSnapshot] = {}
    for thermostat_row in thermostat_rows:
        thermostat_id = row_resource_id(thermostat_row, "thermostat_id", "id")
        ecobee_thermostat_id = positive_resource_id(
            thermostat_row.get("ecobee_thermostat_id")
        )
        if thermostat_id is None or ecobee_thermostat_id is None:
            continue
        raw = raw_by_id.get(ecobee_thermostat_id)
        if raw is None or as_bool(raw.get("inactive")) or as_bool(raw.get("deleted")):
            continue
        settings = safe_mapping(raw.get("settings"), _SETTING_FIELDS)
        audio = safe_mapping(raw.get("audio"), _AUDIO_FIELDS)
        groups = {
            group: {
                key: _configuration_value(key, settings[key])
                for key in keys
                if key in settings
            }
            for group, keys in _SETTING_GROUPS.items()
        }
        groups = {group: values for group, values in groups.items() if values}
        if audio:
            groups["audio"] = {
                key: _configuration_value(key, value) for key, value in audio.items()
            }
        snapshots[thermostat_id] = ThermostatSettingsSnapshot(
            source_details=groups,
            settings=settings,
            audio=audio,
        )
    return snapshots


def temperature_fahrenheit(
    snapshot: ThermostatSettingsSnapshot, key: str
) -> float | None:
    """Return one Ecobee tenths-Fahrenheit setting as Fahrenheit."""

    value = finite_float_or_none(snapshot.setting(key))
    return round(value / 10, 1) if value is not None else None


def absolute_temperature_fahrenheit(
    snapshot: ThermostatSettingsSnapshot, key: str
) -> float | None:
    """Validate an absolute tenths-Fahrenheit setting before presentation rounding."""

    value = finite_float_or_none(snapshot.setting(key))
    scaled = absolute_temperature_value(
        value / 10 if value is not None else None, "°F", tenth_fahrenheit_source=True
    )
    return round(scaled, 1) if scaled is not None else None


def integer_setting(snapshot: ThermostatSettingsSnapshot, key: str) -> int | None:
    """Return one exact integer setting."""

    return exact_int_or_none(snapshot.setting(key))


def nonnegative_integer_setting(
    snapshot: ThermostatSettingsSnapshot, key: str
) -> int | None:
    """Return one integer setting, treating a negative (disabled) value as absent."""

    value = integer_setting(snapshot, key)
    return value if value is not None and value >= 0 else None


def boolean_setting(snapshot: ThermostatSettingsSnapshot, key: str) -> bool | None:
    """Return one exact boolean setting."""

    value = snapshot.setting(key)
    return value if isinstance(value, bool) else None


def text_setting(snapshot: ThermostatSettingsSnapshot, key: str) -> str | None:
    """Return one non-empty text setting."""

    value = snapshot.setting(key)
    return value if isinstance(value, str) and value else None


def date_setting(snapshot: ThermostatSettingsSnapshot, key: str) -> date | None:
    """Return one ISO calendar date without inventing timezone semantics."""

    return parse_iso_date_prefix(text_setting(snapshot, key))


def audio_boolean_setting(
    snapshot: ThermostatSettingsSnapshot, key: str
) -> bool | None:
    """Return one exact allow-listed audio boolean."""

    value = snapshot.audio.get(key)
    return value if isinstance(value, bool) else None


def audio_integer_setting(snapshot: ThermostatSettingsSnapshot, key: str) -> int | None:
    """Return one exact allow-listed audio integer."""

    return exact_int_or_none(snapshot.audio.get(key))


def _configuration_value(key: str, value: Any) -> Any:
    """Attach units where raw Ecobee scalar semantics otherwise invite mistakes."""

    if (
        key in _TENTHS_FAHRENHEIT_FIELDS
        and (parsed := finite_float_or_none(value)) is not None
    ):
        return {"value": round(parsed / 10, 1), "unit": "°F"}
    if key in _SECOND_FIELDS:
        return {"value": value, "unit": "s"}
    if key in _MINUTE_FIELDS:
        return {"value": value, "unit": "min"}
    if key in _PERCENT_FIELDS:
        return {"value": value, "unit": "%"}
    return value
