"""Config flow for Nova Poshta integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow, FlowHandler, FlowResult
from homeassistant.helpers import issue_registry as ir
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    API_KEY,
    CABINET_URL,
    CONF_ENGLISH,
    CONF_NON_ADMINS_SEND,
    CONF_SEARCH,
    CONF_SETTLEMENTS,
    DOMAIN,
)
from .coordinator import InvalidAuth, NovaPoshtaCoordinator, issue_id, place_name

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema(
    {
        vol.Required(API_KEY): cv.string,
    }
)


async def validate_input(hass: HomeAssistant, data: dict) -> NovaPoshtaCoordinator:
    """Validate the user input allows us to connect.

    Data has the keys from USER_SCHEMA with values provided by the user.
    """

    coordinator = NovaPoshtaCoordinator(data, hass)
    await coordinator.async_validate_input()

    return coordinator


def _settlements_selector(options: list[SelectOptionDict]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=options, multiple=True, mode=SelectSelectorMode.LIST
        )
    )


class SettlementsFlow(FlowHandler):
    """Steps that pick the settlements to track, shared by setup and options."""

    _coordinator: NovaPoshtaCoordinator
    # {ref: name}
    _settlements: dict[str, str]
    _english: bool
    _non_admins_send: bool
    # {ref: {ref, name, label}} from the last search
    _found: dict[str, dict[str, str]]

    def _async_finish(self, options: dict[str, Any]) -> FlowResult:
        raise NotImplementedError

    async def async_step_settlements(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick settlements, or search for one that isn't listed."""
        known = {**self._coordinator.parcel_settlements, **self._settlements}
        errors = {}

        if user_input is not None:
            self._settlements = {
                ref: known[ref] for ref in user_input.get(CONF_SETTLEMENTS, [])
            }
            self._english = user_input.get(CONF_ENGLISH, self._english)
            self._non_admins_send = user_input.get(
                CONF_NON_ADMINS_SEND, self._non_admins_send
            )
            query = user_input.get(CONF_SEARCH, "").strip()
            if not query:
                return self._async_finish(
                    {
                        CONF_SETTLEMENTS: self._settlements,
                        CONF_ENGLISH: self._english,
                        CONF_NON_ADMINS_SEND: self._non_admins_send,
                    }
                )

            try:
                found = await self._coordinator.async_search_settlements(query)
            except ConnectionError:
                errors["base"] = "cannot_connect"
            else:
                if found:
                    self._found = {x["ref"]: x for x in found}
                    return await self.async_step_search()
                errors[CONF_SEARCH] = "no_results"

        options = sorted(
            (
                SelectOptionDict(value=ref, label=place_name(name))
                for ref, name in known.items()
            ),
            key=lambda x: x["label"],
        )
        data_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_SETTLEMENTS, default=list(self._settlements)
                ): _settlements_selector(options),
                vol.Optional(CONF_SEARCH): cv.string,
                vol.Optional(CONF_ENGLISH, default=self._english): bool,
                vol.Optional(CONF_NON_ADMINS_SEND, default=self._non_admins_send): bool,
            }
        )
        return self.async_show_form(
            step_id="settlements", data_schema=data_schema, errors=errors
        )

    async def async_step_search(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick from what the search found, then go back to the list."""
        if user_input is not None:
            for ref in user_input.get(CONF_SETTLEMENTS, []):
                self._settlements[ref] = self._found[ref]["name"]
            return await self.async_step_settlements()

        options = [
            SelectOptionDict(value=x["ref"], label=x["label"])
            for x in self._found.values()
        ]
        data_schema = vol.Schema(
            {vol.Optional(CONF_SETTLEMENTS, default=[]): _settlements_selector(options)}
        )
        return self.async_show_form(step_id="search", data_schema=data_schema)


class ConfigFlow(config_entries.ConfigFlow, SettlementsFlow, domain=DOMAIN):
    """Handle a config flow for Nova Poshta."""

    VERSION = 1

    _data: dict[str, Any]

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OptionsFlowHandler:
        """Get the options flow for this handler."""
        return OptionsFlowHandler()

    async def async_step_user(self, user_input=None):
        """Handle the initial step."""
        description_placeholders = {
            "cabinet_url": CABINET_URL,
            "developer_url": "https://developers.novaposhta.ua",
        }

        if user_input is None:
            return self.async_show_form(
                step_id="user",
                data_schema=USER_SCHEMA,
                errors={},
                description_placeholders=description_placeholders,
            )

        errors = {}

        try:
            coordinator = await validate_input(self.hass, user_input)

            await self.async_set_unique_id(user_input[API_KEY])
            self._abort_if_unique_id_configured()

            # Parcels so far suggest which settlements to track
            await coordinator.async_list_parcels()
            self._coordinator = coordinator
            self._data = user_input
            self._settlements = {}
            # The API speaks Ukrainian only, of little use in any other language
            self._english = self.hass.config.language != "uk"
            self._non_admins_send = False
            return await self.async_step_settlements()
        except ConnectionError:
            errors["base"] = "cannot_connect"
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        except AbortFlow as abort_flow_error:
            errors["base"] = abort_flow_error.reason
        except Exception as exception_error:  # pylint: disable=broad-except
            _LOGGER.exception(f"Unexpected exception {exception_error}")
            errors["base"] = "unknown"

        data_schema = self.add_suggested_values_to_schema(USER_SCHEMA, user_input)
        return self.async_show_form(
            step_id="user",
            data_schema=data_schema,
            errors=errors,
            description_placeholders=description_placeholders,
        )

    def _async_finish(self, options: dict[str, Any]) -> FlowResult:
        return self.async_create_entry(
            title="Nova Poshta", data=self._data, options=options
        )

    async def async_step_reconfigure(self, user_input=None) -> FlowResult:
        """Paste a new key, also while the old one still works."""
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input is not None:
            key = user_input[API_KEY]
            try:
                await validate_input(self.hass, {API_KEY: key})
            except ConnectionError:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                # The key is the unique id, so another entry's key can't move here
                if key != entry.unique_id:
                    await self.async_set_unique_id(key, raise_on_progress=False)
                    self._abort_if_unique_id_configured()
                ir.async_delete_issue(self.hass, DOMAIN, issue_id(entry))
                return self.async_update_reload_and_abort(
                    entry, unique_id=key, data={**entry.data, API_KEY: key}
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=USER_SCHEMA,
            errors=errors,
            description_placeholders={"name": entry.title, "cabinet_url": CABINET_URL},
        )


class OptionsFlowHandler(config_entries.OptionsFlowWithReload, SettlementsFlow):
    """Handle Nova Poshta options."""

    async def async_step_init(self, _user_input=None):
        """Start from the settlements tracked now."""
        entry = self.config_entry
        self._settlements = dict(entry.options.get(CONF_SETTLEMENTS, {}))
        self._english = entry.options.get(CONF_ENGLISH, False)
        self._non_admins_send = entry.options.get(CONF_NON_ADMINS_SEND, False)
        self._coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if self._coordinator is None:
            # The entry isn't loaded, so fetch parcels just for the list
            self._coordinator = NovaPoshtaCoordinator(entry.data, self.hass)
            await self._coordinator.async_list_parcels()

        return await self.async_step_settlements()

    def _async_finish(self, options: dict[str, Any]) -> FlowResult:
        return self.async_create_entry(data=options)
