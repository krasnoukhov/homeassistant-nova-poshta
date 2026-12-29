"""Tests for the send_parcel and cancel_waybill actions."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized

from custom_components.nova_poshta.const import CONF_NON_ADMINS_SEND, DOMAIN, PACKAGING
from custom_components.nova_poshta.coordinator import (
    APIError,
    _remember_sent,
    async_sent_numbers,
    sent_store,
    tracked_parcel,
)

from . import KYIV, add_entry, parcel

COORDINATOR = "custom_components.nova_poshta.coordinator.NovaPoshtaCoordinator"

SEND = {
    "from_city": "Харків",
    "from_branch": "17",
    "to_city": "Київ",
    "to_branch": "222",
    "recipient_name": "Shevchenko Taras",
    "recipient_phone": "+38 050 000 0002",
    "weight": 0.5,
    "declared_value": 200,
    "description": "Books",
}


class FakeApi:
    """Answer each (model, method) like Nova Poshta, and remember every call."""

    def __init__(self, recipient_contacts: list[dict]) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.cities: dict[str, list[dict]] = {}
        self.answers = {
            ("Counterparty", "getCounterparties"): lambda p: [
                {"Ref": p["CounterpartyProperty"].lower()}
            ],
            ("Counterparty", "getCounterpartyContactPersons"): lambda p: (
                [{"Ref": "sender-contact", "Phones": "380500000001"}]
                if p["Ref"] == "sender"
                else recipient_contacts
            ),
            ("ContactPerson", "save"): lambda p: [{"Ref": "new-contact"}],
            ("Address", "getCities"): lambda p: self.cities.get(
                p["FindByString"],
                [
                    {
                        "Ref": f"city-{p['FindByString']}",
                        "Description": p["FindByString"],
                        "AreaDescription": "Область",
                    }
                ],
            )[: int(p["Limit"])],
            ("Address", "getWarehouses"): lambda p: [
                {
                    "Ref": f"branch-{p['WarehouseId']}",
                    "Description": f"Відділення №{p['WarehouseId']}",
                }
            ],
            ("InternetDocument", "save"): lambda p: [
                {
                    "Ref": "waybill",
                    "IntDocNumber": "20450000000003",
                    "CostOnSite": 70,
                    "EstimatedDeliveryDate": "06.12.2026",
                }
            ],
            ("InternetDocument", "getDocumentList"): lambda p: [
                {"Ref": "waybill", "IntDocNumber": "20450000000003"}
            ],
            ("InternetDocument", "delete"): lambda p: [{"Ref": "waybill"}],
            ("Common", "getPackList"): lambda p: [
                {"Ref": "other-pack", "Description": "Something else"},
                {
                    "Ref": "flat-box",
                    "Description": PACKAGING["box_0_5_flat"],
                    "Length": "240.0",
                    "Width": "170.0",
                    "Height": "49.0",
                },
            ],
        }

    async def __call__(self, model: str, method: str, properties: dict) -> list:
        self.calls.append((model, method, properties))
        return self.answers[(model, method)](properties)

    def sent(self, model: str, method: str) -> list[dict]:
        return [p for m, n, p in self.calls if (m, n) == (model, method)]


NON_ADMINS_SEND = "binary_sensor.dmytro_non_admins_can_send"
SAVED_TARAS = {
    "Ref": "known",
    "Phones": "380500000002",
    "LastName": "Shevchenko",
    "FirstName": "Taras",
}


async def _setup(hass: HomeAssistant, api: FakeApi, **options: bool) -> None:
    add_entry(hass, **options)
    await hass.config_entries.async_setup(
        next(iter(hass.config_entries.async_entries(DOMAIN))).entry_id
    )
    await hass.async_block_till_done()


async def test_send_saves_a_new_contact_then_the_waybill(
    hass: HomeAssistant, mock_api
) -> None:
    """A new recipient becomes a contact; the waybill uses branch refs."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        response = await hass.services.async_call(
            DOMAIN, "send_parcel", SEND, blocking=True, return_response=True
        )

    assert response == {
        "number": "20450000000003",
        "cost": 70,
        "expected": "06.12.2026",
        "recipient": "Shevchenko Taras",
        "new_contact": True,
        "from": "Харків, Область, Відділення №17",
        "to": "Київ, Область, Відділення №222",
    }
    assert api.sent("ContactPerson", "save") == [
        {
            "CounterpartyRef": "recipient",
            "LastName": "Shevchenko",
            "FirstName": "Taras",
            "Phone": "380500000002",
        }
    ]
    waybill = api.sent("InternetDocument", "save")[0]
    assert {
        k: waybill[k]
        for k in (
            "CitySender",
            "SenderAddress",
            "CityRecipient",
            "RecipientAddress",
            "ContactRecipient",
            "RecipientsPhone",
            "SendersPhone",
            "Weight",
            "Cost",
        )
    } == {
        "CitySender": "city-Харків",
        "SenderAddress": "branch-17",
        "CityRecipient": "city-Київ",
        "RecipientAddress": "branch-222",
        "ContactRecipient": "new-contact",
        "RecipientsPhone": "380500000002",
        "SendersPhone": "380500000001",
        "Weight": "0.5",
        "Cost": "200",
    }


