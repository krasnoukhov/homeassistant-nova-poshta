"""The Nova Poshta integration."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_ENGLISH,
    CONF_SETTLEMENTS,
    DOMAIN,
)
from .coordinator import (
    InvalidAuth,
    NovaPoshtaCoordinator,
    parcels_store,
    statuses_store,
    tracked_store,
)

PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ATTR_CONFIG_ENTRY = "config_entry_id"
# A waybill number as people write it, "20 4516 0730 9011" included
WAYBILL_NUMBER = vol.All(
    cv.string, lambda x: "".join(x.split()), vol.Match(r"^\d{11,14}$")
)
TRACK_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required("number"): WAYBILL_NUMBER,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions that follow a parcel by its number."""

    def coordinator_for(call: ServiceCall) -> NovaPoshtaCoordinator:
        coordinators = hass.data.get(DOMAIN, {})
        entry_id = call.data.get(ATTR_CONFIG_ENTRY)
        if entry_id:
            if entry_id not in coordinators:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="entry_not_loaded",
                    translation_placeholders={"entry_id": entry_id},
                )
            return coordinators[entry_id]
        if len(coordinators) != 1:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="pick_entry"
            )
        return next(iter(coordinators.values()))

    async def track_parcel(call: ServiceCall) -> ServiceResponse:
        return await coordinator_for(call).async_track(call.data["number"])

    async def stop_tracking_parcel(call: ServiceCall) -> None:
        await coordinator_for(call).async_stop_tracking(call.data["number"])

    # Read-only towards Nova Poshta, so open to every user
    hass.services.async_register(
        DOMAIN,
        "track_parcel",
        track_parcel,
        TRACK_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "stop_tracking_parcel", stop_tracking_parcel, TRACK_SCHEMA
    )
    return True


_LOGGER = logging.getLogger(__name__)


async def update_listener(hass, entry):
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Nova Poshta from a config entry."""

    coordinator = NovaPoshtaCoordinator(
        entry.data,
        hass,
        entry.options.get(CONF_SETTLEMENTS),
        entry.options.get(CONF_ENGLISH, False),
        config_entry=entry,
    )

    try:
        await coordinator.async_validate_input()
        await coordinator.async_config_entry_first_refresh()

    except InvalidAuth as invalid_auth_error:
        raise ConfigEntryAuthFailed from invalid_auth_error
    except (ConnectionError, ConfigEntryNotReady) as error:
        # Nova Poshta doesn't answer: go on with the last known parcels if there
        # are any, the coordinator keeps trying. Otherwise not ready rather than
        # failed, so HA retries instead of leaving the entry dead until a manual
        # reload.
        if not await coordinator.async_restore():
            raise ConfigEntryNotReady(str(error)) from error
        _LOGGER.warning(
            "Nova Poshta doesn't answer (%s), showing the parcels as of %s",
            error,
            coordinator.last_success,
        )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(update_listener))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the parcels of a removed entry."""
    await statuses_store(hass, entry.entry_id).async_remove()
    await parcels_store(hass, entry.entry_id).async_remove()
    await tracked_store(hass, entry.entry_id).async_remove()
