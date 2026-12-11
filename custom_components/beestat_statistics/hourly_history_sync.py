"""Hourly sync pass and admin point import into Recorder long-term statistics.

Recorder rows are the only store of record. A pass captures recent five-minute
points, builds hours with the honesty rules of ``hourly_statistics``, fences the
Recorder, and writes full rows for ready hours whose stored row is absent or
differs. It never writes a row for an hour that is not ready, so a stored row is
never cleared. The caller holds the entry's import lock.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.core import HomeAssistant

from .api import BeestatClient
from .config_model import BeestatConfig
from .config_rows import row_resource_id
from .const import (
    CONF_HOURLY_HISTORY,
    CONF_HOURLY_HISTORY_ADOPTION,
    HOURLY_V2_SUFFIX,
)
from .coordinator import BeestatRuntimeData
from .hourly_history_contract import (
    CONTRACT_VERSION,
    DAILY_POLICY,
    MAX_SOURCE_BYTES,
    MAX_SOURCE_ROWS,
    METADATA_FIELDS,
    METHOD_VERSION,
    ROUTINE_LOOKBACK_DAYS,
    HourlyHistoryError,
    bounds,
    quantity_id,
    unmapped_sensor,
    utc,
)
from .hourly_history_values import HistorySeries, build_history_series
from .hourly_recorder import HourlyRecorder
from .hourly_rows import HourlyStatisticRow
from .hourly_statistics import HourlyBucket, build_hourly_statistics
from .import_support import (
    _dedupe_rows,
    _format_beestat_time,
    _hourly_resource_identities,
    _iter_windows,
    _thermostat_data_end_map,
)
from .runtime import BeestatStatisticsConfigEntry
from .statistics_builder import cumulative_statistic_ids

_LOGGER = logging.getLogger(__name__)
_HOUR = timedelta(hours=1)
_SLOT = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class HourlyInventory:
    """The quantities hourly history covers, without any source data."""

    series: tuple[HistorySeries, ...]
    resources: Mapping[str, Mapping[str, Any]]
    adoption: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def descriptors(self) -> dict[str, dict[str, Any]]:
        """Return descriptors keyed by quantity_id."""
        return {item.descriptor["quantity_id"]: item.descriptor for item in self.series}

    @property
    def legacy_ids(self) -> frozenset[str]:
        """Return the legacy daily statistic IDs these quantities replace."""
        return frozenset(
            legacy
            for item in self.series
            for legacy in item.descriptor["legacy_statistic_ids"]
        )


def enabled(entry: BeestatStatisticsConfigEntry) -> bool:
    """Return whether hourly history replaces the daily writer for its quantities."""
    return entry.options.get(CONF_HOURLY_HISTORY) is True


def adoption(entry: BeestatStatisticsConfigEntry) -> dict[str, dict[str, str]]:
    """Return each quantity's saved calendar timezone and adoption time."""
    saved = entry.options.get(CONF_HOURLY_HISTORY_ADOPTION)
    return dict(saved) if isinstance(saved, dict) else {}


def build_inventory(
    config: BeestatConfig,
    summary_rows: Iterable[Mapping[str, Any]],
    adopted: Mapping[str, Mapping[str, Any]],
    evaluated_at: datetime,
    existing: Collection[str] = (),
) -> HourlyInventory:
    """Describe eligible quantities.

    ``existing`` and the adopted quantities keep optional runtime series that the
    daily writer already created, as its own retention rule does. An adopted
    quantity keeps the identities saved at adoption when display slugs change.
    """
    resources = _hourly_resource_identities(config)
    retained = {
        legacy
        for legacy, resource in resources.items()
        if not unmapped_sensor(resource) and quantity_id(resource) in adopted
    }
    stop = evaluated_at.replace(minute=0, second=0, microsecond=0)
    built = build_hourly_statistics(
        {},
        {},
        config,
        start=stop - _HOUR,
        end=stop,
        evaluated_at=evaluated_at,
        source_end_by_thermostat={},
        existing_statistic_ids=(
            *cumulative_statistic_ids(config, [dict(row) for row in summary_rows]),
            *existing,
            *retained,
        ),
    )
    series = _bind_saved(
        tuple(
            replace(item, hours=(), blocked_reason=None)
            for item in build_history_series(built, resources)
        ),
        adopted,
    )
    return HourlyInventory(series, resources, dict(adopted))