async def test_send_reuses_a_saved_contact(hass: HomeAssistant, mock_api) -> None:
    """A recipient already saved with that phone and name is not saved again."""
    api = FakeApi(recipient_contacts=[SAVED_TARAS])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        response = await hass.services.async_call(
            DOMAIN, "send_parcel", SEND, blocking=True, return_response=True
        )

    assert response["new_contact"] is False
    assert api.sent("ContactPerson", "save") == []
    assert api.sent("InternetDocument", "save")[0]["ContactRecipient"] == "known"


async def test_cancel_deletes_by_number(hass: HomeAssistant, mock_api) -> None:
    """The number is looked up among the account's waybills, then deleted."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        await hass.services.async_call(
            DOMAIN, "cancel_waybill", {"number": "20450000000003"}, blocking=True
        )
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN, "cancel_waybill", {"number": "20450000000009"}, blocking=True
            )

    assert api.sent("InternetDocument", "delete") == [{"DocumentRefs": "waybill"}]


async def test_only_admins_may_send(
    hass: HomeAssistant, mock_api, hass_read_only_user
) -> None:
    """Creating waybills is refused to a non-admin user."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                "send_parcel",
                SEND,
                blocking=True,
                return_response=True,
                context=Context(user_id=hass_read_only_user.id),
            )

    assert api.calls == []


async def test_entry_can_let_non_admins_send(
    hass: HomeAssistant, mock_api, hass_read_only_user
) -> None:
    """With the option on, a non-admin user may send and cancel."""
    api = FakeApi(recipient_contacts=[])
    context = Context(user_id=hass_read_only_user.id)
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api, non_admins_send=True)
        assert hass.states.get(NON_ADMINS_SEND).state == "on"
        response = await hass.services.async_call(
            DOMAIN,
            "send_parcel",
            SEND,
            blocking=True,
            return_response=True,
            context=context,
        )
        await hass.services.async_call(
            DOMAIN,
            "cancel_waybill",
            {"number": response["number"]},
            blocking=True,
            context=context,
        )

    assert api.sent("InternetDocument", "delete") == [{"DocumentRefs": "waybill"}]


async def test_option_change_updates_the_sensor(hass: HomeAssistant, mock_api) -> None:
    """Ticking the option shows at once on its sensor, for a dashboard to follow."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        assert hass.states.get(NON_ADMINS_SEND).state == "off"
        entry = next(iter(hass.config_entries.async_entries(DOMAIN)))
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_NON_ADMINS_SEND: True}
        )
        await hass.async_block_till_done()

    assert hass.states.get(NON_ADMINS_SEND).state == "on"


async def test_only_admins_may_cancel(
    hass: HomeAssistant, mock_api, hass_read_only_user
) -> None:
    """Without the option, cancelling is refused to a non-admin user too."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                "cancel_waybill",
                {"number": "20450000000003"},
                blocking=True,
                context=Context(user_id=hass_read_only_user.id),
            )

    assert api.calls == []


