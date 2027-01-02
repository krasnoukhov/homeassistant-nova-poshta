"""DataUpdateCoordinator for the Nova Poshta integration."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
import logging
import re
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from novaposhta.client import APIRequestError, InvalidAPIKeyError, NovaPoshtaApi
from translitua import UkrainianKMU, UkrainianSimple, translit

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ADDRESS_CHANGED_STATUS_CODE,
    API_KEY,
    CABINET_URL,
    CONTACT_PAGES,
    CREATED_DAYS,
    CREATED_STATUS_CODE,
    DELETED_STATUS_CODE,
    DOMAIN,
    EVENT_PARCEL_STATUS,
    GONE_STATUS_CODES,
    HTTP_TIMEOUT,
    IN_TRANSIT_STATUS_CODES,
    NOT_FOUND_STATUS_CODE,
    PACKAGING,
    PARCELS_SAVE_INTERVAL,
    RECEIVED_STATUS_CODES,
    REDIRECT_DAYS,
    SENT_KEPT,
    STALE_AFTER,
    STORAGE_SAVE_DELAY,
    STORAGE_VERSION,
    UPDATE_INTERVAL,
    WAITING_STATUS_CODES,
)
from .texts import COUNTERPARTIES, event_text, status_text

_LOGGER = logging.getLogger(__name__)

# The API gives local times without an offset
TIME_ZONE = ZoneInfo("Europe/Kyiv")


def issue_id(entry: ConfigEntry) -> str:
    return f"api_key_rejected_{entry.entry_id}"


def key_rejected(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """File a repair that points to where the key is extended or replaced.

    No reauth: an expired key is extended in the cabinet, not replaced, so the
    entry keeps polling and recovers by itself.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="api_key_rejected",
        translation_placeholders={"name": entry.title, "cabinet_url": CABINET_URL},
    )


class NovaPoshtaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Nova Poshta Coordinator class."""

    def __init__(
        self,
        data: dict[str, Any],
        hass: HomeAssistant,
        settlements: dict[str, str] | None = None,
        english: bool = False,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize.

        settlements maps the refs of the settlements to track to their names;
        empty means track all of them. english puts what the API says, which is
        Ukrainian only, into English.
        """
        self.settlements = dict(settlements or {})
        self.english = english
        # {number: ((status, update date), timeline)}, so a timeline is fetched
        # again only when its parcel changed
        self._timelines: dict[str, tuple[tuple[Any, Any], list[dict[str, Any]]]] = {}
        # When Nova Poshta last answered
        self.last_success: datetime | None = None
        # What is on disk for a restart during an outage, and since when
        self._saved_data: dict[str, Any] | None = None
        self._saved_at: datetime | None = None
        self._parcels_store: Store[dict[str, Any]] | None = (
            parcels_store(hass, config_entry.entry_id) if config_entry else None
        )
        # {(direction, number): status code} as of the last update, None before it.
        # Kept in storage too, so that a change during a restart isn't missed.
        self._statuses: dict[tuple[str, str], str] | None = None
        self._statuses_store: Store[dict[str, str]] | None = None
        # {settlement ref: its name in Latin letters}, looked up once
        self._latin_names: dict[str, str] = {}
        # (data, {waybill number: the waybill it continues}), built once per update
        self._previous_of: tuple[dict | None, dict[str, dict]] = (None, {})
        # Parcel numbers followed by hand until the account's lists have them,
        # kept in storage; None until loaded
        self._tracked: list[str] | None = None
        # Waybill numbers send_parcel created, kept in storage; None until loaded
        self._sent: list[str] | None = None
        # The account's own phone, which public tracking wants; looked up once
        self._phone: str | None = None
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
            config_entry=config_entry,
        )

    async def _send(self, client_lambda: Callable[[Any], Any]) -> dict[str, Any]:
        try:
            return await client_lambda()
        except httpx.HTTPError as http_error:
            raise ConnectionError(
                f"{type(http_error).__name__}: {http_error}"
            ) from http_error
        except InvalidAPIKeyError as client_error:
            raise InvalidAuth(str(client_error)) from client_error
        except APIRequestError as client_error:
            raise APIError(f"API error: {client_error}") from client_error

    async def async_call(
        self, model: str, method: str, properties: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Make one API call for an action; return its data rows.

        Errors become HomeAssistantError, which the frontend shows as the reason.
        """
        try:
            response = await self._send(
                lambda: self._client.send(model, method, properties)
            )
        except (ConnectionError, InvalidAuth) as error:
            raise HomeAssistantError(f"Nova Poshta: {error}") from error
        return response.get("data") or []

    async def async_request(
        self, model: str, method: str, properties: dict[str, Any]
    ) -> dict[str, Any]:
        """Make one API call for an action; return the whole response.

        Nova Poshta's refusals stay APIError, for the caller to report as a
        result; the rest become HomeAssistantError.
        """
        try:
            return await self._send(
                lambda: self._client.send(model, method, properties)
            )
        except APIError:
            raise
        except (ConnectionError, InvalidAuth) as error:
            raise HomeAssistantError(f"Nova Poshta: {error}") from error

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

    async def async_list_parcels(self) -> None:
        """Fetch only the incoming list, which is enough to suggest settlements."""
        try:
            self.data = await self._get_data()
        except (UpdateFailed, InvalidAuth) as error:
            _LOGGER.debug("Parcels are unavailable: %s", error)

    async def _get_sent_data(self) -> list[dict] | None:
        """Get the parcels sent from the account's phone number.

        They only add to the incoming ones, so a failure here is None rather
        than a failed update.
        """
        try:
            today = date.today()
            # The client has no method for this call yet, hence the plain send
            response = await self._send(
                lambda: self._client.send(
                    "InternetDocument",
                    "getOutgoingDocumentsByPhone",
                    {
                        "DateFrom": f"{(today - timedelta(days=180)).strftime('%d.%m.%Y')} 00:00:00",
                        "DateTo": f"{(today + timedelta(days=1)).strftime('%d.%m.%Y')} 00:00:00",
                        "Limit": "100",
                    },
                )
            )
            return response["data"][0]["result"] if response["data"] else []
        except (ConnectionError, InvalidAuth, LookupError, TypeError) as error:
            _LOGGER.debug("Sent parcels are unavailable: %s", error)
            return None

    async def _get_created_data(self) -> list[dict] | None:
        """Get the waybills created in the account for parcels not handed over yet.

        They come from the account's own list of waybills, in the shape of the
        sent parcels. A failure here is None too.
        """
        try:
            today = date.today()
            response = await self._send(
                lambda: self._client.internet_document.get_document_list(
                    date_time_from=(today - timedelta(days=CREATED_DAYS)).strftime(
                        "%d.%m.%Y"
                    ),
                    date_time_to=(today + timedelta(days=1)).strftime("%d.%m.%Y"),
                    get_full_list=1,
                )
            )
            return [
                created_parcel(x)
                for x in response["data"]
                if str(x.get("StateId")) == CREATED_STATUS_CODE
            ]
        except (ConnectionError, InvalidAuth, LookupError, TypeError) as error:
            _LOGGER.debug("Created waybills are unavailable: %s", error)
            return None

    async def _async_update_data(self) -> dict[str, Any]:
        """Get new sensor data for Nova Poshta component."""
        try:
            data = await self._get_data()
        except InvalidAuth as error:
            key_rejected(self.hass, self.config_entry)
            raise UpdateFailed("Nova Poshta rejected the API key") from error
        ir.async_delete_issue(self.hass, DOMAIN, issue_id(self.config_entry))
        # The lists that failed this time, whose statuses carry over
        unavailable: set[str] = set()
        sent = await self._get_sent_data()
        created = await self._get_created_data()
        if sent is None or created is None:
            unavailable.add("sent")
        data["sent"] = sent or []
        # A waybill isn't among the sent parcels until the parcel is handed over
        known = {x["Number"] for x in data["sent"]}
        data["sent"] += [x for x in created or [] if x["Number"] not in known]
        tracked = await self._get_tracked(
            {x["Number"] for x in data["data"][0]["result"]}
        )
        if tracked is None:
            unavailable.add("tracked")
        data["tracked"] = tracked or []
        await self._load_statuses()
        self._fire_status_events(data, unavailable)
        active = self._active(data["data"][0]["result"], data["sent"], data["tracked"])
        data["timelines"] = {
            x["Number"]: await self._cached_timeline(x) for _, x in active
        }
        # Parcels no longer on their way need no timeline kept
        self._timelines = {
            number: self._timelines[number]
            for number in data["timelines"]
            if number in self._timelines
        }
        redirected = [
            x["Number"]
            for _, x in active
            if x["TrackingStatusCode"] == ADDRESS_CHANGED_STATUS_CODE
        ]
        data["redirects"] = await self._get_redirects(redirected) if redirected else {}
        if self.english:
            # The first waybills of active redirects too, for where they began
            firsts = [self._chain(data, x)[1] for _, x in active]
            await self._learn_latin_names(
                [x for _, x in active] + [x for x in firsts if x is not None]
            )
        self.last_success = dt_util.utcnow()
        self._save_parcels(data)
        return data

    async def _get_latin_name(self, ref: str) -> str | None:
        """Get the name of a settlement the way Nova Poshta spells it in Latin letters."""
        try:
            response = await self._send(
                lambda: self._client.address.get_settlements(ref=ref, limit=1)
            )
            return response["data"][0]["DescriptionTranslit"] or None
        except (ConnectionError, InvalidAuth, LookupError, TypeError) as error:
            _LOGGER.debug("Latin name of %s is unavailable: %s", ref, error)
            return None

    async def _learn_latin_names(self, parcels: Iterable[dict]) -> None:
        """Look up the Latin names of the settlements the parcels go between."""
        for parcel in parcels:
            address = parcel.get("SettlmentAddressData") or {}
            for key in ("SenderSettlementRef", "RecipientSettlementRef"):
                ref = address.get(key)
                if ref and ref not in self._latin_names:
                    name = await self._get_latin_name(ref)
                    if name:
                        self._latin_names[ref] = name

    async def _tracked_numbers(self) -> list[str]:
        if self._tracked is None:
            stored = None
            if self.config_entry is not None:
                stored = await tracked_store(
                    self.hass, self.config_entry.entry_id
                ).async_load()
            self._tracked = list(stored or [])
        return self._tracked

    async def _save_tracked(self) -> None:
        if self.config_entry is not None:
            await tracked_store(self.hass, self.config_entry.entry_id).async_save(
                self._tracked
            )

    async def async_track(self, number: str) -> dict[str, Any]:
        """Follow a parcel by its number until the account's lists have it.

        For a parcel the sender hasn't handed over yet: Nova Poshta's lists only
        show it to the recipient once it's handed over. Answers its details.
        """
        try:
            found = await self._get_tracked_data([number])
        except ConnectionError as error:
            # An explicit action, so say what went wrong rather than "not found"
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cannot_track",
                translation_placeholders={"number": number, "error": str(error)},
            ) from error
        if not found or found[0]["TrackingStatusCode"] == NOT_FOUND_STATUS_CODE:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unknown_parcel",
                translation_placeholders={"number": number},
            )
        tracked = await self._tracked_numbers()
        if number not in tracked:
            tracked.append(number)
            await self._save_tracked()
        await self.async_request_refresh()
        return parcel_details(found[0], self.english, self._latin_names)

    async def async_stop_tracking(self, number: str) -> None:
        """Stop following a parcel by number."""
        tracked = await self._tracked_numbers()
        if number in tracked:
            tracked.remove(number)
            await self._save_tracked()
            await self.async_request_refresh()

    async def _get_tracked(self, listed: set[str]) -> list[dict[str, Any]] | None:
        """Get the parcels followed by number that the incoming list lacks.

        They are kept apart from the account's own lists: a parcel tracked for
        someone else's phone never joins them. A parcel stops being followed once
        the incoming list has it, or once it is received, deleted or unknown. A
        failure here is None, like the other extra lists.
        """
        tracked = await self._tracked_numbers()
        if not tracked:
            return []
        done = {NOT_FOUND_STATUS_CODE, DELETED_STATUS_CODE} | RECEIVED_STATUS_CODES
        try:
            rows = await self._get_tracked_data([x for x in tracked if x not in listed])
        except (ConnectionError, InvalidAuth) as error:
            _LOGGER.debug("Tracking by number is unavailable: %s", error)
            return None
        keep = [
            x
            for x in tracked
            if x not in listed
            and not any(
                y["Number"] == x and y["TrackingStatusCode"] in done for y in rows
            )
        ]
        if keep != tracked:
            self._tracked = keep
            await self._save_tracked()
        return [x for x in rows if x["TrackingStatusCode"] not in done]

    async def _get_tracked_data(self, numbers: list[str]) -> list[dict[str, Any]]:
        """Track parcels by number, in the shape of the incoming list.

        Raises ConnectionError (APIError for an answer of the wrong shape) or
        InvalidAuth: the callers decide what a failure means.
        """
        if not numbers:
            return []
        try:
            if self._phone is None:
                self._phone = await self._get_own_phone()
            response = await self._send(
                lambda: self._client.send(
                    "TrackingDocument",
                    "getStatusDocuments",
                    {
                        # The phone unlocks the details of a parcel not in the account
                        "Documents": [
                            {"DocumentNumber": x, "Phone": self._phone} for x in numbers
                        ]
                    },
                )
            )
            return [tracked_parcel(x) for x in response["data"]]
        except (LookupError, TypeError) as error:
            raise APIError(f"Unexpected answer: {error!r}") from error

    async def _get_own_phone(self) -> str:
        """Get the account's phone, from its sender contact."""
        response = await self._send(
            lambda: self._client.send(
                "Counterparty",
                "getCounterparties",
                {"CounterpartyProperty": "Sender", "Page": "1"},
            )
        )
        sender = response["data"][0]["Ref"]
        response = await self._send(
            lambda: self._client.send(
                "Counterparty",
                "getCounterpartyContactPersons",
                {"Ref": sender, "Page": "1"},
            )
        )
        return response["data"][0]["Phones"]

    async def _get_redirects(self, numbers: list[str]) -> dict[str, dict[str, Any]]:
        """Get the redirects ordered for these parcels that Nova Poshta hasn't made yet.

        Only redirects ordered from this account are listed. A failure here is
        no redirects.
        """
        today = dt_util.now(TIME_ZONE).date()
        try:
            # Bounded by date: the list holds the account's whole history
            response = await self._send(
                lambda: self._client.send(
                    "AdditionalService",
                    "getRedirectionOrdersList",
                    {
                        "Page": "1",
                        "Limit": "100",
                        "BeginDate": (today - timedelta(days=REDIRECT_DAYS)).strftime(
                            "%d.%m.%Y"
                        ),
                        "EndDate": (today + timedelta(days=1)).strftime("%d.%m.%Y"),
                    },
                )
            )
            return {
                x["DocumentNumber"]: redirect_of(x, self.english)
                for x in response["data"]
                if x.get("DocumentNumber") in numbers
                # Once the new leg's waybill exists, the parcels show the new destination
                and not x.get("ExpressWaybillNumber")
            }
        except (ConnectionError, InvalidAuth, LookupError, TypeError) as error:
            _LOGGER.debug("Redirect orders are unavailable: %s", error)
            return {}

    async def _cached_timeline(self, parcel: dict) -> list[dict[str, Any]]:
        """Get a parcel's timeline, again only when its status or update date moved.

        An empty timeline, which is also what a failure gives, is not kept.
        """
        number = parcel["Number"]
        version = (parcel["TrackingStatusCode"], parcel.get("TrackingUpdateDate"))
        cached = self._timelines.get(number)
        if cached is not None and cached[0] == version:
            return cached[1]
        timeline = await self._get_timeline(number)
        if timeline:
            self._timelines[number] = (version, timeline)
        elif cached is not None:
            # Keep the last one known rather than show none
            return cached[1]
        return timeline

    async def _get_timeline(self, number: str) -> list[dict[str, Any]]:
        """Get the stops of a parcel: the ones passed, the current one and the planned.

        Like the sent parcels, a failure here is an empty list.
        """
        try:
            # The client has no method for this call either
            response = await self._send(
                lambda: self._client.send(
                    "InternetDocument",
                    "getDocumentsEWMovement",
                    {"Number": number, "NewFormat": "1"},
                )
            )
            return timeline_of(response["data"][0]["movement"], self.english)
        except (ConnectionError, InvalidAuth, LookupError, TypeError) as error:
            _LOGGER.debug("Timeline of %s is unavailable: %s", number, error)
            return []

    def details(self, parcel: dict) -> dict[str, Any]:
        """Describe a parcel, with its timeline if it has one."""
        return {
            **parcel_details(parcel, self.english, self._latin_names),
            "timeline": self.data.get("timelines", {}).get(parcel["Number"], []),
            "redirect": self.data.get("redirects", {}).get(parcel["Number"]),
            "warehouse_kind": parcel.get("WarehouseKind"),
            "previous_waybill": self._previous_waybill(parcel),
        }

    def _previous_waybill(self, parcel: dict) -> dict[str, Any] | None:
        """Describe the waybill a redirect or a return continues, and where it began.

        The old waybill names the new one in LinkedEWs, wherever the parcel was
        when the redirect was ordered. A chain of redirects is followed back to
        the first waybill for the sender, origin and date.
        """
        previous, first = self._chain(self.data, parcel)
        if previous is None or first is None:
            return None
        start = parcel_details(first, self.english, self._latin_names)
        return {
            "number": previous["Number"],
            "reason": parcel.get("OwnerDocumentType"),
            "first_number": first["Number"],
            "sender": start["sender"],
            "from": start["from"],
            "created": start["created"],
        }

    def _chain(
        self, data: dict[str, Any], parcel: dict
    ) -> tuple[dict | None, dict | None]:
        """Retrieve the waybill a parcel's waybill continues, and the trip's first one.

        Both are None for a waybill that continues none.
        """
        if self._previous_of[0] is not data:
            rows = data["data"][0]["result"] + data.get("sent", [])
            self._previous_of = (
                data,
                {ew["Number"]: x for x in rows for ew in x.get("LinkedEWs") or []},
            )
        previous_of = self._previous_of[1]
        previous = previous_of.get(parcel["Number"])
        if previous is None:
            return None, None
        first = previous
        for _ in range(len(previous_of)):  # in case two waybills ever name each other
            if first["Number"] not in previous_of:
                break
            first = previous_of[first["Number"]]
        return previous, first

    def _active(
        self, incoming: list[dict], sent: list[dict], tracked: list[dict]
    ) -> list[tuple[str, dict]]:
        """Retrieve the parcels that aren't received yet, each with its direction."""
        # A tracked number can be a waybill the sender hasn't handed over yet
        active = IN_TRANSIT_STATUS_CODES | WAITING_STATUS_CODES | {CREATED_STATUS_CODE}
        to_us = self._numbers_to_us(incoming)
        return (
            [
                ("incoming", x)
                for x in self._live(incoming)
                if x["Number"] in to_us
                and x["TrackingStatusCode"] in active
                and (
                    not self.settlements
                    or x["SettlmentAddressData"]["RecipientSettlementRef"]
                    in self.settlements
                )
            ]
            + [("incoming", x) for x in tracked if x["TrackingStatusCode"] in active]
            + [
                ("sent", x)
                for x in self._live(sent)
                if x["TrackingStatusCode"] in active
            ]
        )

    @callback
    def _save_parcels(self, data: dict[str, Any]) -> None:
        """Keep the last answer on disk, for a restart while Nova Poshta is down.

        One snapshot, replaced when the parcels change. Otherwise it is only
        rewritten once in a while, so after a restart during an outage the time
        of the last answer can be up to that much too old.
        """
        if self._parcels_store is None:
            return
        answered = self.last_success
        if (
            data == self._saved_data
            and self._saved_at
            and answered - self._saved_at < timedelta(seconds=PARCELS_SAVE_INTERVAL)
        ):
            return
        self._saved_data, self._saved_at = data, answered
        self._parcels_store.async_delay_save(
            lambda: {"answered": answered.isoformat(), "data": data},
            STORAGE_SAVE_DELAY,
        )

    async def async_restore(self) -> bool:
        """Take the last answer from disk; tell whether there was one."""
        if self._parcels_store is None:
            return False
        stored = await self._parcels_store.async_load()
        if not stored:
            return False
        self.data = stored["data"]
        self.last_success = dt_util.parse_datetime(stored["answered"])
        return True

    @property
    def stale(self) -> bool:
        """Tell whether the last answer is too old to show."""
        return self.last_success is None or dt_util.utcnow() - self.last_success >= (
            timedelta(seconds=STALE_AFTER)
        )

    @callback
    def _async_refresh_finished(self) -> None:
        # HA doesn't update the entities again while an outage goes on, so they
        # wouldn't notice the parcels going stale
        if not self.last_update_success and self.stale:
            self.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Write the parcels snapshot and the statuses now, on unload.

        Each is written whenever there is one, pending or not. Writing cancels
        the Store's delayed write, which would otherwise land after the entry is
        removed and bring its files back: removing them cancels only that
        Store's own write.
        """
        await super().async_shutdown()
        if self._parcels_store is not None and self._saved_at is not None:
            answered, data = self._saved_at, self._saved_data
            await self._parcels_store.async_save(
                {"answered": answered.isoformat(), "data": data}
            )
        if self._statuses_store is not None and self._statuses is not None:
            await self._statuses_store.async_save(self._stored_statuses())

    def _stored_statuses(self) -> dict[str, str]:
        """Return the statuses as they are kept in storage."""
        return {f"{x}:{y}": status for (x, y), status in (self._statuses or {}).items()}

    async def _load_statuses(self) -> None:
        """Recall the statuses from before the restart, once."""
        if self._statuses_store is not None or self.config_entry is None:
            return
        self._statuses_store = statuses_store(self.hass, self.config_entry.entry_id)
        stored = await self._statuses_store.async_load()
        if stored is not None and self._statuses is None:
            self._statuses = {
                tuple(key.split(":", 1)): status for key, status in stored.items()
            }

    @callback
    def _fire_status_events(
        self, data: dict[str, Any], unavailable: Iterable[str] = ()
    ) -> None:
        """Fire an event for every parcel whose status changed since the last update.

        Statuses are kept by the list a parcel comes from: "incoming" (with the
        parcels followed by number, which join that list later) or "sent".
        unavailable names the lists that failed this time ("sent", "tracked"):
        their parcels keep their last statuses, so that they don't fire again
        as new once the list is back.
        """
        incoming = data["data"][0]["result"]
        tracked = data.get("tracked", [])
        parcels = {
            **{("incoming", x["Number"]): x for x in incoming + tracked},
            **{("sent", x["Number"]): x for x in data["sent"]},
        }
        statuses = {key: x["TrackingStatusCode"] for key, x in parcels.items()}
        previous, self._statuses = self._statuses, statuses
        unavailable = set(unavailable)
        followed = set(self._tracked or [])
        for key, status in (previous or {}).items():
            source, number = key
            if key not in statuses and (
                (source == "sent" and "sent" in unavailable)
                or (number in followed and "tracked" in unavailable)
            ):
                statuses[key] = status
        if self._statuses_store is not None and previous != statuses:
            self._statuses_store.async_delay_save(
                self._stored_statuses, STORAGE_SAVE_DELAY
            )
        if previous is None:
            # Nothing to compare the first update with
            return

        # Returns and our own redirects come in the incoming list too, so the
        # direction is where the parcel goes, as for the sensors
        to_us = self._numbers_to_us(incoming) | {x["Number"] for x in tracked}
        for key, status in statuses.items():
            if previous.get(key) == status or key not in parcels:
                continue
            source, number = key
            direction = (
                "incoming" if source == "incoming" and number in to_us else "sent"
            )
            self.hass.bus.async_fire(
                EVENT_PARCEL_STATUS,
                {
                    "entry_id": self.config_entry.entry_id
                    if self.config_entry
                    else None,
                    "direction": direction,
                    "previous_status_code": previous.get(key),
                    **parcel_details(parcels[key], self.english, self._latin_names),
                },
            )

    @property
    def parcels(self) -> list[dict]:
        """Retrieve parcels data from the response."""
        return self.data["data"][0]["result"]

    @property
    def sent_parcels(self) -> list[dict]:
        """Retrieve the parcels sent from the account's phone number."""
        return self.data.get("sent", [])

    @property
    def tracked_parcels(self) -> list[dict]:
        """Retrieve the parcels followed by number that the lists don't have yet."""
        return self.data.get("tracked", [])

    @property
    def incoming_in_transit(self) -> list[dict]:
        """Retrieve parcels on their way to the tracked settlements.

        Parcels followed by number join them whatever their settlement: someone
        asked for each of them by hand.
        """
        to_us = self._numbers_to_us(self.parcels)
        return [
            x
            for x in self._live(self.parcels)
            if x["Number"] in to_us
            and x["TrackingStatusCode"]
            in IN_TRANSIT_STATUS_CODES | {CREATED_STATUS_CODE}
            and (
                not self.settlements
                or x["SettlmentAddressData"]["RecipientSettlementRef"]
                in self.settlements
            )
        ] + [
            x
            for x in self.tracked_parcels
            if x["TrackingStatusCode"]
            in IN_TRANSIT_STATUS_CODES | {CREATED_STATUS_CODE}
        ]

    @property
    def incoming_elsewhere(self) -> list[dict]:
        """Retrieve parcels heading to us in settlements that aren't tracked.

        On the way or waiting there; empty without a settlement filter. One whose
        redirect is ordered (104) is left out: its new waybill counts where it goes.
        """
        if not self.settlements:
            return []
        active = (
            (IN_TRANSIT_STATUS_CODES - {ADDRESS_CHANGED_STATUS_CODE})
            | WAITING_STATUS_CODES
            | {CREATED_STATUS_CODE}
        )
        to_us = self._numbers_to_us(self.parcels)
        return [
            x
            for x in self._live(self.parcels)
            if x["Number"] in to_us
            and x["TrackingStatusCode"] in active
            and x["SettlmentAddressData"]["RecipientSettlementRef"]
            not in self.settlements
        ]

    @property
    def sent_not_received(self) -> list[dict]:
        """Retrieve sent parcels the recipient doesn't have yet.

        That includes the ones waiting at the recipient's warehouse: for the
        sender a parcel isn't done until it's picked up.
        """
        return [
            x
            for x in self._live(self.sent_parcels)
            if x["TrackingStatusCode"]
            in IN_TRANSIT_STATUS_CODES | WAITING_STATUS_CODES | {CREATED_STATUS_CODE}
        ]

    @property
    def to_send(self) -> list[dict]:
        """Retrieve waybills created in the account whose parcel isn't handed over."""
        return [
            x
            for x in self._live(self.sent_parcels)
            if x["TrackingStatusCode"] == CREATED_STATUS_CODE
        ]

    @staticmethod
    def _live(parcels: list[dict]) -> list[dict]:
        """Drop the waybills superseded by a redirect or a return in the list.

        A cancelled redirect stays in the list as deleted or not found, and does not
        supersede the waybill it was meant to continue.
        """
        numbers = {
            x["Number"]
            for x in parcels
            if x["TrackingStatusCode"] not in GONE_STATUS_CODES
        }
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
        # Public tracking writes its dates this way
        "%d-%m-%Y %H:%M:%S",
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


def _amount(value: Any) -> float | None:
    """Turn an API amount into a number; missing and zero amounts become None."""
    try:
        return float(value) or None
    except (TypeError, ValueError):
        return None


def parcels_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Retrieve the storage of the last answer about an entry's parcels."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.parcels")


def statuses_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, str]]:
    """Retrieve the storage of the last seen statuses of an entry's parcels."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.statuses")


def timeline_of(
    movement: dict[str, Any], english: bool = False
) -> list[dict[str, Any]]:
    """Flatten the movement of a parcel into its stops, in order.

    The API marks the times as UTC, but they are Ukrainian time like every other
    date it returns, so the mark is dropped. It names no depot or sorting centre
    (the fields for that come empty), but the event tells which end of the trip
    a stop is at.
    """
    return [
        {
            "state": state,
            "event": stop.get("Event"),
            "description": event_text(stop.get("Event"), stop.get("EventDescription"))
            if english
            else stop.get("EventDescription"),
            "time": _moment(
                str(
                    stop.get("ArrivalTime")
                    or stop.get("DepartureTime")
                    or stop.get("Date")
                    or ""
                )
                .removesuffix("Z")
                .replace("T", " ")[:19]
            ),
            "side": _side(stop.get("Event") or ""),
            "place": stop.get("WarehouseDescription")
            or stop.get("SettlementDescription")
            or None,
        }
        for state in ("passed", "now", "future")
        for stop in movement.get(state) or []
    ]


def _side(event: str) -> str | None:
    """Tell which end of the trip an event happens at, if its name says."""
    if "Sender" in event or event in ("CreateID", "Departure"):
        return "sender"
    if "Destination" in event or "Recipient" in event:
        return "recipient"
    return None


def tracked_parcel(row: dict) -> dict[str, Any]:
    """Put a parcel from public tracking into the shape of the incoming list."""
    return {
        "Number": row["Number"],
        "TypeOfDocument": "Incoming",
        "TrackingStatusCode": str(row.get("StatusCode")),
        "TrackingStatusName": row.get("Status"),
        "TrackingUpdateDate": row.get("TrackingUpdateDate"),
        "LinkedEWs": [],
        "CargoDescription": row.get("CargoDescriptionString"),
        "CounterpartySenderDescription": row.get("CounterpartySenderDescription"),
        "CounterpartyRecipientDescription": row.get("CounterpartyRecipientDescription"),
        "CitySenderDescription": row.get("CitySender"),
        "CityRecipientDescription": row.get("CityRecipient"),
        "SettlmentAddressData": {
            "SenderSettlementRef": row.get("RefSettlementSender"),
            "RecipientSettlementRef": row.get("RefSettlementRecipient"),
            "RecipientSettlementDescription": row.get("CityRecipient"),
            "RecipientWarehouseNumber": str(row.get("WarehouseRecipientNumber") or ""),
        },
        "DateTime": row.get("DateCreated"),
        "ScheduledDeliveryDate": row.get("ScheduledDeliveryDate"),
        "Cost": row.get("AnnouncedPrice"),
        "DocumentCost": row.get("DocumentCost"),
        "PayerType": row.get("PayerType"),
        "AfterpaymentOnGoodsCost": row.get("AfterpaymentOnGoodsCost"),
        # Before hand-over no stop says whether it's a branch or a parcel locker
        "WarehouseKind": {"Postomat": "parcel locker", "Branch": "branch"}.get(
            row.get("CategoryOfWarehouse")
        ),
    }


def tracked_store(hass: HomeAssistant, entry_id: str) -> Store[list[str]]:
    """Retrieve the storage of the parcel numbers followed by hand."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.tracked")


