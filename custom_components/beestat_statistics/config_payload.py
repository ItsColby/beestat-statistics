"""Config-entry payload helpers for Beestat Statistics."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import date
from hashlib import sha256
from typing import Any

from homeassistant.const import CONF_API_KEY

from .config_rows import effective_override_map, override_id, row_resource_id
from .const import (
    API_BASE,
    CONF_API_BASE,
    CONF_CLIMATE_ENTITY_ID,
    CONF_CLIMATE_ENTITY_REF,
    CONF_ENABLED,
    CONF_FILTER_CHANGE_BOUNDARY_RECONCILED_AT,
    CONF_FILTER_CHANGE_BOUNDARY_SOURCE_DATA_END,
    CONF_FILTER_CHANGE_DAY_RUNTIME_BASELINE_SECONDS,
    CONF_FILTER_CHANGE_EVENT,
    CONF_FILTER_CHANGED_AT,
    CONF_FILTER_CHANGED_DATE,
    CONF_FILTER_CHANGED_ENTITY_ID,
    CONF_FILTER_LIFETIME_RUNTIME_HOURS,
    CONF_FILTER_MAX_AGE_DAYS,
    CONF_FILTER_NOTICE_DAYS,
    CONF_ID,
    CONF_INCLUDE_AIR_QUALITY,
    CONF_INCLUDE_CO2,
    CONF_INCLUDE_TEMPERATURE,
    CONF_INCLUDE_VOC,
    CONF_MOTION_ENTITY_ID,
    CONF_MOTION_ENTITY_REF,
    CONF_OCCUPANCY_ENTITY_ID,
    CONF_OCCUPANCY_ENTITY_REF,
    CONF_POINT_LOOKBACK_DAYS,
    CONF_SCAN_INTERVAL_SECONDS,
    CONF_SENSORS,
    CONF_TEMPERATURE_ENTITY_ID,
    CONF_TEMPERATURE_ENTITY_REF,
    CONF_THERMOSTAT_ID,
    CONF_THERMOSTATS,
    DEFAULT_POINT_LOOKBACK_DAYS,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    MAX_POINT_LOOKBACK_DAYS,
    MAX_SCAN_INTERVAL_SECONDS,
    MIN_SCAN_INTERVAL_SECONDS,
)
from .url_validation import normalize_api_base


def thermostat_account_hashes(rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Return continuity anchors keyed by canonical thermostat ID."""

    ids = {
        str(thermostat_id)
        for row in rows
        if (thermostat_id := row_resource_id(row, "thermostat_id", "id")) is not None
    }
    return {
        thermostat_id: sha256(thermostat_id.encode()).hexdigest()
        for thermostat_id in ids
    }


