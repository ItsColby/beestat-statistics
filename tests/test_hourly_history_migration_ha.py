"""The one-time carry-over of the retired hourly journal into entry options."""

from __future__ import annotations

import copy
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from pytest_homeassistant.common import MockConfigEntry

from custom_components.beestat_statistics import async_migrate_entry
from custom_components.beestat_statistics.const import (
    CONF_API_BASE,
    CONF_HOURLY_HISTORY,
    CONF_HOURLY_HISTORY_ADOPTION,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)

QUANTITY = "sensor:10:temperature"


def journal(entry_id: str) -> str:
    return f"beestat_statistics.{entry_id}.hourly_import"


def old_entry(**data: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        minor_version=CONFIG_ENTRY_MINOR_VERSION - 1,
        data={
            CONF_API_KEY: "synthetic-key",
            CONF_API_BASE: "https://api.test/",
            **data,
        },
    )


def selection(status: str, zone: str) -> dict[str, Any]:
    return {
        "timezone": zone,
        "adopted_at": "2026-08-01T00:00:00+00:00",
        "descriptor": {
            "writer_status": status,
            "statistic_id": "beestat:old_room_temperature_hourly_v3",
            "legacy_statistic_ids": ["beestat:old_room_temperature"],
        },
    }


async def test_marker_and_journal_become_option_and_per_quantity_values(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    entry = old_entry(hourly_import_contract=3)
    entry.add_to_hass(hass)
    hass_storage[journal(entry.entry_id)] = {
        "version": 1,
        "minor_version": 1,
        "key": journal(entry.entry_id),
        "data": {
            "history": {
                "selections": {
                    QUANTITY: selection("adopted", "America/Chicago"),
                    "thermostat:1:fan_runtime_hours": selection("held", "UTC"),
                }
            }
        },
    }
    before = copy.deepcopy(hass_storage[journal(entry.entry_id)])

    await async_migrate_entry(hass, entry)

    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert "hourly_import_contract" not in entry.data
    assert entry.options[CONF_HOURLY_HISTORY] is True
    assert entry.options[CONF_HOURLY_HISTORY_ADOPTION] == {
        QUANTITY: {
            "timezone": "America/Chicago",
            "adopted_at": "2026-08-01T00:00:00+00:00",
            "statistic_id": "beestat:old_room_temperature_hourly_v3",
            "legacy_statistic_ids": ["beestat:old_room_temperature"],
        }
    }
    assert hass_storage[journal(entry.entry_id)] == before


async def test_entry_without_marker_changes_only_its_version(
    hass: HomeAssistant,
) -> None:
    entry = old_entry()
    entry.add_to_hass(hass)

    await async_migrate_entry(hass, entry)

    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert CONF_HOURLY_HISTORY not in entry.options


@pytest.mark.parametrize(
    "stored",
    [
        None,
        {"history": {"selections": {QUANTITY: {"timezone": "UTC"}}}},
        {"history": "damaged"},
        {"history": {"selections": {QUANTITY: selection("held", "UTC")}}},
    ],
    ids=["missing", "incomplete-selection", "damaged", "nothing-adopted"],
)
async def test_unreadable_journal_adopts_nothing_and_drops_the_marker(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    stored: Any,
) -> None:
    entry = old_entry(hourly_import_contract=3)
    entry.add_to_hass(hass)
    if stored is not None:
        hass_storage[journal(entry.entry_id)] = {
            "version": 1,
            "minor_version": 1,
            "key": journal(entry.entry_id),
            "data": stored,
        }

    with caplog.at_level(logging.WARNING):
        await async_migrate_entry(hass, entry)

    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert "hourly_import_contract" not in entry.data
    assert CONF_HOURLY_HISTORY not in entry.options
    assert "not carried over" in caplog.text
    assert entry.title in caplog.text


async def test_transient_load_failure_keeps_the_marker_and_retries_later(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    entry = old_entry(hourly_import_contract=3)
    entry.add_to_hass(hass)

    with (
        caplog.at_level(logging.WARNING),
        patch.object(
            Store, "async_load", AsyncMock(side_effect=HomeAssistantError("busy"))
        ),
    ):
        assert await async_migrate_entry(hass, entry) is False

    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION - 1
    assert entry.data["hourly_import_contract"] == 3
    assert "retry at the next start" in caplog.text
