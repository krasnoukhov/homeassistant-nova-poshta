"""Constants for the Nova Poshta integration."""

from homeassistant.const import CONF_API_KEY

DOMAIN = "nova_poshta"
HTTP_TIMEOUT = 15
UPDATE_INTERVAL = 300

API_KEY = CONF_API_KEY
CONF_SETTLEMENTS = "settlements"
CONF_SEARCH = "search"

# Tracking status codes, from the status table of TrackingDocument.getStatusDocuments
# in the API docs. Left out on purpose: 2 deleted, 3 not found, 102 and 103 refused,
# 105 storage stopped.
# 1 waybill created, 12 being put together by Nova Poshta, 4 and 41 in the sender's
# city, 5 heading to the recipient's city, 6 in the recipient's city, 101 with a
# courier, 104 address changed, 111 delivery attempt failed, 112 delivery postponed
IN_TRANSIT_STATUS_CODES = frozenset(
    {"1", "12", "4", "41", "5", "6", "101", "104", "111", "112"}
)

# A waybill that is created but whose parcel isn't handed over yet. A shop can
# create one and never ship, so after this many days it no longer counts.
CREATED_STATUS_CODE = "1"
CREATED_DAYS = 30
