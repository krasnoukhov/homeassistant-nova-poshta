"""Tests for the Nova Poshta coordinator."""

from unittest.mock import AsyncMock, MagicMock

import httpx
from novaposhta.client import APIRequestError
import pytest
from pytest_homeassistant.common import async_capture_events

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.nova_poshta.const import API_KEY, EVENT_PARCEL_STATUS
from custom_components.nova_poshta.coordinator import (
    APIError,
    NovaPoshtaCoordinator,
    legacy_place_name,
    next_expected,
    parcel_details,
    place_name,
    redirect_of,
    timeline_of,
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


async def test_status_events(hass: HomeAssistant) -> None:
    """A changed status fires an event; the first update and no change don't."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    events = async_capture_events(hass, EVENT_PARCEL_STATUS)
    incoming = parcel("1", KYIV, "5", status="5")
    sent = parcel("2", ODESA, "7", status="5", document_type=None)

    def update() -> None:
        coordinator._fire_status_events({**response([incoming]), "sent": [sent]})

    update()
    update()
    await hass.async_block_till_done()
    assert events == []

    incoming["TrackingStatusCode"] = "7"
    sent["TrackingStatusCode"] = "9"
    update()
    await hass.async_block_till_done()

    assert [
        (x.data["direction"], x.data["number"], x.data["previous_status_code"])
        for x in events
    ] == [("incoming", "1", "5"), ("sent", "2", "5")]
    assert events[0].data["status_code"] == "7"
    assert events[0].data["warehouse"] == "5"


async def test_status_event_for_new_parcel(hass: HomeAssistant) -> None:
    """A parcel that shows up after the first update fires an event too."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    events = async_capture_events(hass, EVENT_PARCEL_STATUS)

    coordinator._fire_status_events({**response([]), "sent": []})
    coordinator._fire_status_events(
        {**response([parcel("1", KYIV, "5", status="1")]), "sent": []}
    )
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["previous_status_code"] is None


async def test_sent_parcels_failure_is_none(hass: HomeAssistant) -> None:
    """The incoming parcels don't depend on the sent ones."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client = MagicMock()
    coordinator._client.send = AsyncMock(side_effect=APIRequestError("No access"))

    assert await coordinator._get_sent_data() is None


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
            "ReceivingDateTime": "0001-01-01 00:00:00",
            "FirstDayStorage": "",
            "Cost": "510",
            "RedeliverySum": "1200",
        }
    )

    assert details["expected"] == "2024-05-01T20:00:00+03:00"
    assert details["received"] is None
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


async def test_cancelled_redirect_keeps_parcel_at_warehouse(
    hass: HomeAssistant,
) -> None:
    """A redirect that was cancelled leaves the parcel waiting at the warehouse."""
    coordinator = _coordinator(
        hass,
        [
            parcel("1", KYIV, "5", status="7", linked=("2",)),
            parcel(
                "2",
                KYIV,
                "9",
                status="2",
                document_type="Outgoing",
                owner_document_type="Redirecting",
            ),
        ],
    )

    assert [
        x["Number"]
        for x in coordinator.delivered_by_warehouse({"id": "5", "name": "Kyiv"})
    ] == ["1"]
    assert coordinator.incoming_in_transit == []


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


async def test_timeline() -> None:
    """Stops come out in order, with their times read as local ones."""
    assert timeline_of(
        {
            "passed": [
                {
                    "Event": "ArrivalSenderWarehouse",
                    "EventDescription": "Прийнято: відділення 17",
                    "ArrivalTime": "2024-05-01T10:56:11Z",
                }
            ],
            "now": [
                {
                    "Event": "Departure",
                    "EventDescription": "Виїхала з відділення",
                    "DepartureTime": "2024-05-01T12:16:59Z",
                }
            ],
            "future": [
                {
                    "Event": "InCityRecipientPlanFuture",
                    "EventDescription": "Прибуде до відділення",
                    "Date": "2024-05-02T20:00:00Z",
                }
            ],
        }
    ) == [
        {
            "state": "passed",
            "event": "ArrivalSenderWarehouse",
            "description": "Прийнято: відділення 17",
            "time": "2024-05-01T10:56:11+03:00",
            "side": "sender",
            "place": None,
        },
        {
            "state": "now",
            "event": "Departure",
            "description": "Виїхала з відділення",
            "time": "2024-05-01T12:16:59+03:00",
            "side": "sender",
            "place": None,
        },
        {
            "state": "future",
            "event": "InCityRecipientPlanFuture",
            "description": "Прибуде до відділення",
            "time": "2024-05-02T20:00:00+03:00",
            "side": "recipient",
            "place": None,
        },
    ]
    assert timeline_of({}) == []


async def test_timeline_failure_is_empty(hass: HomeAssistant) -> None:
    """A parcel is still listed when its stops can't be fetched."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client = MagicMock()
    coordinator._client.send = AsyncMock(side_effect=APIRequestError("No access"))

    assert await coordinator._get_timeline("1") == []


async def test_details_in_english() -> None:
    """Statuses and settlements are put into English, people's own text isn't."""
    details = parcel_details(parcel("1", KYIV, "5", status="6"), english=True)

    assert details["status"] == "In the recipient's city"
    assert details["to"] == "Kyiv"
    assert details["description"] == "Книги"
    assert details["sender"] == "Магазин"
    assert details["recipient"] == "Друг"


async def test_private_person_in_english() -> None:
    """Nova Poshta's label for a person is put into English, a name isn't."""
    person = {
        **parcel("1", KYIV, "5"),
        "CounterpartySenderDescription": "Приватна особа",  # noqa: RUF001
    }

    assert parcel_details(person, english=True)["sender"] == "Private person"
    assert parcel_details(person)["sender"] == "Приватна особа"  # noqa: RUF001


async def test_unknown_status_keeps_api_text() -> None:
    """A status with no English yet stays as the API gave it."""
    details = parcel_details(parcel("1", KYIV, "5", status="999"), english=True)

    assert details["status"] == "Статус"


async def test_timeline_in_english() -> None:
    """Events follow a pattern; one that doesn't keeps the API's text."""
    stops = [
        ("CreateID", "Відправник оформив посилку"),
        ("ArrivalSenderWarehouse", "Прийняли на відділенні 134"),
        ("ArrivalSenderPostomat", "Прийняли в поштоматі 12345"),
        ("Departure", "Виїхала з відділення"),
        ("Departure", "Виїхала з поштомату"),
        ("OrderRedirecting", "Змінено місце доставки"),
        ("DepartureFuture", "Виїде з відділення"),
        ("ArrivalSameSettlementLocalFuture", "Прибуде до депо"),
        ("ArrivalRecipientWarehouse", "Прибула до відділення 77"),
        ("ArrivalRecipientPostomat", "Прибула до поштомату 12345"),
        ("ArrivalSenderCityDepot", "Прибула в депо"),
        ("DepartureSenderCityTerminal", "Виїхала з сортувального центру"),
        ("ArrivalDestinationDepotFuture", "Прибуде в депо"),
        ("DepartureDestinationDeliveryServiceFuture", "Виїде з адресного депо"),
        ("InCityRecipientPlanFuture", "Прибуде до поштомату"),
        ("InCityRecipientPlanFuture", "Прибуде до відділення"),
        ("OnTheWayArrival", "Прибула до сортувального центру"),
        ("OnTheWayDeparture", "Виїхала з депо"),
        ("OnTheWayDepartureFuture", "Виїде з сортувального центру"),
        ("OnTheWayArrival", "Прибула до нового місця"),
        ("SomethingNew", "Щось нове"),
    ]
    timeline = timeline_of(
        {"passed": [{"Event": x, "EventDescription": y} for x, y in stops]},
        english=True,
    )

    assert [x["description"] for x in timeline] == [
        "Waybill created, not handed over yet",
        "Accepted at branch 134",
        "Accepted at parcel locker 12345",
        "Left the branch",
        "Left the parcel locker",
        "Redirect ordered",
        "Will leave the branch",
        "Will arrive at the depot",
        "Arrived at branch 77",
        "Arrived at parcel locker 12345",
        "Arrived at the depot",
        "Left the sorting centre",
        "Will arrive at the depot",
        "Will leave the delivery depot",
        "Will arrive at the parcel locker",
        "Will arrive at the branch",
        "Arrived at the sorting centre",
        "Left the depot",
        "Will leave the sorting centre",
        "Прибула до нового місця",
        "Щось нове",
    ]


def test_place_names_in_kmu() -> None:
    """Sensor names use Ukraine's official romanization; the old one is for migration."""
    assert place_name("Івано-Франківськ") == "Ivano-Frankivsk"
    assert place_name("Знам'янка") == "Znamianka"
    assert place_name("Київ") == "Kyiv"
    assert legacy_place_name("Івано-Франківськ") == "Ivano-Frankivs'k"
    assert legacy_place_name("Київ") == "Kyiv"


async def test_settlements_in_nova_poshta_spelling() -> None:
    """Nova Poshta's own Latin spelling wins over a transliteration."""
    details = parcel_details(
        parcel("1", KYIV, "5"), english=True, latin_names={KYIV[0]: "Kyiv City"}
    )

    assert details["to"] == "Kyiv City"


async def test_created_waybills(hass: HomeAssistant) -> None:
    """Only waybills not handed over are taken, in the shape of sent parcels."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client = MagicMock()
    coordinator._client.internet_document.get_document_list = AsyncMock(
        return_value={
            "data": [
                {
                    "IntDocNumber": "20",
                    "StateId": 1,
                    "StateName": "Створено",
                    "Description": "Ключі",
                    "RecipientDescription": "Друг",
                    "CityRecipientDescription": "Київ",
                    "DateTime": "2024-05-01 13:27:43",
                    "EstimatedDeliveryDate": "2024-05-03 12:00:00",
                    "CostOnSite": "90.00",
                },
                {"IntDocNumber": "21", "StateId": 4},
            ]
        }
    )

    created = await coordinator._get_created_data()

    assert [x["Number"] for x in created] == ["20"]
    details = parcel_details(created[0])
    assert details["status_code"] == "1"
    assert details["description"] == "Ключі"
    assert details["recipient"] == "Друг"
    assert details["to"] == "Київ"
    assert details["expected"] == "2024-05-03T12:00:00+03:00"
    assert details["delivery_cost"] == 90


async def test_delivery_to_pay_only_while_unpaid() -> None:
    """The delivery cost is due only while Nova Poshta says it needs payment."""
    unpaid = {
        **parcel("1", KYIV, "5", status="6"),
        "DocumentCost": 80,
        "ExpressWaybillPaymentStatus": "NeedPayment",
    }
    paid = {**unpaid, "ExpressWaybillPaymentStatus": "Paid"}
    seller_pays = {**unpaid, "ExpressWaybillPaymentStatus": "PaymentNotAvailable"}

    assert parcel_details(unpaid)["delivery_to_pay"] == 80
    assert parcel_details(paid)["delivery_to_pay"] is None
    assert parcel_details(seller_pays)["delivery_to_pay"] is None


async def test_created_waybills_failure_is_none(hass: HomeAssistant) -> None:
    """An account that can't list waybills still has its sent parcels."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client = MagicMock()
    coordinator._client.internet_document.get_document_list = AsyncMock(
        side_effect=APIRequestError("No access")
    )

    assert await coordinator._get_created_data() is None


async def test_redirect_order_describes_the_new_destination() -> None:
    """A pending order names the new parcel locker, branch or address."""
    order = {
        "OrderNumber": "104-1",
        "CityRecipient": "Харків",
        "RecipientAddress": 'Харків, Поштомат "Нова Пошта" №12345: вул. Сумська, 1',
        "EstimatedDeliveryDate": "05.12.2026",
    }
    assert redirect_of(order) == {
        "order": "104-1",
        "to": "Харків",
        "kind": "parcel locker",
        "warehouse": "12345",
        "expected": "2026-12-05T00:00:00+02:00",
    }
    assert redirect_of(order, english=True)["to"] == "Kharkiv"
    timed = redirect_of({**order, "EstimatedDeliveryDate": "05.12.2026 18:00:00"})
    assert timed["expected"] == "2026-12-05T18:00:00+02:00"
    branch = redirect_of(
        {**order, "RecipientAddress": "Харків, Відділення №7: вул. Сумська, 1"}
    )
    assert (branch["kind"], branch["warehouse"]) == ("branch", "7")
    home = redirect_of({**order, "RecipientAddress": "Харків, вул. Сумська, 1, кв. 2"})
    assert (home["kind"], home["warehouse"]) == ("address", None)
    for other in ("Вантажне відділення №1", "Пункт приймання-видачі №3"):
        place = redirect_of({**order, "RecipientAddress": f"Харків, {other}: вул. 1"})
        assert (place["kind"], place["warehouse"]) == ("branch", other[-1])


async def test_failed_list_fires_no_events_when_back(hass: HomeAssistant) -> None:
    """Parcels of a list that failed once don't fire again as new when it's back."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    events = async_capture_events(hass, EVENT_PARCEL_STATUS)
    sent = [
        parcel(str(x), ODESA, "7", status="9", document_type=None) for x in range(5)
    ]
    coordinator._tracked = ["20450000000004"]
    tracked = [parcel("20450000000004", KYIV, "5", status="5")]

    coordinator._fire_status_events({**response([]), "sent": sent, "tracked": tracked})
    coordinator._fire_status_events(
        {**response([]), "sent": [], "tracked": []}, {"sent", "tracked"}
    )
    coordinator._fire_status_events({**response([]), "sent": sent, "tracked": tracked})
    await hass.async_block_till_done()

    assert events == []


async def test_status_events_of_a_return_go_away_from_us(hass: HomeAssistant) -> None:
    """The return of a parcel we refused is in the incoming list, but fires as sent."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    events = async_capture_events(hass, EVENT_PARCEL_STATUS)
    refused = parcel("1", KYIV, "5", status="7")
    back = parcel(
        "2",
        ODESA,
        "7",
        status="5",
        document_type="Outgoing",
        owner_document_type="CargoReturn",
    )

    coordinator._fire_status_events({**response([refused]), "sent": []})
    refused.update(TrackingStatusCode="103", LinkedEWs=[{"Number": "2"}])
    coordinator._fire_status_events({**response([refused, back]), "sent": []})
    back["TrackingStatusCode"] = "7"
    coordinator._fire_status_events({**response([refused, back]), "sent": []})
    await hass.async_block_till_done()

    assert [
        (x.data["direction"], x.data["number"], x.data["status_code"]) for x in events
    ] == [("incoming", "1", "103"), ("sent", "2", "5"), ("sent", "2", "7")]


async def test_tracked_parcel_stays_out_of_warehouses(hass: HomeAssistant) -> None:
    """A parcel tracked for someone else's phone is in transit, not delivered to us."""
    coordinator = _coordinator(hass, [])
    coordinator.data["tracked"] = [parcel("20450000000004", ODESA, "9", status="5")]

    assert [x["Number"] for x in coordinator.incoming_in_transit] == ["20450000000004"]
    assert coordinator.warehouses == []
    assert coordinator.parcel_settlements == {}


async def test_timeline_fetched_again_only_on_change(hass: HomeAssistant) -> None:
    """A timeline is fetched again once its parcel moves, and kept if that fails."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    stops = [{"state": "now", "event": "Departure"}]
    coordinator._get_timeline = AsyncMock(return_value=stops)
    moving = parcel("1", KYIV, "5", status="5")

    assert await coordinator._cached_timeline(moving) == stops
    assert await coordinator._cached_timeline(moving) == stops
    assert coordinator._get_timeline.await_count == 1

    moving["TrackingStatusCode"] = "6"
    coordinator._get_timeline.return_value = []
    assert await coordinator._cached_timeline(moving) == stops
    assert coordinator._get_timeline.await_count == 2


async def test_redirects_lookup(hass: HomeAssistant, freezer) -> None:
    """Pending orders of the parcels asked about, from the last 30 Kyiv days."""
    freezer.move_to("2026-12-14T22:30:00+00:00")  # already the 15th in Kyiv
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client = MagicMock()
    order = {"OrderNumber": "104-1", "RecipientAddress": "Харків, вул. Сумська, 1"}
    coordinator._client.send = AsyncMock(
        return_value={
            "data": [
                {**order, "DocumentNumber": "4"},
                {**order, "DocumentNumber": "5", "ExpressWaybillNumber": "6"},
                {**order, "DocumentNumber": "7"},
            ]
        }
    )

    assert list(await coordinator._get_redirects(["4", "5"])) == ["4"]
    properties = coordinator._client.send.call_args.args[2]
    assert (properties["BeginDate"], properties["EndDate"]) == (
        "15.11.2026",
        "16.12.2026",
    )

    coordinator._client.send = AsyncMock(side_effect=APIRequestError("No access"))
    assert await coordinator._get_redirects(["4"]) == {}


async def test_request_keeps_refusals_apart(hass: HomeAssistant) -> None:
    """async_request passes Nova Poshta's refusals on; other failures are errors."""
    coordinator = NovaPoshtaCoordinator({API_KEY: "test-key"}, hass)
    coordinator._client.send = AsyncMock(
        side_effect=APIRequestError("Переадресація недоступна")
    )
    with pytest.raises(APIError, match="Переадресація недоступна"):
        await coordinator.async_request("AdditionalService", "save", {})
    coordinator._client.send = AsyncMock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(HomeAssistantError, match="down"):
        await coordinator.async_request("AdditionalService", "save", {})
