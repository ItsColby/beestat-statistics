"""Config entry migration to a calendar-date filter cycle."""

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.beestat_statistics import async_migrate_entry
from custom_components.beestat_statistics.const import (
    CONFIG_ENTRY_MINOR_VERSION,
    DOMAIN,
)
from custom_components.beestat_statistics.migrations import async_migrate_filter_cycle


def _entry(hass: HomeAssistant, **kwargs: Any) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=7, **kwargs)
    entry.add_to_hass(hass)
    return entry


async def test_migration_moves_data_collections_and_keeps_options(
    hass: HomeAssistant,
) -> None:
    await hass.config.async_update(time_zone="America/New_York")
    entry = _entry(
        hass,
        data={
            "api_key": "test-key",
            "thermostats": [
                {"id": 1, "filter_changed_at": "2026-07-06T01:48:00Z"},
                {
                    "id": 2,
                    "filter_changed_at": "2026-07-06T01:48:00Z",
                    "filter_changed_date": "2026-07-04",
                    "filter_change_event": {},
                    "filter_changed_entity_id": "input_datetime.old_filter",
                    "filter_change_day_runtime_baseline_seconds": 28800,
                    "filter_change_boundary_reconciled_at": "2026-07-06T02:00:00Z",
                    "filter_change_boundary_source_data_end": "2026-07-06T02:00:00Z",
                    "filter_max_age_days": 180,
                },
            ],
            "sensors": [{"id": 3}],
        },
        options={"sensors": [], "point_lookback_days": 45},
    )

    assert await async_migrate_entry(hass, entry)
    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert entry.data == {"api_key": "test-key"}
    assert entry.options["sensors"] == []
    assert entry.options["point_lookback_days"] == 45
    assert entry.options["thermostats"] == [
        {"id": 1, "filter_changed_date": "2026-07-05"},
        {"id": 2, "filter_changed_date": "2026-07-05", "filter_max_age_days": 180},
    ]
    options = dict(entry.options)
    async_migrate_filter_cycle(hass, entry)
    assert entry.options == options


@pytest.mark.parametrize(
    "timestamp", [None, "invalid", "2026-07-06T01:48:00", "0001-01-01T00:00:00Z"]
)
async def test_invalid_timestamp_keeps_the_saved_date(
    hass: HomeAssistant, timestamp: str | None
) -> None:
    await hass.config.async_update(time_zone="America/New_York")
    saved = [{"id": 1}, {"id": 2, "filter_changed_date": "2026-07-04"}]
    rows = [{**row, "filter_changed_at": timestamp} for row in saved]
    entry = _entry(hass, options={"thermostats": rows})

    assert await async_migrate_entry(hass, entry)
    assert entry.options["thermostats"] == saved


async def test_clean_entry_only_updates_minor_version(hass: HomeAssistant) -> None:
    options = {"thermostats": [{"id": 1, "filter_changed_date": "2026-07-05"}]}
    entry = _entry(hass, data={"api_key": "test-key"}, options=options)

    assert await async_migrate_entry(hass, entry)
    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert entry.data == {"api_key": "test-key"}
    assert entry.options == options


async def test_migration_removes_only_retired_registry_entries(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass)
    other = _entry(hass)
    registry = er.async_get(hass)

    removed = [
        registry.async_get_or_create(
            entity_domain, DOMAIN, f"thermostat_1_filter_{suffix}", config_entry=entry
        )
        for entity_domain, suffix in (
            ("sensor", "runtime_hours"),
            ("sensor", "recent_runtime_hours_per_day"),
            ("sensor", "remaining_runtime_hours"),
            ("sensor", "runtime_due_date"),
            ("sensor", "max_age_due_date"),
            ("binary_sensor", "due"),
            ("binary_sensor", "due_soon"),
        )
    ]
    kept = [
        registry.async_get_or_create(
            entity_domain, platform, unique_id, config_entry=config_entry
        )
        for entity_domain, platform, unique_id, config_entry in (
            ("sensor", DOMAIN, "thermostat_1_filter_due_date", entry),
            ("sensor", DOMAIN, "thermostat_1_filter_days_remaining", entry),
            ("date", DOMAIN, "thermostat_1_filter_changed_date", entry),
            ("button", DOMAIN, "thermostat_1_mark_filter_changed", entry),
            ("sensor", DOMAIN, "thermostat_1_filter_due", entry),
            ("binary_sensor", DOMAIN, "thermostat_1_filter_due_soon_extra", entry),
            ("binary_sensor", DOMAIN, "thermostat_0_filter_due", entry),
            ("binary_sensor", "other", "thermostat_1_filter_due", entry),
            ("binary_sensor", DOMAIN, "thermostat_2_filter_due", other),
        )
    ]

    assert await async_migrate_entry(hass, entry)
    assert all(registry.async_get(entity.entity_id) is None for entity in removed)
    assert all(registry.async_get(entity.entity_id) == entity for entity in kept)
