"""Binary sensor platform for Nova Poshta."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_NON_ADMINS_SEND, DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Create the entry's binary sensors."""
    async_add_entities([NonAdminsSendSensor(entry)])


class NonAdminsSendSensor(BinarySensorEntity):
    """Whether non-admins may send, so a dashboard can show them a send button.

    Options changes reload the entry, so the value read at setup stays current.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Non-admins can send"

    def __init__(self, entry: ConfigEntry) -> None:
        """Initialize from the entry's options."""
        self._attr_unique_id = f"{entry.entry_id}-non_admins_send"
        self._attr_is_on = entry.options.get(CONF_NON_ADMINS_SEND, False)
        self._attr_device_info = DeviceInfo(
            name=entry.title,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=DeviceEntryType.SERVICE,
        )
