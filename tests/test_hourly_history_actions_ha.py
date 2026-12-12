"""Hourly history actions, configuration and status attributes on a loaded entry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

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


def _import_request(entry):
    return {
        "config_entry_id": entry.entry_id,
        "file_id": "upload",
        "sha256": "0" * 64,
        "quantity_ids": [QUANTITY],
        "start": NOW.isoformat(),
        "end": (NOW + timedelta(hours=2)).isoformat(),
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
@pytest.mark.parametrize(
    ("error_type", "key"),
    [
        (BeestatAuthError, "beestat_auth_failed"),
        (BeestatApiError, "hourly_statistics_failed"),
        (RuntimeError, "hourly_statistics_failed"),
    ],
)
async def test_coverage_sanitizes_failures_and_only_reauthenticates_for_auth(
    hass, freezer, monkeypatch, caplog, error_type, key
):
    entry, coordinator, importer = await _loaded(hass, freezer)
    detail = "private upstream detail"
    reauth = Mock()
    monkeypatch.setattr(entry, "async_start_reauth_if_available", reauth)
    monkeypatch.setattr(
        importer, "async_get_hourly_history", AsyncMock(side_effect=error_type(detail))
    )
    before = coordinator.import_record

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            DOMAIN,
            "get_hourly_coverage",
            _coverage(entry),
            blocking=True,
            return_response=True,
        )

    assert raised.value.translation_key == key
    assert detail not in str(raised.value)
    assert detail not in caplog.text
    assert reauth.called is (error_type is BeestatAuthError)
    assert coordinator.import_record == before


@pytest.mark.usefixtures("unload_entries")
async def test_import_points_is_admin_only_and_needs_the_option(
    hass, hass_admin_user, freezer
):
    reader = await hass.auth.async_create_user(
        "Fixture reader", group_ids=[GROUP_ID_USER]
    )
    entry, _, _ = await _loaded(hass, freezer, hourly=False)
    request = _import_request(entry)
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
@pytest.mark.parametrize("error_type", [BeestatAuthError, BeestatApiError, OSError])
async def test_import_points_sanitizes_failures_without_reauthentication(
    hass, hass_admin_user, freezer, monkeypatch, caplog, error_type
):
    entry, coordinator, importer = await _loaded(hass, freezer)
    detail = "private upstream detail"
    reauth = Mock()
    monkeypatch.setattr(entry, "async_start_reauth_if_available", reauth)
    monkeypatch.setattr(
        importer,
        "async_import_hourly_points",
        AsyncMock(side_effect=error_type(detail)),
    )
    before = coordinator.import_record

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            DOMAIN,
            "import_hourly_points",
            _import_request(entry),
            blocking=True,
            return_response=True,
            context=Context(user_id=hass_admin_user.id),
        )

    assert raised.value.translation_key == "hourly_statistics_failed"
    assert detail not in str(raised.value)
    assert detail not in caplog.text
    reauth.assert_not_called()
    assert coordinator.import_record == before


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
