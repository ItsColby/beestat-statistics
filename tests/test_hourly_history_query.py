"""Hour and day coverage read from stored native rows."""

from __future__ import annotations

import copy
import unittest
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.beestat_statistics import hourly_history_query as query_module
from custom_components.beestat_statistics.hourly_history_contract import (
    METHOD_VERSION,
    HourlyHistoryError,
)
from custom_components.beestat_statistics.hourly_rows import (
    HourlyStatisticRow,
    RecorderSnapshot,
)
from tests.hourly_history_keys import (
    AMOUNT_SUMMARY_KEYS,
    BUCKET_KEYS,
    DAY_BUCKET_KEYS,
    DESCRIPTOR_KEYS,
    MEASUREMENT_SUMMARY_KEYS,
    RESPONSE_KEYS,
    SERIES_KEYS,
)

HOUR = timedelta(hours=1)
NEW_YORK = ZoneInfo("America/New_York")
RUNTIME = "thermostat:1:heat_runtime_hours"
TEMPERATURE = "sensor:10:temperature"
RUNTIME_ID = "beestat:zone_heat_runtime_rate_hourly_v3"
TEMPERATURE_ID = "beestat:room_temperature_hourly_v3"
LEGACY_RUNTIME_ID = "beestat:zone_heat_runtime_hours"
RUNTIME_METADATA = {
    "statistic_id": RUNTIME_ID,
    "source": "beestat",
    "unit_of_measurement": "%",
    "unit_class": "unitless",
    "mean_type": 1,
    "has_sum": False,
}
TEMPERATURE_METADATA = {
    "statistic_id": TEMPERATURE_ID,
    "source": "beestat",
    "unit_of_measurement": "°F",
    "unit_class": "temperature",
    "mean_type": 1,
    "has_sum": False,
}
LEGACY_METADATA = {
    "statistic_id": LEGACY_RUNTIME_ID,
    "source": "beestat",
    "unit_of_measurement": "h",
    "unit_class": "duration",
    "mean_type": 0,
    "has_sum": True,
}


def descriptor(quantity, native, kind, unit, representation_unit, unit_class, legacy):
    return {
        "quantity_id": quantity,
        "thermostat_id": 1,
        "sensor_id": None if kind != "measurement" else 10,
        "quantity": quantity.rsplit(":", 1)[1],
        "kind": kind,
        "logical_unit": unit,
        "method_version": METHOD_VERSION,
        "statistic_id": native,
        "legacy_statistic_ids": [legacy],
        "representation": {
            "kind": "arithmetic_mean",
            "native_field": "mean",
            "unit_of_measurement": representation_unit,
            "unit_class": unit_class,
            "logical_multiplier": 0.01 if kind == "runtime" else 1.0,
            "v2_statistic_id": legacy + "_hourly_v2",
        },
    }


DESCRIPTORS = {
    RUNTIME: descriptor(
        RUNTIME, RUNTIME_ID, "runtime", "h", "%", "unitless", LEGACY_RUNTIME_ID
    ),
    TEMPERATURE: descriptor(
        TEMPERATURE,
        TEMPERATURE_ID,
        "measurement",
        "°F",
        "°F",
        "temperature",
        "beestat:room_temperature",
    ),
}


class FakeRecorder:
    """Serve detached snapshots the way the native adapter does."""

    def __init__(self):
        self.rows: dict[str, list[HourlyStatisticRow]] = {}
        self.metadata: dict[str, dict] = {}

    def put(self, statistic_id, metadata, rows):
        self.metadata[statistic_id] = metadata
        self.rows[statistic_id] = sorted(rows, key=lambda row: row.start)

    async def async_snapshot_range(self, statistic_id, start, end):
        rows = self.rows.get(statistic_id, [])
        return RecorderSnapshot(
            tuple(row for row in rows if start <= row.start < end),
            self.metadata.get(statistic_id),
            rows[-1].start if rows else None,
        )


def request(start, end, *quantities, period="hour"):
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "quantity_ids": list(quantities or (RUNTIME,)),
        "period": period,
    }


class HourlyHistoryQueryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.start = datetime(2026, 9, 10, 4, tzinfo=UTC)
        self.recorder = FakeRecorder()
        self.context = {
            "identity": {
                "entry_id": "fixture",
                "api_base": "https://api.beestat.io/",
                "account_anchors": ["account-1"],
            },
            "timezone": "America/New_York",
            "evaluated_at": self.start + timedelta(days=3),
            "adoption": {},
        }

    async def ask(self, start, end, *quantities, period="hour", context=None):
        return await query_module.async_history_response(
            self.recorder,
            request(start, end, *quantities, period=period),
            DESCRIPTORS,
            context or self.context,
        )

    def put_runtime(self, start, means, metadata=RUNTIME_METADATA):
        self.recorder.put(
            RUNTIME_ID,
            metadata,
            [
                HourlyStatisticRow(start + index * HOUR, mean=mean)
                for index, mean in enumerate(means)
            ],
        )

    async def test_ready_hour_is_a_logical_amount_and_absent_hours_are_not_zero(self):
        self.put_runtime(self.start, [50.0, 150.0, 0.0])
        end = self.start + 5 * HOUR
        series = (await self.ask(self.start, end))["series"][0]
        buckets = series["buckets"]
        self.assertEqual([item["reason"] for item in buckets[:3]], ["ready"] * 3)
        self.assertEqual([item["value"] for item in buckets[:3]], [0.5, 1.5, 0.0])
        self.assertEqual(
            [(item["reason"], item["value"]) for item in buckets[3:]],
            [("provisional", None)] * 2,
        )
        self.assertEqual(series["summary"]["verified_hours"], 3)
        self.assertEqual(series["summary"]["observed_amount"], 2.0)
        self.assertIsNone(series["summary"]["complete_total"])

    async def test_hour_before_the_newest_stored_row_without_a_row_is_missing(self):
        self.recorder.put(
            RUNTIME_ID,
            RUNTIME_METADATA,
            [HourlyStatisticRow(self.start + HOUR, mean=50.0)],
        )
        buckets = (await self.ask(self.start, self.start + 3 * HOUR))["series"][0][
            "buckets"
        ]
        self.assertEqual(
            [item["reason"] for item in buckets], ["missing", "ready", "provisional"]
        )

    async def test_hour_ending_after_evaluation_is_provisional_even_with_newer_rows(
        self,
    ):
        self.context["evaluated_at"] = self.start + HOUR + timedelta(minutes=30)
        self.put_runtime(self.start + 2 * HOUR, [50.0])
        buckets = (await self.ask(self.start, self.start + 3 * HOUR))["series"][0][
            "buckets"
        ]
        self.assertEqual(
            [item["reason"] for item in buckets], ["missing", "provisional", "ready"]
        )
        self.assertEqual([item["closed_hours"] for item in buckets], [1, 0, 0])

    async def test_changed_native_metadata_makes_stored_rows_unusable(self):
        self.put_runtime(
            self.start, [50.0], {**RUNTIME_METADATA, "unit_of_measurement": "s"}
        )
        bucket = (await self.ask(self.start, self.start + HOUR))["series"][0][
            "buckets"
        ][0]
        self.assertNotEqual(bucket["reason"], "ready")
        self.assertIsNone(bucket["value"])

    async def test_measurement_keeps_extrema_and_rejects_inconsistent_rows(self):
        self.recorder.put(
            TEMPERATURE_ID,
            TEMPERATURE_METADATA,
            [
                HourlyStatisticRow(self.start, mean=72.0, min=70.0, max=75.0),
                HourlyStatisticRow(self.start + HOUR, mean=72.0, min=73.0, max=75.0),
            ],
        )
        series = (await self.ask(self.start, self.start + 2 * HOUR, TEMPERATURE))[
            "series"
        ][0]
        first, second = series["buckets"]
        self.assertEqual(
            (first["reason"], first["value"], first["min"], first["max"]),
            ("ready", 72.0, 70.0, 75.0),
        )
        self.assertNotEqual(second["reason"], "ready")
        self.assertEqual(series["summary"]["observed_mean"], 72.0)
        self.assertEqual(series["summary"]["summary_basis"], "verified_point_hours")

    async def test_large_finite_measurement_means_stay_finite(self):
        big = 1.5e308
        self.recorder.put(
            TEMPERATURE_ID,
            TEMPERATURE_METADATA,
            [
                HourlyStatisticRow(
                    self.start + index * HOUR, mean=big, min=big, max=big
                )
                for index in range(2)
            ],
        )
        summary = (await self.ask(self.start, self.start + 2 * HOUR, TEMPERATURE))[
            "series"
        ][0]["summary"]
        self.assertEqual(summary["observed_mean"], big)

    async def test_complete_day_is_ready_and_a_partial_day_is_not(self):
        day = datetime(2026, 9, 10, 4, tzinfo=UTC)
        self.put_runtime(day, [50.0] * 23)
        window = (day, day + timedelta(days=1))
        partial_day = (await self.ask(*window, period="day"))["series"][0]["buckets"][0]
        self.assertEqual(partial_day["reason"], "partial")
        self.assertEqual(partial_day["verified_hours"], 23)
        self.assertEqual(partial_day["expected_hours"], 24)
        self.put_runtime(day, [50.0] * 24)
        complete = (await self.ask(*window, period="day"))["series"][0]
        self.assertEqual(complete["buckets"][0]["reason"], "ready")
        self.assertEqual(complete["buckets"][0]["value"], 12.0)
        self.assertEqual(complete["summary"]["complete_total"], 12.0)

    async def test_dst_days_have_twenty_three_and_twenty_five_hours(self):
        for local_day, hours in (
            (datetime(2026, 3, 8, tzinfo=NEW_YORK), 23),
            (datetime(2026, 11, 1, tzinfo=NEW_YORK), 25),
        ):
            with self.subTest(day=local_day.date()):
                first = local_day.replace(tzinfo=NEW_YORK).astimezone(UTC)
                end = (
                    (local_day + timedelta(days=1))
                    .replace(tzinfo=NEW_YORK)
                    .astimezone(UTC)
                )
                self.context["evaluated_at"] = end + timedelta(days=1)
                self.put_runtime(first, [100.0] * hours)
                bucket = (await self.ask(first, end, period="day"))["series"][0][
                    "buckets"
                ][0]
                self.assertEqual((end - first) // HOUR, hours)
                self.assertEqual(bucket["calendar_hours"], hours)
                self.assertEqual(bucket["reason"], "ready")
                self.assertEqual(bucket["value"], float(hours))

    async def test_calendar_that_splits_a_utc_hour_is_rejected(self):
        self.context["timezone"] = "Asia/Kathmandu"
        with self.assertRaisesRegex(HourlyHistoryError, "calendar_splits_utc_hour"):
            await self.ask(self.start, self.start + 2 * HOUR, period="day")

    def put_legacy_days(self, first_day, totals):
        self.recorder.put(
            LEGACY_RUNTIME_ID,
            LEGACY_METADATA,
            [
                HourlyStatisticRow(
                    (first_day + timedelta(days=index))
                    .replace(tzinfo=NEW_YORK)
                    .astimezone(UTC),
                    state=total,
                    sum=total,
                )
                for index, total in enumerate(totals)
            ],
        )

    async def test_closed_day_before_adoption_uses_the_legacy_daily_value(self):
        self.put_legacy_days(datetime(2026, 9, 9, tzinfo=NEW_YORK), (10.0, 14.5))
        self.context["adoption"] = {
            RUNTIME: {
                "timezone": "America/New_York",
                "adopted_at": "2026-09-12T00:00:00+00:00",
            }
        }
        window = (self.start, self.start + timedelta(days=1))
        series = (await self.ask(*window, period="day"))["series"][0]
        bucket = series["buckets"][0]
        self.assertEqual(bucket["reason"], "legacy_day")
        self.assertEqual(bucket["source_basis"], "legacy_daily")
        self.assertEqual(bucket["method_basis"], "legacy_daily_cumulative")
        self.assertEqual(bucket["value"], 4.5)
        self.assertEqual(series["summary"]["legacy_days"], 1)

    async def test_legacy_fallback_needs_the_saved_calendar_and_adoption(self):
        self.put_legacy_days(datetime(2026, 9, 9, tzinfo=NEW_YORK), (10.0, 14.5))
        window = (self.start, self.start + timedelta(days=1))
        for adoption in (
            {},
            {
                RUNTIME: {
                    "timezone": "America/Chicago",
                    "adopted_at": "2026-09-12T00:00:00+00:00",
                }
            },
            {RUNTIME: {"timezone": "America/New_York", "adopted_at": None}},
            {
                RUNTIME: {
                    "timezone": "America/New_York",
                    "adopted_at": "2026-09-10T04:00:00+00:00",
                }
            },
        ):
            with self.subTest(adoption=adoption):
                self.context["adoption"] = adoption
                bucket = (await self.ask(*window, period="day"))["series"][0][
                    "buckets"
                ][0]
                self.assertNotEqual(bucket["reason"], "legacy_day")

    async def test_complete_hourly_day_wins_over_a_legacy_value(self):
        self.put_legacy_days(datetime(2026, 9, 9, tzinfo=NEW_YORK), (10.0, 14.5))
        self.put_runtime(self.start, [50.0] * 24)
        self.context["adoption"] = {
            RUNTIME: {
                "timezone": "America/New_York",
                "adopted_at": "2026-09-12T00:00:00+00:00",
            }
        }
        bucket = (
            await self.ask(self.start, self.start + timedelta(days=1), period="day")
        )["series"][0]["buckets"][0]
        self.assertEqual((bucket["reason"], bucket["value"]), ("ready", 12.0))

    async def test_response_key_sets_are_the_contract(self):
        self.put_runtime(self.start, [50.0] * 24)
        self.recorder.put(
            TEMPERATURE_ID,
            TEMPERATURE_METADATA,
            [HourlyStatisticRow(self.start, mean=72.0, min=70.0, max=75.0)],
        )
        window = (self.start, self.start + timedelta(days=1))
        hourly = await self.ask(*window, RUNTIME, TEMPERATURE)
        daily = await self.ask(*window, RUNTIME, TEMPERATURE, period="day")
        for response, bucket_keys in ((hourly, BUCKET_KEYS), (daily, DAY_BUCKET_KEYS)):
            self.assertEqual(set(response), RESPONSE_KEYS)
            self.assertEqual(response["contract_version"], 4)
            for series in response["series"]:
                self.assertEqual(set(series), SERIES_KEYS)
                self.assertEqual(set(series["descriptor"]), DESCRIPTOR_KEYS)
                self.assertTrue(series["buckets"])
                for bucket in series["buckets"]:
                    self.assertEqual(set(bucket), bucket_keys)
            amount, measurement = response["series"]
            self.assertEqual(set(amount["summary"]), AMOUNT_SUMMARY_KEYS)
            self.assertEqual(set(measurement["summary"]), MEASUREMENT_SUMMARY_KEYS)

    async def test_invalid_requests_fail_with_stable_codes(self):
        for args, code in (
            ((self.start, self.start + timedelta(days=367)), "window_invalid"),
            ((self.start + timedelta(minutes=1), self.start + 2 * HOUR), "whole_hour"),
            ((self.start, self.start), "window_invalid"),
        ):
            with (
                self.subTest(code=code),
                self.assertRaisesRegex(HourlyHistoryError, code),
            ):
                await self.ask(*args)
        with self.assertRaisesRegex(HourlyHistoryError, "quantity_unknown"):
            await self.ask(self.start, self.start + HOUR, "thermostat:9:fan")

    async def test_answering_does_not_mutate_its_inputs(self):
        self.put_runtime(self.start, [50.0])
        descriptors, context = copy.deepcopy(DESCRIPTORS), copy.deepcopy(self.context)
        asked = request(self.start, self.start + HOUR)
        before = copy.deepcopy(asked)
        await query_module.async_history_response(
            self.recorder, asked, descriptors, context
        )
        self.assertEqual(
            (descriptors, context, asked), (DESCRIPTORS, self.context, before)
        )


if __name__ == "__main__":
    unittest.main()
