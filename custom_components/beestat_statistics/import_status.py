"""Immutable import and alert-dismissal records with their one attribute projection.

The status sensor, the partial-import binary sensor and diagnostics all read these
records, so each reports the same values for the same pass.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .config_rows import isoformat_or_none


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Summary of one import pass."""

    imported_series: int
    imported_rows: int
    source_rows: int
    skipped_windows: int
    skipped_runtime_thermostat_windows: int
    skipped_runtime_sensor_windows: int
    skipped_window_examples: tuple[dict[str, str], ...]
    summary_mode: str
    summary_window_start: str | None
    summary_window_end: str | None
    summary_overlap_days: int | None
    summary_fallback_reason: str | None
    cumulative_seed_count: int
    hourly_blocked_reason: str | None = None
    coverage_incomplete: bool = False

    @property
    def partial(self) -> bool:
        """Return whether windows or hourly coverage were skipped."""

        return self.skipped_windows > 0 or self.coverage_incomplete


@dataclass(frozen=True, slots=True)
class ImportRecord:
    """The last successful import and whether a later pass failed.

    A failed pass keeps the last result; only its summary describes the failure.
    """

    result: ImportResult | None = None
    finished_at: datetime | None = None
    failed: bool = False


@dataclass(frozen=True, slots=True)
class DismissAttempt:
    """One Beestat filter-alert dismissal attempt."""

    attempt_at: datetime
    thermostat_id: int
    matched: int = 0
    dismissed: int = 0
    error: str | None = None


def import_status_attributes(record: ImportRecord) -> dict[str, Any]:
    """Return every import-status attribute; consumers select the keys they expose."""

    result = record.result
    summary_failed = record.failed
    return {
        "last_import_success_at": isoformat_or_none(record.finished_at),
        "last_imported_series": result.imported_series if result else None,
        "last_imported_rows": result.imported_rows if result else None,
        "last_import_source_rows": result.source_rows if result else None,
        "last_import_partial": result.partial if result else None,
        "last_import_hourly_coverage_incomplete": (
            result.coverage_incomplete if result else None
        ),
        "last_import_skipped_windows": result.skipped_windows if result else None,
        "last_import_skipped_runtime_thermostat_windows": (
            result.skipped_runtime_thermostat_windows if result else None
        ),
        "last_import_skipped_runtime_sensor_windows": (
            result.skipped_runtime_sensor_windows if result else None
        ),
        "last_import_skipped_window_examples": (
            list(result.skipped_window_examples) if result else []
        ),
        "last_import_summary_mode": (
            "failed" if summary_failed else result.summary_mode if result else None
        ),
        "last_import_summary_window_start": (
            None if summary_failed or not result else result.summary_window_start
        ),
        "last_import_summary_window_end": (
            None if summary_failed or not result else result.summary_window_end
        ),
        "last_import_summary_overlap_days": (
            None if summary_failed or not result else result.summary_overlap_days
        ),
        "last_import_summary_fallback_reason": (
            "import_failed"
            if summary_failed
            else result.summary_fallback_reason
            if result
            else None
        ),
        "last_import_cumulative_seed_count": (
            None if summary_failed or not result else result.cumulative_seed_count
        ),
        "last_import_hourly_blocked_reason": (
            None if summary_failed or not result else result.hourly_blocked_reason
        ),
        "last_import_writers": (
            None
            if summary_failed or not result
            else {
                "legacy_imported_series": result.imported_series,
                "legacy_imported_rows": result.imported_rows,
                "hourly_blocked_reason": result.hourly_blocked_reason,
            }
        ),
    }


def dismiss_attributes(attempt: DismissAttempt | None) -> dict[str, Any]:
    """Return every dismissal attribute; consumers select the keys they expose."""

    return {
        "last_filter_alert_dismiss_attempt_at": isoformat_or_none(
            attempt.attempt_at if attempt else None
        ),
        "last_filter_alert_dismiss_thermostat_id": (
            attempt.thermostat_id if attempt else None
        ),
        "last_filter_alert_dismiss_matched": attempt.matched if attempt else None,
        "last_filter_alert_dismissed": attempt.dismissed if attempt else None,
        "last_filter_alert_dismiss_error": attempt.error if attempt else None,
    }
