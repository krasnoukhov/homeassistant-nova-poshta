"""Tests for the Nova Poshta sensors."""

from datetime import timedelta
from unittest.mock import patch

from pytest_homeassistant.common import (
    async_capture_events,
    async_fire_time_changed,
)

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.nova_poshta.const import (
    DOMAIN,
    EVENT_PARCEL_STATUS,
    PARCELS_SAVE_INTERVAL,
    STORAGE_SAVE_DELAY,
)

from . import IVANO_FRANKIVSK, KYIV, ODESA, add_entry, parcel
from .conftest import COORDINATOR


def _registered(hass: HomeAssistant, entry, key: str) -> er.RegistryEntry:
    """Register a sensor the way an earlier run would have."""
    return er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}-{key}", config_entry=entry
    )


async def test_sensors_per_warehouse(hass: HomeAssistant, mock_api) -> None:
    """Each warehouse counts only its own parcels."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    kyiv = hass.states.get("sensor.dmytro_delivered_parcels_in_kyiv_5")
    assert kyiv.state == "1"
    assert kyiv.attributes["parcels"] == ["Книги - Магазин"]
    assert hass.states.get("sensor.dmytro_delivered_parcels_in_odesa_5").state == "2"


async def test_untracked_sensors_removed(hass: HomeAssistant, mock_api) -> None:
    """Sensors outside the tracked settlements go, even ones with no parcels left."""
    entry = add_entry(hass, {KYIV[0]: KYIV[1]})
    old_kyiv = _registered(hass, entry, "delivered_parcels_kyiv_9")
    old_odesa = _registered(hass, entry, "delivered_parcels_odesa_9")
    # A different settlement whose name starts with a tracked one's
    old_kyiv_other = _registered(hass, entry, "delivered_parcels_kyiv_oblast_9")

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    assert registry.async_get(old_kyiv.entity_id) is not None
    assert registry.async_get(old_odesa.entity_id) is None
    assert registry.async_get(old_kyiv_other.entity_id) is None
    assert hass.states.get("sensor.dmytro_delivered_parcels_in_kyiv_5").state == "1"
    assert registry.async_get("sensor.dmytro_delivered_parcels_in_odesa_5") is None


async def test_all_settlements_keep_old_sensors(hass: HomeAssistant, mock_api) -> None:
    """With no settlements picked nothing is removed."""
    entry = add_entry(hass)
    old_odesa = _registered(hass, entry, "delivered_parcels_odesa_9")

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get(old_odesa.entity_id) is not None


async def test_old_spelling_moves_to_kmu(hass: HomeAssistant, mock_api) -> None:
    """A sensor named before 1.10.0 gets the KMU unique id and keeps its entity id."""
    mock_api.parcels.append(parcel("4", IVANO_FRANKIVSK, "26"))
    entry = add_entry(hass)
    old = _registered(hass, entry, "delivered_parcels_ivano__frankivs'k_26")

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    moved = registry.async_get(old.entity_id)
    assert moved.unique_id == f"{entry.entry_id}-delivered_parcels_ivano__frankivsk_26"
    state = hass.states.get(old.entity_id)
    assert state.state == "1"
    assert state.attributes["friendly_name"].endswith("Ivano-Frankivsk@26")
    assert (
        registry.async_get("sensor.dmytro_delivered_parcels_in_ivano_frankivsk_26")
        is None
    )


async def test_old_spelling_in_tracked_settlement_stays(
    hass: HomeAssistant, mock_api
) -> None:
    """The settlement clean-up keeps an old-spelling sensor with no parcels: it moves."""
    entry = add_entry(hass, {IVANO_FRANKIVSK[0]: IVANO_FRANKIVSK[1]})
    old = _registered(hass, entry, "delivered_parcels_ivano__frankivs'k_9")

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    moved = er.async_get(hass).async_get(old.entity_id)
    assert moved.unique_id == f"{entry.entry_id}-delivered_parcels_ivano__frankivsk_9"


async def test_old_spelling_moves_when_a_parcel_arrives(
    hass: HomeAssistant, mock_api
) -> None:
    """A settlement first seen after setup moves its old sensor before adding one."""
    entry = add_entry(hass)
    old = _registered(hass, entry, "delivered_parcels_l'viv_3")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    mock_api.parcels.append(parcel("4", ("lviv-ref", "Львів"), "3"))
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get(old.entity_id).unique_id == (
        f"{entry.entry_id}-delivered_parcels_lviv_3"
    )
    assert hass.states.get(old.entity_id).state == "1"


async def test_incoming_in_transit(hass: HomeAssistant, mock_api) -> None:
    """Parcels on the way are counted before they reach a warehouse."""
    mock_api.parcels += [
        parcel("4", KYIV, "5", status="5", expected="2024-05-02 18:00:00"),
        parcel("5", ODESA, "5", status="6", expected="2024-05-01 20:00:00"),
        parcel("6", KYIV, "5", status="9"),
    ]
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    in_transit = hass.states.get("sensor.dmytro_incoming_parcels_in_transit")
    assert in_transit.state == "2"
    assert in_transit.attributes["parcels"] == ["Книги - Магазин"] * 2
    assert in_transit.attributes["next_expected"] == "2024-05-01T20:00:00+03:00"
    assert [x["number"] for x in in_transit.attributes["details"]] == ["4", "5"]
    assert (
        in_transit.attributes["details"][0]["expected"] == "2024-05-02T18:00:00+03:00"
    )
    # The warehouse sensors still count only what has arrived
    assert hass.states.get("sensor.dmytro_delivered_parcels_in_kyiv_5").state == "1"


async def test_incoming_in_transit_follows_settlements(
    hass: HomeAssistant, mock_api
) -> None:
    """Parcels heading elsewhere aren't counted, and the sensor survives the cleanup."""
    mock_api.parcels += [
        parcel("4", KYIV, "5", status="5"),
        parcel("5", ODESA, "5", status="6"),
    ]
    entry = add_entry(hass, {KYIV[0]: KYIV[1]})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.dmytro_incoming_parcels_in_transit").state == "1"


