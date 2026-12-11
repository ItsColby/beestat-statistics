"""Constants and identity helpers of the hourly history contract.

Recorder long-term statistics are the only store of record (docs/hourly-history.md).
Consumers select explicit physical quantity identities from configuration and never
derive a Recorder identifier.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

CONTRACT_VERSION = 4
METHOD_VERSION = "five_minute_complete_hour_v3"
DAILY_POLICY = "complete_points_else_legacy_day"
MAX_QUANTITIES = 64
MAX_DAYS = 366
MAX_HOURS = 24 * MAX_DAYS
ROUTINE_LOOKBACK_DAYS = 45
MAX_SOURCE_BYTES = 8 * 1024 * 1024
MAX_SOURCE_ROWS = 10_000
METADATA_FIELDS = (
    "statistic_id",
    "source",
    "unit_of_measurement",
    "unit_class",
    "mean_type",
    "has_sum",
)

# The consumer-visible key sets of contract 4, defined once. docs/hourly-history.md
# names exactly these; tests compare the produced objects and the document to them.
REQUEST_KEYS = frozenset(
    {
        "config_entry_id",
        "contract_version",
        "quantity_ids",
        "start",
        "end",
        "period",
        "daily_policy",
    }
)
RESPONSE_KEYS = frozenset(
    {
        "contract_version",
        "identity",
        "method_version",
        "daily_policy",
        "start",
        "end",
        "period",
        "timezone",
        "series",
    }
)
SERIES_KEYS = frozenset({"descriptor", "buckets", "summary"})
DESCRIPTOR_KEYS = frozenset(
    {
        "quantity_id",
        "thermostat_id",
        "sensor_id",
        "quantity",
        "kind",
        "logical_unit",
        "method_version",
        "statistic_id",
        "legacy_statistic_ids",
        "representation",
    }
)
REPRESENTATION_KEYS = frozenset(
    {
        "kind",
        "native_field",
        "unit_of_measurement",
        "unit_class",
        "logical_multiplier",
        "v2_statistic_id",
    }
)
BUCKET_KEYS = frozenset(
    {
        "start",
        "end",
        "value",
        "min",
        "max",
        "reason",
        "verified_hours",
        "expected_hours",
        "closed_hours",
        "observed_amount",
        "complete_total",
        "source_basis",
        "method_basis",
        "eligible_intervals",
    }
)
DAY_BUCKET_KEYS = BUCKET_KEYS | {
    "calendar_start",
    "calendar_end",
    "calendar_hours",
    "point_observed_amount",
    "observed_intervals",
    "coverage_reasons",
}
SUMMARY_KEYS = frozenset(
    {
        "scope",
        "start",
        "end",
        "verified_hours",
        "expected_hours",
        "closed_hours",
        "eligible_hours",
        "eligible_buckets",
        "legacy_days",
        "coverage_reasons",
    }
)
AMOUNT_SUMMARY_KEYS = SUMMARY_KEYS | {
    "observed_amount",
    "complete_total",
    "eligible_amount",
}
MEASUREMENT_SUMMARY_KEYS = SUMMARY_KEYS | {
    "observed_mean",
    "observed_min",
    "observed_max",
    "summary_basis",
}
_NAME = re.compile(r"[a-z][a-z0-9_]*")


class HourlyHistoryError(ValueError):
    """A hourly history request or pass cannot proceed; the message is a stable code."""


def utc(value: str | datetime, *, whole_hour: bool = False) -> datetime:
    """Return an aware UTC datetime, optionally requiring a whole UTC hour."""
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        raise HourlyHistoryError("history_timestamp_requires_offset")
    stamp = stamp.astimezone(UTC)
    if whole_hour and (stamp.minute or stamp.second or stamp.microsecond):
        raise HourlyHistoryError("history_timestamp_requires_whole_hour")
    return stamp


def bounds(start: str | datetime, end: str | datetime) -> tuple[datetime, datetime]:
    """Validate a half-open window of whole UTC hours spanning at most MAX_DAYS."""
    first, stop = utc(start, whole_hour=True), utc(end, whole_hour=True)
    if not first < stop <= first + timedelta(days=MAX_DAYS):
        raise HourlyHistoryError("history_window_invalid")
    return first, stop


def unmapped_sensor(resource: Mapping[str, Any]) -> bool:
    """Recognize a sensor without a parent thermostat: daily-only, no hourly identity."""
    sensor, quantity = resource.get("sensor_id"), resource.get("quantity")
    return (
        "thermostat_id" in resource
        and resource["thermostat_id"] is None
        and type(sensor) is int
        and sensor > 0
        and isinstance(quantity, str)
        and _NAME.fullmatch(quantity) is not None
    )


def quantity_id(resource: Mapping[str, Any]) -> str:
    """Name a physical quantity as ``thermostat:<id>:<q>`` or ``sensor:<id>:<q>``."""
    thermostat = resource.get("thermostat_id")
    sensor = resource.get("sensor_id")
    quantity = resource.get("quantity")
    if (
        type(thermostat) is not int
        or thermostat <= 0
        or (sensor is not None and (type(sensor) is not int or sensor <= 0))
        or not isinstance(quantity, str)
        or _NAME.fullmatch(quantity) is None
    ):
        raise HourlyHistoryError("history_quantity_identity_invalid")
    owner = f"thermostat:{thermostat}" if sensor is None else f"sensor:{sensor}"
    return f"{owner}:{quantity}"