async def test_packaging_describes_one_seat_in_that_box(
    hass: HomeAssistant, mock_api
) -> None:
    """The box's own size, in centimetres, is the seat's size."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        await hass.services.async_call(
            DOMAIN,
            "send_parcel",
            {**SEND, "packaging": "box_0_5_flat"},
            blocking=True,
            return_response=True,
        )
        await hass.services.async_call(
            DOMAIN, "send_parcel", SEND, blocking=True, return_response=True
        )

    packed, unpacked = api.sent("InternetDocument", "save")
    assert packed["OptionsSeat"] == [
        {
            "weight": "0.5",
            "volumetricLength": "24",
            "volumetricWidth": "17",
            "volumetricHeight": "4.9",
            "volumetricVolume": "0.0020",
            "packRef": "flat-box",
        }
    ]
    assert "OptionsSeat" not in unpacked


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
        await _setup(hass, FakeApi(recipient_contacts=[]))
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
        await _setup(hass, FakeApi(recipient_contacts=[]))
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
        await _setup(hass, FakeApi(recipient_contacts=[]))
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(
                DOMAIN,
                "track_parcel",
                {"number": "20450000000009"},
                blocking=True,
                return_response=True,
            )

    assert error.value.translation_key == "cannot_track"


async def test_send_saves_a_contact_when_the_name_differs(
    hass: HomeAssistant, mock_api
) -> None:
    """Another name on a saved phone gets its own contact, not the saved name."""
    api = FakeApi(recipient_contacts=[SAVED_TARAS])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        response = await hass.services.async_call(
            DOMAIN,
            "send_parcel",
            {**SEND, "recipient_name": "Shevchenko  Oksana"},
            blocking=True,
            return_response=True,
        )

    assert response["new_contact"] is True
    assert response["recipient"] == "Shevchenko Oksana"
    assert api.sent("ContactPerson", "save")[0]["FirstName"] == "Oksana"


async def test_phone_is_normalised_and_checked(hass: HomeAssistant, mock_api) -> None:
    """0XXXXXXXXX becomes 380XXXXXXXXX; a partial number is refused unsent."""
    api = FakeApi(recipient_contacts=[SAVED_TARAS])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        response = await hass.services.async_call(
            DOMAIN,
            "send_parcel",
            {**SEND, "recipient_phone": "050 000 00 02"},
            blocking=True,
            return_response=True,
        )
        assert response["new_contact"] is False
        api.calls.clear()
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                "send_parcel",
                {**SEND, "recipient_phone": "0500000"},
                blocking=True,
                return_response=True,
            )

    assert api.calls == []


async def test_payer_maps_to_the_api_value(hass: HomeAssistant, mock_api) -> None:
    """The lowercase option keys become the API's Sender and Recipient."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        for payer in ("recipient", "sender"):
            await hass.services.async_call(
                DOMAIN,
                "send_parcel",
                {**SEND, "payer": payer},
                blocking=True,
                return_response=True,
            )

    assert [x["PayerType"] for x in api.sent("InternetDocument", "save")] == [
        "Recipient",
        "Sender",
    ]


async def test_dates_are_kyiv_dates(hass: HomeAssistant, mock_api, freezer) -> None:
    """Just after Kyiv midnight it's already the next day there, wherever HA is."""
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to("2026-12-11 22:30:00+00:00")
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        await hass.services.async_call(
            DOMAIN, "send_parcel", SEND, blocking=True, return_response=True
        )
        await hass.services.async_call(
            DOMAIN, "cancel_waybill", {"number": "20450000000003"}, blocking=True
        )

    assert api.sent("InternetDocument", "save")[0]["DateTime"] == "12.12.2026"
    assert api.sent("InternetDocument", "getDocumentList")[-1]["DateTimeTo"] == (
        "13.12.2026"
    )


