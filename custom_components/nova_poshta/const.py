"""Constants for the Nova Poshta integration."""

from homeassistant.const import CONF_API_KEY

DOMAIN = "nova_poshta"
# Where API keys are made
CABINET_URL = "https://new.novaposhta.ua/dashboard/settings/developers"
HTTP_TIMEOUT = 15
UPDATE_INTERVAL = 300
STORAGE_VERSION = 1
STORAGE_SAVE_DELAY = 10
PARCELS_SAVE_INTERVAL = 3600
# How long the last known parcels are shown while Nova Poshta doesn't answer
STALE_AFTER = 86400

API_KEY = CONF_API_KEY
CONF_SETTLEMENTS = "settlements"
CONF_SEARCH = "search"
# Put what the API says into English; off for entries made before it existed
CONF_ENGLISH = "english"
# Let users who aren't administrators send parcels and cancel waybills
CONF_NON_ADMINS_SEND = "non_admins_send"

EVENT_PARCEL_STATUS = f"{DOMAIN}_parcel_status"

# Tracking status codes, from the status table of TrackingDocument.getStatusDocuments
# in the API docs. Left out on purpose: 1 waybill created (getIncomingDocumentsByPhone
# lists a parcel only once it is handed over), 2 deleted, 3 not found, 102 and 103
# refused, 105 storage stopped.
# 12 being put together by Nova Poshta, 4 and 41 in the sender's city, 5 heading to
# the recipient's city, 6 in the recipient's city, 101 with a courier, 104 address
# changed, 111 delivery attempt failed, 112 delivery postponed
IN_TRANSIT_STATUS_CODES = frozenset(
    {"12", "4", "41", "5", "6", "101", "104", "111", "112"}
)
# 7 at the warehouse, 8 in the poshtomat
WAITING_STATUS_CODES = frozenset({"7", "8"})
# 9 received, 10 and 11 received with a money transfer, 106 received with a return
# waybill created
RECEIVED_STATUS_CODES = frozenset({"9", "10", "11", "106"})
# A waybill that no longer exists: 2 deleted, 3 not found
GONE_STATUS_CODES = frozenset({"2", "3"})

# A waybill created in our account whose parcel isn't handed over yet. Only this
# many days are looked up, so one that is never sent drops out after that.
CREATED_STATUS_CODE = "1"
# A redirect was ordered; until Nova Poshta makes the waybill for the new leg, the
# parcel still shows its old destination
ADDRESS_CHANGED_STATUS_CODE = "104"
# Redirect orders are looked up this many days back; the list is newest first
REDIRECT_DAYS = 30
DELETED_STATUS_CODE = "2"
NOT_FOUND_STATUS_CODE = "3"

# Packaging Nova Poshta can put a parcel in, by option: their name in Common.getPackList,
# exactly as they spell it, mixed alphabets included (the C in C/13 is Cyrillic there)
PACKAGING = {
    "envelope_small": "Конверт з ПБ плівкою С/13 (150х215) мм",  # noqa: RUF001
    "envelope_medium": "Конверт з ПБ плівкою D/14 (180х265) мм",  # noqa: RUF001
    "box_0_5_flat": "Коробка (0,5 кг) пласка з наповнювачем",
    "box_0_5": "Коробка (0,5кг) стандартна з наповнювачем",  # noqa: RUF001
    "box_1": "Коробка (1 кг) стандартна з наповнювачем",
    "box_2": "Коробка (2 кг) з наповнювачем",
    "box_5": "Коробка (5 кг) з наповнювачем",
    "box_10": "Коробка (10 кг) з наповнювачем",
    "locker_box_small": "Коробка для поштомату (мала)",
    "locker_box_medium": "Коробка для поштомату (середня)",
    "locker_box_large": "Коробка для поштомату (велика)",
}
CREATED_DAYS = 30
# Pages of saved recipient contacts searched before saving a new one
CONTACT_PAGES = 20
# Waybill numbers send_parcel remembers, so non-admins may cancel only those
SENT_KEPT = 200