async def test_incoming_elsewhere(hass: HomeAssistant, mock_api) -> None:
    """Parcels to untracked settlements count, on the way or waiting, till redirected."""
    mock_api.parcels += [
        parcel("4", ODESA, "5", status="5", expected="2024-05-02 18:00:00"),
        parcel("5", ODESA, "5", status="9"),
        parcel("6", KYIV, "5", status="5"),
        # Redirect ordered, no new waybill yet
        parcel("7", ODESA, "5", status="104"),
        # Redirected home: the new waybill supersedes the old one
        parcel("8", ODESA, "5", status="5", linked=("9",)),
        parcel(
            "9",
            KYIV,
            "5",
            status="5",
            document_type="Outgoing",
            owner_document_type="Redirecting",
        ),
    ]
    entry = add_entry(hass, {KYIV[0]: KYIV[1]})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    elsewhere = hass.states.get("sensor.dmytro_incoming_parcels_elsewhere")
    assert elsewhere.state == "3"
    assert [x["number"] for x in elsewhere.attributes["details"]] == ["2", "3", "4"]
    assert elsewhere.attributes["details"][2]["to"] == "Одеса"
    assert elsewhere.attributes["next_expected"] == "2024-05-02T18:00:00+03:00"
    assert elsewhere.attributes["icon"] == "mdi:map-marker-alert"
    assert (
        er.async_get(hass).async_get(elsewhere.entity_id).unique_id
        == f"{entry.entry_id}-incoming_parcels_elsewhere"
    )
    in_transit = hass.states.get("sensor.dmytro_incoming_parcels_in_transit")
    assert [x["number"] for x in in_transit.attributes["details"]] == ["6", "9"]


async def test_no_elsewhere_without_settlements(hass: HomeAssistant, mock_api) -> None:
    """Tracking every settlement leaves nowhere else; an old sensor goes."""
    entry = add_entry(hass)
    old = _registered(hass, entry, "incoming_parcels_elsewhere")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get(old.entity_id) is None
    assert hass.states.get(old.entity_id) is None
    assert hass.states.get("sensor.dmytro_incoming_parcels_in_transit") is not None