def split_entry_payload(
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split config-entry data from user-tunable options."""

    data: dict[str, Any] = {
        CONF_API_KEY: _clean_string(payload[CONF_API_KEY]),
        CONF_API_BASE: normalize_api_base(
            _clean_string(payload.get(CONF_API_BASE, API_BASE)) or API_BASE
        ),
    }
    if payload.get(CONF_THERMOSTATS):
        data[CONF_THERMOSTATS] = _normalize_thermostat_overrides(
            payload[CONF_THERMOSTATS]
        )
    if payload.get(CONF_SENSORS):
        data[CONF_SENSORS] = payload[CONF_SENSORS]
    return data, options_from_user_input(payload)


def options_from_user_input(payload: Mapping[str, Any]) -> dict[str, int]:
    """Return normalized options from a config or options flow payload."""

    return {
        CONF_POINT_LOOKBACK_DAYS: normalize_point_lookback_days(
            payload.get(CONF_POINT_LOOKBACK_DAYS)
        ),
        CONF_SCAN_INTERVAL_SECONDS: normalize_scan_interval_seconds(
            payload.get(CONF_SCAN_INTERVAL_SECONDS)
        ),
    }


def normalize_point_lookback_days(value: Any) -> int:
    """Return a supported point-history window from persisted or submitted data."""

    return _bounded_int(
        value,
        default=DEFAULT_POINT_LOOKBACK_DAYS,
        minimum=1,
        maximum=MAX_POINT_LOOKBACK_DAYS,
    )


def normalize_scan_interval_seconds(value: Any) -> int:
    """Return a supported acquisition cadence from persisted or submitted data."""

    return _bounded_int(
        value,
        default=DEFAULT_SCAN_INTERVAL_SECONDS,
        minimum=MIN_SCAN_INTERVAL_SECONDS,
        maximum=MAX_SCAN_INTERVAL_SECONDS,
    )


def connection_data_from_user_input(
    current_data: Mapping[str, Any],
    user_input: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge reconfigure/reauth user input with existing connection data."""

    api_key = _clean_string(user_input.get(CONF_API_KEY))
    api_base = _clean_string(user_input.get(CONF_API_BASE))
    return {
        CONF_API_KEY: api_key or current_data[CONF_API_KEY],
        CONF_API_BASE: normalize_api_base(
            api_base or current_data.get(CONF_API_BASE, API_BASE)
        ),
    }


def entry_runtime_config_data(
    entry: Any, *, options: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Overlay mapping collections from saved or candidate options."""

    data = dict(entry.data)
    if options is None:
        options = entry.options
    for key in (CONF_THERMOSTATS, CONF_SENSORS):
        if key in options:
            data[key] = options[key]
    return data


def saved_override_collection(
    data: Mapping[str, Any], options: Mapping[str, Any], key: str
) -> tuple[str, Any]:
    """Return the owner and value of one saved override collection."""

    if key in options:
        return "options", options[key]
    if key in data:
        return "data", data[key]
    return "automatic", None


def effective_thermostat_override(
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    thermostat_id: int,
) -> dict[str, Any] | None:
    """Return the current effective override for one thermostat."""

    _source, value = saved_override_collection(data, options, CONF_THERMOSTATS)
    item = effective_override_map(value).get(thermostat_id)
    return dict(item) if item is not None else None


def update_thermostat_override_options(
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    thermostat_id: int,
    updates: Mapping[str, Any],
) -> dict[str, Any]:
    """Return options with one thermostat override merged."""

    return _update_override_options(
        data,
        options,
        CONF_THERMOSTATS,
        thermostat_id,
        updates,
        managed_fields=(
            CONF_CLIMATE_ENTITY_ID,
            CONF_CLIMATE_ENTITY_REF,
            CONF_TEMPERATURE_ENTITY_ID,
            CONF_TEMPERATURE_ENTITY_REF,
            CONF_OCCUPANCY_ENTITY_ID,
            CONF_OCCUPANCY_ENTITY_REF,
            CONF_MOTION_ENTITY_ID,
            CONF_MOTION_ENTITY_REF,
            CONF_FILTER_CHANGED_AT,
            CONF_FILTER_CHANGE_EVENT,
            CONF_FILTER_CHANGE_BOUNDARY_RECONCILED_AT,
            CONF_FILTER_CHANGE_BOUNDARY_SOURCE_DATA_END,
            CONF_FILTER_CHANGE_DAY_RUNTIME_BASELINE_SECONDS,
            CONF_FILTER_CHANGED_ENTITY_ID,
            CONF_FILTER_CHANGED_DATE,
            CONF_FILTER_LIFETIME_RUNTIME_HOURS,
            CONF_FILTER_MAX_AGE_DAYS,
            CONF_FILTER_NOTICE_DAYS,
        ),
    )


def update_sensor_override_options(
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    sensor_id: int,
    updates: Mapping[str, Any],
) -> dict[str, Any]:
    """Return options with one room-sensor override merged."""

    return _update_override_options(
        data,
        options,
        CONF_SENSORS,
        sensor_id,
        updates,
        managed_fields=(
            CONF_THERMOSTAT_ID,
            CONF_TEMPERATURE_ENTITY_ID,
            CONF_TEMPERATURE_ENTITY_REF,
            CONF_OCCUPANCY_ENTITY_ID,
            CONF_OCCUPANCY_ENTITY_REF,
            CONF_MOTION_ENTITY_ID,
            CONF_MOTION_ENTITY_REF,
            CONF_INCLUDE_TEMPERATURE,
            CONF_INCLUDE_AIR_QUALITY,
            CONF_INCLUDE_CO2,
            CONF_INCLUDE_VOC,
        ),
    )


def update_source_scope_options(
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    *,
    known_thermostat_ids: tuple[int, ...],
    enabled_thermostat_ids: tuple[int, ...],
    known_sensor_ids: tuple[int, ...],
    enabled_sensor_ids: tuple[int, ...],
    explicitly_enabled_thermostat_ids: tuple[int, ...] = (),
    explicitly_enabled_sensor_ids: tuple[int, ...] = (),
) -> dict[str, Any]:
    """Return options with discovered Beestat source scope updated."""

    new_options = dict(options)
    _set_source_scope_options(
        new_options,
        data,
        options,
        CONF_THERMOSTATS,
        known_thermostat_ids,
        enabled_thermostat_ids,
        explicitly_enabled_thermostat_ids,
    )
    _set_source_scope_options(
        new_options,
        data,
        options,
        CONF_SENSORS,
        known_sensor_ids,
        enabled_sensor_ids,
        explicitly_enabled_sensor_ids,
    )
    return new_options


def _set_source_scope_options(
    new_options: dict[str, Any],
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    key: str,
    known_ids: tuple[int, ...],
    enabled_ids: tuple[int, ...],
    explicitly_enabled_ids: tuple[int, ...],
) -> None:
    """Update enabled flags while preserving mapping fields and unknown rows."""

    _source, value = saved_override_collection(data, options, key)
    items = _copy_override_items(value)
    enabled = set(enabled_ids)
    explicitly_enabled = set(explicitly_enabled_ids)
    for item_id in sorted(set(known_ids)):
        item = _find_override_item(items, item_id)
        if item_id in enabled:
            if item_id in explicitly_enabled:
                item[CONF_ENABLED] = True
            else:
                item.pop(CONF_ENABLED, None)
        else:
            item[CONF_ENABLED] = False

    identity_counts = Counter(
        override_id(item) for item in items if isinstance(item, dict)
    )
    items = [
        item
        for item in items
        if not (
            isinstance(item, dict)
            and set(item) == {CONF_ID}
            and (row_id := override_id(item)) in known_ids
            and identity_counts[row_id] == 1
        )
    ]
    if items or key in data:
        new_options[key] = items
    else:
        new_options.pop(key, None)


def _update_override_options(
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    key: str,
    item_id: int,
    updates: Mapping[str, Any],
    *,
    managed_fields: tuple[str, ...],
) -> dict[str, Any]:
    new_options = dict(options)
    _source, value = saved_override_collection(data, options, key)
    items = _copy_override_items(value)
    item = _find_override_item(items, item_id)
    for field in managed_fields:
        if field not in updates:
            continue
        value = updates[field]
        if value in (None, ""):
            item.pop(field, None)
        else:
            item[field] = value
    new_options[key] = items
    return new_options


def _find_override_item(items: list[Any], item_id: int) -> dict[str, Any]:
    for item in reversed(items):
        if isinstance(item, dict) and override_id(item) == item_id:
            item[CONF_ID] = item_id
            return item
    item = {CONF_ID: item_id}
    items.append(item)
    return item


def _copy_override_items(value: Any) -> list[Any]:
    """Copy editable rows while retaining unowned malformed or future values."""

    if not isinstance(value, list):
        return []
    return [dict(item) if isinstance(item, dict) else item for item in value]


def _normalize_thermostat_overrides(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        normalized = dict(item)
        if isinstance(normalized.get(CONF_FILTER_CHANGED_DATE), date):
            normalized[CONF_FILTER_CHANGED_DATE] = normalized[
                CONF_FILTER_CHANGED_DATE
            ].isoformat()
        items.append(normalized)
    return items


def _bounded_int(
    value: Any,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    """Return one integer constrained to the persisted option contract."""

    try:
        parsed = int(value)
    except TypeError, ValueError, OverflowError:
        return default
    parsed = max(parsed, minimum)
    return min(parsed, maximum)


def _clean_string(value: Any) -> str:
    """Return a stripped config string without preserving copy/paste whitespace."""

    if value is None:
        return ""
    return str(value).strip()
