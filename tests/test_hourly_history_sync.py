"""The routine sync pass and the admin point import, against a fake Recorder."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.beestat_statistics import hourly_history_sync as sync_module
from custom_components.beestat_statistics.api import BeestatApiError
from custom_components.beestat_statistics.config_model import (
    BeestatConfig,
    ConfiguredSensor,
    ConfiguredThermostat,
)
from custom_components.beestat_statistics.hourly_history_contract import (
    HourlyHistoryError,
)
from custom_components.beestat_statistics.hourly_rows import (
    HourlyStatisticRow,
    RecorderSnapshot,
)

QUANTITY = "sensor:10:temperature"
STATISTIC_ID = "beestat:room_a_temperature_hourly_v3"
HOUR = timedelta(hours=1)
FIRST = datetime(2026, 9, 10, 10, tzinfo=UTC)
NOW = FIRST + timedelta(hours=2, minutes=30)
CONFIG = BeestatConfig(
    thermostats=(ConfiguredThermostat(1, "zone_a", "Zone A"),),
    sensors=(
        ConfiguredSensor(
            10, "room_a", "Room A", 1, "zone_a", True, False, False, False
        ),
    ),
)


class FakeRecorder:
    """Store submitted rows the way Recorder would, and remember each submission."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[datetime, HourlyStatisticRow]] = {}
        self.metadata: dict[str, dict[str, Any]] = {}
        self.submissions: list[tuple[str, tuple[HourlyStatisticRow, ...]]] = []

    def put(self, statistic_id: str, rows: list[HourlyStatisticRow]) -> None:
        self.rows.setdefault(statistic_id, {}).update({row.start: row for row in rows})

    async def async_snapshot_range(self, statistic_id, start, end):
        rows = sorted(self.rows.get(statistic_id, {}).values(), key=lambda r: r.start)
        return RecorderSnapshot(
            tuple(row for row in rows if start <= row.start < end),
            self.metadata.get(statistic_id),
            rows[-1].start if rows else None,
        )

    def submit(self, metadata, rows) -> None:
        statistic_id = metadata["statistic_id"]
        self.metadata[statistic_id] = dict(metadata)
        self.put(statistic_id, list(rows))
        self.submissions.append((statistic_id, tuple(rows)))


class FakeClient:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.error: Exception | None = None

    async def async_read_runtime_thermostat(self, thermostat_id, first, last):
        return []

    async def async_read_runtime_sensor(self, sensor_id, first, last):
        if self.error:
            raise self.error
        return [dict(row) for row in self.rows]


def slots(hour: datetime, temperature: float = 70.0, count: int = 12):
    return [
        {
            "sensor_id": 10,
            "timestamp": (hour + timedelta(minutes=5 * index)).isoformat(),
            "temperature": temperature,
        }
        for index in range(count)
    ]


def data(horizon: datetime, **thermostat: Any) -> Any:
    return SimpleNamespace(
        config=CONFIG,
        thermostat_rows=(
            {"thermostat_id": 1, "data_end": horizon.isoformat(), **thermostat},
        ),
    )


@pytest.fixture
def recorder() -> FakeRecorder:
    return FakeRecorder()


def history(recorder, rows):
    return sync_module.HourlyHistory(None, FakeClient(rows), recorder)  # type: ignore[arg-type]


def inventory(adopted=None, now=NOW):
    return sync_module.build_inventory(
        CONFIG, [], {QUANTITY: {}} if adopted is None else adopted, now
    )


async def run(hist, horizon=NOW - timedelta(minutes=5), adopted=None, now=NOW):
    return await hist.async_sync(
        inventory(adopted, now), data(horizon), evaluated_at=now, lookback_days=1
    )


def stored_starts(recorder):
    return sorted(recorder.rows.get(STATISTIC_ID, {}))


async def test_twelve_of_twelve_slots_write_a_full_row(recorder):
    assert await run(history(recorder, slots(FIRST))) == 1
    (_, (row,)) = recorder.submissions[0]
    assert (row.start, row.mean, row.min, row.max) == (FIRST, 70.0, 70.0, 70.0)


async def test_eleven_of_twelve_slots_write_nothing(recorder):
    assert await run(history(recorder, slots(FIRST, count=11))) == 0
    assert not recorder.submissions


async def test_hour_beyond_the_horizon_is_provisional_and_not_written(recorder):
    rows = slots(FIRST) + slots(FIRST + HOUR)
    await run(history(recorder, rows), horizon=FIRST + HOUR + timedelta(minutes=30))
    assert stored_starts(recorder) == [FIRST]


