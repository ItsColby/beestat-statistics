"""Home Assistant service actions for Beestat Statistics."""

from __future__ import annotations

from functools import partial
from typing import Any

import probatio
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .config_rows import positive_resource_id
from .configuration import configuration_response
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_END,
    ATTR_END_DATE,
    ATTR_SKIP_SYNC,
    ATTR_START,
    ATTR_START_DATE,
    CONF_POINT_LOOKBACK_DAYS,
    CONF_THERMOSTAT_ID,
    DOMAIN,
    MAX_POINT_LOOKBACK_DAYS,
    SERVICE_GET_CONFIGURATION,
    SERVICE_GET_HOURLY_COVERAGE,
    SERVICE_GET_RAW_POINTS,
    SERVICE_IMPORT_HOURLY_POINTS,
    SERVICE_IMPORT_STATISTICS,
    SERVICE_REBUILD_STATISTICS,
)
from .hourly_history_contract import CONTRACT_VERSION, HourlyHistoryError
from .hourly_history_service import COVERAGE_HISTORY_SCHEMA, IMPORT_POINTS_SCHEMA
from .import_support import UnknownThermostatError
from .raw_points import parse_raw_point_request
from .runtime import (
    BeestatStatisticsRuntime,
    beestat_error_boundary,
    entry_point_lookback_days,
    entry_scan_interval_seconds,
)

IMPORT_SERVICE_SCHEMA = probatio.Schema(
    {
        probatio.Optional(CONF_POINT_LOOKBACK_DAYS): probatio.All(
            probatio.Coerce(int),
            probatio.Range(min=1, max=MAX_POINT_LOOKBACK_DAYS),
        ),
        probatio.Optional(ATTR_SKIP_SYNC, default=False): cv.boolean,
    }
)


def _positive_thermostat_id(value: Any) -> int:
    if (thermostat_id := positive_resource_id(value)) is None:
        raise probatio.Invalid("thermostat_id must be an exact positive integer")
    return thermostat_id


REBUILD_SERVICE_SCHEMA = probatio.Schema(
    {
        probatio.Optional(CONF_THERMOSTAT_ID): _positive_thermostat_id,
        probatio.Optional(ATTR_START_DATE): cv.date,
        probatio.Optional(ATTR_END_DATE): cv.date,
        probatio.Optional(ATTR_SKIP_SYNC, default=False): cv.boolean,
    }
)

GET_CONFIGURATION_SERVICE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


GET_RAW_POINTS_SERVICE_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        probatio.Required("resource"): probatio.In(
            ("runtime_thermostat", "runtime_sensor")
        ),
        probatio.Required("resource_id"): int,
        probatio.Required(ATTR_START): cv.datetime,
        probatio.Required(ATTR_END): cv.datetime,
    }
)


def async_register_services(hass: HomeAssistant) -> None:
    """Register the integration's domain-level actions."""

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_IMPORT_STATISTICS,
        partial(_async_handle_import_service, hass),
        schema=IMPORT_SERVICE_SCHEMA,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_CONFIGURATION,
        partial(_async_handle_get_configuration, hass),
        schema=GET_CONFIGURATION_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_HOURLY_COVERAGE,
        partial(_async_handle_hourly_service, hass),
        schema=COVERAGE_HISTORY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RAW_POINTS,
        partial(_async_handle_raw_points_service, hass),
        schema=GET_RAW_POINTS_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_IMPORT_HOURLY_POINTS,
        partial(_async_handle_import_points, hass),
        schema=IMPORT_POINTS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REBUILD_STATISTICS,
        partial(_async_handle_rebuild_service, hass),
        schema=REBUILD_SERVICE_SCHEMA,
    )


def _first_runtime(hass: HomeAssistant) -> BeestatStatisticsRuntime:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        runtime: BeestatStatisticsRuntime | None = getattr(entry, "runtime_data", None)
        if runtime is not None:
            return runtime
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="no_loaded_entry",
    )


def _loaded_entry(
    hass: HomeAssistant,
    entry_id: str,
    *,
    require_data: bool = False,
) -> tuple[ConfigEntry, BeestatStatisticsRuntime]:
    """Return a loaded Beestat entry, optionally requiring coordinator data."""

    entry = hass.config_entries.async_get_entry(entry_id)
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
        or (runtime := getattr(entry, "runtime_data", None)) is None
        or (require_data and runtime.coordinator.data is None)
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_loaded_entry",
        )
    return entry, runtime


