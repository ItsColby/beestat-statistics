"""Import Beestat HVAC data into Home Assistant external statistics."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .api import BeestatAuthError, BeestatClient, exception_fingerprint
from .const import (
    CONF_API_BASE,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)
from .coordinator import BeestatRuntimeDataCoordinator
from .entity import (
    async_register_service_device,
    async_remove_cross_integration_device_ownership,
    is_beestat_only_device,
)
from .importer import BeestatStatisticsImporter
from .issues import (
    _async_track_override_issue_updates,
    _async_update_override_issues,
    async_set_insecure_api_base_issue,
)
from .migrations import (
    _async_migrate_homekit_device_assignments,
    _current_beestat_device_identifiers,
    async_migrate_filter_cycle,
)
from .runtime import (
    BeestatStatisticsConfigEntry,
    BeestatStatisticsRuntime,
    entry_point_lookback_days,
    entry_scan_interval_seconds,
)
from .services import async_register_services
from .task_coalescer import CoalescingTaskScheduler
from .tracking import (
    _async_track_room_temperature_sources,
    _async_track_source_device_relinks,
    _async_track_time_zone_updates,
)
from .url_validation import normalize_api_base

_LOGGER = logging.getLogger(__name__)

PLATFORMS: tuple[Platform, ...] = (
    Platform.BUTTON,
    Platform.BINARY_SENSOR,
    Platform.DATE,
    Platform.SENSOR,
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions."""

    async_register_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BeestatStatisticsConfigEntry,
) -> None:
    """Set up Beestat Statistics from a config entry."""

    local_tz = ZoneInfo(str(hass.config.time_zone))
    api_base = _validated_entry_api_base(hass, entry)
    client = BeestatClient(
        async_get_clientsession(hass),
        entry.data[CONF_API_KEY],
        api_base,
    )
    scan_interval_seconds = entry_scan_interval_seconds(entry)
    coordinator = BeestatRuntimeDataCoordinator(
        hass,
        entry,
        client,
        local_tz=local_tz,
        scan_interval_seconds=scan_interval_seconds,
    )
    importer = BeestatStatisticsImporter(
        hass,
        client,
        coordinator,
        point_lookback_days=entry_point_lookback_days(entry),
    )
    entry.runtime_data = BeestatStatisticsRuntime(
        client=client,
        coordinator=coordinator,
        importer=importer,
    )
    _async_track_time_zone_updates(hass, entry, coordinator)

    await coordinator.async_config_entry_first_refresh()
    async_register_service_device(hass, entry)
    _async_migrate_homekit_device_assignments(hass, entry, coordinator.data)
    _async_track_source_device_relinks(hass, entry)
    _async_track_room_temperature_sources(hass, entry)
    if coordinator.data is not None:
        async_remove_cross_integration_device_ownership(
            hass,
            entry.entry_id,
            (
                *(item.device_id for item in coordinator.data.config.thermostats),
                *(item.device_id for item in coordinator.data.config.sensors),
            ),
        )
    _async_update_override_issues(hass, entry)
    _async_track_override_issue_updates(hass, entry)

    scheduled_import_unavailable_logged = False

    async def async_run_scheduled_import(*, skip_sync: bool = False) -> None:
        nonlocal scheduled_import_unavailable_logged
        try:
            await importer.async_import_statistics(skip_sync=skip_sync)
        except BeestatAuthError as err:
            coordinator.beestat_config_entry.async_start_reauth_if_available(hass)
            coordinator.async_record_import_error(err)
            if not scheduled_import_unavailable_logged:
                _LOGGER.info(
                    "Beestat statistics import is unavailable due to authentication failure"
                )
                scheduled_import_unavailable_logged = True
        except Exception as err:  # noqa: BLE001 - sanitize scheduled task failures
            coordinator.async_record_import_error(err)
            if not scheduled_import_unavailable_logged:
                _LOGGER.info(
                    "Beestat statistics import is unavailable (%s)",
                    exception_fingerprint(err),
                )
                scheduled_import_unavailable_logged = True
        else:
            if scheduled_import_unavailable_logged:
                _LOGGER.info("Beestat statistics import is available again")
                scheduled_import_unavailable_logged = False

    import_scheduler = CoalescingTaskScheduler(
        async_run_scheduled_import,
        lambda coroutine: entry.async_create_background_task(
            hass,
            coroutine,
            f"{DOMAIN}_scheduled_import",
        ),
    )

    @callback
    def async_schedule_import(_event_or_time: Any) -> None:
        """Schedule one bounded import pass from an event-loop callback."""

        import_scheduler.schedule()

    remove_interval = async_track_time_interval(
        hass,
        async_schedule_import,
        timedelta(seconds=scan_interval_seconds),
    )
    entry.async_on_unload(remove_interval)

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception, asyncio.CancelledError:
        await _async_rollback_platforms(hass, entry)
        raise
    entry.async_create_background_task(
        hass,
        async_run_scheduled_import(skip_sync=True),
        f"{DOMAIN}_startup_import",
        eager_start=False,
    )


async def _async_rollback_platforms(
    hass: HomeAssistant, entry: BeestatStatisticsConfigEntry
) -> None:
    """Release acquired platforms without replacing the setup failure."""
    try:
        await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    except (Exception, asyncio.CancelledError) as err:  # noqa: BLE001 - preserve setup failure
        _LOGGER.error(
            "Error unloading platforms after setup failure (%s)",
            exception_fingerprint(err),
        )


def _validated_entry_api_base(
    hass: HomeAssistant,
    entry: BeestatStatisticsConfigEntry,
) -> str:
    """Return a secure stored API base before any credential-bearing transport."""

    try:
        api_base = normalize_api_base(entry.data[CONF_API_BASE])
    except ValueError:
        async_set_insecure_api_base_issue(hass, active=True)
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_api_base",
        ) from None
    async_set_insecure_api_base_issue(hass, active=False)
    return api_base


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate the previous schema and report upgrade steps for older entries."""

    entry_version = (entry.version, entry.minor_version)
    if entry_version == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION - 1,
    ):
        async_migrate_filter_cycle(hass, entry)
        return True

    version = f"{entry.version}.{entry.minor_version}"
    # The bridge release still has the journal reader that preserves adopted statistics.
    if entry_version <= (1, 6):
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="entry_version_requires_bridge",
            translation_placeholders={
                "version": version,
                "bridge_release": "v2026.12.5",
                "legacy_bridge_release": "v2026.10.7",
            },
        )

    _LOGGER.error(
        "Cannot migrate Beestat Statistics config entry from version %s; "
        "install the release that saved it, or an earlier one to migrate an older entry",
        version,
    )
    raise ConfigEntryError(
        translation_domain=DOMAIN,
        translation_key="unsupported_entry_version",
        translation_placeholders={"version": version},
    )


async def async_unload_entry(
    hass: HomeAssistant,
    entry: BeestatStatisticsConfigEntry,
) -> None:
    """Unload a Beestat Statistics config entry."""

    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: BeestatStatisticsConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow stale Beestat-only fallback devices to be removed manually."""

    runtime: BeestatStatisticsRuntime | None = getattr(entry, "runtime_data", None)
    data = runtime.coordinator.data if runtime is not None else None
    if data is None:
        return False

    if not is_beestat_only_device(device_entry, entry.entry_id):
        return False

    beestat_identifiers = set(device_entry.identifiers)
    return beestat_identifiers.isdisjoint(_current_beestat_device_identifiers(data))
