"""DataUpdateCoordinator for the Nova Poshta integration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
import logging
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from novaposhta.client import APIRequestError, InvalidAPIKeyError, NovaPoshtaApi
from translitua import UkrainianSimple, translit

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    API_KEY,
    CREATED_DAYS,
    CREATED_STATUS_CODE,
    DOMAIN,
    HTTP_TIMEOUT,
    IN_TRANSIT_STATUS_CODES,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# The API gives local times without an offset
TIME_ZONE = ZoneInfo("Europe/Kyiv")


class NovaPoshtaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Nova Poshta Coordinator class."""

    def __init__(
        self,
        data: dict[str, Any],
        hass: HomeAssistant,
        settlements: dict[str, str] | None = None,
    ) -> None:
        """Initialize.

        settlements maps the refs of the settlements to track to their names;
        empty means track all of them.
        """
        self.settlements = dict(settlements or {})
        async_http_client = AsyncHttpClientWrapper(get_async_client(hass))
        self._client = NovaPoshtaApi(
            data[API_KEY],
            timeout=HTTP_TIMEOUT,
            async_mode=True,
            raise_for_errors=True,
            http_client=async_http_client,
        )

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )

    async def _send(self, client_lambda: Callable[[Any], Any]) -> dict[str, Any]:
        try:
            return await client_lambda()
        except httpx.HTTPError as http_error:
            raise ConnectionError(
                f"{type(http_error).__name__}: {http_error}"
            ) from http_error
        except InvalidAPIKeyError as client_error:
            raise InvalidAuth from client_error
        except APIRequestError as client_error:
            raise APIError(f"API error: {client_error}") from client_error

    async def async_validate_input(self) -> None:
        """Validate Nova Poshta component."""
        return await self._send(self._client.common.get_cargo_types)

    async def async_search_settlements(self, query: str) -> list[dict[str, str]]:
        """Search settlements by name: [{ref, name, label}]."""
        try:
            response = await self._send(
                lambda: self._client.address.search_settlements(
                    city_name=query, limit=20
                )
            )
        except APIError:
            # A non-Cyrillic query is an API error, not an empty result
            return []

        return [
            {
                "ref": x["Ref"],
                "name": x["MainDescription"],
                "label": x["Present"],
            }
            for result in response["data"]
            for x in result["Addresses"]
        ]

    async def _get_data(self) -> dict[str, Any]:
        """Get new sensor data for Nova Poshta component."""
        try:
            today = date.today()
            return await self._send(
                lambda: self._client.internet_document.get_incoming_documents_by_phone(
                    date_from=f"{(today - timedelta(days=180)).strftime('%d.%m.%Y')} 00:00:00",
                    date_to=f"{(today + timedelta(days=1)).strftime('%d.%m.%Y')} 00:00:00",
                    limit=100,
                )
            )
        except ConnectionError as http_error:
            raise UpdateFailed(str(http_error)) from http_error

    async def _async_update_data(self) -> dict[str, Any]:
        """Get new sensor data for Nova Poshta component."""
        return await self._get_data()

    @property
    def parcels(self) -> list[dict]:
        """Retrieve parcels data from the response."""
        return self.data["data"][0]["result"]

    @property
    def incoming_in_transit(self) -> list[dict]:
        """Retrieve parcels on their way to the tracked settlements."""
        to_us = self._numbers_to_us(self.parcels)
        return [
            x
            for x in self._live(self.parcels)
            if x["Number"] in to_us
            and x["TrackingStatusCode"] in IN_TRANSIT_STATUS_CODES
            and not _never_handed_over(x)
            and (
                not self.settlements
                or x["SettlmentAddressData"]["RecipientSettlementRef"]
                in self.settlements
            )
        ]

    @staticmethod
    def _live(parcels: list[dict]) -> list[dict]:
        """Drop the waybills superseded by a redirect or a return in the list."""
        numbers = {x["Number"] for x in parcels}
        return [
            x
            for x in parcels
            if not any(ew["Number"] in numbers for ew in x.get("LinkedEWs") or [])
        ]

    @staticmethod
    def _numbers_to_us(parcels: list[dict]) -> set[str]:
        """Retrieve the numbers of the waybills heading to us.

        A redirect or a return opens a new waybill for the same parcel, and Nova
        Poshta types it by who ordered the service ("Outgoing" for our own
        redirect) rather than by where the parcel is going. So such a waybill
        takes its direction from the one it continues: a redirect keeps it, a
        return reverses it. Without that one in the list, it counts as ours.
        """
        continued = {
            ew["Number"]: x for x in parcels for ew in x.get("LinkedEWs") or []
        }

        def to_us(parcel: dict, hops: int) -> bool:
            if not parcel.get("OwnerDocumentType"):
                return parcel.get("TypeOfDocument") == "Incoming"
            previous = continued.get(parcel["Number"])
            if previous is None or hops == 0:
                return True
            returning = parcel["OwnerDocumentType"] == "CargoReturn"
            return to_us(previous, hops - 1) != returning

        return {x["Number"] for x in parcels if to_us(x, len(parcels))}

    @property
    def parcel_settlements(self) -> dict[str, str]:
        """Retrieve settlements parcels went to, tracked or not: {ref: name}."""
        if self.data is None:
            return {}

        return {
            x["SettlmentAddressData"]["RecipientSettlementRef"]: x[
                "SettlmentAddressData"
            ]["RecipientSettlementDescription"]
            for x in self.parcels
        }

    @property
    def warehouses(self) -> list[frozenset]:
        """Retrieve unique warehouses in the tracked settlements."""
        # _LOGGER.debug(f"Parcels ({len(self.parcels)}): {self.parcels}")
        return list(
            set(
                map(
                    lambda x: frozenset(warehouse_of(x).items()),
                    filter(
                        lambda x: (
                            not self.settlements
                            or x["SettlmentAddressData"]["RecipientSettlementRef"]
                            in self.settlements
                        ),
                        self.parcels,
                    ),
                )
            )
        )

    def delivered_by_warehouse(self, warehouse: dict) -> list[dict]:
        """Retrieve delivered parcels for the warehouse."""
        # A redirected parcel stays at 7/8 at the old warehouse while its new
        # waybill travels, so only the live waybill of each parcel counts
        to_us = self._numbers_to_us(self.parcels)
        return [
            x
            for x in self._live(self.parcels)
            if x["Number"] in to_us
            and x["TrackingStatusCode"] in ("7", "8")
            # Warehouse numbers repeat across settlements, so match the name too
            and warehouse_of(x) == warehouse
        ]


