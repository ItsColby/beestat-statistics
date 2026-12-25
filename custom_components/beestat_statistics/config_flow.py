"""Config flow for Beestat Statistics."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import probatio
from homeassistant import config_entries
from homeassistant.components.recorder.statistics import async_list_statistic_ids
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    BeestatApiError,
    BeestatAuthError,
    BeestatClient,
    exception_fingerprint,
)
from .config_model import (
    MappingDeviceConflict,
    mapping_device_conflicts,
)
from .config_payload import (
    SENSOR_IMPORT_FIELDS,
    connection_data_from_user_input,
    entry_runtime_config_data,
    options_from_user_input,
    split_entry_payload,
    thermostat_account_hashes,
    update_sensor_override_options,
    update_source_scope_options,
    update_thermostat_override_options,
)
from .config_rows import as_bool, effective_override_map, row_resource_id
from .const import (
    API_BASE,
    CONF_ACCOUNT_FINGERPRINT,
    CONF_API_BASE,
    CONF_CLIMATE_ENTITY_ID,
    CONF_FILTER_BLOWER_POWER_W,
    CONF_FILTER_LIFETIME_RUNTIME_HOURS,
    CONF_FILTER_MAX_AGE_DAYS,
    CONF_FILTER_NOTICE_DAYS,
    CONF_FILTER_POWER_ENTITY_ID,
    CONF_HOURLY_HISTORY,
    CONF_ID,
    CONF_INCLUDE_AIR_QUALITY,
    CONF_INCLUDE_CO2,
    CONF_INCLUDE_TEMPERATURE,
    CONF_INCLUDE_VOC,
    CONF_MOTION_ENTITY_ID,
    CONF_OCCUPANCY_ENTITY_ID,
    CONF_POINT_LOOKBACK_DAYS,
    CONF_SCAN_INTERVAL_SECONDS,
    CONF_SENSORS,
    CONF_TEMPERATURE_ENTITY_ID,
    CONF_THERMOSTAT_ID,
    CONF_THERMOSTATS,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_UNIQUE_ID,
    CONFIG_ENTRY_VERSION,
    CONFIG_TITLE,
    DEFAULT_FILTER_BLOWER_POWER_W,
    DEFAULT_FILTER_LIFETIME_RUNTIME_HOURS,
    DEFAULT_FILTER_MAX_AGE_DAYS,
    DEFAULT_FILTER_NOTICE_DAYS,
    DEFAULT_POINT_LOOKBACK_DAYS,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    MAX_FILTER_BLOWER_POWER_W,
    MAX_FILTER_LIFETIME_RUNTIME_HOURS,
    MAX_FILTER_MAX_AGE_DAYS,
    MAX_FILTER_NOTICE_DAYS,
    MAX_POINT_LOOKBACK_DAYS,
    MAX_SCAN_INTERVAL_SECONDS,
    MIN_FILTER_BLOWER_POWER_W,
    MIN_SCAN_INTERVAL_SECONDS,
)
from .entity_reference import (
    SENSOR_STABLE_ENTITY_FIELDS,
    THERMOSTAT_STABLE_ENTITY_FIELDS,
    entity_reference_field,
    mapping_updates_with_entity_references,
    resolve_mapping_fields,
)

_LOGGER = logging.getLogger(__name__)

API_KEY_SELECTOR = TextSelector(
    TextSelectorConfig(
        type=TextSelectorType.PASSWORD,
        autocomplete="current-password",
    )
)
API_BASE_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
POINT_LOOKBACK_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=1,
        max=MAX_POINT_LOOKBACK_DAYS,
        mode=NumberSelectorMode.BOX,
        step=1,
    )
)
SCAN_INTERVAL_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=MIN_SCAN_INTERVAL_SECONDS,
        max=MAX_SCAN_INTERVAL_SECONDS,
        mode=NumberSelectorMode.BOX,
        step=1,
    )
)
THERMOSTAT_ENTITY_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="climate"),
)
TEMPERATURE_ENTITY_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="sensor", device_class="temperature"),
)
OCCUPANCY_ENTITY_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="binary_sensor", device_class="occupancy"),
)
MOTION_ENTITY_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="binary_sensor", device_class="motion"),
)
FILTER_LIFETIME_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=1,
        max=MAX_FILTER_LIFETIME_RUNTIME_HOURS,
        mode=NumberSelectorMode.BOX,
        step=1,
    )
)
FILTER_MAX_AGE_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=1,
        max=MAX_FILTER_MAX_AGE_DAYS,
        mode=NumberSelectorMode.BOX,
        step=1,
    )
)
FILTER_NOTICE_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=MAX_FILTER_NOTICE_DAYS,
        mode=NumberSelectorMode.BOX,
        step=1,
    )
)
FILTER_POWER_ENTITY_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="sensor", device_class="power"),
)
FILTER_BLOWER_POWER_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=MIN_FILTER_BLOWER_POWER_W,
        max=MAX_FILTER_BLOWER_POWER_W,
        mode=NumberSelectorMode.BOX,
        step=1,
        unit_of_measurement="W",
    )
)
BOOLEAN_SELECTOR = BooleanSelector()

OPTIONS_SCHEMA = probatio.Schema(
    {
        probatio.Optional(
            CONF_POINT_LOOKBACK_DAYS,
            default=DEFAULT_POINT_LOOKBACK_DAYS,
        ): POINT_LOOKBACK_SELECTOR,
        probatio.Optional(
            CONF_SCAN_INTERVAL_SECONDS,
            default=DEFAULT_SCAN_INTERVAL_SECONDS,
        ): SCAN_INTERVAL_SELECTOR,
        probatio.Optional(CONF_HOURLY_HISTORY, default=False): BOOLEAN_SELECTOR,
    }
)


OPTIONS_MENU = [
    "timing",
    "source_scope",
    "confirm_automatic_mappings",
    "thermostat_mapping",
    "sensor_mapping",
]

_CONF_INCLUDED_THERMOSTAT_IDS = "included_thermostat_ids"
_CONF_INCLUDED_SENSOR_IDS = "included_sensor_ids"

_FILTER_POLICY_DEFAULTS = {
    CONF_FILTER_LIFETIME_RUNTIME_HOURS: DEFAULT_FILTER_LIFETIME_RUNTIME_HOURS,
    CONF_FILTER_MAX_AGE_DAYS: DEFAULT_FILTER_MAX_AGE_DAYS,
    CONF_FILTER_NOTICE_DAYS: DEFAULT_FILTER_NOTICE_DAYS,
    CONF_FILTER_BLOWER_POWER_W: DEFAULT_FILTER_BLOWER_POWER_W,
}

_MAPPING_FIELD_LABELS = {
    CONF_CLIMATE_ENTITY_ID: "Climate",
    CONF_TEMPERATURE_ENTITY_ID: "Temperature",
    CONF_OCCUPANCY_ENTITY_ID: "Occupancy",
    CONF_MOTION_ENTITY_ID: "Motion",
}

type _AutomaticMappingSignature = tuple[tuple[str, int, str, str, str, str], ...]
type _SourceScopeSignature = tuple[tuple[str, str, str], ...]


@dataclass(frozen=True, slots=True)
class _ResourceChoices:
    options: list[SelectOptionDict]
    inactive_ids: set[int]


@dataclass(frozen=True, slots=True)
class _SourceScopeCandidate:
    options: dict[str, Any]
    removals: tuple[int, int]


@dataclass(frozen=True, slots=True)
class _PendingAccountChange:
    entry: config_entries.ConfigEntry
    data: dict[str, Any]
    options: dict[str, Any]
    entry_data_snapshot: dict[str, Any]
    entry_options_snapshot: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _AutomaticMappingCandidate:
    options: dict[str, Any]
    thermostat_count: int
    sensor_count: int
    entity_count: int
    mapping_details: str
    signature: _AutomaticMappingSignature


class BeestatStatisticsConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a Beestat Statistics config flow."""

    VERSION = CONFIG_ENTRY_VERSION
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION
    _pending: _PendingAccountChange | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""

        return BeestatStatisticsOptionsFlow()

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle setup initiated from the UI."""

        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(CONFIG_ENTRY_UNIQUE_ID)
            if not str(user_input.get(CONF_API_KEY, "")).strip():
                errors[CONF_API_KEY] = "api_key_required"
            else:
                try:
                    data, options = split_entry_payload(user_input)
                except ValueError:
                    errors[CONF_API_BASE] = "invalid_api_base"
                else:
                    account_fingerprint = await _async_validated_fingerprint(
                        self.hass, data
                    )
                    if isinstance(account_fingerprint, str):
                        errors["base"] = account_fingerprint
                    else:
                        data[CONF_ACCOUNT_FINGERPRINT] = account_fingerprint
                        return self.async_create_entry(
                            title=CONFIG_TITLE,
                            data=data,
                            options=options,
                        )

        return self.async_show_form(
            step_id="user",
            data_schema=_connection_data_schema(
                user_input or {}, allow_blank_api_key=False
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle updates to required connection data."""

        entry = self._get_reconfigure_entry()
        return await self._async_update_entry_data_flow(
            "reconfigure",
            entry,
            user_input,
        )

    async def async_step_reauth(
        self,
        _entry_data: Mapping[str, Any],
    ) -> ConfigFlowResult:
        """Handle Beestat API key reauthentication."""

        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Prompt for updated Beestat credentials."""

        entry = self._get_reauth_entry()
        return await self._async_update_entry_data_flow(
            "reauth_confirm",
            entry,
            user_input,
            require_api_key=True,
        )

    async def async_step_account_change_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Confirm an intentional switch to a different Beestat account."""

        pending = self._pending
        if pending is None:
            if self.source == config_entries.SOURCE_RECONFIGURE:
                return await self.async_step_reconfigure()
            return await self.async_step_reauth_confirm()

        if user_input is not None:
            self._pending = None
            await self.async_set_unique_id(CONFIG_ENTRY_UNIQUE_ID)
            self._abort_if_unique_id_mismatch()
            if _entry_owner_changed(
                pending.entry,
                data_snapshot=pending.entry_data_snapshot,
                options_snapshot=pending.entry_options_snapshot,
            ):
                return self.async_abort(reason="configuration_changed")
            return self.async_update_reload_and_abort(
                pending.entry,
                data=pending.data,
                options=pending.options,
                reload_even_if_entry_is_unchanged=False,
            )

        return self.async_show_form(
            step_id="account_change_confirm",
            data_schema=probatio.Schema({}),
        )

    async def _async_update_entry_data_flow(
        self,
        step_id: str,
        entry: config_entries.ConfigEntry,
        user_input: dict[str, Any] | None,
        *,
        require_api_key: bool = False,
    ) -> ConfigFlowResult:
        """Validate and update config entry data from reconfigure/reauth flows."""

        errors: dict[str, str] = {}
        if user_input is not None:
            data_snapshot = deepcopy(dict(entry.data))
            options_snapshot = deepcopy(dict(entry.options))
            if require_api_key and not str(user_input.get(CONF_API_KEY, "")).strip():
                errors[CONF_API_KEY] = "api_key_required"
            else:
                try:
                    data_updates = connection_data_from_user_input(
                        data_snapshot,
                        user_input,
                    )
                except ValueError:
                    errors[CONF_API_BASE] = "invalid_api_base"
                else:
                    account_fingerprint = await _async_validated_fingerprint(
                        self.hass, data_updates
                    )
                    if isinstance(account_fingerprint, str):
                        errors["base"] = account_fingerprint
                    else:
                        return await self._async_apply_validated_connection(
                            entry,
                            account_fingerprint=account_fingerprint,
                            data_updates=data_updates,
                            data_snapshot=data_snapshot,
                            options_snapshot=options_snapshot,
                        )

        return self.async_show_form(
            step_id=step_id,
            data_schema=_connection_data_schema(
                {**entry.data, **(user_input or {})},
                allow_blank_api_key=not require_api_key,
            ),
            errors=errors,
        )

    async def _async_apply_validated_connection(
        self,
        entry: config_entries.ConfigEntry,
        *,
        account_fingerprint: Any,
        data_updates: dict[str, Any],
        data_snapshot: dict[str, Any],
        options_snapshot: dict[str, Any],
    ) -> ConfigFlowResult:
        """Stage an account replacement or save a same-account connection."""

        if _wrong_account(data_snapshot, account_fingerprint) or (
            not _same_connection_data(data_snapshot, data_updates)
            and not data_snapshot.get(CONF_ACCOUNT_FINGERPRINT)
        ):
            if _entry_owner_changed(
                entry,
                data_snapshot=data_snapshot,
                options_snapshot=options_snapshot,
            ):
                self._pending = None
                return self.async_abort(reason="configuration_changed")
            data_updates[CONF_ACCOUNT_FINGERPRINT] = account_fingerprint
            self._pending = _PendingAccountChange(
                entry=entry,
                data={**data_snapshot, **data_updates},
                options={
                    key: value
                    for key, value in options_snapshot.items()
                    if key not in (CONF_THERMOSTATS, CONF_SENSORS)
                },
                entry_data_snapshot=data_snapshot,
                entry_options_snapshot=options_snapshot,
            )
            return await self.async_step_account_change_confirm()

        data_updates[CONF_ACCOUNT_FINGERPRINT] = account_fingerprint
        self._pending = None
        await self.async_set_unique_id(CONFIG_ENTRY_UNIQUE_ID)
        self._abort_if_unique_id_mismatch()
        if _entry_owner_changed(entry, data_snapshot=data_snapshot):
            return self.async_abort(reason="configuration_changed")
        return self.async_update_reload_and_abort(
            entry,
            data_updates=data_updates,
            reload_even_if_entry_is_unchanged=False,
        )