def sent_store(hass: HomeAssistant, entry_id: str) -> Store[list[str]]:
    """Retrieve the storage of the waybill numbers send_parcel created."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.sent")


async def async_sent_numbers(coordinator: NovaPoshtaCoordinator) -> list[str]:
    """The waybill numbers send_parcel created, newest last."""
    if coordinator.config_entry is None:
        return []
    if coordinator._sent is None:
        stored = await sent_store(
            coordinator.hass, coordinator.config_entry.entry_id
        ).async_load()
        # Another call may have loaded it, and added to it, while this one waited
        if coordinator._sent is None:
            coordinator._sent = list(stored or [])
    return coordinator._sent


async def _remember_sent(coordinator: NovaPoshtaCoordinator, number: str) -> None:
    if coordinator.config_entry is None:
        return
    numbers = await async_sent_numbers(coordinator)
    numbers.append(number)
    # Cancel only finds waybills of the last CREATED_DAYS days; this is plenty
    del numbers[:-SENT_KEPT]
    await sent_store(coordinator.hass, coordinator.config_entry.entry_id).async_save(
        list(numbers)
    )


def created_parcel(waybill: dict) -> dict[str, Any]:
    """Put a waybill from the account's list into the shape of a sent parcel."""
    return {
        "Number": waybill["IntDocNumber"],
        "TrackingStatusCode": str(waybill["StateId"]),
        "TrackingStatusName": waybill.get("StateName"),
        "TrackingUpdateDate": waybill.get("DateTime"),
        "LinkedEWs": [],
        "CargoDescription": waybill.get("Description"),
        "CounterpartySenderDescription": waybill.get("SenderDescription"),
        "CounterpartyRecipientDescription": waybill.get("RecipientDescription"),
        "CitySenderDescription": waybill.get("CitySenderDescription"),
        "CityRecipientDescription": waybill.get("CityRecipientDescription"),
        "SettlmentAddressData": waybill.get("SettlmentAddressData") or {},
        "DateTime": waybill.get("DateTime"),
        "ScheduledDeliveryDate": waybill.get("ScheduledDeliveryDate")
        or waybill.get("EstimatedDeliveryDate"),
        "Cost": waybill.get("Cost"),
        "DocumentCost": waybill.get("CostOnSite"),
        "PayerType": waybill.get("PayerType"),
        "AfterpaymentOnGoodsCost": waybill.get("AfterpaymentOnGoodsCost"),
    }


