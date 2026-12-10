"""Tests for the track_parcel and stop_tracking_parcel actions."""

from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.nova_poshta.const import DOMAIN
from custom_components.nova_poshta.coordinator import APIError, tracked_parcel

from . import KYIV, add_entry, parcel

COORDINATOR = "custom_components.nova_poshta.coordinator.NovaPoshtaCoordinator"


async def _setup(hass: HomeAssistant) -> None:
    add_entry(hass)
    await hass.config_entries.async_setup(
        next(iter(hass.config_entries.async_entries(DOMAIN))).entry_id
    )
    await hass.async_block_till_done()


async def test_tracked_parcel_joins_the_incoming_ones_until_listed(
    hass: HomeAssistant, mock_api
) -> None:
    """A tracked number shows among the incoming parcels; listed, it's dropped."""
    created = {
        "Number": "20450000000004",
        "StatusCode": "1",
        "Status": "Створено",
        "CargoDescriptionString": "Patch",
        "CitySender": "Чернівці",
        "CityRecipient": "Київ",
        "RefSettlementRecipient": "kyiv-ref",
        "WarehouseRecipientNumber": 5,
        "CategoryOfWarehouse": "Postomat",
        "DateCreated": "04-12-2026 13:20:12",
        "ScheduledDeliveryDate": "06-12-2026 18:00:00",
    }
    tracking = AsyncMock(
        side_effect=lambda numbers: [tracked_parcel(created)] if numbers else []
    )
    with patch(f"{COORDINATOR}._get_tracked_data", tracking):
        await _setup(hass)
        details = await hass.services.async_call(
            DOMAIN,
            "track_parcel",
            {"number": "20 4500 0000 0004"},
            blocking=True,
            return_response=True,
        )
        await hass.async_block_till_done()
        assert (details["status_code"], details["expected"]) == (
            "1",
            "2026-12-06T18:00:00+02:00",
        )
        sensor = "sensor.dmytro_incoming_parcels_in_transit"
        tracked = [
            x
            for x in hass.states.get(sensor).attributes["details"]
            if x["number"] == "20450000000004"
        ]
        assert tracked[0]["warehouse_kind"] == "parcel locker"

        # Handed over: the incoming list has it now, so following stops
        mock_api.parcels.append(parcel("20450000000004", KYIV, "5", status="4"))
        coordinator = hass.data[DOMAIN][
            next(iter(hass.config_entries.async_entries(DOMAIN))).entry_id
        ]
        await coordinator.async_refresh()
        assert await coordinator._tracked_numbers() == []


async def test_unknown_number_is_refused(hass: HomeAssistant, mock_api) -> None:
    """Nova Poshta's "not found" isn't followed."""
    unknown = AsyncMock(
        return_value=[tracked_parcel({"Number": "20450000000009", "StatusCode": "3"})]
    )
    with patch(f"{COORDINATOR}._get_tracked_data", unknown):
        await _setup(hass)
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                "track_parcel",
                {"number": "20450000000009"},
                blocking=True,
                return_response=True,
            )


async def test_tracking_failure_says_why(hass: HomeAssistant, mock_api) -> None:
    """A failed lookup isn't reported as an unknown parcel."""
    failing = AsyncMock(side_effect=APIError("API error: No access"))
    with patch(f"{COORDINATOR}._get_tracked_data", failing):
        await _setup(hass)
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(
                DOMAIN,
                "track_parcel",
                {"number": "20450000000009"},
                blocking=True,
                return_response=True,
            )

    assert error.value.translation_key == "cannot_track"