def _datetime(value: Any) -> datetime | None:
    """Turn an API date into a Kyiv time; empty and unknown dates become None."""
    if not value or str(value).startswith("0001-01-01"):
        return None
    for date_format in (
        "%Y-%m-%d %H:%M:%S",
        "%d.%m.%Y %H:%M:%S",
        "%Y-%m-%d",
        "%d.%m.%Y",
    ):
        try:
            return datetime.strptime(str(value), date_format).replace(tzinfo=TIME_ZONE)
        except ValueError:
            continue
    _LOGGER.debug("Unknown date format: %s", value)
    return None


def _moment(value: Any) -> str | None:
    """Turn an API date into ISO format with the offset."""
    moment = _datetime(value)
    return moment.isoformat() if moment else None


def _never_handed_over(parcel: dict) -> bool:
    """Tell whether a waybill was created long ago and its parcel never sent."""
    created = _datetime(parcel.get("DateTime"))
    return (
        parcel["TrackingStatusCode"] == CREATED_STATUS_CODE
        and created is not None
        and created < datetime.now(TIME_ZONE) - timedelta(days=CREATED_DAYS)
    )


def _amount(value: Any) -> float | None:
    """Turn an API amount into a number; missing and zero amounts become None."""
    try:
        return float(value) or None
    except (TypeError, ValueError):
        return None


def parcel_details(parcel: dict) -> dict[str, Any]:
    """Describe a parcel for sensor attributes."""
    address = parcel.get("SettlmentAddressData") or {}
    return {
        "number": parcel["Number"],
        "status_code": parcel["TrackingStatusCode"],
        "status": parcel.get("TrackingStatusName"),
        "status_updated": _moment(parcel.get("TrackingUpdateDate")),
        "description": parcel.get("CargoDescription"),
        "sender": parcel.get("CounterpartySenderDescription"),
        "recipient": parcel.get("CounterpartyRecipientDescription"),
        "from": parcel.get("CitySenderDescription"),
        "to": parcel.get("CityRecipientDescription")
        or address.get("RecipientSettlementDescription"),
        "warehouse": address.get("RecipientWarehouseNumber"),
        "created": _moment(parcel.get("DateTime")),
        "expected": _moment(parcel.get("ScheduledDeliveryDate")),
        "paid_storage_from": _moment(parcel.get("FirstDayStorage")),
        "returns_on": _moment(parcel.get("CargoAutoReturnDate")),
        "declared_value": _amount(parcel.get("Cost")),
        "delivery_cost": _amount(parcel.get("DocumentCost")),
        "delivery_payer": parcel.get("PayerType"),
        "cash_on_delivery": _amount(parcel.get("AfterpaymentOnGoodsCost"))
        or _amount(parcel.get("RedeliverySum")),
    }


def next_expected(parcels: list[dict]) -> str | None:
    """Retrieve the earliest expected delivery among the parcels."""
    moments = [
        x for x in (_datetime(p.get("ScheduledDeliveryDate")) for p in parcels) if x
    ]
    return min(moments).isoformat() if moments else None


def place_name(name: str) -> str:
    """Transliterate a place name the way sensor names spell it."""
    return translit(name, UkrainianSimple).replace("Kyyiv", "Kyiv")


def warehouse_of(parcel: dict) -> dict:
    """Retrieve the warehouse a parcel goes to."""
    address = parcel["SettlmentAddressData"]
    return {
        "id": address["RecipientWarehouseNumber"],
        "name": place_name(
            parcel["CityRecipientDescription"]
            or address["RecipientSettlementDescription"]
        ),
    }


class AsyncHttpClientWrapper:
    def __init__(self, client):
        self._client = client

    def AsyncClient(self, *args, **kwargs):
        return self._client


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class APIError(ConnectionError):
    """Error to indicate the API rejected a request."""
