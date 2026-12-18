"""Tests for a rejected API key: the repair, recovery and reconfigure."""

from datetime import timedelta
from unittest.mock import patch

from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.nova_poshta.const import (
    API_KEY,
    DOMAIN,
    STORAGE_SAVE_DELAY,
    UPDATE_INTERVAL,
)
from custom_components.nova_poshta.coordinator import InvalidAuth

from . import add_entry
from .conftest import COORDINATOR

KYIV_SENSOR = "sensor.dmytro_delivered_parcels_in_kyiv_5"


def _issue(hass: HomeAssistant, entry: ConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"api_key_rejected_{entry.entry_id}"
    )


def _rejected():
    return patch(
        f"{COORDINATOR}.async_validate_input",
        side_effect=InvalidAuth("API key expired"),
    )


async def _later(hass: HomeAssistant, seconds: int) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    # A setup retry runs in the background
    await hass.async_block_till_done(wait_background_tasks=True)


async def _rejected_at_start(hass: HomeAssistant) -> ConfigEntry:
    entry = add_entry(hass)
    with _rejected():
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def _reconfigure(hass: HomeAssistant, entry: ConfigEntry, key: str) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {API_KEY: key}
    )
    await hass.async_block_till_done()
    return result


async def test_rejected_key_files_a_repair_and_retries(
    hass: HomeAssistant, mock_api
) -> None:
    entry = await _rejected_at_start(hass)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = _issue(hass, entry)
    assert issue.translation_key == "api_key_rejected"
    assert issue.translation_placeholders["name"] == "Dmytro"
    # Extending the key needs no form
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_extended_key_is_picked_up(hass: HomeAssistant, mock_api) -> None:
    entry = await _rejected_at_start(hass)

    await _later(hass, UPDATE_INTERVAL)

    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass, entry) is None
    assert hass.states.get(KYIV_SENSOR).state == "1"


async def test_rejected_at_restart_keeps_the_last_parcels(
    hass: HomeAssistant, mock_api
) -> None:
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _later(hass, STORAGE_SAVE_DELAY + 1)

    with _rejected():
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass, entry) is not None
    assert hass.states.get(KYIV_SENSOR).state == "1"

    await _later(hass, UPDATE_INTERVAL)
    assert _issue(hass, entry) is None


async def test_key_rejected_while_running(hass: HomeAssistant, mock_api) -> None:
    """The repair shows while the last parcels stay; a good poll clears it."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][entry.entry_id]
    answers = mock_api.get_data.side_effect

    mock_api.get_data.side_effect = InvalidAuth("API key expired")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert _issue(hass, entry) is not None
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(KYIV_SENSOR).state == "1"

    mock_api.get_data.side_effect = answers
    await coordinator.async_refresh()
    assert _issue(hass, entry) is None


async def test_reconfigure_replaces_the_key(hass: HomeAssistant, mock_api) -> None:
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await _reconfigure(hass, entry, "new-key")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[API_KEY] == "new-key"
    assert entry.unique_id == "new-key"
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_clears_the_repair(hass: HomeAssistant, mock_api) -> None:
    entry = await _rejected_at_start(hass)

    result = await _reconfigure(hass, entry, "new-key")

    assert result["reason"] == "reconfigure_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass, entry) is None
    assert hass.states.get(KYIV_SENSOR).state == "1"


async def test_reconfigure_with_a_rejected_key_asks_again(
    hass: HomeAssistant, mock_api
) -> None:
    entry = add_entry(hass)

    with _rejected():
        result = await _reconfigure(hass, entry, "bad-key")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[API_KEY] == "test-key"


async def test_reconfigure_refuses_another_entrys_key(
    hass: HomeAssistant, mock_api
) -> None:
    MockConfigEntry(
        domain=DOMAIN, title="Yana", unique_id="yana-key", data={API_KEY: "yana-key"}
    ).add_to_hass(hass)
    entry = add_entry(hass)

    result = await _reconfigure(hass, entry, "yana-key")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[API_KEY] == "test-key"


async def test_reconfigure_with_the_same_key(hass: HomeAssistant, mock_api) -> None:
    """The entry's own key isn't 'already configured'."""
    entry = add_entry(hass)

    result = await _reconfigure(hass, entry, "test-key")

    assert result["reason"] == "reconfigure_successful"


async def test_removed_entry_drops_the_repair(hass: HomeAssistant, mock_api) -> None:
    entry = await _rejected_at_start(hass)
    assert _issue(hass, entry) is not None

    await hass.config_entries.async_remove(entry.entry_id)
    assert _issue(hass, entry) is None