async def test_sent_not_received(hass: HomeAssistant, mock_api) -> None:
    """Sent parcels count until the recipient picks them up."""
    mock_api.sent = [
        parcel("10", ODESA, "5", status="5", document_type=None),
        parcel("11", ODESA, "5", status="7", document_type=None),
        parcel("12", ODESA, "5", status="9", document_type=None),
    ]
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    sent = hass.states.get("sensor.dmytro_sent_parcels_not_received")
    assert sent.state == "2"
    assert sent.attributes["parcels"] == ["Книги - Друг"] * 2
    assert [x["number"] for x in sent.attributes["details"]] == ["10", "11"]
    # Somebody else's warehouse gets no sensor
    assert hass.states.get("sensor.dmytro_incoming_parcels_in_transit").state == "0"


async def test_no_sent_parcels(hass: HomeAssistant, mock_api) -> None:
    """With nothing sent the sensor reads zero."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.dmytro_sent_parcels_not_received").state == "0"
    assert hass.states.get("sensor.dmytro_parcels_to_send").state == "0"


async def test_timeline_in_details(hass: HomeAssistant, mock_api) -> None:
    """A parcel on its way carries its stops; one without them an empty list."""
    stops = [
        {"state": "now", "event": "Departure", "description": "Виїхала", "time": None}
    ]
    mock_api.parcels += [
        parcel("4", KYIV, "5", status="5"),
        parcel("5", KYIV, "5", status="6"),
    ]
    mock_api.timelines = {"4": stops}
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    details = hass.states.get("sensor.dmytro_incoming_parcels_in_transit").attributes[
        "details"
    ]
    assert [x["timeline"] for x in details] == [stops, []]


async def test_pending_redirect_in_details(hass: HomeAssistant, mock_api) -> None:
    """Only a parcel whose address changed is looked up and gets its redirect."""
    redirect = {"order": "104-1", "kind": "parcel locker", "warehouse": "12345"}
    mock_api.parcels += [
        parcel("4", KYIV, "5", status="104"),
        parcel("5", KYIV, "5", status="6"),
    ]
    mock_api.redirects = {"4": redirect, "5": {"order": "never asked for"}}
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    details = hass.states.get("sensor.dmytro_incoming_parcels_in_transit").attributes[
        "details"
    ]
    assert [x["redirect"] for x in details] == [redirect, None]


async def test_previous_waybill_in_details(hass: HomeAssistant, mock_api) -> None:
    """A twice redirected parcel names the waybill it continues and where it began."""
    first = {
        **parcel("6", KYIV, "5", status="104", linked=("7",)),
        "CitySenderDescription": "Одеса",
        "DateTime": "2026-12-02 10:56:11",
    }
    # Redirected again while still on its way, before reaching any branch
    second = parcel("7", KYIV, "5", status="104", linked=("8",))
    third = parcel("8", KYIV, "9", status="5", owner_document_type="Redirecting")
    mock_api.parcels += [first, second, third]
    entry = add_entry(hass, english=True)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    details = hass.states.get("sensor.dmytro_incoming_parcels_in_transit").attributes[
        "details"
    ]
    assert {x["number"]: x["previous_waybill"] for x in details}["8"] == {
        "number": "7",
        "reason": "Redirecting",
        "first_number": "6",
        "sender": "Магазин",
        "from": "Odesa",
        "created": "2026-12-02T10:56:11+02:00",
    }


async def test_latin_names_are_looked_up_once(hass: HomeAssistant, mock_api) -> None:
    """A parcel on its way gets Nova Poshta's spelling of where it goes."""
    mock_api.parcels += [parcel("4", KYIV, "5", status="5")]
    mock_api.latin_names = {KYIV[0]: "Kyiv City"}
    entry = add_entry(hass, english=True)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    details = hass.states.get("sensor.dmytro_incoming_parcels_in_transit").attributes[
        "details"
    ]
    assert details[0]["to"] == "Kyiv City"


async def test_status_change_during_restart_fires_event(
    hass: HomeAssistant, mock_api, hass_storage
) -> None:
    """A parcel that arrived while Home Assistant was down is still announced."""
    mock_api.parcels = [parcel("4", KYIV, "5", status="7")]
    entry = add_entry(hass)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.statuses"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.statuses",
        "data": {"incoming:4": "6"},
    }
    events = async_capture_events(hass, EVENT_PARCEL_STATUS)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert [(x.data["number"], x.data["previous_status_code"]) for x in events] == [
        ("4", "6")
    ]