class BeestatStatisticsOptionsFlow(config_entries.OptionsFlowWithReload):
    """Handle Beestat Statistics options."""

    _thermostat_id: int | None = None
    _sensor_id: int | None = None
    _displayed_mapping_fields: tuple[str, ...] = ()
    _unresolved_mappings: Mapping[str, tuple[str, str]] = {}
    _automatic_imports: Mapping[str, bool] = {}
    _source_scope_form_signature: _SourceScopeSignature | None = None
    _pending_scope_selection: tuple[frozenset[int], frozenset[int]] | None = None
    _pending_scope_signature: _SourceScopeSignature | None = None
    _pending_scope_removals = (0, 0)
    _pending_automatic_mapping_signature: _AutomaticMappingSignature | None = None

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Manage integration options."""

        return self.async_show_menu(
            step_id="init",
            menu_options=OPTIONS_MENU,
        )

    async def async_step_timing(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Manage import timing options."""

        if user_input is not None:
            return self.async_create_entry(
                data={
                    **dict(self.config_entry.options),
                    **options_from_user_input(user_input),
                    CONF_HOURLY_HISTORY: bool(user_input.get(CONF_HOURLY_HISTORY)),
                }
            )

        return self.async_show_form(
            step_id="timing",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA,
                self.config_entry.options,
            ),
        )

    async def async_step_source_scope(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Choose which discovered Beestat resources are exposed and imported."""

        thermostats = _thermostat_choices(self.config_entry)
        sensors = _sensor_choices(self.config_entry)
        signature = _source_scope_signature(thermostats.options, sensors.options)
        if user_input is not None and signature == self._source_scope_form_signature:
            selected_thermostats = frozenset(
                int(value)
                for value in user_input.get(_CONF_INCLUDED_THERMOSTAT_IDS, ())
            )
            selected_sensors = frozenset(
                int(value) for value in user_input.get(_CONF_INCLUDED_SENSOR_IDS, ())
            )
            candidate = _source_scope_candidate(
                self.config_entry,
                thermostats,
                sensors,
                selected_thermostats,
                selected_sensors,
            )
            if any(candidate.removals):
                self._pending_scope_selection = (
                    selected_thermostats,
                    selected_sensors,
                )
                self._pending_scope_signature = signature
                self._pending_scope_removals = candidate.removals
                return self._show_source_scope_confirmation()
            return self.async_create_entry(data=candidate.options)

        self._source_scope_form_signature = signature
        enabled_thermostats, enabled_sensors = _source_scope_defaults(self.config_entry)
        return self.async_show_form(
            step_id="source_scope",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        _CONF_INCLUDED_THERMOSTAT_IDS,
                        default=[str(item) for item in sorted(enabled_thermostats)],
                    ): _select_selector(thermostats.options, multiple=True),
                    probatio.Required(
                        _CONF_INCLUDED_SENSOR_IDS,
                        default=[str(item) for item in sorted(enabled_sensors)],
                    ): _select_selector(sensors.options, multiple=True),
                }
            ),
            errors=(
                {}
                if thermostats.options or sensors.options
                else {"base": "no_discovered_items"}
            ),
        )

    async def async_step_source_scope_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Confirm removal of currently exposed Beestat resources."""

        if self._pending_scope_selection is None:
            return await self.async_step_source_scope()
        if user_input is not None:
            thermostats = _thermostat_choices(self.config_entry)
            sensors = _sensor_choices(self.config_entry)
            signature = _source_scope_signature(thermostats.options, sensors.options)
            if signature != self._pending_scope_signature:
                self._clear_pending_scope_preview()
                return await self.async_step_source_scope()
            selected_thermostats, selected_sensors = self._pending_scope_selection
            candidate = _source_scope_candidate(
                self.config_entry,
                thermostats,
                sensors,
                selected_thermostats,
                selected_sensors,
            )
            if candidate.removals != self._pending_scope_removals and any(
                candidate.removals
            ):
                self._pending_scope_removals = candidate.removals
                return self._show_source_scope_confirmation()
            self._clear_pending_scope_preview()
            return self.async_create_entry(data=candidate.options)
        return self._show_source_scope_confirmation()

    def _show_source_scope_confirmation(self) -> ConfigFlowResult:
        """Show the current destructive source-scope preview."""

        thermostat_count, sensor_count = self._pending_scope_removals
        return self.async_show_form(
            step_id="source_scope_confirm",
            data_schema=probatio.Schema({}),
            description_placeholders={
                "thermostat_count": str(thermostat_count),
                "sensor_count": str(sensor_count),
            },
        )

    def _clear_pending_scope_preview(self) -> None:
        """Clear a completed or invalidated source-scope confirmation."""

        self._pending_scope_selection = None
        self._pending_scope_signature = None
        self._pending_scope_removals = (0, 0)

    async def async_step_thermostat_mapping(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Select a Beestat thermostat to map."""

        if user_input is not None:
            self._thermostat_id = int(user_input[CONF_ID])
            return await self.async_step_thermostat_mapping_detail()

        options = _thermostat_choices(self.config_entry).options
        return self.async_show_form(
            step_id="thermostat_mapping",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ID): _select_selector(options),
                }
            ),
            errors=_selection_errors(options),
        )

    async def async_step_confirm_automatic_mappings(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Confirm all ambiguity-safe cached automatic mappings in one update."""

        candidate = _automatic_mapping_options(
            self.config_entry,
            er.async_get(self.hass),
            dr.async_get(self.hass),
            hass=self.hass,
        )
        if candidate is None:
            self._pending_automatic_mapping_signature = None
            return self.async_abort(reason="no_automatic_mappings")
        if user_input is not None and (
            self._pending_automatic_mapping_signature == candidate.signature
        ):
            self._pending_automatic_mapping_signature = None
            return self.async_create_entry(data=candidate.options)

        self._pending_automatic_mapping_signature = candidate.signature
        return self.async_show_form(
            step_id="confirm_automatic_mappings",
            data_schema=probatio.Schema({}),
            description_placeholders={
                "thermostat_count": str(candidate.thermostat_count),
                "sensor_count": str(candidate.sensor_count),
                "entity_count": str(candidate.entity_count),
                "mapping_details": candidate.mapping_details,
            },
        )

    async def async_step_thermostat_mapping_detail(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Configure one Beestat thermostat mapping."""

        if self._thermostat_id is None:
            return await self.async_step_thermostat_mapping()

        errors: dict[str, str] = {}
        if user_input is None:
            suggestions = self._mapping_defaults(self._thermostat_id, thermostats=True)
        else:
            suggestions = user_input
            power_entity_id = user_input.get(CONF_FILTER_POWER_ENTITY_ID)
            if power_entity_id and not await async_list_statistic_ids(
                self.hass, statistic_ids={power_entity_id}
            ):
                errors["base"] = "power_statistics_unavailable"
            else:
                submission = self._mapping_submission(
                    self._thermostat_id, user_input, thermostats=True
                )
                if isinstance(submission, dict):
                    return self.async_create_entry(data=submission)
                errors["base"] = submission

        return self.async_show_form(
            step_id="thermostat_mapping_detail",
            description_placeholders={
                "item": _option_label(
                    _thermostat_choices(self.config_entry).options, self._thermostat_id
                ),
            },
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Optional(
                            CONF_CLIMATE_ENTITY_ID
                        ): THERMOSTAT_ENTITY_SELECTOR,
                        probatio.Optional(
                            CONF_TEMPERATURE_ENTITY_ID
                        ): TEMPERATURE_ENTITY_SELECTOR,
                        probatio.Optional(
                            CONF_OCCUPANCY_ENTITY_ID
                        ): OCCUPANCY_ENTITY_SELECTOR,
                        probatio.Optional(
                            CONF_MOTION_ENTITY_ID
                        ): MOTION_ENTITY_SELECTOR,
                        probatio.Optional(CONF_FILTER_LIFETIME_RUNTIME_HOURS): (
                            FILTER_LIFETIME_SELECTOR
                        ),
                        probatio.Optional(
                            CONF_FILTER_MAX_AGE_DAYS
                        ): FILTER_MAX_AGE_SELECTOR,
                        probatio.Optional(
                            CONF_FILTER_NOTICE_DAYS
                        ): FILTER_NOTICE_SELECTOR,
                        probatio.Optional(
                            CONF_FILTER_POWER_ENTITY_ID
                        ): FILTER_POWER_ENTITY_SELECTOR,
                        probatio.Optional(
                            CONF_FILTER_BLOWER_POWER_W
                        ): FILTER_BLOWER_POWER_SELECTOR,
                    }
                ),
                suggestions,
            ),
            errors={**self._unresolved_mapping_errors(suggestions), **errors},
        )

    async def async_step_sensor_mapping(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Select a Beestat room sensor to map."""

        if user_input is not None:
            self._sensor_id = int(user_input[CONF_ID])
            return await self.async_step_sensor_mapping_detail()

        options = _sensor_choices(self.config_entry).options
        return self.async_show_form(
            step_id="sensor_mapping",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ID): _select_selector(options),
                }
            ),
            errors=_selection_errors(options),
        )

    async def async_step_sensor_mapping_detail(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Configure one Beestat room-sensor mapping."""

        if self._sensor_id is None:
            return await self.async_step_sensor_mapping()

        errors: dict[str, str] = {}
        if user_input is None:
            suggestions = self._mapping_defaults(self._sensor_id, thermostats=False)
        else:
            submission = self._mapping_submission(
                self._sensor_id, user_input, thermostats=False
            )
            if isinstance(submission, dict):
                return self.async_create_entry(data=submission)
            errors["base"] = submission
            suggestions = user_input

        return self.async_show_form(
            step_id="sensor_mapping_detail",
            description_placeholders={
                "item": _option_label(
                    _sensor_choices(self.config_entry).options, self._sensor_id
                ),
            },
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Optional(CONF_THERMOSTAT_ID): _select_selector(
                            _thermostat_choices(self.config_entry).options,
                            custom_value=True,
                        ),
                        probatio.Optional(
                            CONF_TEMPERATURE_ENTITY_ID
                        ): TEMPERATURE_ENTITY_SELECTOR,
                        probatio.Optional(
                            CONF_OCCUPANCY_ENTITY_ID
                        ): OCCUPANCY_ENTITY_SELECTOR,
                        probatio.Optional(
                            CONF_MOTION_ENTITY_ID
                        ): MOTION_ENTITY_SELECTOR,
                        probatio.Optional(CONF_INCLUDE_TEMPERATURE): BOOLEAN_SELECTOR,
                        probatio.Optional(CONF_INCLUDE_AIR_QUALITY): BOOLEAN_SELECTOR,
                        probatio.Optional(CONF_INCLUDE_CO2): BOOLEAN_SELECTOR,
                        probatio.Optional(CONF_INCLUDE_VOC): BOOLEAN_SELECTOR,
                    }
                ),
                suggestions,
            ),
            errors={**self._unresolved_mapping_errors(suggestions), **errors},
        )

    def _mapping_defaults(
        self, resource_id: int, *, thermostats: bool
    ) -> dict[str, Any]:
        """Return the form defaults and record the fields shown for the submission."""

        key, fields, extra_fields = (
            (
                CONF_THERMOSTATS,
                THERMOSTAT_STABLE_ENTITY_FIELDS,
                (*_FILTER_POLICY_DEFAULTS, CONF_FILTER_POWER_ENTITY_ID),
            )
            if thermostats
            else (CONF_SENSORS, SENSOR_STABLE_ENTITY_FIELDS, (CONF_THERMOSTAT_ID,))
        )
        rows = self.config_entry.options.get(key)
        override = effective_override_map(rows).get(resource_id, {})
        registry = er.async_get(self.hass)
        defaults = resolve_mapping_fields(registry, override, fields)
        self._unresolved_mappings = {
            field: (
                str(override[field]),
                "mapping_entity_removed"
                if registry.async_get(str(override[field])) is None
                else "mapping_entity_id_reused",
            )
            for field in fields
            if override.get(field) and field not in defaults
        }
        defaults.update(
            {
                field: entity_id
                for field, (entity_id, _) in self._unresolved_mappings.items()
            }
        )
        self._displayed_mapping_fields = tuple(
            field for field in (*fields, *extra_fields) if field in defaults
        )
        if thermostats:
            return {**_FILTER_POLICY_DEFAULTS, **defaults}
        self._automatic_imports = {
            field: value
            for field, value in _effective_imports(
                self.config_entry, resource_id
            ).items()
            if field not in override
        }
        return {**defaults, **self._automatic_imports}

    def _unresolved_mapping_errors(self, values: Mapping[str, Any]) -> dict[str, str]:
        """Explain each field still holding a saved entity that no longer resolves."""

        return {
            field: error
            for field, (entity_id, error) in self._unresolved_mappings.items()
            if values.get(field) == entity_id
        }

    def _mapping_submission(
        self, resource_id: int, user_input: dict[str, Any], *, thermostats: bool
    ) -> dict[str, Any] | str:
        """Build valid options or return the form error for a manual mapping."""

        fields, update_options = (
            (THERMOSTAT_STABLE_ENTITY_FIELDS, update_thermostat_override_options)
            if thermostats
            else (SENSOR_STABLE_ENTITY_FIELDS, update_sensor_override_options)
        )
        entity_registry = er.async_get(self.hass)
        submitted = {**dict.fromkeys(self._displayed_mapping_fields), **user_input}
        for field, error in self._unresolved_mapping_errors(submitted).items():
            # Follow the message shown, even if the ID was reused since.
            if error == "mapping_entity_removed":
                del submitted[field]
        # An untouched switch keeps following what Beestat supplies.
        for field, value in self._automatic_imports.items():
            if submitted.get(field) == value:
                del submitted[field]
        try:
            updates = mapping_updates_with_entity_references(
                entity_registry, submitted, fields
            )
        except ValueError:
            return "mapping_source_unavailable"
        candidate = update_options(self.config_entry.options, resource_id, updates)
        if _has_new_mapping_device_conflicts(
            self.config_entry,
            entity_registry,
            candidate,
            dr.async_get(self.hass),
            hass=self.hass,
        ):
            return "mapping_device_conflict"
        return candidate


async def _async_validate_input(
    hass: HomeAssistant,
    user_input: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate that Beestat accepts the configured API key."""

    client = BeestatClient(
        async_get_clientsession(hass),
        user_input[CONF_API_KEY],
        user_input[CONF_API_BASE],
        timeout=20,
        retries=1,
    )
    thermostat_rows = await client.async_read_id("thermostat")
    return _account_fingerprint(thermostat_rows)


async def _async_validated_fingerprint(
    hass: HomeAssistant,
    user_input: dict[str, Any],
) -> dict[str, Any] | str:
    """Return the account fingerprint, or the flow error key for a failure."""

    try:
        account_fingerprint = await _async_validate_input(hass, user_input)
    except BeestatAuthError:
        return "invalid_auth"
    except BeestatApiError:
        return "cannot_connect"
    except Exception as err:  # noqa: BLE001 - sanitize at the flow boundary
        _LOGGER.error(
            "Unexpected exception validating Beestat setup (%s)",
            exception_fingerprint(err),
        )
        return "unknown"
    return account_fingerprint or "account_identity_unavailable"


def _account_fingerprint(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return a stable account-comparison token, not a privacy control."""

    anchors = thermostat_account_hashes(row for row in rows if isinstance(row, Mapping))
    if not anchors:
        return None
    return {"thermostat_id_hashes": [anchors[row_id] for row_id in sorted(anchors)]}


def _same_connection_data(
    current_data: Mapping[str, Any],
    new_data: Mapping[str, Any],
) -> bool:
    """Return whether two entry payloads point at the same Beestat connection."""

    return current_data.get(CONF_API_KEY) == new_data.get(
        CONF_API_KEY
    ) and current_data.get(CONF_API_BASE, API_BASE) == new_data.get(
        CONF_API_BASE, API_BASE
    )


def _entry_owner_changed(
    entry: config_entries.ConfigEntry,
    *,
    data_snapshot: Mapping[str, Any],
    options_snapshot: Mapping[str, Any] | None = None,
) -> bool:
    """Return whether an entry owner changed after a flow retained its state."""

    return dict(entry.data) != data_snapshot or (
        options_snapshot is not None and dict(entry.options) != options_snapshot
    )


def _wrong_account(
    current_data: Mapping[str, Any],
    account_fingerprint: Any | None,
) -> bool:
    """Return whether fingerprints require possible account-change confirmation."""

    current_fingerprint = current_data.get(CONF_ACCOUNT_FINGERPRINT)
    if not current_fingerprint or not account_fingerprint:
        return False

    current_hashes = _thermostat_hashes(current_fingerprint)
    proposed_hashes = _thermostat_hashes(account_fingerprint)
    # A side without hashes cannot be compared and is disjoint from everything:
    # fail closed.
    return current_hashes.isdisjoint(proposed_hashes)


def _thermostat_hashes(fingerprint: Any) -> set[str]:
    """Return per-thermostat hash anchors from a stored account fingerprint."""

    if not isinstance(fingerprint, Mapping):
        return set()
    values = fingerprint.get("thermostat_id_hashes")
    if not isinstance(values, list):
        return set()
    return {str(value) for value in values if value not in (None, "")}


def _connection_data_schema(
    current_data: Mapping[str, Any],
    *,
    allow_blank_api_key: bool,
) -> probatio.Schema:
    """Return connection fields without prefilling an API key."""

    api_key_field = (
        probatio.Required(CONF_API_KEY, default="")
        if allow_blank_api_key
        else probatio.Required(CONF_API_KEY)
    )
    return probatio.Schema(
        {
            api_key_field: API_KEY_SELECTOR,
            probatio.Optional(
                CONF_API_BASE,
                default=current_data.get(CONF_API_BASE, API_BASE),
            ): API_BASE_SELECTOR,
        }
    )


def _select_selector(
    options: list[SelectOptionDict],
    *,
    custom_value: bool = False,
    multiple: bool = False,
) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=(
                options
                if options or multiple
                else [SelectOptionDict(value="", label="No discovered items")]
            ),
            custom_value=custom_value,
            multiple=multiple,
        )
    )


def _thermostat_choices(entry: config_entries.ConfigEntry) -> _ResourceChoices:
    return _resource_choices(
        entry,
        rows_attribute="thermostat_rows",
        config_id_attribute="thermostat_id",
        override_key=CONF_THERMOSTATS,
        fallback_label="Thermostat",
    )


def _effective_imports(
    entry: config_entries.ConfigEntry, sensor_id: int
) -> dict[str, bool]:
    """Return which measurements the running integration imports for a sensor."""

    runtime = getattr(entry, "runtime_data", None)
    data = runtime.coordinator.data if runtime is not None else None
    for sensor in data.config.sensors if data is not None else ():
        if sensor.sensor_id == sensor_id:
            return {field: getattr(sensor, field) for field in SENSOR_IMPORT_FIELDS}
    return {}


def _sensor_choices(entry: config_entries.ConfigEntry) -> _ResourceChoices:
    return _resource_choices(
        entry,
        rows_attribute="sensor_rows",
        config_id_attribute="sensor_id",
        override_key=CONF_SENSORS,
        fallback_label="Sensor",
    )


def _resource_choices(
    entry: config_entries.ConfigEntry,
    *,
    rows_attribute: str,
    config_id_attribute: str,
    override_key: str,
    fallback_label: str,
) -> _ResourceChoices:
    """Return discovered plus saved resource choices, including disabled rows."""

    runtime = getattr(entry, "runtime_data", None)
    data = runtime.coordinator.data if runtime is not None else None
    labels: dict[int, str] = {}
    inactive: set[int] = set()
    configured = getattr(data.config, override_key, ()) if data is not None else ()
    for item in configured:
        item_id = int(getattr(item, config_id_attribute))
        labels[item_id] = str(item.name)
    rows = getattr(data, rows_attribute, ()) if data is not None else ()
    for row in rows:
        row_id = row_resource_id(row, config_id_attribute, "id")
        if row_id is None:
            continue
        label = row.get("name") or f"{fallback_label} {row_id}"
        labels.setdefault(row_id, str(label))
        if as_bool(row.get("inactive")):
            inactive.add(row_id)
    config_data = entry_runtime_config_data(entry)
    for saved_id in effective_override_map(config_data.get(override_key)):
        labels.setdefault(saved_id, f"Saved {fallback_label.lower()} {saved_id}")

    options = sorted(
        (
            SelectOptionDict(
                value=str(item_id),
                label=(
                    f"{label} ({item_id}, inactive)"
                    if item_id in inactive
                    else f"{label} ({item_id})"
                ),
            )
            for item_id, label in labels.items()
        ),
        key=lambda option: str(option["label"]).casefold(),
    )
    return _ResourceChoices(options, inactive)


def _option_ids(options: list[SelectOptionDict]) -> tuple[int, ...]:
    return tuple(int(option["value"]) for option in options)


def _source_scope_signature(
    thermostat_options: list[SelectOptionDict],
    sensor_options: list[SelectOptionDict],
) -> _SourceScopeSignature:
    """Return the complete source choices and labels accepted by the user."""

    return tuple(
        (kind, str(option["value"]), str(option["label"]))
        for kind, options in (
            ("thermostat", thermostat_options),
            ("sensor", sensor_options),
        )
        for option in options
    )


def _source_scope_defaults(
    entry: config_entries.ConfigEntry,
) -> tuple[set[int], set[int]]:
    runtime = getattr(entry, "runtime_data", None)
    data = runtime.coordinator.data if runtime is not None else None
    if data is None:
        return set(), set()
    return (
        {int(thermostat.thermostat_id) for thermostat in data.config.thermostats},
        {int(sensor.sensor_id) for sensor in data.config.sensors},
    )


def _source_scope_candidate(
    entry: config_entries.ConfigEntry,
    thermostats: _ResourceChoices,
    sensors: _ResourceChoices,
    selected_thermostats: frozenset[int],
    selected_sensors: frozenset[int],
) -> _SourceScopeCandidate:
    """Rebase one source-scope selection onto the entry's current options."""

    enabled_thermostats, enabled_sensors = _source_scope_defaults(entry)
    options = update_source_scope_options(
        entry.options,
        known_thermostat_ids=_option_ids(thermostats.options),
        enabled_thermostat_ids=tuple(sorted(selected_thermostats)),
        explicitly_enabled_thermostat_ids=tuple(
            sorted(selected_thermostats & thermostats.inactive_ids)
        ),
        known_sensor_ids=_option_ids(sensors.options),
        enabled_sensor_ids=tuple(sorted(selected_sensors)),
        explicitly_enabled_sensor_ids=tuple(
            sorted(selected_sensors & sensors.inactive_ids)
        ),
    )
    return _SourceScopeCandidate(
        options=options,
        removals=(
            len(enabled_thermostats - selected_thermostats),
            len(enabled_sensors - selected_sensors),
        ),
    )


def _has_new_mapping_device_conflicts(
    entry: config_entries.ConfigEntry,
    entity_registry: Any,
    candidate_options: Mapping[str, Any],
    device_registry: Any,
    *,
    hass: HomeAssistant | None,
) -> bool:
    """Return whether an options update introduces a mapping-device conflict."""

    runtime = getattr(entry, "runtime_data", None)
    data = getattr(getattr(runtime, "coordinator", None), "data", None)

    def conflicts(config: dict[str, Any]) -> set[MappingDeviceConflict]:
        return set(
            mapping_device_conflicts(
                hass, data, config, entity_registry, device_registry
            )
        )

    current = conflicts(entry_runtime_config_data(entry))
    candidate = conflicts(entry_runtime_config_data(entry, options=candidate_options))
    return not candidate.issubset(current)


def _automatic_mapping_options(
    entry: config_entries.ConfigEntry,
    registry: Any,
    device_registry: Any = None,
    *,
    hass: HomeAssistant | None = None,
) -> _AutomaticMappingCandidate | None:
    """Build one options update from cached ambiguity-safe automatic mappings."""

    runtime = getattr(entry, "runtime_data", None)
    data = getattr(getattr(runtime, "coordinator", None), "data", None)
    config = getattr(data, "config", None)
    if config is None:
        return None

    config_data = entry_runtime_config_data(entry)
    options = dict(entry.options)
    counts = [0, 0]
    entity_count = 0
    mapping_details: list[str] = []
    signature: list[tuple[str, int, str, str, str, str]] = []

    collections = (
        (
            CONF_THERMOSTATS,
            "thermostat_id",
            THERMOSTAT_STABLE_ENTITY_FIELDS,
            update_thermostat_override_options,
            "Thermostat",
        ),
        (
            CONF_SENSORS,
            "sensor_id",
            SENSOR_STABLE_ENTITY_FIELDS,
            update_sensor_override_options,
            "Room sensor",
        ),
    )
    for index, (key, id_field, fields, update_options, kind) in enumerate(collections):
        overrides = effective_override_map(config_data.get(key))
        for item in getattr(config, key, ()):
            item_id = int(getattr(item, id_field))
            mapping = _stable_mapping_updates(
                registry,
                item,
                _unconfirmed_mapping_fields(overrides.get(item_id, {}), fields),
            )
            if mapping is None:
                continue
            updates, mapped_fields = mapping
            options = update_options(options, item_id, updates)
            counts[index] += 1
            entity_count += len(mapped_fields)
            _append_mapping_preview(
                mapping_details,
                signature,
                kind=kind,
                item_id=item_id,
                item_name=str(item.name),
                mapped_fields=mapped_fields,
            )

    thermostat_count, sensor_count = counts
    if (
        thermostat_count == 0 and sensor_count == 0
    ) or _has_new_mapping_device_conflicts(
        entry, registry, options, device_registry, hass=hass
    ):
        return None
    return _AutomaticMappingCandidate(
        options=options,
        thermostat_count=thermostat_count,
        sensor_count=sensor_count,
        entity_count=entity_count,
        mapping_details="\n".join(mapping_details),
        signature=tuple(sorted(signature)),
    )


def _stable_mapping_updates(
    registry: Any,
    item: Any,
    fields: tuple[str, ...],
) -> (
    tuple[
        dict[str, Any],
        tuple[tuple[str, str, Mapping[str, Any]], ...],
    ]
    | None
):
    updates: dict[str, Any] = {}
    mapped_fields: list[tuple[str, str, Mapping[str, Any]]] = []
    for field in fields:
        value = getattr(item, field, None)
        if value in (None, ""):
            continue
        try:
            field_updates = mapping_updates_with_entity_references(
                registry,
                {field: value},
                (field,),
            )
        except ValueError:
            continue
        updates.update(field_updates)
        reference = field_updates.get(entity_reference_field(field))
        if isinstance(reference, Mapping):
            mapped_fields.append((field, str(value), reference))
    if not updates:
        return None
    return updates, tuple(mapped_fields)


def _append_mapping_preview(
    details: list[str],
    signature: list[tuple[str, int, str, str, str, str]],
    *,
    kind: str,
    item_id: int,
    item_name: str,
    mapped_fields: tuple[tuple[str, str, Mapping[str, Any]], ...],
) -> None:
    """Append private UI details and a stable candidate signature."""

    display_name = _mapping_preview_label(item_name)
    for field, entity_id, reference in mapped_fields:
        details.append(
            f"- {kind} `{display_name}` ({item_id}) — "
            f"{_MAPPING_FIELD_LABELS[field]}: `{entity_id}`"
        )
        signature.append(
            (
                kind,
                item_id,
                field,
                str(reference["domain"]),
                str(reference["platform"]),
                str(reference["unique_id"]),
            )
        )


def _mapping_preview_label(value: str) -> str:
    """Return one bounded inline-code-safe name for a confirmation preview."""

    normalized = " ".join(value.split()).replace("`", "'") or "Unnamed"
    return normalized if len(normalized) <= 80 else f"{normalized[:77]}..."


def _unconfirmed_mapping_fields(
    override: Mapping[str, Any],
    fields: tuple[str, ...],
) -> tuple[str, ...]:
    return tuple(
        field
        for field in fields
        if override.get(field) in (None, "")
        and entity_reference_field(field) not in override
    )


def _option_label(options: list[SelectOptionDict], item_id: int) -> str:
    item_value = str(item_id)
    for option in options:
        if option["value"] == item_value:
            return str(option["label"])
    return item_value


def _selection_errors(options: list[SelectOptionDict]) -> dict[str, str]:
    return {} if options else {"base": "no_discovered_items"}
