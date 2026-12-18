"""Estimate furnace blower hours from hourly long-term power statistics."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import get_instance

_LOGGER = logging.getLogger(__name__)

IDLE_FALLBACK_W = 10.0
# Above this hourly maximum the furnace ran something other than the blower
# alone; Beestat fan time covers that hour instead.
BLOWER_MAX_W = 400.0
# The recorder compiles an hour shortly after it ends; a day is final once its
# last hour has had this long to compile.
_SETTLE_DELAY = timedelta(hours=2)


@dataclass(frozen=True, slots=True)
class PowerHour:
    """One hourly mean/min/max power statistic in watts."""

    start: datetime
    mean: float
    low: float | None
    high: float | None


def power_hours_from_rows(rows: Iterable[Mapping[str, Any]]) -> tuple[PowerHour, ...]:
    """Detach recorder rows, dropping any without a finite start and mean."""

    hours = []
    for row in rows:
        start, mean = row.get("start"), _number(row.get("mean"))
        if not isinstance(start, int | float) or mean is None:
            continue
        hours.append(
            PowerHour(
                datetime.fromtimestamp(start, UTC),
                mean,
                _number(row.get("min")),
                _number(row.get("max")),
            )
        )
    return tuple(hours)


def blower_hours_by_day(
    hours: Iterable[PowerHour], blower_w: float, local_tz: ZoneInfo
) -> dict[date, float]:
    """Return blower hours for each local day that has power statistics.

    Idle is the day's lowest hourly minimum. Each hour whose maximum stays within
    the blower-only range adds its mean's fraction of the idle-to-blower span,
    clamped to one hour. Hours reaching `BLOWER_MAX_W` add nothing. A heat-call
    hour in range counts as blower time, so the result errs high on heat days.
    """

    by_day: dict[date, list[PowerHour]] = {}
    for hour in hours:
        by_day.setdefault(hour.start.astimezone(local_tz).date(), []).append(hour)
    result: dict[date, float] = {}
    for day, day_hours in by_day.items():
        lows = [hour.low for hour in day_hours if hour.low is not None]
        idle = min(lows) if lows else IDLE_FALLBACK_W
        span = blower_w - idle
        total = 0.0
        for hour in day_hours:
            if span <= 0 or (hour.high is not None and hour.high > BLOWER_MAX_W):
                continue
            total += min(max((hour.mean - idle) / span, 0.0), 1.0)
        result[day] = total
    return result


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if isfinite(value) else None


class PowerStatisticsCache:
    """Hold hourly power statistics per entity, reading only unsettled days."""

    def __init__(self, hass: HomeAssistant, local_tz: ZoneInfo) -> None:
        self._hass = hass
        self._local_tz = local_tz
        self._hours: dict[str, dict[date, tuple[PowerHour, ...]]] = {}
        self._settled: dict[str, set[date]] = {}

    async def async_refresh(
        self, first_days: Mapping[str, date], now: datetime
    ) -> None:
        """Read each entity's statistics from its first unsettled day through now.

        A failed read keeps the cached days; days never read stay absent.
        """

        today = now.astimezone(self._local_tz).date()
        for entity_id, first_day in first_days.items():
            settled = self._settled.setdefault(entity_id, set())
            days = self._hours.setdefault(entity_id, {})
            for day in [day for day in days if day < first_day]:
                del days[day]
                settled.discard(day)
            unsettled = [
                first_day + timedelta(days=offset)
                for offset in range((today - first_day).days + 1)
                if first_day + timedelta(days=offset) not in settled
            ]
            if not unsettled:
                continue
            start = datetime.combine(unsettled[0], time.min, self._local_tz)
            try:
                rows = await self._async_read(entity_id, start, now)
            except Exception:  # noqa: BLE001 - statistics are an optional input
                _LOGGER.warning("Could not read power statistics for %s", entity_id)
                continue
            fresh: dict[date, list[PowerHour]] = {}
            for hour in power_hours_from_rows(rows):
                fresh.setdefault(
                    hour.start.astimezone(self._local_tz).date(), []
                ).append(hour)
            for day in unsettled:
                if day in fresh:
                    days[day] = tuple(fresh[day])
                else:
                    days.pop(day, None)
                end = datetime.combine(
                    day + timedelta(days=1), time.min, self._local_tz
                )
                if now >= end + _SETTLE_DELAY:
                    settled.add(day)

    def blower_hours(self, entity_id: str, blower_w: float) -> dict[date, float]:
        """Return cached blower hours by local day for one entity."""

        days = self._hours.get(entity_id, {})
        return blower_hours_by_day(
            (hour for hours in days.values() for hour in hours),
            blower_w,
            self._local_tz,
        )

    async def _async_read(
        self, entity_id: str, start: datetime, end: datetime
    ) -> list[Mapping[str, Any]]:
        result = await get_instance(self._hass).async_add_executor_job(
            partial(
                statistics_during_period,
                self._hass,
                start.astimezone(UTC),
                end.astimezone(UTC),
                {entity_id},
                "hour",
                {"power": "W"},
                {"mean", "min", "max"},
            )
        )
        rows = result.get(entity_id, [])
        return list(rows)
