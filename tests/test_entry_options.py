"""Tests for the persisted filter cycle date."""

from __future__ import annotations

import asyncio
import types
import unittest
from collections.abc import Callable
from datetime import date
from zoneinfo import ZoneInfo

from freezegun import freeze_time

from custom_components.beestat_statistics import api, entry_options


class EntryOptionsTest(unittest.IsolatedAsyncioTestCase):
    async def test_button_writes_local_date_before_dismissal_and_refresh(self) -> None:
        coordinator = _FakeCoordinator(dismissed=1)
        coordinator.beestat_config_entry.options = _prior_options()

        with freeze_time("2026-07-06T01:48:00Z"):
            await entry_options.async_mark_filter_changed(coordinator, 1001)

        self.assertEqual(
            coordinator.beestat_config_entry.options,
            {"thermostats": [{"id": 1001, "filter_changed_date": "2026-07-05"}]},
        )
        self.assertEqual(coordinator.dismissed_thermostat_ids, [1001])
        self.assertEqual(coordinator.refresh_skip_sync_values, [False])
        self.assertEqual(coordinator.rebuild_count, 1)

    async def test_button_keeps_date_when_best_effort_updates_fail(self) -> None:
        coordinator = _FakeCoordinator(
            dismiss_error=api.BeestatApiError("offline"),
            rebuild_error=RuntimeError("cached rebuild failed"),
            refresh_error=RuntimeError("refresh failed"),
        )

        with freeze_time("2026-07-05T21:48:00Z"):
            await entry_options.async_mark_filter_changed(coordinator, 1001)

        self.assertEqual(
            coordinator.beestat_config_entry.options,
            {"thermostats": [{"id": 1001, "filter_changed_date": "2026-07-05"}]},
        )
        self.assertEqual(coordinator.dismissed_thermostat_ids, [1001])
        self.assertEqual(coordinator.refresh_skip_sync_values, [False])

    async def test_manual_date_refetches_without_dismissing_alerts(self) -> None:
        coordinator = _FakeCoordinator()
        coordinator.beestat_config_entry.options = _prior_options()

        await entry_options.async_set_filter_changed_date(
            coordinator, 1001, date(2026, 6, 18)
        )

        self.assertEqual(
            coordinator.beestat_config_entry.options,
            {"thermostats": [{"id": 1001, "filter_changed_date": "2026-06-18"}]},
        )
        self.assertEqual(coordinator.dismissed_thermostat_ids, [])
        self.assertEqual(coordinator.refresh_skip_sync_values, [True])
        self.assertEqual(coordinator.rebuild_count, 0)

    async def test_manual_date_rolls_back_if_refresh_fails(self) -> None:
        coordinator = _FakeCoordinator(refresh_error=RuntimeError("refresh failed"))
        prior = _prior_options()
        coordinator.beestat_config_entry.options = prior

        with self.assertRaisesRegex(RuntimeError, "refresh failed"):
            await entry_options.async_set_filter_changed_date(
                coordinator, 1001, date(2026, 6, 18)
            )

        self.assertEqual(coordinator.beestat_config_entry.options, prior)

    async def test_failed_refresh_preserves_a_newer_write_or_closed_entry(self) -> None:
        def update(coordinator: _FakeCoordinator) -> None:
            coordinator.beestat_config_entry.options = {"concurrent_option": True}

        def close(coordinator: _FakeCoordinator) -> None:
            coordinator.is_closed = True

        for during_refresh, expected in (
            (update, {"concurrent_option": True}),
            (
                close,
                {"thermostats": [{"id": 1001, "filter_changed_date": "2026-07-05"}]},
            ),
        ):
            with self.subTest(during_refresh=during_refresh):
                coordinator = _FakeCoordinator(
                    during_refresh=during_refresh,
                    refresh_error=RuntimeError("refresh failed"),
                )
                with self.assertRaisesRegex(RuntimeError, "refresh failed"):
                    await entry_options.async_set_filter_changed_date(
                        coordinator, 1001, date(2026, 7, 5)
                    )
                self.assertEqual(coordinator.beestat_config_entry.options, expected)

    async def test_closed_runtime_rejects_writes(self) -> None:
        coordinator = _FakeCoordinator()
        coordinator.is_closed = True
        with self.assertRaises(asyncio.CancelledError):
            await entry_options.async_set_filter_changed_date(
                coordinator, 1001, date(2026, 7, 5)
            )
        with self.assertRaises(asyncio.CancelledError):
            await entry_options.async_mark_filter_changed(coordinator, 1001)
        self.assertEqual(coordinator.beestat_config_entry.options, {})


def _prior_options() -> dict:
    return {"thermostats": [{"id": 1001, "filter_changed_date": "2026-07-01"}]}


class _FakeCoordinator:
    def __init__(
        self,
        *,
        dismissed: int = 0,
        dismiss_error: Exception | None = None,
        refresh_error: Exception | None = None,
        rebuild_error: Exception | None = None,
        during_refresh: Callable[[_FakeCoordinator], None] | None = None,
    ) -> None:
        self.beestat_config_entry = types.SimpleNamespace(
            data={}, options={}, entry_id="test-entry"
        )
        self.hass = types.SimpleNamespace(
            config_entries=types.SimpleNamespace(async_update_entry=self._update_entry)
        )
        self._dismissed = dismissed
        self._dismiss_error = dismiss_error
        self.dismissed_thermostat_ids: list[int] = []
        self.refresh_skip_sync_values: list[bool] = []
        self.refresh_error = refresh_error
        self.rebuild_error = rebuild_error
        self.during_refresh = during_refresh
        self.rebuild_count = 0
        self.local_tz = ZoneInfo("America/New_York")
        self.is_closed = False

    def _update_entry(self, entry, *, options):
        entry.options = options

    async def async_dismiss_filter_alerts(self, thermostat_id: int) -> int:
        self.dismissed_thermostat_ids.append(thermostat_id)
        if self._dismiss_error is not None:
            raise self._dismiss_error
        return self._dismissed

    async def async_refresh_runtime(
        self,
        *,
        skip_sync: bool,
        summary_window: bool = False,
    ) -> None:
        self.refresh_skip_sync_values.append(skip_sync)
        if self.during_refresh is not None:
            self.during_refresh(self)
        if self.refresh_error is not None:
            raise self.refresh_error

    def async_rebuild_runtime_from_cached_rows(self) -> None:
        self.rebuild_count += 1
        if self.rebuild_error is not None:
            raise self.rebuild_error
