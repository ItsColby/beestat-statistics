"""Persist the local filter cycle date in config entry options."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from .api import exception_fingerprint
from .config_payload import update_thermostat_override_options
from .const import CONF_FILTER_CHANGED_DATE

if TYPE_CHECKING:
    from .coordinator import BeestatRuntimeDataCoordinator

_LOGGER = logging.getLogger(__name__)


def _save_filter_date(
    coordinator: BeestatRuntimeDataCoordinator, thermostat_id: int, changed_date: date
) -> dict[str, Any]:
    if coordinator.is_closed:
        raise asyncio.CancelledError
    entry = coordinator.beestat_config_entry
    options = update_thermostat_override_options(
        entry.options,
        thermostat_id,
        {CONF_FILTER_CHANGED_DATE: changed_date.isoformat()},
    )
    coordinator.hass.config_entries.async_update_entry(entry, options=options)
    return options


async def async_set_filter_changed_date(
    coordinator: BeestatRuntimeDataCoordinator, thermostat_id: int, changed_date: date
) -> None:
    """Save a corrected date and refetch the history needed to evaluate it."""

    entry = coordinator.beestat_config_entry
    old_options = entry.options
    options = _save_filter_date(coordinator, thermostat_id, changed_date)
    try:
        await coordinator.async_refresh_runtime(skip_sync=True)
    except Exception:
        if not coordinator.is_closed and entry.options == options:
            coordinator.hass.config_entries.async_update_entry(
                entry, options=old_options
            )
        raise


async def async_mark_filter_changed(
    coordinator: BeestatRuntimeDataCoordinator, thermostat_id: int
) -> None:
    """Record today's replacement and acknowledge matching Beestat alerts."""

    _save_filter_date(
        coordinator,
        thermostat_id,
        datetime.now(UTC).astimezone(coordinator.local_tz).date(),
    )
    try:
        coordinator.async_rebuild_runtime_from_cached_rows()
    except Exception as err:  # noqa: BLE001 - persistence is the primary contract
        _LOGGER.warning(
            "Saved filter change but cached runtime state could not be rebuilt (%s)",
            exception_fingerprint(err),
        )
    try:
        dismissed = await coordinator.async_dismiss_filter_alerts(thermostat_id)
    except Exception as err:  # noqa: BLE001 - dismissal is best-effort
        _LOGGER.warning(
            "Unable to dismiss Beestat filter alerts after a filter change; "
            "the local filter change was saved (%s)",
            exception_fingerprint(err),
        )
    else:
        if dismissed:
            _LOGGER.info(
                "Dismissed %s Beestat filter alert(s) after a filter change", dismissed
            )
    try:
        await coordinator.async_refresh_runtime(skip_sync=False, summary_window=True)
    except Exception as err:  # noqa: BLE001 - retain the recorded physical change
        _LOGGER.warning(
            "Saved filter change but Beestat runtime could not be refreshed (%s)",
            exception_fingerprint(err),
        )
