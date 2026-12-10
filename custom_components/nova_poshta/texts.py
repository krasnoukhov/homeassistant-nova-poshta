"""English for what the Nova Poshta API only says in Ukrainian.

The wording follows Nova Post's own English: branch, parcel locker.
"""

from __future__ import annotations

import re

# The status table of TrackingDocument.getStatusDocuments in the API docs
STATUSES = {
    "1": "Waybill created, not handed over yet",
    "2": "Deleted",
    "3": "Number not found",
    "4": "In the sender's city",
    "41": "In the sender's city",
    "5": "On the way to the recipient's city",
    "6": "In the recipient's city",
    "7": "Arrived at the branch",
    "8": "Arrived at the parcel locker",
    "9": "Received",
    "10": "Received, money transfer on its way",
    "11": "Received, money transfer paid out",
    "12": "Being put together by Nova Poshta",
    "101": "On the way to the recipient",
    "102": "Refused, return requested",
    "103": "Refused by the recipient",
    "104": "Address changed",
    "105": "Storage stopped",
    "106": "Received, return waybill created",
    "111": "Delivery attempt failed",
    "112": "Delivery postponed by the recipient",
}

# Timeline events that don't follow the pattern below
EVENTS = {
    "CreateID": "Waybill created, not handed over yet",
    "OrderRedirecting": "Redirect ordered",
    # A hop within one city, as after a redirect to another branch there
    "ArrivalSameSettlementLocal": "Arrived at the depot",
    "ArrivalSameSettlementLocalFuture": "Will arrive at the depot",
}

# Arrival or departure, at which end of the trip, at what, and whether it's a plan:
# ArrivalSenderCityDepot, DepartureDestinationDeliveryServiceFuture
_EVENT = re.compile(
    r"(Arrival|Departure)(?:SenderCity|Sender|Destination)"
    r"(Warehouse|Depot|Terminal|DeliveryService)(Future)?"
)
# The two ends of the trip: handed over by the sender, ready for the recipient
_HANDOVER = re.compile(r"Arrival(Sender|Recipient)(Warehouse|Postomat)")
# Stops between the two cities: OnTheWayArrival, OnTheWayDepartureFuture
_ON_THE_WAY = re.compile(r"OnTheWay(Arrival|Departure)(Future)?")
_ON_THE_WAY_PLACES = (
    ("сортувальн", "the sorting centre"),
    ("адресн", "the delivery depot"),
    ("депо", "the depot"),
)
_PLACES = {
    "Warehouse": "the branch",
    "Depot": "the depot",
    "Terminal": "the sorting centre",
    "DeliveryService": "the delivery depot",
}
_VERBS = {
    ("Arrival", None): "Arrived at",
    ("Departure", None): "Left",
    ("Arrival", "Future"): "Will arrive at",
    ("Departure", "Future"): "Will leave",
}


# How Nova Poshta labels a sender or recipient that is a person, not a company
COUNTERPARTIES = {"Приватна особа": "Private person"}  # noqa: RUF001


def status_text(code: str, fallback: str | None) -> str | None:
    """Retrieve the English for a tracking status, or what the API said."""
    return STATUSES.get(code, fallback)


def event_text(event: str | None, fallback: str | None) -> str | None:
    """Retrieve the English for a timeline event, or what the API said."""
    if not event:
        return fallback
    if event in EVENTS:
        return EVENTS[event]
    if event == "InCityRecipientPlanFuture":
        place = "the parcel locker" if "поштомат" in (fallback or "") else "the branch"
        return f"Will arrive at {place}"
    if event in ("Departure", "DepartureFuture"):
        place = "the parcel locker" if "поштомат" in (fallback or "") else "the branch"
        verb = "Will leave" if event.endswith("Future") else "Left"
        return f"{verb} {place}"
    if match := _ON_THE_WAY.fullmatch(event):
        # A stop on the way between cities; only the text says at what
        place = next(
            (p for word, p in _ON_THE_WAY_PLACES if word in (fallback or "")), None
        )
        if place is None:
            return fallback
        return f"{_VERBS[(match[1], match[2])]} {place}"
    if match := _HANDOVER.fullmatch(event):
        # The API puts the number of the branch or parcel locker in its text
        verb = "Accepted" if match[1] == "Sender" else "Arrived"
        place = "parcel locker" if match[2] == "Postomat" else "branch"
        number = re.search(r"\d+", fallback or "")
        return f"{verb} at {place} {number.group()}" if number else verb
    if match := _EVENT.fullmatch(event):
        movement, place, future = match.groups()
        return f"{_VERBS[(movement, future)]} {_PLACES[place]}"
    return fallback