async def test_first_setup_fires_no_events_and_stores_statuses(
    hass: HomeAssistant, mock_api, hass_storage
) -> None:
    """With nothing stored there's nothing to compare with; the statuses are kept."""
    entry = add_entry(hass)
    events = async_capture_events(hass, EVENT_PARCEL_STATUS)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=STORAGE_SAVE_DELAY + 1)
    )
    await hass.async_block_till_done()

    assert events == []
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}.statuses"]["data"] == {
        "incoming:1": "7",
        "incoming:2": "7",
        "incoming:3": "7",
    }


async def test_removed_entry_forgets_statuses(
    hass: HomeAssistant, mock_api, hass_storage
) -> None:
    """Removing the entry removes what was stored for it."""
    entry = add_entry(hass)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.statuses"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.statuses",
        "data": {"incoming:1": "7"},
    }
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert f"{DOMAIN}.{entry.entry_id}.statuses" not in hass_storage


async def test_created_waybill_is_a_sent_parcel(hass: HomeAssistant, mock_api) -> None:
    """A parcel shows up before it's handed over, and once when it's in both lists."""
    mock_api.sent = [parcel("10", KYIV, "5", status="4", document_type=None)]
    mock_api.created = [
        parcel("10", KYIV, "5", status="1", document_type=None),
        parcel("11", ODESA, "5", status="1", document_type=None),
    ]
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    sent = hass.states.get("sensor.dmytro_sent_parcels_not_received")
    assert [(x["number"], x["status_code"]) for x in sent.attributes["details"]] == [
        ("10", "4"),
        ("11", "1"),
    ]
    # Only the one not handed over is still to send
    to_send = hass.states.get("sensor.dmytro_parcels_to_send")
    assert to_send.state == "1"
    assert to_send.attributes["parcels"] == ["Книги - Друг"]
    assert [x["number"] for x in to_send.attributes["details"]] == ["11"]


async def test_failed_update_keeps_last_known_parcels(
    hass: HomeAssistant, mock_api
) -> None:
    """An outage at Nova Poshta doesn't blank the sensors."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    answered = hass.states.get("sensor.dmytro_last_update").state
    assert answered not in ("unknown", "unavailable")
    mock_api.get_data.side_effect = UpdateFailed("Server disconnected")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()

    assert hass.states.get("sensor.dmytro_delivered_parcels_in_odesa_5").state == "2"
    # ...and the time of the last answer doesn't move
    assert hass.states.get("sensor.dmytro_last_update").state == answered


async def test_restart_during_outage_restores_parcels(
    hass: HomeAssistant, mock_api, hass_storage, caplog
) -> None:
    """A restart while Nova Poshta is down shows what the last answer had."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=STORAGE_SAVE_DELAY + 1)
    )
    await hass.async_block_till_done()
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}.parcels"]["data"]
    assert len(stored["data"]["data"][0]["result"]) == 3

    mock_api.get_data.side_effect = UpdateFailed("Server disconnected")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.dmytro_delivered_parcels_in_odesa_5").state == "2"
    # The sensor shows the stored time, to the second
    last_update = hass.states.get("sensor.dmytro_last_update").state
    assert last_update[:19] == stored["answered"][:19]
    # ...and the log says so, as the first refresh doesn't log its failure
    assert (
        "Nova Poshta fails (Server disconnected), showing the parcels as "
        f"of {dt_util.parse_datetime(stored['answered'])}"
    ) in caplog.text


async def test_restart_while_unreachable_restores_parcels(
    hass: HomeAssistant, mock_api
) -> None:
    """A connection error before the first refresh restores the parcels too."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=STORAGE_SAVE_DELAY + 1)
    )
    await hass.async_block_till_done()

    with patch(
        f"{COORDINATOR}.async_validate_input", side_effect=ConnectionError("Timeout")
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.dmytro_delivered_parcels_in_odesa_5").state == "2"


async def test_unchanged_parcels_are_saved_hourly(
    hass: HomeAssistant, mock_api, hass_storage, freezer
) -> None:
    """The same parcels aren't written on every update, only once an hour."""
    entry = add_entry(hass)
    key = f"{DOMAIN}.{entry.entry_id}.parcels"
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=STORAGE_SAVE_DELAY + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    first = hass_storage[key]["data"]["answered"]

    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=STORAGE_SAVE_DELAY + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["answered"] == first

    freezer.tick(timedelta(seconds=PARCELS_SAVE_INTERVAL))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=STORAGE_SAVE_DELAY + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["answered"] != first


