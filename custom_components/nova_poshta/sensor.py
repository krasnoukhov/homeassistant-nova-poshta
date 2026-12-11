"""Home Assistant component for accessing the Nova Poshta API.

The sensor component creates multipe sensors regarding Nova Poshta status.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
import re
from typing import Any, cast

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import (
    DOMAIN,
)
from .coordinator import (
    NovaPoshtaCoordinator,
    next_expected,
    place_name,
)
from .entity import NovaPoshtaEntity

_LOGGER = logging.getLogger(__name__)


def snakecase(string: str) -> str:
    """Snake-case a warehouse name exactly as stringcase 1.2.0 did.

    The result is part of the sensor's unique ID, so it must not change.
    """
    string = re.sub(r"[\-\.\s]", "_", str(string))
    if not string:
        return string
    return string[0].lower() + re.sub(
        r"[A-Z]", lambda matched: "_" + matched.group(0).lower(), string[1:]
    )


def _key(warehouse: dict) -> str:
    return f"delivered_parcels_{snakecase(warehouse['name'])}_{warehouse['id']}"


def _unique_id(entry: ConfigEntry, warehouse: dict) -> str:
    return f"{entry.entry_id}-{_key(warehouse)}"


# Sensors that sum up the account rather than a warehouse: key, name, icon,
# what the other party is called, and the parcels to count
SUMMARIES: tuple[
    tuple[str, str, str, str, Callable[[NovaPoshtaCoordinator], list[dict]]], ...
] = (
    (
        "incoming_parcels_in_transit",
        "Incoming parcels in transit",
        "mdi:truck-delivery",
        "CounterpartySenderDescription",
        lambda coordinator: coordinator.incoming_in_transit,
    ),
    (
        "sent_parcels_not_received",
        "Sent parcels not received",
        "mdi:package-up",
        "CounterpartyRecipientDescription",
        lambda coordinator: coordinator.sent_not_received,
    ),
)


def _remove_untracked(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: NovaPoshtaCoordinator
) -> None:
    """Remove sensors of warehouses outside the tracked settlements."""
    tracked = {_unique_id(entry, dict(w)) for w in coordinator.warehouses}
    tracked |= {f"{entry.entry_id}-{summary[0]}" for summary in SUMMARIES}
    tracked.add(f"{entry.entry_id}-last_update")
    # Older sensors have no parcels to tell their settlement by; the unique id
    # only has the name, so keep those whose name is a tracked settlement's.
    prefixes = [
        _unique_id(entry, {"name": place_name(name), "id": ""})
        for name in coordinator.settlements.values()
    ]

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        unique_id = entity.unique_id
        if unique_id in tracked or any(
            unique_id.startswith(prefix) and "_" not in unique_id[len(prefix) :]
            for prefix in prefixes
        ):
            continue
        _LOGGER.debug("Removing %s, outside the tracked settlements", entity.entity_id)
        registry.async_remove(entity.entity_id)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Create Nova Poshta sensor entities in HASS."""
    coordinator: NovaPoshtaCoordinator = hass.data[DOMAIN][entry.entry_id]

    if coordinator.settlements:
        _remove_untracked(hass, entry, coordinator)

    known_warehouses: set[frozenset] = set()

    def _check_warehouses() -> None:
        current_warehouses = set(coordinator.warehouses)
        new_warehouses = current_warehouses - known_warehouses

        # _LOGGER.debug(f"New warehouses: {new_warehouses}")
        if new_warehouses:
            known_warehouses.update(new_warehouses)
            async_add_entities(
                [
                    NovaPoshtaSensor(coordinator, entry, warehouse)
                    for warehouse in new_warehouses
                ]
            )

    _check_warehouses()
    entry.async_on_unload(coordinator.async_add_listener(_check_warehouses))

    async_add_entities(
        [
            *(
                NovaPoshtaSummarySensor(coordinator, entry, *summary)
                for summary in SUMMARIES
            ),
            NovaPoshtaLastUpdateSensor(coordinator, entry),
        ]
    )


class NovaPoshtaSensor(NovaPoshtaEntity, SensorEntity):
    """Representation of the Nova Poshta sensor."""

    # One entry per parcel is too much to keep with every state change
    _unrecorded_attributes = frozenset({"details"})

    _warehouse: dict

    def __init__(
        self,
        coordinator: NovaPoshtaCoordinator,
        entry: ConfigEntry,
        warehouse: frozenset,
    ) -> None:
        """Initialize a Nova Poshta entity."""
        super().__init__(coordinator)

        self._warehouse = dict(warehouse)
        sep = "@" if self._warehouse["id"] else ""
        self.entity_description = SensorEntityDescription(
            key=_key(self._warehouse),
            name=f"Delivered parcels in {self._warehouse['name']}{sep}{self._warehouse['id']}",
            state_class=SensorStateClass.TOTAL,
            icon="mdi:package-down",
        )
        self._attr_unique_id = _unique_id(entry, self._warehouse)
        self._attr_device_info = DeviceInfo(
            name=entry.title,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        return cast(StateType, len(self._parcels))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the state attributes."""
        return {
            "parcels": list(
                map(
                    lambda x: (
                        f"{x['CargoDescription']} - {x['CounterpartySenderDescription']}"
                    ),
                    self._parcels,
                )
            ),
            "details": [self.coordinator.details(x) for x in self._parcels],
        }

    @property
    def _parcels(self) -> list[dict]:
        return self.coordinator.delivered_by_warehouse(self._warehouse)


class NovaPoshtaSummarySensor(NovaPoshtaEntity, SensorEntity):
    """Representation of a sensor that counts parcels across the account."""

    # One entry per parcel is too much to keep with every state change
    _unrecorded_attributes = frozenset({"details"})

    def __init__(
        self,
        coordinator: NovaPoshtaCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
        counterparty: str,
        parcels: Callable[[NovaPoshtaCoordinator], list[dict]],
    ) -> None:
        """Initialize a Nova Poshta entity."""
        super().__init__(coordinator)

        self._counterparty = counterparty
        self._parcels_of = parcels
        self.entity_description = SensorEntityDescription(
            key=key,
            name=name,
            state_class=SensorStateClass.TOTAL,
            icon=icon,
        )
        self._attr_unique_id = f"{entry.entry_id}-{key}"
        self._attr_device_info = DeviceInfo(
            name=entry.title,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        return cast(StateType, len(self._parcels))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the state attributes."""
        return {
            "parcels": [
                f"{x.get('CargoDescription')} - {x.get(self._counterparty)}"
                for x in self._parcels
            ],
            "next_expected": next_expected(self._parcels),
            "details": [self.coordinator.details(x) for x in self._parcels],
        }

    @property
    def _parcels(self) -> list[dict]:
        return self._parcels_of(self.coordinator)


class NovaPoshtaLastUpdateSensor(NovaPoshtaEntity, SensorEntity):
    """Representation of when Nova Poshta last answered.

    The other sensors keep their last known parcels through an outage; this one
    tells how old they are.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Last update"

    def __init__(self, coordinator: NovaPoshtaCoordinator, entry: ConfigEntry) -> None:
        """Initialize a Nova Poshta entity."""
        super().__init__(coordinator)

        self._attr_unique_id = f"{entry.entry_id}-last_update"
        self._attr_device_info = DeviceInfo(
            name=entry.title,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        """Stay past the cap: this is how a long outage shows."""
        return self.coordinator.last_success is not None

    @property
    def native_value(self) -> StateType | datetime:
        """Return the state of the sensor."""
        return self.coordinator.last_success