async def _async_handle_import_service(hass: HomeAssistant, call: ServiceCall) -> None:
    """Import Beestat statistics on demand."""

    runtime = _first_runtime(hass)
    with beestat_error_boundary(
        runtime.coordinator,
        "Beestat statistics import service failure",
        record_error=True,
        generic_key="statistics_import_failed",
    ):
        await runtime.importer.async_import_statistics(
            point_lookback_days=call.data.get(CONF_POINT_LOOKBACK_DAYS),
            skip_sync=call.data[ATTR_SKIP_SYNC],
        )


async def _async_handle_get_configuration(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Return the effective configuration for one loaded entry."""

    entry, runtime = _loaded_entry(
        hass, call.data[ATTR_CONFIG_ENTRY_ID], require_data=True
    )
    data = runtime.coordinator.data
    return configuration_response(
        entry_id=entry.entry_id,
        entry_options=entry.options,
        config=data.config,
        point_lookback_days=entry_point_lookback_days(entry),
        scan_interval_seconds=entry_scan_interval_seconds(entry),
        thermostat_rows=data.thermostat_rows,
        thermostat_settings=data.thermostat_settings,
        hourly_statistics={"history_v3": runtime.importer.history_configuration()},
    )


async def _async_handle_hourly_service(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    _entry, runtime = _loaded_entry(hass, call.data[ATTR_CONFIG_ENTRY_ID])
    if call.data["contract_version"] != CONTRACT_VERSION:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="hourly_contract_unsupported",
            translation_placeholders={"contract": str(CONTRACT_VERSION)},
        )
    try:
        with beestat_error_boundary(
            runtime.coordinator,
            "Hourly statistics action did not complete",
            passthrough=(HourlyHistoryError,),
            generic_key="hourly_statistics_failed",
            generic_api_error=True,
        ):
            return await runtime.importer.async_get_hourly_history(dict(call.data))
    except HourlyHistoryError as err:
        raise _hourly_validation_error(err) from None


def _hourly_validation_error(err: HourlyHistoryError) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="hourly_request_invalid",
        translation_placeholders={"code": str(err)},
    )


async def _admin_required(hass: HomeAssistant, call: ServiceCall, key: str) -> None:
    """Allow only an active administrator, with a translated refusal."""

    user = (
        await hass.auth.async_get_user(call.context.user_id)
        if call.context.user_id is not None
        else None
    )
    if user is None or not user.is_active or not user.is_admin:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


async def _async_handle_import_points(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Let only an active admin fill missing hours from an uploaded point file."""
    await _admin_required(hass, call, "hourly_history_admin_required")
    _entry, runtime = _loaded_entry(hass, call.data[ATTR_CONFIG_ENTRY_ID])
    try:
        with beestat_error_boundary(
            runtime.coordinator,
            "History action did not complete",
            passthrough=(HourlyHistoryError,),
            generic_key="hourly_statistics_failed",
            generic_api_error=True,
            reauth=False,
        ):
            response: ServiceResponse = (
                await runtime.importer.async_import_hourly_points(dict(call.data))
            )
            return response
    except HourlyHistoryError as err:
        raise _hourly_validation_error(err) from None


async def _async_handle_raw_points_service(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Export only a bounded fixed resource read for an active admin caller."""

    await _admin_required(hass, call, "raw_points_admin_required")
    _entry, runtime = _loaded_entry(hass, call.data[ATTR_CONFIG_ENTRY_ID])
    try:
        with beestat_error_boundary(
            runtime.coordinator,
            "Raw point read did not complete",
            passthrough=(ValueError,),
            generic_key="raw_points_failed",
            generic_api_error=True,
            reauth=False,
        ):
            request = parse_raw_point_request(
                call.data["resource"],
                call.data["resource_id"],
                call.data[ATTR_START],
                call.data[ATTR_END],
            )
            return await runtime.importer.async_get_raw_points(request)
    except ValueError:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="raw_points_invalid"
        ) from None


async def _async_handle_rebuild_service(hass: HomeAssistant, call: ServiceCall) -> None:
    """Rebuild Beestat statistics on demand."""

    runtime = _first_runtime(hass)
    start_date = call.data.get(ATTR_START_DATE)
    end_date = call.data.get(ATTR_END_DATE)
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_rebuild_date_range",
        )
    try:
        with beestat_error_boundary(
            runtime.coordinator,
            "Beestat statistics rebuild service failure",
            record_error=True,
            generic_key="statistics_import_failed",
            passthrough=(UnknownThermostatError,),
        ):
            await runtime.importer.async_import_statistics(
                skip_sync=call.data[ATTR_SKIP_SYNC],
                force_full_summary=True,
                rebuild_start=start_date,
                rebuild_end=end_date,
                thermostat_id=call.data.get(CONF_THERMOSTAT_ID),
            )
    except UnknownThermostatError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_thermostat_id",
            translation_placeholders={"thermostat_id": str(err.thermostat_id)},
        ) from None
