"""Filter cycle projections from daily Beestat data."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.beestat_statistics.blower_power import (
    PowerHour,
    blower_hours_by_day,
)
from custom_components.beestat_statistics.config_model import ConfiguredThermostat
from custom_components.beestat_statistics.filter_forecast import build_filter_forecast

LOCAL_TZ = ZoneInfo("America/New_York")


def _forecast(
    rows,
    *,
    today=date(2026, 7, 5),
    lifetime=10,
    max_age=30,
    changed=date(2026, 7, 1),
    power=None,
    blower_hours=None,
):
    return build_filter_forecast(
        ConfiguredThermostat(
            thermostat_id=1,
            slug="zone",
            name="Zone",
            filter_lifetime_runtime_hours=lifetime,
            filter_max_age_days=max_age,
            filter_notice_days=2,
            filter_power_entity_id=power,
        ),
        rows,
        changed_date=changed,
        changed_source="configured",
        today=today,
        local_tz=LOCAL_TZ,
        blower_hours=blower_hours,
    )


def test_change_day_is_excluded_and_partial_today_counts() -> None:
    forecast = _forecast(
        [
            {"date": "2026-07-01", "count": 288, "sum_fan": 36000},
            {"date": "2026-07-02", "count": 288, "sum_fan": 3600},
            {"date": "2026-07-04", "count": 42, "sum_fan": 7200},
            {"date": "2026-07-05", "count": 12, "sum_fan": 3600},
            {"date": "2026-07-06", "count": 288, "sum_fan": 36000},
        ]
    )
    assert forecast.runtime_hours == 4
    assert forecast.runtime_missing_days == 1
    assert forecast.remaining_runtime_hours == 6
    assert forecast.recent_runtime_hours_per_day == 5.5
    assert forecast.runtime_due_date == date(2026, 7, 6)


@pytest.mark.parametrize(
    ("max_age", "due_date", "due_by", "past_due"),
    [
        (10, date(2026, 7, 4), "runtime", True),
        (2, date(2026, 7, 3), "max_age", True),
        (3, date(2026, 7, 4), "max_age", True),
    ],
)
def test_lifetime_crossing_and_calendar_limit(
    max_age, due_date, due_by, past_due
) -> None:
    forecast = _forecast(
        [
            {"date": "2026-07-02", "count": 24, "sum_fan": 7200},
            {"date": "2026-07-04", "count": 120, "sum_fan": 28800},
            {"date": "2026-07-05", "count": 12, "sum_fan": 3600},
        ],
        max_age=max_age,
    )

    assert forecast.runtime_due_date == date(2026, 7, 4)
    assert forecast.due_date == due_date
    assert forecast.due_by == due_by
    assert forecast.due is past_due
    assert forecast.due_soon is True
    assert forecast.days_remaining == (due_date - date(2026, 7, 5)).days


def test_runtime_and_remaining_hours_add_up_to_the_lifetime() -> None:
    forecast = _forecast(
        [
            {"date": f"2026-07-{day:02}", "count": 288, "sum_fan": 86400}
            for day in range(2, 14)
        ]
        + [{"date": "2026-07-14", "count": 20, "sum_fan": 6840}],
        today=date(2026, 7, 14),
        lifetime=300,
    )
    assert forecast.runtime_hours == 289.9
    assert forecast.remaining_runtime_hours == 10.1


def test_projection_stays_anchored_to_latest_data_day() -> None:
    rows = [{"date": "2026-07-03", "count": 288, "sum_fan": 7200}]
    first = _forecast(rows)
    second = _forecast(rows, today=date(2026, 7, 6))

    assert first.runtime_due_date == second.runtime_due_date == date(2026, 7, 7)
    assert first.days_remaining == 2
    assert second.days_remaining == 1
    assert second.due is False
    assert second.due_soon is True


def test_recent_rate_uses_only_complete_local_days_across_dst() -> None:
    forecast = _forecast(
        [
            {"date": "2026-03-07", "count": 288, "sum_fan": 3600},
            {"date": "2026-03-08", "count": 276, "sum_fan": 10800},
            {"date": "2026-03-09", "count": 277, "sum_fan": 7200},
            {"date": "2026-03-10", "count": 288, "sum_fan": 36000},
        ],
        today=date(2026, 3, 10),
        changed=None,
    )

    assert forecast.recent_runtime_hours_per_day == 2
    assert (
        forecast.due_date
        is forecast.due_by
        is forecast.due
        is forecast.due_soon
        is None
    )


def test_invalid_runtime_does_not_disable_calendar_limit() -> None:
    forecast = _forecast(
        [
            {"date": "bad", "count": 288, "sum_fan": 3600},
            {"date": "2026-07-02", "count": 288, "sum_fan": -1},
            {"date": "2026-07-03", "count": 288, "sum_fan": 3600, "deleted": "1"},
        ]
    )

    assert forecast.runtime_hours is forecast.runtime_due_date is None
    assert forecast.runtime_missing_days == 2
    assert forecast.due_by == "max_age"
    assert forecast.due_date == date(2026, 7, 31)


def test_unrepresentable_age_limit_is_unknown() -> None:
    forecast = _forecast([], today=date.max, changed=date.max)
    assert forecast.due_date is forecast.max_age_due_date is None


def _hours(day: int, *readings: tuple[float, float, float]) -> list[PowerHour]:
    """Hourly (mean, min, max) readings from local midnight of 2026-07-<day>."""

    first = datetime(2026, 7, day, 4, tzinfo=UTC)
    return [
        PowerHour(first + timedelta(hours=index), mean, low, high)
        for index, (mean, low, high) in enumerate(readings)
    ]


def _blower(*hours: PowerHour, blower_w: float = 82):
    return blower_hours_by_day(hours, blower_w, LOCAL_TZ)


IDLE = (7.5, 7.5, 9.0)
BLOWER_ONLY = (82.0, 80.0, 90.0)


@pytest.mark.parametrize(
    ("readings", "expected"),
    [
        # Humidifier-only day: blower hours come from power.
        ([IDLE] * 14 + [BLOWER_ONLY] * 10, 10),
        # A cooling hour contributes nothing from power.
        ([IDLE] * 23 + [(820.0, 7.5, 830.0)], 0),
        ([IDLE, BLOWER_ONLY, BLOWER_ONLY, (820.0, 80.0, 830.0)], 2),
        # A heat-call hour with a low maximum clamps to one blower hour.
        ([IDLE, (320.0, 80.0, 399.0)], 1),
        # Readings below idle never subtract.
        ([IDLE, (5.0, 7.5, 9.0)], 0),
        # Idle falls back to 10 W when minimums are missing.
        ([(46.0, None, 50.0)], 0.5),
    ],
)
def test_blower_hours_from_power(readings, expected) -> None:
    hours = [
        PowerHour(datetime(2026, 7, 2, 4, tzinfo=UTC) + timedelta(hours=i), *reading)
        for i, reading in enumerate(readings)
    ]
    result = blower_hours_by_day(hours, 82, LOCAL_TZ)
    assert result[date(2026, 7, 2)] == pytest.approx(expected)


def test_empty_power_map_reports_beestat_fan() -> None:
    rows = [{"date": "2026-07-02", "count": 288, "sum_fan": 3600}]
    forecast = _forecast(rows, power="sensor.furnace_power", blower_hours={})

    assert forecast.runtime_hours == _forecast(rows).runtime_hours == 1
    assert forecast.runtime_source == "beestat_fan"


def test_power_outside_the_cycle_does_not_change_the_source() -> None:
    forecast = _forecast(
        [{"date": "2026-07-02", "count": 288, "sum_fan": 3600}],
        power="sensor.furnace_power",
        blower_hours={date(2026, 6, 30): 5.0},
    )

    assert forecast.runtime_source == "beestat_fan"


def test_humidifier_day_uses_power_over_beestat_fan() -> None:
    forecast = _forecast(
        [{"date": "2026-07-02", "count": 288, "sum_fan": 2592}],
        power="sensor.furnace_power",
        blower_hours={date(2026, 7, 2): 9.0},
    )

    assert forecast.runtime_hours == 9
    assert forecast.runtime_source == "beestat_fan_or_blower_power"


def test_cooling_day_keeps_beestat_fan_when_power_is_excluded() -> None:
    blower = _blower(*_hours(2, (820.0, 7.5, 830.0), BLOWER_ONLY))
    forecast = _forecast(
        [{"date": "2026-07-02", "count": 288, "sum_fan": 3600}],
        power="sensor.furnace_power",
        blower_hours=blower,
    )

    assert forecast.runtime_hours == 1


def test_day_without_statistics_falls_back_to_beestat() -> None:
    forecast = _forecast(
        [
            {"date": "2026-07-02", "count": 288, "sum_fan": 3600},
            {"date": "2026-07-03", "count": 288, "sum_fan": 7200},
        ],
        power="sensor.furnace_power",
        blower_hours={date(2026, 7, 2): 0.5},
    )

    assert forecast.runtime_hours == 3


def test_recent_rate_uses_the_same_per_day_rule() -> None:
    forecast = _forecast(
        [
            {"date": "2026-07-02", "count": 288, "sum_fan": 3600},
            {"date": "2026-07-03", "count": 288, "sum_fan": 3600},
        ],
        power="sensor.furnace_power",
        blower_hours={date(2026, 7, 2): 9.0},
    )

    assert forecast.recent_runtime_hours_per_day == 5


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        # Spring-forward day is 23 local hours; the 24th row is the next day.
        (
            datetime(2026, 3, 8, 5, tzinfo=UTC),
            {date(2026, 3, 8): 23, date(2026, 3, 9): 1},
        ),
        # Fall-back day is 25 local hours.
        (datetime(2026, 11, 1, 4, tzinfo=UTC), {date(2026, 11, 1): 24}),
    ],
)
def test_blower_hours_follow_local_days_across_dst(start, expected) -> None:
    hours = [PowerHour(start + timedelta(hours=i), 82.0, 7.5, 90.0) for i in range(24)]

    assert blower_hours_by_day(hours, 82, LOCAL_TZ) == pytest.approx(expected)
