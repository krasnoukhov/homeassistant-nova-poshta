"""Tests for the Nova Poshta coordinator."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from novaposhta.client import APIRequestError

from homeassistant.core import HomeAssistant

from custom_components.nova_poshta.const import API_KEY
from custom_components.nova_poshta.coordinator import (
    TIME_ZONE,
    NovaPoshtaCoordinator,
    next_expected,
    parcel_details,
)

from . import KYIV, ODESA, parcel, response


def _coordinator(
    hass: HomeAssistant, parcels: list[dict], settlements: dict[str, str] | None = None
) -> NovaPoshtaCoordinator:
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass, settlements)
    coordinator.data = response(parcels)
    return coordinator


async def test_same_warehouse_number_in_two_settlements(hass: HomeAssistant) -> None:
    """Kyiv@5 and Odesa@5 are different warehouses."""
    coordinator = _coordinator(
        hass,
        [parcel("1", KYIV, "5"), parcel("2", ODESA, "5"), parcel("3", ODESA, "5")],
    )

    assert sorted(dict(x)["name"] for x in coordinator.warehouses) == ["Kyiv", "Odesa"]
    assert len(coordinator.delivered_by_warehouse({"id": "5", "name": "Kyiv"})) == 1
    assert len(coordinator.delivered_by_warehouse({"id": "5", "name": "Odesa"})) == 2


async def test_settlements_limit_warehouses(hass: HomeAssistant) -> None:
    """Only tracked settlements have warehouses; all are offered to pick."""
    coordinator = _coordinator(
        hass,
        [parcel("1", KYIV, "5"), parcel("2", ODESA, "7")],
        {KYIV[0]: KYIV[1]},
    )

    assert [dict(x) for x in coordinator.warehouses] == [{"id": "5", "name": "Kyiv"}]
    assert coordinator.parcel_settlements == {KYIV[0]: KYIV[1], ODESA[0]: ODESA[1]}


async def test_redirect_to_untracked_settlement(hass: HomeAssistant) -> None:
    """A parcel redirected elsewhere leaves the tracked warehouse."""
    coordinator = _coordinator(
        hass,
        [
            parcel("1", KYIV, "5", linked=("2",)),
            parcel(
                "2",
                ODESA,
                "7",
                document_type="Outgoing",
                owner_document_type="Redirecting",
            ),
        ],
        {KYIV[0]: KYIV[1]},
    )

    assert coordinator.delivered_by_warehouse({"id": "5", "name": "Kyiv"}) == []


async def test_parcel_settlements_before_first_update(hass: HomeAssistant) -> None:
    """No data yet means nothing to offer."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)

    assert coordinator.parcel_settlements == {}


async def test_search_settlements(hass: HomeAssistant) -> None:
    """Search results map to ref, name and label."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client = MagicMock()
    coordinator._client.address.search_settlements = AsyncMock(
        return_value={
            "data": [
                {
                    "TotalCount": 1,
                    "Addresses": [
                        {
                            "Ref": KYIV[0],
                            "MainDescription": KYIV[1],
                            "Present": "м. Київ, Київська обл.",
                        }
                    ],
                }
            ]
        }
    )

    assert await coordinator.async_search_settlements("Київ") == [
        {"ref": KYIV[0], "name": KYIV[1], "label": "м. Київ, Київська обл."}
    ]


async def test_search_settlements_in_latin(hass: HomeAssistant) -> None:
    """The API rejects Latin queries; that's an empty result."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client = MagicMock()
    coordinator._client.address.search_settlements = AsyncMock(
        side_effect=APIRequestError("CityName has invalid characters")
    )

    assert await coordinator.async_search_settlements("Kyiv") == []


async def test_superseded_parcel_not_in_transit(hass: HomeAssistant) -> None:
    """A redirected parcel counts once, as its live waybill."""
    coordinator = _coordinator(
        hass,
        [
            parcel("1", KYIV, "5", status="5", linked=("2",)),
            parcel(
                "2",
                KYIV,
                "7",
                status="5",
                document_type="Outgoing",
                owner_document_type="Redirecting",
            ),
        ],
    )

    assert [x["Number"] for x in coordinator.incoming_in_transit] == ["2"]


async def test_parcel_details() -> None:
    """Empty API dates and zero amounts become None."""
    details = parcel_details(
        {
            **parcel("1", KYIV, "5", status="7", expected="2024-05-01 20:00:00"),
            "FirstDayStorage": "",
            "Cost": "510",
            "RedeliverySum": "1200",
        }
    )

    assert details["expected"] == "2024-05-01T20:00:00+03:00"
    assert details["paid_storage_from"] is None
    assert details["declared_value"] == 510
    assert details["cash_on_delivery"] == 1200
    assert details["to"] == KYIV[1]


async def test_parcel_redirected_from_warehouse_counts_once(
    hass: HomeAssistant,
) -> None:
    """The old waybill stays at the warehouse while the redirect travels."""
    coordinator = _coordinator(
        hass,
        [
            parcel("1", KYIV, "5", status="7", linked=("2",)),
            parcel(
                "2",
                KYIV,
                "9",
                status="5",
                document_type="Outgoing",
                owner_document_type="Redirecting",
            ),
        ],
    )

    assert coordinator.delivered_by_warehouse({"id": "5", "name": "Kyiv"}) == []
    assert [x["Number"] for x in coordinator.incoming_in_transit] == ["2"]


async def test_return_of_refused_parcel_not_incoming(hass: HomeAssistant) -> None:
    """A parcel we refuse goes back to its sender, not to us."""
    coordinator = _coordinator(
        hass,
        [
            parcel("1", KYIV, "5", status="103", linked=("2",)),
            parcel(
                "2",
                ODESA,
                "7",
                status="5",
                document_type="Outgoing",
                owner_document_type="CargoReturn",
            ),
        ],
    )

    assert coordinator.incoming_in_transit == []


async def test_return_of_our_parcel_is_incoming(hass: HomeAssistant) -> None:
    """A parcel we sent that comes back is on its way to us."""
    coordinator = _coordinator(
        hass,
        [
            parcel(
                "2",
                KYIV,
                "5",
                status="5",
                document_type="Outgoing",
                owner_document_type="CargoReturn",
            ),
        ],
    )

    assert [x["Number"] for x in coordinator.incoming_in_transit] == ["2"]


async def test_waybill_never_handed_over(hass: HomeAssistant) -> None:
    """A waybill created long ago and never sent drops out of the count."""
    now = datetime.now(TIME_ZONE)
    coordinator = _coordinator(
        hass,
        [
            parcel(
                "1",
                KYIV,
                "5",
                status="1",
                created=(now - timedelta(days=2)).strftime("%d.%m.%Y %H:%M:%S"),
            ),
            parcel(
                "2",
                KYIV,
                "5",
                status="1",
                created=(now - timedelta(days=40)).strftime("%d.%m.%Y %H:%M:%S"),
            ),
        ],
    )

    assert [x["Number"] for x in coordinator.incoming_in_transit] == ["1"]


async def test_next_expected_has_time_zone() -> None:
    """Dates carry the Kyiv offset, so templates can compare them with now()."""
    assert (
        next_expected(
            [
                parcel("1", KYIV, "5", expected="2024-12-02 18:00:00"),
                parcel("2", KYIV, "5", expected="02.12.2024 09:00:00"),
                parcel("3", KYIV, "5"),
            ]
        )
        == "2024-12-02T09:00:00+02:00"
    )
