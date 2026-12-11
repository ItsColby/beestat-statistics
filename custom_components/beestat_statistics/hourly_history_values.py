"""Native hourly representation of qualified five-minute observations.

The hourly builder remains the single sample parser and arithmetic owner. This
projection changes only the stored representation: runtime hours become mean
percent, and degree days become mean Fahrenheit departure. Neither needs a
cumulative predecessor or synthetic extrema, so every hour is one independent row.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from math import isfinite
from typing import Any

from .const import (
    HOURLY_V2_SUFFIX,
    STATISTIC_MEAN_TYPE_ARITHMETIC,
    STATISTIC_SOURCE,
)
from .hourly_history_contract import (
    METHOD_VERSION,
    HourlyHistoryError,
    quantity_id,
    unmapped_sensor,
)
from .hourly_statistics import HourlyBucket, HourlySeries

_STATISTIC_ID = re.compile(r"beestat:[a-z0-9_]+")
_DEGREE_DAYS = {"heating_degree_days", "cooling_degree_days"}


@dataclass(frozen=True, slots=True)
class HistorySeries:
    """A physical descriptor, its expected native metadata and hourly buckets."""

    descriptor: dict[str, Any]
    metadata: dict[str, Any]
    hours: tuple[HourlyBucket, ...]
    blocked_reason: str | None = None

    @property
    def statistic_id(self) -> str:
        """Return the native Recorder identity."""
        return str(self.metadata["statistic_id"])


def build_history_series(
    series: tuple[HourlySeries, ...], resources: Mapping[str, Mapping[str, Any]]
) -> tuple[HistorySeries, ...]:
    """Project builder output without reinterpreting raw source samples.

    ``resources`` maps each legacy daily statistic ID to its physical resource and
    quantity. A sensor without a parent thermostat stays daily-only and is omitted.
    """
    result: list[HistorySeries] = []
    quantities: set[str] = set()
    natives: set[str] = set()
    for item in series:
        resource = resources.get(item.statistic_id)
        if resource is None:
            raise HourlyHistoryError("history_quantity_identity_missing")
        if unmapped_sensor(resource):
            continue
        descriptor, metadata, factor = _descriptor(item, resource)
        if (
            descriptor["quantity_id"] in quantities
            or descriptor["statistic_id"] in natives
        ):
            raise HourlyHistoryError("history_quantity_identity_ambiguous")
        quantities.add(descriptor["quantity_id"])
        natives.add(descriptor["statistic_id"])
        hours = tuple(_hour(hour, factor) for hour in item.hours)
        result.append(HistorySeries(descriptor, metadata, hours, item.blocked_reason))
    return tuple(result)


def _descriptor(
    item: HourlySeries, resource: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], float | None]:
    legacy = item.statistic_id
    quantity = resource["quantity"]
    if _STATISTIC_ID.fullmatch(legacy) is None or not legacy.endswith(f"_{quantity}"):
        raise HourlyHistoryError("history_source_quantity_mismatch")
    metadata = {
        **item.metadata,
        "source": STATISTIC_SOURCE,
        "has_sum": False,
        "mean_type": STATISTIC_MEAN_TYPE_ARITHMETIC,
    }
    factor: float | None = None
    kind = "measurement"
    logical_unit = str(item.metadata["unit_of_measurement"])
    if quantity.endswith("_runtime_hours"):
        kind, logical_unit, factor = "runtime", "h", 100.0
        metadata.update(unit_of_measurement="%", unit_class="unitless")
        metadata["name"] = (
            str(item.metadata["name"]).removesuffix(" Hourly") + " Hourly Rate"
        )
    elif quantity in _DEGREE_DAYS:
        kind, logical_unit, factor = "degree_days", "°F·day", 24.0
        metadata.update(unit_of_measurement="°F", unit_class="temperature_delta")
        metadata["name"] = (
            str(item.metadata["name"]).removesuffix(" Hourly") + " Hourly Departure"
        )
    if bool(item.metadata.get("has_sum")) != (factor is not None):
        raise HourlyHistoryError("history_source_representation_mismatch")
    native = _native_statistic_id(legacy, kind)
    metadata["statistic_id"] = native
    descriptor = {
        "quantity_id": quantity_id(resource),
        "thermostat_id": resource["thermostat_id"],
        "sensor_id": resource.get("sensor_id"),
        "quantity": quantity,
        "kind": kind,
        "logical_unit": logical_unit,
        "method_version": METHOD_VERSION,
        "statistic_id": native,
        "legacy_statistic_ids": [legacy],
        "representation": {
            "kind": "arithmetic_mean",
            "native_field": "mean",
            "unit_of_measurement": metadata["unit_of_measurement"],
            "unit_class": metadata.get("unit_class"),
            "logical_multiplier": 1 / factor if factor is not None else 1.0,
            "v2_statistic_id": legacy + HOURLY_V2_SUFFIX,
        },
    }
    return descriptor, metadata, factor


def _native_statistic_id(legacy: str, kind: str) -> str:
    if kind == "runtime":
        legacy = legacy.removesuffix("_runtime_hours") + "_runtime_rate"
    elif kind == "degree_days":
        legacy = legacy.removesuffix("_degree_days") + "_temperature_departure"
    return legacy + "_hourly_v3"


def _hour(hour: HourlyBucket, factor: float | None) -> HourlyBucket:
    if hour.values is None:
        return hour
    if factor is None:
        return replace(hour, values=dict(hour.values))
    mean = hour.values["increment"] * factor
    return replace(
        hour,
        values={"mean": mean} if isfinite(mean) else None,
        reason=hour.reason if isfinite(mean) else "invalid_slots",
    )