def parcel_details(
    parcel: dict, english: bool = False, latin_names: dict[str, str] | None = None
) -> dict[str, Any]:
    """Describe a parcel for sensor attributes and events.

    latin_names maps settlement refs to Nova Poshta's own Latin spelling, which
    is better than a transliteration when it is known.
    """
    address = parcel.get("SettlmentAddressData") or {}
    status = parcel.get("TrackingStatusName")
    sender = parcel.get("CounterpartySenderDescription")
    recipient = parcel.get("CounterpartyRecipientDescription")
    origin = parcel.get("CitySenderDescription")
    destination = parcel.get("CityRecipientDescription") or address.get(
        "RecipientSettlementDescription"
    )
    if english:
        status = status_text(parcel["TrackingStatusCode"], status)
        sender = COUNTERPARTIES.get(sender, sender)
        recipient = COUNTERPARTIES.get(recipient, recipient)
        latin_names = latin_names or {}
        origin = latin_names.get(address.get("SenderSettlementRef")) or (
            place_name(origin) if origin else origin
        )
        destination = latin_names.get(address.get("RecipientSettlementRef")) or (
            place_name(destination) if destination else destination
        )
    return {
        "number": parcel["Number"],
        "status_code": parcel["TrackingStatusCode"],
        "status": status,
        "status_updated": _moment(parcel.get("TrackingUpdateDate")),
        "description": parcel.get("CargoDescription"),
        "sender": sender,
        "recipient": recipient,
        "from": origin,
        "to": destination,
        "warehouse": address.get("RecipientWarehouseNumber"),
        "created": _moment(parcel.get("DateTime")),
        "expected": _moment(parcel.get("ScheduledDeliveryDate")),
        "received": _moment(parcel.get("ReceivingDateTime"))
        if parcel["TrackingStatusCode"] in RECEIVED_STATUS_CODES
        else None,
        "paid_storage_from": _moment(parcel.get("FirstDayStorage")),
        "returns_on": _moment(parcel.get("CargoAutoReturnDate")),
        "declared_value": _amount(parcel.get("Cost")),
        "delivery_cost": _amount(parcel.get("DocumentCost")),
        "delivery_payer": parcel.get("PayerType"),
        # Only while Nova Poshta still waits for it; paid in the app, it goes
        "delivery_to_pay": _amount(parcel.get("DocumentCost"))
        if parcel.get("ExpressWaybillPaymentStatus") == "NeedPayment"
        else None,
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
    """Transliterate a place name the way sensor names spell it (Ukraine's KMU 2010)."""
    return translit(name, UkrainianKMU)


def legacy_place_name(name: str) -> str:
    """Spell a place name as sensor unique ids did before 1.10.0."""
    return translit(name, UkrainianSimple).replace("Kyyiv", "Kyiv")


def settlement_of(parcel: dict) -> str:
    """Retrieve the name of the settlement a parcel goes to, in Ukrainian."""
    return (
        parcel["CityRecipientDescription"]
        or parcel["SettlmentAddressData"]["RecipientSettlementDescription"]
    )


def warehouse_of(parcel: dict) -> dict:
    """Retrieve the warehouse a parcel goes to."""
    return {
        "id": parcel["SettlmentAddressData"]["RecipientWarehouseNumber"],
        "name": place_name(settlement_of(parcel)),
    }


class AsyncHttpClientWrapper:
    def __init__(self, client):
        self._client = client

    def AsyncClient(self, *args, **kwargs):
        return self._client


async def async_send_parcel(
    coordinator: NovaPoshtaCoordinator,
    from_city: str,
    from_branch: str,
    to_city: str,
    to_branch: str,
    recipient_name: str,
    recipient_phone: str,
    weight: float,
    declared_value: int,
    description: str,
    payer: str = "sender",
    packaging: str = "none",
) -> dict[str, Any]:
    """Create a waybill between two branches or parcel lockers, given by number.

    recipient_phone is 380XXXXXXXXX (the action's schema makes it so). Reuses a
    saved recipient contact with the same phone and name, or saves one. Nothing
    is charged until the parcel is handed over; async_cancel_waybill deletes it
    before that. The calls and their order were tested by hand on 2026-12-04.
    """
    call = coordinator.async_call
    sender = (
        await call(
            "Counterparty",
            "getCounterparties",
            {"CounterpartyProperty": "Sender", "Page": "1"},
        )
    )[0]["Ref"]
    sender_contact = (
        await call(
            "Counterparty",
            "getCounterpartyContactPersons",
            {"Ref": sender, "Page": "1"},
        )
    )[0]
    recipient = (
        await call(
            "Counterparty",
            "getCounterparties",
            {"CounterpartyProperty": "Recipient", "Page": "1"},
        )
    )[0]["Ref"]
    phone = recipient_phone
    last_name, _, first_name = " ".join(recipient_name.split()).partition(" ")
    first_name = first_name or last_name
    known = await _find_contact(call, recipient, phone, last_name, first_name)
    new_contact = not known
    if new_contact:
        # The recipient must be a saved contact: a name and phone inline are refused
        known = (
            await call(
                "ContactPerson",
                "save",
                {
                    "CounterpartyRef": recipient,
                    "LastName": last_name,
                    "FirstName": first_name,
                    "Phone": phone,
                },
            )
        )[0]
    contact = known["Ref"]
    origin = await _city(call, from_city)
    destination = await _city(call, to_city)
    origin_branch = await _branch(call, origin["Ref"], from_branch)
    destination_branch = await _branch(call, destination["Ref"], to_branch)
    seats = await _packed_seat(call, packaging, weight) if packaging != "none" else {}
    created = (
        await call(
            "InternetDocument",
            "save",
            {
                "PayerType": payer.capitalize(),
                "PaymentMethod": "Cash",
                "DateTime": dt_util.now(TIME_ZONE).strftime("%d.%m.%Y"),
                "CargoType": "Parcel",
                "Weight": str(weight),
                "SeatsAmount": "1",
                "ServiceType": "WarehouseWarehouse",
                "Description": description,
                "Cost": str(declared_value),
                "CitySender": origin["Ref"],
                "Sender": sender,
                "SenderAddress": origin_branch["Ref"],
                "ContactSender": sender_contact["Ref"],
                "SendersPhone": sender_contact.get("Phones") or "",
                "CityRecipient": destination["Ref"],
                "Recipient": recipient,
                "RecipientAddress": destination_branch["Ref"],
                "ContactRecipient": contact,
                "RecipientsPhone": phone,
                **seats,
            },
        )
    )[0]
    number = created.get("IntDocNumber")
    if number:
        await _remember_sent(coordinator, number)
    await coordinator.async_request_refresh()
    # What Nova Poshta resolved the names and numbers to, to check before handing over
    return {
        "number": number,
        "cost": created.get("CostOnSite"),
        "expected": created.get("EstimatedDeliveryDate"),
        # The name Nova Poshta holds for the contact, which is what the waybill shows
        "recipient": " ".join(
            filter(
                None,
                (known.get("LastName", last_name), known.get("FirstName", first_name)),
            )
        ),
        "new_contact": new_contact,
        "from": f"{_place(origin)}, {origin_branch.get('Description', from_branch)}",
        "to": f"{_place(destination)}, {destination_branch.get('Description', to_branch)}",
    }


async def async_cancel_waybill(coordinator: NovaPoshtaCoordinator, number: str) -> None:
    """Delete a waybill this account created, while it isn't handed over."""
    today = dt_util.now(TIME_ZONE).date()
    waybills = await coordinator.async_call(
        "InternetDocument",
        "getDocumentList",
        {
            "DateTimeFrom": (today - timedelta(days=CREATED_DAYS)).strftime("%d.%m.%Y"),
            # A day ahead, like the sent-parcels fetch, so none just made is missed
            "DateTimeTo": (today + timedelta(days=1)).strftime("%d.%m.%Y"),
            "Page": "1",
            "Limit": "500",
        },
    )
    found = [x for x in waybills if x.get("IntDocNumber") == number]
    if not found:
        raise HomeAssistantError(
            f"Waybill {number} isn't among the ones this account created in the last {CREATED_DAYS} days"
        )
    await coordinator.async_call(
        "InternetDocument", "delete", {"DocumentRefs": found[0]["Ref"]}
    )
    await coordinator.async_request_refresh()


async def async_redirect_parcel(
    coordinator: NovaPoshtaCoordinator, number: str, to_city: str, to_branch: str
) -> dict[str, Any]:
    """Order a redirect of a parcel to a branch or parcel locker, given by number.

    Nova Poshta's own check comes first, and it says who orders (the recipient
    for an incoming parcel). The recipient pays for the redirect at pickup. A
    refusal is a result with Nova Poshta's reason, not an error.
    """
    call = coordinator.async_call
    city = await _city(call, to_city)
    branch = await _branch(call, city["Ref"], to_branch)
    result: dict[str, Any] = {
        "number": number,
        "to": f"{_place(city)}, {branch.get('Description', to_branch)}",
        "order": None,
        "reason": None,
    }
    try:
        checked = await coordinator.async_request(
            "AdditionalService", "checkPossibilityForRedirecting", {"Number": number}
        )
    except APIError as error:
        return {**result, "result": "not_allowed", "reason": _reason(error)}
    rows = checked.get("data") or []
    if not rows:
        return {**result, "result": "not_allowed"}
    parcel = rows[0]
    if parcel.get("WarehouseRef") == branch["Ref"]:
        return {**result, "result": "already"}
    try:
        saved = await coordinator.async_request(
            "AdditionalService",
            "save",
            {
                "OrderType": "orderRedirecting",
                "IntDocNumber": number,
                "Customer": (checked.get("info") or {}).get("Customer") or "Recipient",
                "ServiceType": "WarehouseWarehouse",
                "RecipientWarehouse": branch["Ref"],
                "Recipient": parcel.get("CounterpartyRecipientRef"),
                "RecipientContactName": parcel.get("RecipientName"),
                "RecipientPhone": parcel.get("PhoneRecipient"),
                "PayerType": "Recipient",
                "PaymentMethod": "Cash",
                "Note": "",
            },
        )
    except APIError as error:
        return {**result, "result": "refused", "reason": _reason(error)}
    order = (saved.get("data") or [{}])[0]
    await coordinator.async_request_refresh()
    return {
        **result,
        "result": "ordered",
        "order": order.get("Number") or order.get("OrderNumber"),
    }


def _reason(error: APIError) -> str:
    return str(error).removeprefix("API error: ")


async def _find_contact(
    call: Callable, recipient: str, phone: str, last_name: str, first_name: str
) -> dict[str, Any] | None:
    """The saved recipient contact with exactly this phone and name, if any."""
    wanted = (last_name.casefold(), first_name.casefold())
    previous = None
    for page in range(1, CONTACT_PAGES + 1):
        contacts = await call(
            "Counterparty",
            "getCounterpartyContactPersons",
            {"Ref": recipient, "Page": str(page)},
        )
        if not contacts or contacts == previous:
            return None
        for contact in contacts:
            phones = "".join(x for x in str(contact.get("Phones") or "") if x.isdigit())
            name = (
                str(contact.get("LastName") or "").strip().casefold(),
                str(contact.get("FirstName") or "").strip().casefold(),
            )
            if phones == phone and name == wanted:
                return contact
        previous = contacts
    return None


def _place(city: dict[str, Any]) -> str:
    area = city.get("AreaDescription")
    return (
        f"{city.get('Description', '')}, {area}"
        if area
        else city.get("Description", "")
    )


async def _city(call: Callable, name: str) -> dict[str, Any]:
    """The city for a name, or "name, region" when several share the name."""
    city, _, region = name.partition(",")
    city, region = city.strip(), region.strip().casefold()
    # Dozens of villages can share a name, and the region is matched only after this
    cities = await call("Address", "getCities", {"FindByString": city, "Limit": "150"})
    exact = [
        x
        for x in cities
        if x.get("Description", "").casefold() == city.casefold()
        and str(x.get("AreaDescription") or "").casefold().startswith(region)
    ]
    if len(exact) == 1:
        return exact[0]
    if not exact and not region and len(cities) == 1:
        # Not an exact match: the response names it, to check before handing over
        return cities[0]
    options = "; ".join(_place(x) for x in (exact or cities)[:5]) or "none"
    raise HomeAssistantError(
        f"No single city called {name}; Nova Poshta has: {options}. "
        "Add the region after a comma to pick one."
    )


async def _packed_seat(call: Callable, packaging: str, weight: float) -> dict[str, Any]:
    """Describe the parcel as one seat in Nova Poshta's packaging.

    Packing needs the seat's size; the packaging's own size is what Nova Poshta
    uses anyway, so nobody has to measure. Tested on a waybill on 2026-12-04.
    """
    packs = await call("Common", "getPackList", {})
    found = [x for x in packs if x.get("Description") == PACKAGING[packaging]]
    if not found:
        raise HomeAssistantError(f"Nova Poshta no longer offers {PACKAGING[packaging]}")
    pack = found[0]
    # getPackList gives millimetres, a seat wants centimetres; envelopes are flat
    length, width, height = (
        max(float(pack.get(x) or 0) / 10, 1) for x in ("Length", "Width", "Height")
    )
    return {
        "OptionsSeat": [
            {
                "weight": str(weight),
                "volumetricLength": f"{length:g}",
                "volumetricWidth": f"{width:g}",
                "volumetricHeight": f"{height:g}",
                "volumetricVolume": f"{length * width * height / 1_000_000:.4f}",
                "packRef": pack["Ref"],
            }
        ]
    }


async def _branch(call: Callable, city_ref: str, number: str) -> dict[str, Any]:
    # The address refs in the parcel lists are another kind; save refuses them
    branches = await call(
        "Address", "getWarehouses", {"CityRef": city_ref, "WarehouseId": str(number)}
    )
    if not branches:
        raise HomeAssistantError(f"No branch or parcel locker {number} in that city")
    return branches[0]


def redirect_of(order: dict, english: bool = False) -> dict[str, Any]:
    """Describe a pending redirect order: where to, and when it is expected.

    The order has no field for the kind of place, only the address as text: a
    parcel locker is "Поштомат ... №N", any other warehouse (a branch, a cargo
    branch, a pickup point) has a "№N", and a home address has none.
    """
    address = order.get("RecipientAddress") or ""
    number = re.search(r"№\s*(\d+)", address)
    if "поштомат" in address.casefold():
        kind = "parcel locker"
    elif number:
        kind = "branch"
    else:
        kind = "address"
    city = order.get("CityRecipient")
    return {
        "order": order.get("OrderNumber"),
        "to": place_name(city) if english and city else city,
        "kind": kind,
        "warehouse": number.group(1) if number else None,
        "expected": _moment(order.get("EstimatedDeliveryDate")),
    }


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class APIError(ConnectionError):
    """Error to indicate the API rejected a request."""
