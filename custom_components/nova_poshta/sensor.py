"""Home Assistant component for accessing the Nova Poshta API.

The sensor component creates multipe sensors regarding Nova Poshta status.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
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
    legacy_place_name,
    next_expected,
    place_name,
    settlement_of,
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


@dataclass(frozen=True, kw_only=True)
class NovaPoshtaSummaryDescription(SensorEntityDescription):
    """A sensor that sums up the account rather than a warehouse."""

    # The parcels to count
    parcels_fn: Callable[[NovaPoshtaCoordinator], list[dict]]
    # The field that names the other party, for the parcels attribute
    counterparty_key: str
    state_class: SensorStateClass | None = SensorStateClass.TOTAL
    # Only for an entry with a settlement filter
    filtered_only: bool = False


SUMMARIES: tuple[NovaPoshtaSummaryDescription, ...] = (
    NovaPoshtaSummaryDescription(
        key="incoming_parcels_in_transit",
        name="Incoming parcels in transit",
        icon="mdi:truck-delivery",
        counterparty_key="CounterpartySenderDescription",
        parcels_fn=lambda coordinator: coordinator.incoming_in_transit,
    ),
    NovaPoshtaSummaryDescription(
        key="incoming_parcels_elsewhere",
        name="Incoming parcels elsewhere",
        icon="mdi:map-marker-alert",
        counterparty_key="CounterpartySenderDescription",
        parcels_fn=lambda coordinator: coordinator.incoming_elsewhere,
        filtered_only=True,
    ),
    NovaPoshtaSummaryDescription(
        key="sent_parcels_not_received",
        name="Sent parcels not received",
        icon="mdi:package-up",
        counterparty_key="CounterpartyRecipientDescription",
        parcels_fn=lambda coordinator: coordinator.sent_not_received,
    ),
    NovaPoshtaSummaryDescription(
        key="parcels_to_send",
        name="Parcels to send",
        icon="mdi:package-variant-closed",
        counterparty_key="CounterpartyRecipientDescription",
        parcels_fn=lambda coordinator: coordinator.to_send,
    ),
)


def _migrate_spelling(
    hass: HomeAssistant, entry: ConfigEntry, names: Iterable[str]
) -> None:
    """Move sensors named in the pre-1.10.0 spelling to the KMU one.

    Only the unique id changes, so entity ids and history stay.
    """
    moves = {}
    for name in names:
        old = _unique_id(entry, {"name": legacy_place_name(name), "id": ""})
        new = _unique_id(entry, {"name": place_name(name), "id": ""})
        if old != new:
            moves[old] = new
    if not moves:
        return

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        for old, new in moves.items():
            warehouse = entity.unique_id[len(old) :]
            # "_" in the rest: another settlement whose name starts with this one's
            if not entity.unique_id.startswith(old) or "_" in warehouse:
                continue
            if registry.async_get_entity_id(entity.domain, DOMAIN, new + warehouse):
                break
            _LOGGER.debug("Moving %s to the KMU spelling", entity.entity_id)
            registry.async_update_entity(
                entity.entity_id, new_unique_id=new + warehouse
            )
            break


def _place_names(coordinator: NovaPoshtaCoordinator) -> set[str]:
    """Retrieve the Ukrainian names of the tracked settlements and parcels' ones."""
    return set(coordinator.settlements.values()) | {
        settlement_of(x) for x in coordinator.parcels
    }


def _remove_untracked(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: NovaPoshtaCoordinator
) -> None:
    """Remove sensors of warehouses outside the tracked settlements."""
    tracked = {_unique_id(entry, dict(w)) for w in coordinator.warehouses}
    tracked |= {f"{entry.entry_id}-{summary.key}" for summary in SUMMARIES}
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

    # Before the clean-up, which only knows the new spelling
    _migrate_spelling(hass, entry, _place_names(coordinator))
    if coordinator.settlements:
        _remove_untracked(hass, entry, coordinator)
    summaries = [s for s in SUMMARIES if coordinator.settlements or not s.filtered_only]
    registry = er.async_get(hass)
    for summary in set(SUMMARIES) - set(summaries):
        unique_id = f"{entry.entry_id}-{summary.key}"
        if entity_id := registry.async_get_entity_id("sensor", DOMAIN, unique_id):
            registry.async_remove(entity_id)

    known_warehouses: set[frozenset] = set()

    def _check_warehouses() -> None:
        current_warehouses = set(coordinator.warehouses)
        new_warehouses = current_warehouses - known_warehouses

        # _LOGGER.debug(f"New warehouses: {new_warehouses}")
        if new_warehouses:
            known_warehouses.update(new_warehouses)
            _migrate_spelling(hass, entry, _place_names(coordinator))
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
                NovaPoshtaSummarySensor(coordinator, entry, summary)
                for summary in summaries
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

    entity_description: NovaPoshtaSummaryDescription

    def __init__(
        self,
        coordinator: NovaPoshtaCoordinator,
        entry: ConfigEntry,
        description: NovaPoshtaSummaryDescription,
    ) -> None:
        """Initialize a Nova Poshta entity."""
        super().__init__(coordinator)

        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}-{description.key}"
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
        counterparty = self.entity_description.counterparty_key
        return {
            "parcels": [
                f"{x.get('CargoDescription')} - {x.get(counterparty)}"
                for x in self._parcels
            ],
            "next_expected": next_expected(self._parcels),
            "details": [self.coordinator.details(x) for x in self._parcels],
        }

    @property
    def _parcels(self) -> list[dict]:
        return self.entity_description.parcels_fn(self.coordinator)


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