async def test_rerun_submits_nothing(recorder):
    hist = history(recorder, slots(FIRST))
    await run(hist)
    assert await run(hist) == 0
    assert len(recorder.submissions) == 1


async def test_restart_resumes_by_diff(recorder):
    rows = slots(FIRST) + slots(FIRST + HOUR)
    recorder.put(STATISTIC_ID, [HourlyStatisticRow(FIRST, 70.0, 70.0, 70.0)])
    await run(history(recorder, rows))
    assert [row.start for _, batch in recorder.submissions for row in batch] == [
        FIRST + HOUR
    ]


async def test_provider_revision_upserts_the_changed_hour(recorder):
    await run(history(recorder, slots(FIRST)))
    await run(history(recorder, slots(FIRST, temperature=72.0)))
    assert recorder.rows[STATISTIC_ID][FIRST].mean == 72.0
    assert len(recorder.submissions) == 2


async def test_hour_that_stops_being_ready_keeps_its_row_and_warns(recorder, caplog):
    await run(history(recorder, slots(FIRST)))
    with caplog.at_level(logging.WARNING):
        assert await run(history(recorder, slots(FIRST, count=11))) == 0
    assert recorder.rows[STATISTIC_ID][FIRST].mean == 70.0
    assert "no longer ready" in caplog.text


async def test_stored_row_equal_to_beestat_is_not_rewritten(recorder):
    await run(history(recorder, slots(FIRST)))
    recorder.put(STATISTIC_ID, [HourlyStatisticRow(FIRST, 70.0 + 1e-13, 70.0, 70.0)])
    assert await run(history(recorder, slots(FIRST))) == 0
    assert len(recorder.submissions) == 1


async def test_admin_edit_differing_from_beestat_is_replaced(recorder):
    await run(history(recorder, slots(FIRST)))
    recorder.put(STATISTIC_ID, [HourlyStatisticRow(FIRST, 65.0, 65.0, 65.0)])
    assert await run(history(recorder, slots(FIRST))) == 1
    assert recorder.rows[STATISTIC_ID][FIRST].mean == 70.0


async def test_capture_failure_writes_nothing(recorder):
    hist = history(recorder, slots(FIRST))
    hist._client.error = BeestatApiError("down")
    with pytest.raises(BeestatApiError):
        await run(hist)
    assert not recorder.submissions


async def test_metadata_conflict_is_refused_before_writing(recorder):
    recorder.metadata[STATISTIC_ID] = {
        "statistic_id": STATISTIC_ID,
        "source": "beestat",
        "unit_of_measurement": "kWh",
        "unit_class": "energy",
        "mean_type": 0,
        "has_sum": True,
    }
    with pytest.raises(HourlyHistoryError, match="history_metadata_conflict"):
        await run(history(recorder, slots(FIRST)))
    assert not recorder.submissions


class FakeHass:
    def __init__(self, content: bytes) -> None:
        self.content = content

    async def async_add_executor_job(self, function, *args):
        return self.content


def point_import(recorder, content: bytes, monkeypatch, **changes):
    monkeypatch.setattr(sync_module, "_read_upload", lambda hass, file_id: content)
    hist = sync_module.HourlyHistory(FakeHass(content), None, recorder)  # type: ignore[arg-type]
    request = {
        "file_id": "upload",
        "sha256": hashlib.sha256(content).hexdigest(),
        "quantity_ids": [QUANTITY],
        "start": FIRST.isoformat(),
        "end": (FIRST + 3 * HOUR).isoformat(),
        **changes,
    }
    return hist.async_import_points(
        inventory(), data(NOW), request, evaluated_at=NOW + HOUR
    )


def file_of(*hours: datetime) -> bytes:
    return json.dumps([row for hour in hours for row in slots(hour)]).encode()


async def test_import_fills_the_gap_and_skips_existing_rows(recorder, monkeypatch):
    recorder.put(STATISTIC_ID, [HourlyStatisticRow(FIRST, 60.0, 60.0, 60.0)])
    content = file_of(FIRST, FIRST + HOUR)
    result = await point_import(recorder, content, monkeypatch)
    assert result["written"] == 1
    assert result["skipped"]["already_stored"] == 1
    assert recorder.rows[STATISTIC_ID][FIRST].mean == 60.0
    assert recorder.rows[STATISTIC_ID][FIRST + HOUR].mean == 70.0


async def test_import_reports_incomplete_hours_by_reason(recorder, monkeypatch):
    content = json.dumps(slots(FIRST, count=11)).encode()
    result = await point_import(recorder, content, monkeypatch)
    assert result["written"] == 0
    assert sum(result["skipped"].values()) >= 1
    assert not recorder.submissions


