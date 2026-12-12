"""Pin the exact attribute key sets that dashboards and automations read."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.beestat_statistics.binary_sensor import (
    BeestatImportPartialProblemBinarySensor,
)
from custom_components.beestat_statistics.date import BeestatFilterChangedDate
from custom_components.beestat_statistics.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.beestat_statistics.import_status import ImportResult
from custom_components.beestat_statistics.sensor import (
    GLOBAL_SENSOR_DESCRIPTIONS,
    BeestatSensor,
    _build_entities,
    mapping_summary,
)
from tests.runtime_support import _coordinator_data

STATUS_KEYS = {
    "last_error",
    "last_error_at",
    "last_runtime_fetch",
    "summary_row_count",
    "last_import_success",
    "last_imported_rows",
    "last_import_source_rows",
    "last_import_partial",
    "last_import_skipped_windows",
    "last_import_skipped_runtime_sensor_windows",
    "last_import_skipped_runtime_thermostat_windows",
    "last_import_skipped_window_examples",
    "last_import_summary_mode",
    "last_import_summary_window_start",
    "last_import_summary_window_end",
    "last_import_summary_overlap_days",
    "last_import_summary_fallback_reason",
    "last_import_cumulative_seed_count",
    "last_import_writers",
    "hourly_history_revision",
    "hourly_history_status",
    "last_filter_alert_dismiss_attempt_at",
    "last_filter_alert_dismiss_matched",
    "last_filter_alert_dismissed",
    "last_filter_alert_dismiss_error",
}
PARTIAL_KEYS = {
    "last_import_hourly_coverage_incomplete",
    "last_import_hourly_blocked_reason",
    "last_import_skipped_windows",
    "last_import_skipped_runtime_thermostat_windows",
    "last_import_skipped_runtime_sensor_windows",
    "last_import_skipped_window_examples",
}
DATE_KEYS = {
    "source",
    "home_assistant_override_date",
}
FORECAST_KEYS = {
    "changed_date",
    "changed_source",
    "runtime_hours",
    "recent_runtime_hours_per_day",
    "lifetime_runtime_hours",
    "remaining_runtime_hours",
    "runtime_due_date",
    "max_age_days",
    "max_age_due_date",
    "due_date",
    "due_by",
    "days_remaining",
    "notice_days",
    "due",
    "due_soon",
    "runtime_missing_days",
}
DIAGNOSTIC_KEYS = {
    "status",
    "last_error",
    "last_error_at",
    "last_import_success_at",
    "last_imported_series",
    "last_imported_rows",
    "last_import_source_rows",
    "last_import_partial",
    "last_import_skipped_windows",
    "last_import_skipped_runtime_thermostat_windows",
    "last_import_skipped_runtime_sensor_windows",
    "last_import_skipped_window_examples",
    "last_import_summary_mode",
    "last_import_summary_window_start",
    "last_import_summary_window_end",
    "last_import_summary_overlap_days",
    "last_import_summary_fallback_reason",
    "last_import_cumulative_seed_count",
    "last_import_writers",
    "last_import_hourly_coverage_incomplete",
    "hourly_history_status",
    "hourly_history_revision",
    "last_filter_alert_dismiss_attempt_at",
    "last_filter_alert_dismiss_thermostat_id",
    "last_filter_alert_dismiss_matched",
    "last_filter_alert_dismissed",
    "last_filter_alert_dismiss_error",
}


def _record_success(coordinator: Any) -> None:
    coordinator.async_record_import_result(
        ImportResult(
            imported_series=1,
            imported_rows=2,
            source_rows=24,
            skipped_windows=1,
            skipped_runtime_thermostat_windows=1,
            skipped_runtime_sensor_windows=0,
            skipped_window_examples=({"resource": "runtime_sensor"},),
            summary_mode="windowed",
            summary_window_start="2026-06-24",
            summary_window_end="2026-07-01",
            summary_overlap_days=7,
            summary_fallback_reason=None,
            cumulative_seed_count=3,
            hourly_blocked_reason="incomplete_coverage",
            coverage_incomplete=True,
        )
    )


def _record_failure(coordinator: Any) -> None:
    coordinator.async_record_import_error(RuntimeError("boom"))


@pytest.mark.parametrize("outcome", ["success", "failure"])
async def test_attribute_key_sets_are_stable(
    hass: HomeAssistant, freezer: Any, outcome: str
) -> None:
    """Import status, partial flag, filter date and diagnostics keep their keys."""

    now = datetime(2026, 7, 1, 12, tzinfo=UTC)
    freezer.move_to(now)
    entry, coordinator, client = _coordinator_data(hass, evaluated_at=now)
    client.redact_error = lambda error: "Import failed"
    entry.runtime_data = type("Runtime", (), {"coordinator": coordinator})()
    try:
        _record_success(coordinator)
        if outcome == "failure":
            _record_failure(coordinator)
        status = BeestatSensor(
            coordinator,
            next(item for item in GLOBAL_SENSOR_DESCRIPTIONS if item.key == "status"),
            None,
        )
        partial = BeestatImportPartialProblemBinarySensor(coordinator)
        date_entity = BeestatFilterChangedDate(
            coordinator, coordinator.data.config.thermostats[0]
        )
        assert set(status.extra_state_attributes) >= STATUS_KEYS
        assert set(status.extra_state_attributes) - STATUS_KEYS <= _MAPPING_KEYS(status)
        assert set(partial.extra_state_attributes) == PARTIAL_KEYS
        assert set(date_entity.extra_state_attributes) == DATE_KEYS
        due_date = next(
            entity
            for entity in _build_entities(coordinator)
            if entity.translation_key == "filter_due_date"
        )
        assert set(due_date.extra_state_attributes) == FORECAST_KEYS
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert set(diagnostics["coordinator"]) == DIAGNOSTIC_KEYS
    finally:
        await entry._async_process_on_unload(hass)


def _MAPPING_KEYS(status: BeestatSensor) -> set[str]:
    """Mapping-summary keys are open-ended; every other key must be pinned."""

    return set(mapping_summary(status.coordinator.data))
