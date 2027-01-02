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
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_ENGLISH,
    CONF_NON_ADMINS_SEND,
    CONF_SETTLEMENTS,
    DOMAIN,
    PACKAGING,
)
from .coordinator import (
    InvalidAuth,
    NovaPoshtaCoordinator,
    async_cancel_waybill,
    async_redirect_parcel,
    async_send_parcel,
    async_sent_numbers,
    issue_id,
    key_rejected,
    parcels_store,
    sent_store,
    statuses_store,
    tracked_store,
)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ATTR_CONFIG_ENTRY = "config_entry_id"


def _phone(value: str) -> str:
    """A Ukrainian mobile number as 380XXXXXXXXX, from that or 0XXXXXXXXX."""
    digits = "".join(x for x in cv.string(value) if x.isdigit())
    if len(digits) == 10 and digits.startswith("0"):
        digits = f"38{digits}"
    if len(digits) != 12 or not digits.startswith("380"):
        raise vol.Invalid("expected a phone number as 380XXXXXXXXX or 0XXXXXXXXX")
    return digits


SEND_PARCEL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required("from_city"): cv.string,
        vol.Required("from_branch"): cv.string,
        vol.Required("to_city"): cv.string,
        vol.Required("to_branch"): cv.string,
        vol.Required("recipient_name"): cv.string,
        vol.Required("recipient_phone"): _phone,
        vol.Required("weight"): vol.All(vol.Coerce(float), vol.Range(min=0.1)),
        vol.Required("declared_value"): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Required("description"): cv.string,
        vol.Optional("payer", default="sender"): vol.In(["sender", "recipient"]),
        vol.Optional("packaging", default="none"): vol.In(["none", *PACKAGING]),
    }
)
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
CANCEL_WAYBILL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required("number"): WAYBILL_NUMBER,
    }
)
REDIRECT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required("number"): WAYBILL_NUMBER,
        vol.Required("to_city"): cv.string,
        vol.Required("to_branch"): cv.string,
    }
)
# What redirect_parcel answers when nothing went wrong
REDIRECT_DONE = frozenset({"ordered", "already"})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions.

    Creating and deleting waybills and ordering redirects is admin only unless
    the entry allows others (a waybill costs money once the parcel is handed
    over, a redirect at pickup); tracking is open to every user.
    """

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

    async def sender_for(call: ServiceCall) -> tuple[NovaPoshtaCoordinator, bool]:
        """The entry's coordinator once the caller may send, and if it's an admin.

        The check async_register_admin_service makes, but per entry. No user
        means an automation or a script, which counts as an admin.
        """
        coordinator = coordinator_for(call)
        if not call.context.user_id:
            return coordinator, True
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None:
            raise UnknownUser(context=call.context)
        entry = coordinator.config_entry
        if not user.is_admin and not (
            entry and entry.options.get(CONF_NON_ADMINS_SEND, False)
        ):
            raise Unauthorized(context=call.context)
        return coordinator, user.is_admin

    async def send_parcel(call: ServiceCall) -> ServiceResponse:
        fields = {k: v for k, v in call.data.items() if k != ATTR_CONFIG_ENTRY}
        coordinator, _ = await sender_for(call)
        return await async_send_parcel(coordinator, **fields)

    async def cancel_waybill(call: ServiceCall) -> None:
        coordinator, admin = await sender_for(call)
        number = call.data["number"]
        # Non-admins may cancel only what send_parcel made, not the app's waybills
        if not admin and number not in await async_sent_numbers(coordinator):
            raise Unauthorized(context=call.context)
        await async_cancel_waybill(coordinator, number)

    hass.services.async_register(
        DOMAIN,
        "send_parcel",
        send_parcel,
        SEND_PARCEL_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "cancel_waybill", cancel_waybill, CANCEL_WAYBILL_SCHEMA
    )

    async def redirect_parcel(call: ServiceCall) -> ServiceResponse:
        coordinator, _ = await sender_for(call)
        result = await async_redirect_parcel(
            coordinator,
            call.data["number"],
            call.data["to_city"],
            call.data["to_branch"],
        )
        if result["result"] not in REDIRECT_DONE and not call.return_response:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=f"redirect_{result['result']}",
                translation_placeholders={
                    "number": result["number"],
                    "reason": result["reason"] or "-",
                },
            )
        return result if call.return_response else None

    hass.services.async_register(
        DOMAIN,
        "redirect_parcel",
        redirect_parcel,
        REDIRECT_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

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

    except (ConnectionError, ConfigEntryNotReady, InvalidAuth) as error:
        # Nova Poshta doesn't answer or rejects the key (extending it in the
        # cabinet fixes that without a new one): go on with the last known
        # parcels if there are any, the coordinator keeps trying. Otherwise not
        # ready rather than failed, so HA retries instead of leaving the entry
        # dead until a manual reload.
        if isinstance(error, InvalidAuth):
            key_rejected(hass, entry)
        if not await coordinator.async_restore():
            raise ConfigEntryNotReady(str(error)) from error
        _LOGGER.warning(
            "Nova Poshta fails (%s), showing the parcels as of %s",
            error,
            coordinator.last_success,
        )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the parcels and the repair of a removed entry."""
    ir.async_delete_issue(hass, DOMAIN, issue_id(entry))
    await statuses_store(hass, entry.entry_id).async_remove()
    await parcels_store(hass, entry.entry_id).async_remove()
    await tracked_store(hass, entry.entry_id).async_remove()
    await sent_store(hass, entry.entry_id).async_remove()