async def test_cities_sharing_a_name_need_the_region(
    hass: HomeAssistant, mock_api
) -> None:
    """Two places with one name: the error lists their regions, a region picks one."""
    api = FakeApi(recipient_contacts=[])
    api.cities["Іванівка"] = [
        {
            "Ref": "ivanivka-kh",
            "Description": "Іванівка",
            "AreaDescription": "Харківська",
        },
        {"Ref": "ivanivka-od", "Description": "Іванівка", "AreaDescription": "Одеська"},
    ]
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        with pytest.raises(
            HomeAssistantError, match="Іванівка, Харківська; Іванівка, Одеська"
        ):
            await hass.services.async_call(
                DOMAIN,
                "send_parcel",
                {**SEND, "to_city": "Іванівка"},
                blocking=True,
                return_response=True,
            )
        response = await hass.services.async_call(
            DOMAIN,
            "send_parcel",
            {**SEND, "to_city": "Іванівка, одеська"},
            blocking=True,
            return_response=True,
        )

    assert api.sent("InternetDocument", "save")[0]["CityRecipient"] == "ivanivka-od"
    assert response["to"] == "Іванівка, Одеська, Відділення №222"


async def test_non_admins_cancel_only_what_was_sent_here(
    hass: HomeAssistant, mock_api, hass_read_only_user
) -> None:
    """A waybill made in the app stays out of a non-admin's reach."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api, non_admins_send=True)
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                "cancel_waybill",
                {"number": "20450000000003"},
                blocking=True,
                context=Context(user_id=hass_read_only_user.id),
            )

    assert api.sent("InternetDocument", "delete") == []


async def test_region_finds_a_place_past_the_first_twenty(
    hass: HomeAssistant, mock_api
) -> None:
    """The region is matched after the search, so the search must reach far enough."""
    api = FakeApi(recipient_contacts=[])
    api.cities["Іванівка"] = [
        {"Ref": f"ivanivka-{n}", "Description": "Іванівка", "AreaDescription": "Інша"}
        for n in range(30)
    ] + [
        {"Ref": "ivanivka-od", "Description": "Іванівка", "AreaDescription": "Одеська"}
    ]
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        await hass.services.async_call(
            DOMAIN,
            "send_parcel",
            {**SEND, "to_city": "Іванівка, Одеська"},
            blocking=True,
            return_response=True,
        )

    assert api.sent("InternetDocument", "save")[0]["CityRecipient"] == "ivanivka-od"


async def test_response_names_the_contact_as_nova_poshta_saved_it(
    hass: HomeAssistant, mock_api
) -> None:
    """The recipient in the response is the name on the waybill, not the input."""
    api = FakeApi(recipient_contacts=[])
    api.answers[("ContactPerson", "save")] = lambda p: [
        {"Ref": "new-contact", "LastName": "Schewtschenko", "FirstName": "Taras"}
    ]
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
        response = await hass.services.async_call(
            DOMAIN, "send_parcel", SEND, blocking=True, return_response=True
        )

    assert response["recipient"] == "Schewtschenko Taras"


async def test_sends_at_once_keep_both_numbers(hass: HomeAssistant, mock_api) -> None:
    """Two sends remembered together both stay cancellable."""
    api = FakeApi(recipient_contacts=[])
    with patch(f"{COORDINATOR}.async_call", side_effect=api.__call__):
        await _setup(hass, api)
    entry = next(iter(hass.config_entries.async_entries(DOMAIN)))
    coordinator = hass.data[DOMAIN][entry.entry_id]

    async def slow_load(self):
        await asyncio.sleep(0)  # a disk read lets the other send run meanwhile

    with patch("custom_components.nova_poshta.coordinator.Store.async_load", slow_load):
        await asyncio.gather(
            _remember_sent(coordinator, "20450000000001"),
            _remember_sent(coordinator, "20450000000002"),
        )
    await hass.async_block_till_done()

    assert sorted(await async_sent_numbers(coordinator)) == [
        "20450000000001",
        "20450000000002",
    ]
    assert sorted(await sent_store(hass, entry.entry_id).async_load()) == [
        "20450000000001",
        "20450000000002",
    ]
