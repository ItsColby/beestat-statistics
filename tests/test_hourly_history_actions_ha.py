"""Hourly history actions, configuration and status attributes on a loaded entry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components import beestat_statistics as integration
from custom_components.beestat_statistics import importer as importer_module
from custom_components.beestat_statistics.api import BeestatApiError, BeestatAuthError
from custom_components.beestat_statistics.const import (
    CONF_HOURLY_HISTORY,
    DOMAIN,
)
from custom_components.beestat_statistics.hourly_history_contract import (
    CONTRACT_VERSION,
)
from tests.runtime_support import _coordinator_data

NOW = datetime(2026, 9, 10, 18, tzinfo=UTC)
QUANTITY = "thermostat:1:fan_runtime_hours"


async def _loaded(hass, freezer, *, hourly=True):
    freezer.move_to(NOW)
    entry, coordinator, _ = _coordinator_data(hass, evaluated_at=NOW)
    if hourly:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_HOURLY_HISTORY: True}
        )
    importer = importer_module.BeestatStatisticsImporter(
        hass, SimpleNamespace(), coordinator, point_lookback_days=1
    )
    entry.runtime_data = SimpleNamespace(
        client=importer._hourly._client,
        coordinator=coordinator,
        importer=importer,
    )
    entry.mock_state(hass, ConfigEntryState.LOADED)
    assert await integration.async_setup(hass, {})
    return entry, coordinator, importer


def _coverage(entry, **changes):
    return {
        "config_entry_id": entry.entry_id,
        "contract_version": CONTRACT_VERSION,
        "quantity_ids": [QUANTITY],
        "start": NOW.isoformat(),
        "end": (NOW + timedelta(hours=2)).isoformat(),
        **changes,
    }


@pytest.mark.usefixtures("unload_entries")
async def test_contract_three_request_is_rejected_naming_contract_four(hass, freezer):
    entry, _, _ = await _loaded(hass, freezer)
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            DOMAIN,
            "get_hourly_coverage",
            _coverage(entry, contract_version=3),
            blocking=True,
            return_response=True,
        )
    assert raised.value.translation_key == "hourly_contract_unsupported"
    assert raised.value.translation_placeholders == {"contract": str(CONTRACT_VERSION)}
    assert CONTRACT_VERSION == 4


@pytest.mark.usefixtures("unload_entries")
async def test_history_configuration_has_only_the_contract_fields(hass, freezer):
    _, _, importer = await _loaded(hass, freezer)
    configuration = importer.history_configuration()
    assert set(configuration) == {
        "contract_version",
        "method_version",
        "daily_policy",
        "identity",
        "quantities",
    }
    assert configuration["contract_version"] == CONTRACT_VERSION


@pytest.mark.usefixtures("unload_entries")
async def test_import_points_is_admin_only_and_needs_the_option(
    hass, hass_admin_user, freezer
):
    reader = await hass.auth.async_create_user(
        "Fixture reader", group_ids=[GROUP_ID_USER]
    )
    entry, _, _ = await _loaded(hass, freezer, hourly=False)
    request = {
        "config_entry_id": entry.entry_id,
        "file_id": "upload",
        "sha256": "0" * 64,
        "quantity_ids": [QUANTITY],
        "start": NOW.isoformat(),
        "end": (NOW + timedelta(hours=2)).isoformat(),
    }
    for context, key in (
        (Context(user_id=reader.id), "hourly_history_admin_required"),
        (Context(), "hourly_history_admin_required"),
        (Context(user_id=hass_admin_user.id), "hourly_request_invalid"),
    ):
        with pytest.raises(ServiceValidationError) as raised:
            await hass.services.async_call(
                DOMAIN,
                "import_hourly_points",
                request,
                blocking=True,
                return_response=True,
                context=context,
            )
        assert raised.value.translation_key == key
    assert raised.value.translation_placeholders == {"code": "history_disabled"}


@pytest.mark.usefixtures("unload_entries")
async def test_status_and_revision_refresh_after_every_pass(hass, freezer):
    _, coordinator, importer = await _loaded(hass, freezer)
    importer._async_existing_detailed_statistic_ids = AsyncMock(
        return_value=frozenset()
    )
    sync = AsyncMock(return_value=0)
    importer._hourly.async_sync = sync
    assert coordinator.hourly_history_status == "idle"
    assert coordinator.hourly_history_revision is None

    async def sync_pass():
        return await importer._async_sync_hourly(
            coordinator.data, lookback_days=1, rebuilding=False
        )

    assert (await sync_pass())[0] is None
    first = coordinator.hourly_history_revision
    assert (coordinator.hourly_history_status, first) == ("idle", NOW.isoformat())

    freezer.tick(timedelta(hours=1))
    assert (await sync_pass())[0] is None
    assert coordinator.hourly_history_revision == (NOW + timedelta(hours=1)).isoformat()

    sync.side_effect = BeestatApiError("down")
    freezer.tick(timedelta(hours=1))
    error, _ = await sync_pass()
    assert error == "history_capture_failed"
    assert coordinator.hourly_history_status == "error"
    assert coordinator.hourly_history_revision == (NOW + timedelta(hours=2)).isoformat()


@pytest.mark.usefixtures("unload_entries")
async def test_auth_failure_in_the_pass_is_raised_for_reauth(hass, freezer):
    _, coordinator, importer = await _loaded(hass, freezer)
    importer._async_existing_detailed_statistic_ids = AsyncMock(
        return_value=frozenset()
    )
    importer._hourly.async_sync = AsyncMock(side_effect=BeestatAuthError("expired"))
    with pytest.raises(BeestatAuthError):
        await importer._async_sync_hourly(
            coordinator.data, lookback_days=1, rebuilding=False
        )
    assert coordinator.hourly_history_status == "error"