def _bind_saved(
    series: tuple[HistorySeries, ...], saved: Mapping[str, Mapping[str, Any]]
) -> tuple[HistorySeries, ...]:
    """Replace derived identities with those saved for an adopted quantity.

    The saved legacy alias leads, so the legacy-day fallback keeps reading the
    daily series that was maintained; the current alias follows.
    """
    bound: list[HistorySeries] = []
    for item in series:
        record = saved.get(item.descriptor["quantity_id"], {})
        native = record.get("statistic_id")
        aliases = record.get("legacy_statistic_ids")
        if native is None or aliases is None:
            bound.append(item)
            continue
        descriptor = dict(item.descriptor)
        descriptor["statistic_id"] = native
        descriptor["legacy_statistic_ids"] = list(
            dict.fromkeys([*aliases, *descriptor["legacy_statistic_ids"]])
        )
        descriptor["representation"] = {
            **descriptor["representation"],
            "v2_statistic_id": aliases[0] + HOURLY_V2_SUFFIX,
        }
        bound.append(
            replace(
                item,
                descriptor=descriptor,
                metadata={**item.metadata, "statistic_id": native},
            )
        )
    return tuple(bound)


def history_configuration(
    inventory: HourlyInventory, identity: Mapping[str, Any]
) -> dict[str, Any]:
    """Project the hourly contract and its quantities for ``get_configuration``."""
    return {
        "contract_version": CONTRACT_VERSION,
        "method_version": METHOD_VERSION,
        "daily_policy": DAILY_POLICY,
        "identity": dict(identity),
        "quantities": [dict(item.descriptor) for item in inventory.series],
    }


