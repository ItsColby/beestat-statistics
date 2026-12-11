"""Hour and day coverage read from Recorder long-term statistics.

A stored native row is the only evidence an hour is ready: the sync pass writes a
row only for an hour that passed the builder's honesty rules. Days fall back to a
legacy daily value only for days before adoption, in the calendar the legacy
writer used.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .const import STATISTIC_MEAN_TYPE_ARITHMETIC, STATISTIC_SOURCE
from .hourly_history_contract import (
    CONTRACT_VERSION,
    DAILY_POLICY,
    METADATA_FIELDS,
    METHOD_VERSION,
    HourlyHistoryError,
    bounds,
    utc,
)
from .hourly_recorder import HourlyRecorder
from .hourly_rows import HourlyStatisticRow, RecorderSnapshot, finite_number

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_READ_WINDOW = timedelta(days=20)


@dataclass(frozen=True)
class _Query:
    quantities: tuple[str, ...]
    start: datetime
    end: datetime
    period: str
    timezone: str
    evaluated_at: datetime


async def async_history_response(
    recorder: HourlyRecorder,
    request: Mapping[str, Any],
    descriptors: Mapping[str, dict[str, Any]],
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """Answer one contract-4 coverage request.

    ``descriptors`` maps quantity_id to its descriptor. ``context`` carries
    identity, timezone, evaluated_at and ``adoption`` (quantity_id to the saved
    timezone and adopted_at that own that quantity's legacy days).
    """
    start, end = bounds(request["start"], request["end"])
    query = _Query(
        tuple(request["quantity_ids"]),
        start,
        end,
        request.get("period", "hour"),
        context["timezone"],
        utc(context["evaluated_at"]),
    )
    ZoneInfo(query.timezone)  # Validate the calendar owner even for an hourly response.
    if any(identifier not in descriptors for identifier in query.quantities):
        raise HourlyHistoryError("history_quantity_unknown")
    series = [
        await _series(
            recorder,
            query,
            descriptors[identifier],
            context.get("adoption", {}).get(identifier),
        )
        for identifier in query.quantities
    ]
    return {
        "contract_version": CONTRACT_VERSION,
        "identity": {
            key: context.get("identity", {}).get(key)
            for key in ("entry_id", "api_base", "account_anchors")
        },
        "method_version": METHOD_VERSION,
        "daily_policy": DAILY_POLICY,
        "start": query.start.isoformat(),
        "end": query.end.isoformat(),
        "period": query.period,
        "timezone": query.timezone,
        "series": series,
    }


async def _series(
    recorder: HourlyRecorder,
    query: _Query,
    descriptor: dict[str, Any],
    adoption: Mapping[str, Any] | None,
) -> dict[str, Any]:
    snapshot = await recorder.async_snapshot_range(
        descriptor["statistic_id"], query.start, query.end
    )
    usable = _metadata_agrees(descriptor, snapshot.metadata)
    native = {row.start: row for row in snapshot.rows} if usable else {}
    hours = [
        _hour(query, descriptor, stamp, native.get(stamp), snapshot.newest)
        for stamp in _hour_starts(query.start, query.end)
    ]
    buckets = hours
    if query.period == "day":
        legacy = await _legacy_days(recorder, query, descriptor, adoption)
        buckets = [
            _day(query, descriptor, first, end, hours, legacy.get(first))
            for first, end in _day_windows(query)
        ]
    return {
        "descriptor": dict(descriptor),
        "buckets": buckets,
        "summary": _summary(query, descriptor, hours, buckets),
    }


def _hour_starts(start: datetime, end: datetime) -> list[datetime]:
    return [start + index * _HOUR for index in range((end - start) // _HOUR)]


def _expected_metadata(descriptor: Mapping[str, Any]) -> dict[str, Any]:
    representation = descriptor["representation"]
    return {
        "statistic_id": descriptor["statistic_id"],
        "source": STATISTIC_SOURCE,
        "unit_of_measurement": representation["unit_of_measurement"],
        "unit_class": representation["unit_class"],
        "mean_type": STATISTIC_MEAN_TYPE_ARITHMETIC,
        "has_sum": False,
    }


def _metadata_agrees(
    descriptor: Mapping[str, Any], native: Mapping[str, Any] | None
) -> bool:
    if native is None:
        return True  # No metadata means no rows: every hour is judged by absence.
    expected = _expected_metadata(descriptor)
    return all(
        field in native
        and type(native[field]) is type(expected[field])
        and native[field] == expected[field]
        for field in METADATA_FIELDS
    )


def _hour(
    query: _Query,
    descriptor: Mapping[str, Any],
    start: datetime,
    row: HourlyStatisticRow | None,
    newest: datetime | None,
) -> dict[str, Any]:
    end = start + _HOUR
    measurement = descriptor["kind"] == "measurement"
    if row is not None and _valid(row, measurement):
        reason = "ready"
    elif end > query.evaluated_at or newest is None or start > newest:
        reason = "provisional"
    else:
        reason = "missing"
    bucket = _empty_bucket(start, end, query.evaluated_at, reason)
    if reason != "ready" or row is None:
        return bucket
    value = _logical_value(descriptor["kind"], row.mean)
    amount = None if measurement else value
    bucket.update(
        {
            "value": value,
            "min": row.min if measurement else None,
            "max": row.max if measurement else None,
            "verified_hours": 1,
            "observed_amount": amount,
            "complete_total": amount,
            "source_basis": "points",
            "eligible_intervals": [[start.isoformat(), end.isoformat()]],
        }
    )
    return bucket


def _valid(row: HourlyStatisticRow, measurement: bool) -> bool:
    if finite_number(row.mean) is None or row.state is not None or row.sum is not None:
        return False
    if not measurement:
        return row.min is None and row.max is None
    low, high = finite_number(row.min), finite_number(row.max)
    return (
        low is not None and high is not None and low <= finite_number(row.mean) <= high  # type: ignore[operator]
    )


def _logical_value(kind: str, native_mean: Any) -> float:
    value = finite_number(native_mean)
    if value is None:
        raise HourlyHistoryError("history_nonfinite_value")
    return value / {"runtime": 100, "degree_days": 24, "measurement": 1}[kind]


def _empty_bucket(
    start: datetime, end: datetime, evaluated_at: datetime, reason: str
) -> dict[str, Any]:
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "value": None,
        "min": None,
        "max": None,
        "reason": reason,
        "verified_hours": 0,
        "expected_hours": 1,
        "closed_hours": int(end <= evaluated_at),
        "observed_amount": None,
        "complete_total": None,
        "source_basis": "unavailable",
        "method_basis": METHOD_VERSION,
        "eligible_intervals": [],
    }


def _sum(values: list[float]) -> float | None:
    if not values:
        return None
    try:
        value = math.fsum(values)
    except OverflowError as err:
        raise HourlyHistoryError("history_aggregate_overflow") from err
    if not math.isfinite(value):
        raise HourlyHistoryError("history_aggregate_overflow")
    return value


def _day_windows(query: _Query) -> list[tuple[datetime, datetime]]:
    zone = ZoneInfo(query.timezone)
    day = query.start.astimezone(zone).date()
    windows: list[tuple[datetime, datetime]] = []
    while (first := datetime.combine(day, time.min, zone).astimezone(UTC)) < query.end:
        end = datetime.combine(day + _DAY, time.min, zone).astimezone(UTC)
        if any(
            stamp.minute or stamp.second or stamp.microsecond for stamp in (first, end)
        ):
            raise HourlyHistoryError("history_calendar_splits_utc_hour")
        windows.append((first, end))
        day += _DAY
    return windows


def _day(
    query: _Query,
    descriptor: Mapping[str, Any],
    first: datetime,
    end: datetime,
    hours: list[dict[str, Any]],
    legacy: Mapping[str, Any] | None,
) -> dict[str, Any]:
    start, stop = max(query.start, first), min(query.end, end)
    first_index = (start - query.start) // _HOUR
    included = hours[first_index : first_index + (stop - start) // _HOUR]
    verified = [item for item in included if item["reason"] == "ready"]
    bucket = _point_day(query, descriptor, start, stop, included, verified)
    bucket.update(
        {
            "calendar_start": first.isoformat(),
            "calendar_end": end.isoformat(),
            "calendar_hours": (end - first) // _HOUR,
        }
    )
    whole_day = start == first and stop == end
    if whole_day and len(verified) == (end - first) // _HOUR:
        bucket.update({"reason": "ready", "eligible_intervals": _intervals(verified)})
        bucket["complete_total"] = bucket["observed_amount"]
        return bucket
    if whole_day and legacy is not None:
        return _legacy_day(bucket, descriptor, first, end, legacy)
    return bucket


def _point_day(
    query: _Query,
    descriptor: Mapping[str, Any],
    start: datetime,
    end: datetime,
    included: list[dict[str, Any]],
    verified: list[dict[str, Any]],
) -> dict[str, Any]:
    amount = descriptor["kind"] != "measurement"
    values = [item["value"] for item in verified]
    total = _sum(values) if amount else None
    reasons = {item["reason"] for item in included}
    reason = (
        "partial"
        if verified
        else "provisional"
        if "provisional" in reasons
        else "missing"
    )
    bucket = _empty_bucket(start, end, query.evaluated_at, reason)
    bucket.update(
        {
            "value": total if amount else _mean(values),
            "min": None if amount else min((i["min"] for i in verified), default=None),
            "max": None if amount else max((i["max"] for i in verified), default=None),
            "verified_hours": len(verified),
            "expected_hours": len(included),
            "closed_hours": sum(item["closed_hours"] for item in included),
            "observed_amount": total if amount else None,
            "point_observed_amount": total if amount else None,
            "source_basis": "points" if verified else "unavailable",
            "observed_intervals": _intervals(verified),
            "coverage_reasons": dict(Counter(item["reason"] for item in included)),
        }
    )
    return bucket


def _intervals(hours: list[dict[str, Any]]) -> list[list[str]]:
    return [[item["start"], item["end"]] for item in hours]


def _legacy_day(
    bucket: dict[str, Any],
    descriptor: Mapping[str, Any],
    first: datetime,
    end: datetime,
    legacy: Mapping[str, Any],
) -> dict[str, Any]:
    amount = descriptor["kind"] != "measurement"
    value = legacy["value"]
    return {
        **bucket,
        "value": value,
        "min": None if amount else legacy["min"],
        "max": None if amount else legacy["max"],
        "reason": "legacy_day",
        "source_basis": "legacy_daily",
        "method_basis": legacy["method"],
        "observed_amount": value if amount else None,
        "complete_total": value if amount else None,
        "eligible_intervals": [
            [stamp.isoformat(), (stamp + _HOUR).isoformat()]
            for stamp in _hour_starts(first, end)
        ],
    }


def _summary(
    query: _Query,
    descriptor: Mapping[str, Any],
    hours: list[dict[str, Any]],
    buckets: list[dict[str, Any]],
) -> dict[str, Any]:
    verified = [item for item in hours if item["reason"] == "ready"]
    eligible = [item for item in buckets if item["eligible_intervals"]]
    common = {
        "scope": "query",
        "start": query.start.isoformat(),
        "end": query.end.isoformat(),
        "verified_hours": len(verified),
        "expected_hours": len(hours),
        "closed_hours": sum(item["closed_hours"] for item in hours),
        "eligible_hours": sum(len(item["eligible_intervals"]) for item in eligible),
        "eligible_buckets": len(eligible),
        "legacy_days": sum(item["source_basis"] == "legacy_daily" for item in buckets),
        "coverage_reasons": dict(Counter(item["reason"] for item in hours)),
    }
    if descriptor["kind"] != "measurement":
        total = _sum(
            [
                item["observed_amount"]
                for item in buckets
                if item["observed_amount"] is not None
            ]
        )
        return {
            **common,
            "observed_amount": total,
            "complete_total": total if len(eligible) == len(buckets) else None,
            "eligible_amount": _sum([item["value"] for item in eligible]),
        }
    return {
        **common,
        "observed_mean": _mean([item["value"] for item in verified]),
        "observed_min": min((item["min"] for item in verified), default=None),
        "observed_max": max((item["max"] for item in verified), default=None),
        "summary_basis": "verified_point_hours",
    }


def _mean(values: list[float]) -> float | None:
    """Average finite measurements without overflowing their intermediate sum."""
    if not values:
        return None
    scale = max(abs(value) for value in values)
    return (
        scale * (math.fsum(value / scale for value in values) / len(values))
        if scale
        else 0.0
    )


async def _legacy_days(
    recorder: HourlyRecorder,
    query: _Query,
    descriptor: Mapping[str, Any],
    adoption: Mapping[str, Any] | None,
) -> dict[datetime, dict[str, Any]]:
    """Return closed days before adoption that the legacy writer stored.

    The saved timezone and adoption time own the calendar; a missing or different
    one yields no fallback rather than a substituted current value.
    """
    if (
        adoption is None
        or adoption.get("timezone") != query.timezone
        or adoption.get("adopted_at") is None
    ):
        return {}
    aliases = descriptor["legacy_statistic_ids"]
    zone = ZoneInfo(query.timezone)
    days = _eligible_days(query, zone, utc(adoption["adopted_at"]))
    if not days:
        return {}
    rows = await _read_legacy_rows(
        recorder,
        aliases[0],
        _midnight(days[0] - _DAY, zone),
        _midnight(days[-1] + _DAY, zone),
        _legacy_metadata(aliases[0], descriptor),
        zone,
    )
    result: dict[datetime, dict[str, Any]] = {}
    for day in days:
        row = rows.get(_midnight(day, zone))
        if row is not None:
            numeric = _daily_numeric(
                descriptor["kind"], row, rows.get(_midnight(day - _DAY, zone))
            )
            if numeric is not None:
                result[_midnight(day, zone)] = numeric
    return result


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, zone).astimezone(UTC)


def _eligible_days(query: _Query, zone: ZoneInfo, adopted_at: datetime) -> list[date]:
    day = query.start.astimezone(zone).date()
    adoption_day = adopted_at.astimezone(zone).date()
    days: list[date] = []
    while day < adoption_day and (start := _midnight(day, zone)) < query.end:
        stop = _midnight(day + _DAY, zone)
        if query.start <= start and stop <= min(query.end, query.evaluated_at):
            days.append(day)
        day += _DAY
    return days


def _legacy_metadata(alias: str, descriptor: Mapping[str, Any]) -> dict[str, Any]:
    kind = descriptor["kind"]
    if kind == "runtime":
        unit, unit_class = "h", "duration"
    elif kind == "degree_days":
        unit, unit_class = "degree days", None
    else:
        unit, unit_class = (
            descriptor["logical_unit"],
            descriptor["representation"]["unit_class"],
        )
    return {
        "statistic_id": alias,
        "source": STATISTIC_SOURCE,
        "unit_of_measurement": unit,
        "unit_class": unit_class,
        "mean_type": 1 if kind == "measurement" else 0,
        "has_sum": kind != "measurement",
    }


async def _read_legacy_rows(
    recorder: HourlyRecorder,
    alias: str,
    start: datetime,
    end: datetime,
    expected: dict[str, Any],
    zone: ZoneInfo,
) -> dict[datetime, HourlyStatisticRow]:
    rows: dict[datetime, HourlyStatisticRow] = {}
    while start < end:
        stop = min(start + _READ_WINDOW, end)
        snapshot: RecorderSnapshot = await recorder.async_snapshot_range(
            alias, start, stop
        )
        if snapshot.metadata is not None and any(
            snapshot.metadata.get(field) != expected[field] for field in expected
        ):
            return {}
        for row in snapshot.rows:
            if row.start.astimezone(zone).timetz().replace(tzinfo=None) == time.min:
                rows[row.start] = row
        start = stop
    return rows


def _daily_numeric(
    kind: str, row: HourlyStatisticRow, previous: HourlyStatisticRow | None
) -> dict[str, Any] | None:
    if kind == "measurement":
        return _measurement(row)
    if previous is None or not _counter(row) or not _counter(previous):
        return None
    assert row.sum is not None and previous.sum is not None
    if row.sum < previous.sum:
        return None
    return {
        "method": "legacy_daily_cumulative",
        "value": row.sum - previous.sum,
    }


def _counter(row: HourlyStatisticRow) -> bool:
    return (
        row.sum is not None
        and finite_number(row.sum) is not None
        and finite_number(row.state) is not None
        and row.sum >= 0
        and row.state == row.sum
        and row.mean is None
        and row.min is None
        and row.max is None
    )


def _measurement(row: HourlyStatisticRow) -> dict[str, Any] | None:
    if (
        row.mean is None
        or finite_number(row.mean) is None
        or row.sum is not None
        or row.state is not None
    ):
        return None
    if row.min is not None and (finite_number(row.min) is None or row.min > row.mean):
        return None
    if row.max is not None and (finite_number(row.max) is None or row.max < row.mean):
        return None
    return {
        "method": "legacy_sample_mean",
        "value": row.mean,
        "min": row.min,
        "max": row.max,
    }
