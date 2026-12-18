"""Calculate the filter replacement forecast from daily Beestat summaries.

A thermostat with a furnace power sensor counts each day as the larger of
Beestat fan time and the blower time derived from that sensor."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import ceil, floor, fsum
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from .config_rows import as_bool, finite_nonnegative, parse_iso_date_prefix
from .const import FILTER_RECENT_RUNTIME_DAYS

if TYPE_CHECKING:
    from .config_model import ConfiguredThermostat

_STEP = 300


@dataclass(frozen=True, slots=True)
class FilterForecast:
    """Derived replacement forecast for one thermostat filter."""

    changed_date: date | None
    changed_source: str | None
    runtime_hours: float | None
    recent_runtime_hours_per_day: float | None
    lifetime_runtime_hours: float
    remaining_runtime_hours: float | None
    runtime_due_date: date | None
    max_age_days: int
    max_age_due_date: date | None
    due_date: date | None
    due_by: Literal["runtime", "max_age"] | None
    days_remaining: int | None
    notice_days: int
    due: bool | None
    due_soon: bool | None
    runtime_missing_days: int | None
    runtime_source: Literal["beestat_fan", "beestat_fan_or_blower_power"] = (
        "beestat_fan"
    )


def build_filter_forecast(
    thermostat: ConfiguredThermostat,
    rows: Iterable[Mapping[str, Any]],
    *,
    changed_date: date | None,
    changed_source: str | None,
    today: date,
    local_tz: ZoneInfo,
    blower_hours: Mapping[date, float] | None = None,
) -> FilterForecast:
    """Project replacement from observed runtime and the calendar limit.

    `blower_hours` maps local days to power-derived blower hours and applies only
    to a thermostat with a furnace power sensor; a day it omits counts Beestat fan
    time alone.
    """

    days = _summary_days(rows)
    blower_hours = (blower_hours or {}) if thermostat.filter_power_entity_id else {}
    rate = build_recent_runtime_rate(
        days, today=today, local_tz=local_tz, blower_hours=blower_hours
    )
    lifetime = thermostat.filter_lifetime_runtime_hours
    runtime = remaining = None
    runtime_due = max_age_due = None
    missing = None
    if changed_date is not None:
        runtime, remaining, runtime_due, missing = _cycle_runtime(
            days, changed_date, today, local_tz, lifetime, rate, blower_hours
        )
        max_age_due = _date_after_days(changed_date, thermostat.filter_max_age_days)

    due_by: Literal["runtime", "max_age"] | None = None
    due_date = max_age_due
    if runtime_due is not None and (max_age_due is None or runtime_due < max_age_due):
        due_date, due_by = runtime_due, "runtime"
    elif max_age_due is not None:
        due_by = "max_age"
    days_remaining = (due_date - today).days if due_date is not None else None
    return FilterForecast(
        changed_date=changed_date,
        changed_source=changed_source,
        runtime_hours=runtime,
        recent_runtime_hours_per_day=rate,
        lifetime_runtime_hours=lifetime,
        remaining_runtime_hours=remaining,
        runtime_due_date=runtime_due,
        max_age_days=thermostat.filter_max_age_days,
        max_age_due_date=max_age_due,
        due_date=due_date,
        due_by=due_by,
        days_remaining=days_remaining,
        notice_days=thermostat.filter_notice_days,
        due=days_remaining <= 0 if days_remaining is not None else None,
        due_soon=(
            days_remaining <= thermostat.filter_notice_days
            if days_remaining is not None
            else None
        ),
        runtime_missing_days=missing,
        runtime_source=(
            "beestat_fan_or_blower_power"
            if thermostat.filter_power_entity_id
            else "beestat_fan"
        ),
    )


def _cycle_runtime(
    days: Mapping[date, Mapping[str, Any]],
    changed_date: date,
    today: date,
    local_tz: ZoneInfo,
    lifetime: float,
    rate: float | None,
    blower_hours: Mapping[date, float],
) -> tuple[float | None, float | None, date | None, int]:
    cycle_days = sorted(day for day in days if changed_date < day <= today)
    missing = max((today - changed_date).days - 1, 0) - sum(
        day < today for day in cycle_days
    )
    lifetime_seconds = round(lifetime * 3600)
    total = 0.0
    has_runtime = False
    threshold_date = None
    for day in cycle_days:
        if (
            seconds := _day_runtime_seconds(
                day, days[day], local_tz, blower_hours.get(day)
            )
        ) is None:
            continue
        has_runtime = True
        total += seconds
        if threshold_date is None and total >= lifetime_seconds:
            threshold_date = day
    if not has_runtime:
        return None, None, None, missing
    runtime = floor(total / 360) / 10
    remaining = ceil(max(lifetime_seconds - total, 0) / 360) / 10
    runtime_due = threshold_date
    if runtime_due is None and rate:
        runtime_due = _date_after_days(cycle_days[-1], int(remaining / rate))
    return runtime, remaining, runtime_due, missing


def build_recent_runtime_rate(
    days: Mapping[date, Mapping[str, Any]],
    *,
    today: date,
    local_tz: ZoneInfo,
    blower_hours: Mapping[date, float] | None = None,
) -> float | None:
    """Average complete past local days in the recent window."""

    first = today - timedelta(days=FILTER_RECENT_RUNTIME_DAYS)
    values = []
    for day, row in days.items():
        if not first <= day < today:
            continue
        duration = _day_seconds(day, local_tz)
        count = finite_nonnegative(row.get("count"))
        runtime = _day_runtime_seconds(
            day, row, local_tz, (blower_hours or {}).get(day)
        )
        if count == duration / _STEP and runtime is not None:
            values.append(runtime)
    return round(fsum(values) / 3600 / len(values), 2) if values else None


def _day_runtime_seconds(
    day: date,
    row: Mapping[str, Any],
    local_tz: ZoneInfo,
    blower_hours: float | None,
) -> float | None:
    """Return the larger of Beestat fan seconds and power-derived blower seconds."""

    duration = _day_seconds(day, local_tz)
    fan = finite_nonnegative(row.get("sum_fan"), duration)
    if blower_hours is None:
        return fan
    blower = min(blower_hours * 3600, duration)
    return blower if fan is None else max(fan, blower)


def _day_seconds(day: date, local_tz: ZoneInfo) -> float:
    """Use elapsed UTC time for five-minute slots on DST transition days."""

    start = datetime.combine(day, time.min, local_tz).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time.min, local_tz).astimezone(UTC)
    return (end - start).total_seconds()


def _summary_days(rows: Iterable[Mapping[str, Any]]) -> dict[date, Mapping[str, Any]]:
    effective: dict[date, Mapping[str, Any]] = {}
    for row in rows:
        if (day := parse_iso_date_prefix(row.get("date"))) is None:
            continue
        effective[day] = row
    return {
        day: row for day, row in effective.items() if not as_bool(row.get("deleted"))
    }


def _date_after_days(start: date, days: int) -> date | None:
    """Leave an unrepresentable forecast unknown while retaining other limits."""

    try:
        return start + timedelta(days=days)
    except OverflowError:
        return None
