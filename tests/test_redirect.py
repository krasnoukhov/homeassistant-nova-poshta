"""Tests for the redirect_parcel action."""

from unittest.mock import patch

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized

from custom_components.nova_poshta.const import DOMAIN
from custom_components.nova_poshta.coordinator import APIError

from . import add_entry
from .test_services import COORDINATOR, FakeApi

NUMBER = "20450000000001"
REDIRECT = {"number": NUMBER, "to_city": "Крихівці", "to_branch": "49669"}
CHECKED = {
    "success": True,
    "info": {"Customer": "Recipient"},
    "data": [
        {
            "Number": NUMBER,
            "WarehouseRef": "branch-222",
            "CounterpartyRecipientRef": "recipient-ref",
            "RecipientName": "Shevchenko Taras",
            "PhoneRecipient": "380500000002",
        }
    ],
}


class FakeRequests:
    """Answer async_request per method: a response, or an APIError to raise."""

    def __init__(self, check=CHECKED, save=None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.answers = {
            "checkPossibilityForRedirecting": check,
            "save": save or {"success": True, "data": [{"Number": "102-0001"}]},
        }

    async def __call__(self, model: str, method: str, properties: dict) -> dict:
        assert model == "AdditionalService"
        self.calls.append((method, properties))
        answer = self.answers[method]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]


async def _redirect(
    hass: HomeAssistant, requests: FakeRequests, data: dict = REDIRECT, **kwargs
):
    with (
        patch(f"{COORDINATOR}.async_call", side_effect=FakeApi([]).__call__),
        patch(f"{COORDINATOR}.async_request", side_effect=requests.__call__),
    ):
        entry = add_entry(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return await hass.services.async_call(
            DOMAIN, "redirect_parcel", data, blocking=True, **kwargs
        )


async def test_orders_the_redirect_as_the_check_says(
    hass: HomeAssistant, mock_api
) -> None:
    """The check names the customer and recipient; the order goes to that branch."""
    requests = FakeRequests()
    response = await _redirect(hass, requests, return_response=True)

    assert response == {
        "number": NUMBER,
        "to": "Крихівці, Область, Відділення №49669",
        "order": "102-0001",
        "reason": None,
        "result": "ordered",
    }
    assert requests.calls == [
        ("checkPossibilityForRedirecting", {"Number": NUMBER}),
        (
            "save",
            {
                "OrderType": "orderRedirecting",
                "IntDocNumber": NUMBER,
                "Customer": "Recipient",
                "ServiceType": "WarehouseWarehouse",
                "RecipientWarehouse": "branch-49669",
                "Recipient": "recipient-ref",
                "RecipientContactName": "Shevchenko Taras",
                "RecipientPhone": "380500000002",
                "PayerType": "Recipient",
                "PaymentMethod": "Cash",
                "Note": "",
            },
        ),
    ]


async def test_number_as_people_write_it(hass: HomeAssistant, mock_api) -> None:
    requests = FakeRequests()
    await _redirect(
        hass,
        requests,
        {**REDIRECT, "number": "2045 0000 0000 01"},
        return_response=True,
    )

    assert requests.calls[0] == ("checkPossibilityForRedirecting", {"Number": NUMBER})


async def test_not_allowed_says_why(hass: HomeAssistant, mock_api) -> None:
    """Nova Poshta's refusal at the check is a result, and nothing is ordered."""
    requests = FakeRequests(check=APIError("API error: Переадресація недоступна"))
    response = await _redirect(hass, requests, return_response=True)

    assert response["result"] == "not_allowed"
    assert response["reason"] == "Переадресація недоступна"
    assert requests.methods() == ["checkPossibilityForRedirecting"]


async def test_nothing_checked_is_not_allowed(hass: HomeAssistant, mock_api) -> None:
    requests = FakeRequests(check={"success": True, "data": []})
    response = await _redirect(hass, requests, return_response=True)

    assert response["result"] == "not_allowed"
    assert requests.methods() == ["checkPossibilityForRedirecting"]


async def test_already_going_there(hass: HomeAssistant, mock_api) -> None:
    requests = FakeRequests()
    response = await _redirect(
        hass, requests, {**REDIRECT, "to_branch": "222"}, return_response=True
    )

    assert response["result"] == "already"
    assert requests.methods() == ["checkPossibilityForRedirecting"]


async def test_refused_order_says_why(hass: HomeAssistant, mock_api) -> None:
    requests = FakeRequests(save=APIError("API error: Too heavy for the locker"))
    response = await _redirect(hass, requests, return_response=True)

    assert response["result"] == "refused"
    assert response["reason"] == "Too heavy for the locker"
    assert response["order"] is None


async def test_without_response_a_refusal_is_an_error(
    hass: HomeAssistant, mock_api
) -> None:
    requests = FakeRequests(check=APIError("API error: Переадресація недоступна"))
    with pytest.raises(HomeAssistantError) as error:
        await _redirect(hass, requests)

    assert error.value.translation_key == "redirect_not_allowed"
    assert error.value.translation_placeholders == {
        "number": NUMBER,
        "reason": "Переадресація недоступна",
    }


async def test_without_response_an_order_is_quiet(
    hass: HomeAssistant, mock_api
) -> None:
    requests = FakeRequests()
    assert await _redirect(hass, requests) is None
    assert requests.methods() == ["checkPossibilityForRedirecting", "save"]


async def test_only_admins_may_redirect(
    hass: HomeAssistant, mock_api, hass_read_only_user
) -> None:
    requests = FakeRequests()
    with pytest.raises(Unauthorized):
        await _redirect(
            hass,
            requests,
            return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )

    assert requests.calls == []


async def test_failure_to_reach_nova_poshta_is_an_error(
    hass: HomeAssistant, mock_api
) -> None:
    """Only Nova Poshta's own refusals are results; a dead connection isn't one."""
    requests = FakeRequests(check=HomeAssistantError("Nova Poshta: ConnectError"))
    with pytest.raises(HomeAssistantError, match="ConnectError"):
        await _redirect(hass, requests, return_response=True)