async def test_removed_entry_forgets_parcels(
    hass: HomeAssistant, mock_api, hass_storage
) -> None:
    """A write still pending when the entry goes doesn't bring the snapshot back."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=STORAGE_SAVE_DELAY + 1)
    )
    await hass.async_block_till_done()

    assert f"{DOMAIN}.{entry.entry_id}.parcels" not in hass_storage
    assert f"{DOMAIN}.{entry.entry_id}.statuses" not in hass_storage


async def test_parcels_go_unavailable_after_a_day(
    hass: HomeAssistant, mock_api, freezer
) -> None:
    """Parcels older than a day aren't shown; the time of the last answer is."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    answered = hass.states.get("sensor.dmytro_last_update").state

    answer = mock_api.get_data.side_effect
    mock_api.get_data.side_effect = UpdateFailed("Server disconnected")
    freezer.tick(timedelta(hours=23, minutes=58))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dmytro_delivered_parcels_in_odesa_5").state == "2"

    # The next try fails too, past the day
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert (
        hass.states.get("sensor.dmytro_delivered_parcels_in_odesa_5").state
        == "unavailable"
    )
    assert hass.states.get("sensor.dmytro_last_update").state == answered

    # Back once Nova Poshta answers
    mock_api.get_data.side_effect = answer
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dmytro_delivered_parcels_in_odesa_5").state == "2"
    assert hass.states.get("sensor.dmytro_last_update").state != answered


async def test_first_start_during_outage_retries(hass: HomeAssistant, mock_api) -> None:
    """With nothing on disk there's nothing to show yet."""
    mock_api.get_data.side_effect = UpdateFailed("Server disconnected")
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_english_is_off_for_existing_entries(
    hass: HomeAssistant, mock_api
) -> None:
    """An entry from before the English option keeps Nova Poshta's own values."""
    mock_api.parcels += [parcel("4", KYIV, "5", status="5")]
    mock_api.latin_names = {KYIV[0]: "Kyiv City"}
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    details = hass.states.get("sensor.dmytro_incoming_parcels_in_transit").attributes[
        "details"
    ]
    assert (details[0]["status"], details[0]["to"]) == ("Статус", "Київ")


async def test_old_redirects_need_no_latin_names(hass: HomeAssistant, mock_api) -> None:
    """A redirect received long ago doesn't send its places to be looked up."""
    mock_api.parcels += [
        parcel("10", IVANO_FRANKIVSK, "5", status="9", linked=("11",)),
        parcel(
            "11", IVANO_FRANKIVSK, "5", status="9", owner_document_type="Redirecting"
        ),
    ]
    entry = add_entry(hass, english=True)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    looked_up = {x.args[0] for x in mock_api.get_latin_name.call_args_list}
    assert IVANO_FRANKIVSK[0] not in looked_up
    assert KYIV[0] in looked_up


async def test_summary_sensors_keep_their_identity(
    hass: HomeAssistant, mock_api
) -> None:
    """The account-wide sensors keep the unique ids, icons and state class they had."""
    entry = add_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for entity_id, unique_id, icon in (
        (
            "sensor.dmytro_incoming_parcels_in_transit",
            f"{entry.entry_id}-incoming_parcels_in_transit",
            "mdi:truck-delivery",
        ),
        (
            "sensor.dmytro_sent_parcels_not_received",
            f"{entry.entry_id}-sent_parcels_not_received",
            "mdi:package-up",
        ),
        (
            "sensor.dmytro_parcels_to_send",
            f"{entry.entry_id}-parcels_to_send",
            "mdi:package-variant-closed",
        ),
    ):
        assert registry.async_get(entity_id).unique_id == unique_id
        state = hass.states.get(entity_id)
        assert state.attributes["icon"] == icon
        assert state.attributes["state_class"] == "total"