async def test_import_refuses_a_digest_mismatch(recorder, monkeypatch):
    with pytest.raises(HourlyHistoryError, match="history_import_sha256_mismatch"):
        await point_import(recorder, file_of(FIRST), monkeypatch, sha256="0" * 64)


async def test_import_refuses_unknown_quantities(recorder, monkeypatch):
    with pytest.raises(HourlyHistoryError, match="history_quantity_unknown"):
        await point_import(
            recorder,
            file_of(FIRST),
            monkeypatch,
            quantity_ids=["sensor:99:temperature"],
        )


async def test_import_refuses_malformed_files(recorder, monkeypatch):
    with pytest.raises(HourlyHistoryError, match="history_import_invalid"):
        await point_import(recorder, b"not json", monkeypatch)


async def test_no_longer_ready_warning_is_logged_once_per_hour(recorder, caplog):
    await run(history(recorder, slots(FIRST)))
    hist = history(recorder, slots(FIRST, count=11))
    with caplog.at_level(logging.WARNING):
        await run(hist)
        await run(hist)
    assert caplog.text.count("no longer ready") == 1


async def test_adopted_identities_survive_a_slug_rename(recorder):
    saved = {
        QUANTITY: {
            "statistic_id": "beestat:old_room_temperature_hourly_v3",
            "legacy_statistic_ids": ["beestat:old_room_temperature"],
        }
    }
    (item,) = (
        item
        for item in inventory(saved).series
        if item.descriptor["quantity_id"] == QUANTITY
    )
    assert item.descriptor["statistic_id"] == "beestat:old_room_temperature_hourly_v3"
    assert item.descriptor["legacy_statistic_ids"] == [
        "beestat:old_room_temperature",
        "beestat:room_a_temperature",
    ]
    await run(history(recorder, slots(FIRST)), adopted=saved)
    assert list(recorder.rows) == ["beestat:old_room_temperature_hourly_v3"]
    assert recorder.metadata["beestat:old_room_temperature_hourly_v3"][
        "statistic_id"
    ] == ("beestat:old_room_temperature_hourly_v3")


FALL_BACK = datetime(2026, 11, 1, 4, tzinfo=UTC)
FALL_NOW = FALL_BACK + timedelta(hours=4, minutes=30)
NEW_YORK = {QUANTITY: {"timezone": "America/New_York"}}


def fall_back_rows():
    return [row for hour in range(4) for row in slots(FALL_BACK + hour * HOUR)]


@pytest.mark.parametrize("zone_source", ["thermostat", "adoption"])
async def test_repeated_wall_clock_hours_are_left_alone_by_the_feed(
    recorder, zone_source, caplog
):
    stored = [
        HourlyStatisticRow(FALL_BACK + offset * HOUR, 55.0, 55.0, 55.0)
        for offset in (1, 2)
    ]
    recorder.put(STATISTIC_ID, stored)
    hist = history(recorder, fall_back_rows())
    horizon = FALL_NOW - timedelta(minutes=5)
    if zone_source == "thermostat":
        feed = data(horizon, timezone="America/New_York")
        adopted = None
    else:
        feed, adopted = data(horizon), NEW_YORK
    await hist.async_sync(
        inventory(adopted, FALL_NOW), feed, evaluated_at=FALL_NOW, lookback_days=1
    )
    rows = recorder.rows[STATISTIC_ID]
    assert rows[FALL_BACK + HOUR].mean == 55.0
    assert rows[FALL_BACK + 2 * HOUR].mean == 55.0
    assert rows[FALL_BACK].mean == 70.0
    assert rows[FALL_BACK + 3 * HOUR].mean == 70.0
    assert "no longer ready" not in caplog.text


async def test_import_fills_a_repeated_wall_clock_hour(recorder, monkeypatch):
    content = json.dumps(slots(FALL_BACK + 2 * HOUR)).encode()
    monkeypatch.setattr(sync_module, "_read_upload", lambda hass, file_id: content)
    hist = sync_module.HourlyHistory(FakeHass(content), None, recorder)  # type: ignore[arg-type]
    result = await hist.async_import_points(
        inventory(NEW_YORK, FALL_NOW),
        data(FALL_NOW),
        {
            "file_id": "upload",
            "sha256": hashlib.sha256(content).hexdigest(),
            "quantity_ids": [QUANTITY],
            "start": FALL_BACK.isoformat(),
            "end": (FALL_BACK + 4 * HOUR).isoformat(),
        },
        evaluated_at=FALL_NOW,
    )
    assert result["written"] == 1