class HourlyHistory:
    """Write ready hours to Recorder statistics; owns no persistent state."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: BeestatClient,
        recorder: HourlyRecorder | None = None,
    ) -> None:
        self._hass = hass
        self._client = client
        self.recorder = recorder or HourlyRecorder(hass)
        self._warned: set[tuple[str, datetime]] = set()

    async def async_sync(
        self,
        inventory: HourlyInventory,
        data: BeestatRuntimeData,
        *,
        evaluated_at: datetime,
        lookback_days: int,
    ) -> int:
        """Capture, build, diff and write one routine window; return rows queued.

        A capture or Recorder failure raises before any row is queued.
        """
        now = evaluated_at.replace(microsecond=0)
        current = now.replace(minute=0, second=0)
        start = current - timedelta(days=min(lookback_days, ROUTINE_LOOKBACK_DAYS))
        end = current + _HOUR
        horizons = _thermostat_data_end_map(data.thermostat_rows)
        thermostat_rows, sensor_rows = await self._capture(
            inventory, horizons, start, now
        )
        built = self._build(
            inventory,
            data,
            thermostat_rows,
            sensor_rows,
            start=start,
            end=end,
            evaluated_at=now,
            horizons=horizons,
        )
        built = _without_repeated_hours(built, inventory, data)
        return await self._write(built, start, end)

    async def async_import_points(
        self,
        inventory: HourlyInventory,
        data: BeestatRuntimeData,
        request: Mapping[str, Any],
        *,
        evaluated_at: datetime,
    ) -> dict[str, Any]:
        """Fill gaps from an uploaded point file; stored rows are never changed."""
        start, end = bounds(request["start"], request["end"])
        descriptors = inventory.descriptors
        scope = list(dict.fromkeys(request["quantity_ids"]))
        if any(identifier not in descriptors for identifier in scope):
            raise HourlyHistoryError("history_quantity_unknown")
        resources = {
            (
                descriptors[identifier]["thermostat_id"],
                descriptors[identifier]["sensor_id"],
            )
            for identifier in scope
        }
        if len(resources) != 1:
            raise HourlyHistoryError("history_import_resource_ambiguous")
        thermostat_id, sensor_id = next(iter(resources))
        content = await self._hass.async_add_executor_job(
            _read_upload, self._hass, request["file_id"]
        )
        if sha256(content).hexdigest() != request["sha256"].lower():
            raise HourlyHistoryError("history_import_sha256_mismatch")
        points = _parse_points(content)
        horizon = max(utc(point["timestamp"]) for point in points)
        rows = {sensor_id or thermostat_id: points}
        built = self._build(
            inventory,
            data,
            {} if sensor_id else rows,
            rows if sensor_id else {},
            start=start,
            end=end,
            evaluated_at=evaluated_at,
            horizons={thermostat_id: horizon},
        )
        selected = tuple(
            item for item in built if item.descriptor["quantity_id"] in scope
        )
        skipped: dict[str, int] = {}
        written = 0
        for item in selected:
            stored = await self._stored(item, start, end)
            new: list[HourlyStatisticRow] = []
            for hour in item.hours:
                if (row := _row(hour)) is None:
                    skipped[hour.reason] = skipped.get(hour.reason, 0) + 1
                elif hour.start in stored:
                    skipped["already_stored"] = skipped.get("already_stored", 0) + 1
                else:
                    new.append(row)
            if new:
                self.recorder.submit(item.metadata, tuple(new))
                written += len(new)
        return {
            "contract_version": CONTRACT_VERSION,
            "written": written,
            "skipped": skipped,
        }

    async def _capture(
        self,
        inventory: HourlyInventory,
        horizons: Mapping[int, datetime],
        start: datetime,
        end: datetime,
    ) -> tuple[dict[int, list[dict[str, Any]]], dict[int, list[dict[str, Any]]]]:
        thermostats: dict[int, list[dict[str, Any]]] = {}
        sensors: dict[int, list[dict[str, Any]]] = {}
        for item in inventory.series:
            thermostat_id = item.descriptor["thermostat_id"]
            sensor_id = item.descriptor["sensor_id"]
            target = thermostats if sensor_id is None else sensors
            resource_id = thermostat_id if sensor_id is None else sensor_id
            if resource_id in target:
                continue
            read = (
                self._client.async_read_runtime_thermostat
                if sensor_id is None
                else self._client.async_read_runtime_sensor
            )
            rows: list[dict[str, Any]] = []
            for first, last in _iter_windows(
                start, min(end, horizons.get(thermostat_id, end))
            ):
                rows.extend(
                    await read(
                        resource_id,
                        _format_beestat_time(first),
                        _format_beestat_time(last),
                    )
                )
            target[resource_id] = _dedupe_rows(
                rows, id_field="thermostat_id" if sensor_id is None else "sensor_id"
            )
        return thermostats, sensors

    def _build(
        self,
        inventory: HourlyInventory,
        data: BeestatRuntimeData,
        thermostat_rows: Mapping[int, list[dict[str, Any]]],
        sensor_rows: Mapping[int, list[dict[str, Any]]],
        *,
        start: datetime,
        end: datetime,
        evaluated_at: datetime,
        horizons: Mapping[int, datetime],
    ) -> tuple[HistorySeries, ...]:
        built = build_hourly_statistics(
            thermostat_rows,
            sensor_rows,
            data.config,
            start=start,
            end=end,
            evaluated_at=evaluated_at,
            source_end_by_thermostat=horizons,
            existing_statistic_ids=inventory.legacy_ids,
        )
        known = {item.descriptor["quantity_id"]: item for item in inventory.series}
        derived = (
            item
            for item in build_history_series(built, inventory.resources)
            if item.descriptor["quantity_id"] in known
        )
        return _bind_saved(
            tuple(derived),
            {
                identifier: {
                    "statistic_id": item.descriptor["statistic_id"],
                    "legacy_statistic_ids": item.descriptor["legacy_statistic_ids"],
                }
                for identifier, item in known.items()
            },
        )

    async def _stored(
        self, item: HistorySeries, start: datetime, end: datetime
    ) -> dict[datetime, HourlyStatisticRow]:
        snapshot = await self.recorder.async_snapshot_range(
            item.statistic_id, start, end
        )
        if snapshot.metadata is not None and any(
            snapshot.metadata[field] != item.metadata[field]
            for field in METADATA_FIELDS
        ):
            raise HourlyHistoryError("history_metadata_conflict")
        return {row.start: row for row in snapshot.rows}

    async def _write(
        self, built: tuple[HistorySeries, ...], start: datetime, end: datetime
    ) -> int:
        queued = 0
        for item in built:
            stored = await self._stored(item, start, end)
            changed: list[HourlyStatisticRow] = []
            lost: list[datetime] = []
            for hour in item.hours:
                row = _row(hour)
                have = stored.get(hour.start)
                if row is None:
                    if (
                        have is not None
                        and (key := (item.statistic_id, hour.start)) not in self._warned
                    ):
                        self._warned.add(key)
                        lost.append(hour.start)
                elif have is None or not _same(have, row):
                    changed.append(row)
            if lost:
                _LOGGER.warning(
                    "%s hours of %s are stored but no longer ready; rows kept",
                    len(lost),
                    item.statistic_id,
                )
            if changed:
                self.recorder.submit(item.metadata, tuple(changed))
                queued += len(changed)
        return queued


def _without_repeated_hours(
    series: tuple[HistorySeries, ...],
    inventory: HourlyInventory,
    data: BeestatRuntimeData,
) -> tuple[HistorySeries, ...]:
    """Mark hours of a repeated fall-back wall-clock hour as unplaced.

    The runtime feed merges or misplaces the two occurrences, so neither UTC hour
    is ready from it; a stored row is kept and only an explicit-offset file fills
    them. The thermostat's own timezone wins over the quantity's saved one.
    """
    zones = {
        thermostat_id: row["timezone"]
        for row in data.thermostat_rows
        if (thermostat_id := row_resource_id(row, "thermostat_id", "id")) is not None
        and isinstance(row.get("timezone"), str)
    }
    result: list[HistorySeries] = []
    for item in series:
        name = zones.get(item.descriptor["thermostat_id"]) or inventory.adoption.get(
            item.descriptor["quantity_id"], {}
        ).get("timezone")
        try:
            zone = ZoneInfo(name) if name else None
        except ZoneInfoNotFoundError, ValueError, OSError:
            zone = None
        if zone is None:
            result.append(item)
            continue
        hours = tuple(
            replace(hour, values=None, reason="missing_slots")
            if _repeated_wall_hour(hour.start, zone)
            else hour
            for hour in item.hours
        )
        result.append(replace(item, hours=hours))
    return tuple(result)


def _repeated_wall_hour(start: datetime, zone: ZoneInfo) -> bool:
    def wall(moment: datetime) -> datetime:
        return moment.astimezone(zone).replace(tzinfo=None)

    return wall(start) in (wall(start - _HOUR), wall(start + _HOUR))


def _row(hour: HourlyBucket) -> HourlyStatisticRow | None:
    """Return the full native row of a ready hour, or None for any other hour."""
    if hour.reason != "ready" or hour.values is None:
        return None
    values = hour.values
    return HourlyStatisticRow(
        hour.start, values.get("mean"), values.get("min"), values.get("max")
    )


def _same(stored: HourlyStatisticRow, row: HourlyStatisticRow) -> bool:
    return all(
        (a is None and b is None)
        or (a is not None and b is not None and math.isclose(a, b, rel_tol=1e-12))
        for a, b in (
            (stored.mean, row.mean),
            (stored.min, row.min),
            (stored.max, row.max),
        )
    )


def _read_upload(hass: HomeAssistant, file_id: str) -> bytes:
    with process_uploaded_file(hass, file_id) as path, path.open("rb") as source:
        content = source.read(MAX_SOURCE_BYTES + 1)
    if len(content) > MAX_SOURCE_BYTES:
        raise HourlyHistoryError("history_import_too_large")
    return content


def _parse_points(content: bytes) -> list[dict[str, Any]]:
    """Parse raw five-minute point rows whose timestamps carry explicit offsets."""
    try:
        rows = json.loads(content)
    except ValueError as err:
        raise HourlyHistoryError("history_import_invalid") from err
    if (
        not isinstance(rows, list)
        or not rows
        or len(rows) > MAX_SOURCE_ROWS
        or any(not isinstance(row, dict) for row in rows)
    ):
        raise HourlyHistoryError("history_import_invalid")
    points: list[dict[str, Any]] = []
    for row in rows:
        stamp = row.get("timestamp")
        if not isinstance(stamp, str):
            raise HourlyHistoryError("history_import_invalid")
        try:
            moment = utc(stamp)
        except (ValueError, OverflowError) as err:
            if isinstance(err, HourlyHistoryError):
                raise
            raise HourlyHistoryError("history_import_invalid") from err
        points.append({**row, "timestamp": moment.astimezone(UTC).isoformat()})
    return points
