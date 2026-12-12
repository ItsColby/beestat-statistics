"""Effective config-row identity and shared scalar normalization helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from math import isfinite
from typing import Any

from .const import CONF_ID


def positive_resource_id(value: Any) -> int | None:
    """Normalize an exact positive source identity without numeric truncation."""

    parsed = exact_int_or_none(value)
    return parsed if parsed is not None and parsed > 0 else None


def row_resource_id(row: Mapping[str, Any], *fields: str) -> int | None:
    """Return the first field holding an exact positive source identity."""

    for field in fields:
        if (value := positive_resource_id(row.get(field))) is not None:
            return value
    return None


def rows_by_thermostat_id(
    rows: Iterable[dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Index rows by their thermostat identity (`thermostat_id`, else `id`)."""

    return {
        thermostat_id: row
        for row in rows
        if (thermostat_id := row_resource_id(row, "thermostat_id", "id")) is not None
    }


def override_id(item: Mapping[str, Any]) -> int | None:
    """Resolve the first present identity field; malformed owners remain unowned."""

    for key in (CONF_ID, "sensor_id", "thermostat_id"):
        if key in item:
            return positive_resource_id(item[key])
    return None


def effective_override_map(value: Any) -> dict[int, dict[str, Any]]:
    """Index the last valid override row for each resource ID."""

    effective: dict[int, dict[str, Any]] = {}
    if not isinstance(value, list):
        return effective
    for item in value:
        if not isinstance(item, dict):
            continue
        item_id = override_id(item)
        if item_id is not None:
            effective[item_id] = item
    return effective


def string_or_none(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def parse_iso_date_prefix(value: Any) -> date | None:
    """Read the calendar date without interpreting its time or timezone."""

    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def latest_iso_date(rows: Iterable[Mapping[str, Any]]) -> date | None:
    """Return the newest valid `date` field among the rows."""

    return max(
        (
            day
            for row in rows
            if (day := parse_iso_date_prefix(row.get("date"))) is not None
        ),
        default=None,
    )


def isoformat_or_none(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in {"true", "1", "yes", "on"}
    return bool(value)


def optional_bool(value: Any) -> bool | None:
    """Return an explicit source boolean without manufacturing false."""

    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
        return None
    if value in (0, 1):
        return bool(value)
    return None


def safe_scalar(value: Any) -> str | int | float | bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if isfinite(value) else None
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value else None


def safe_mapping(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = {}
    for key in keys:
        scalar = safe_scalar(value.get(key))
        if scalar is not None:
            result[key] = scalar
    return result


def finite_float_or_none(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except OverflowError, TypeError, ValueError:
        return None
    return parsed if isfinite(parsed) else None


def finite_nonnegative(value: Any, maximum: float | None = None) -> float | None:
    result = finite_float_or_none(value)
    if result is None or result < 0 or (maximum is not None and result > maximum):
        return None
    return result


def exact_int_or_none(value: Any) -> int | None:
    """Parse an integer source value without accepting booleans or truncating floats."""

    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except OverflowError, TypeError, ValueError:
        return None
    if isinstance(value, float) and value != parsed:
        return None
    return parsed


def parse_source_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except ValueError, OverflowError:
        return None
