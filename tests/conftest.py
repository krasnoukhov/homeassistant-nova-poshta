"""Fixtures for Nova Poshta tests."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from . import IVANO_FRANKIVSK, KYIV, ODESA, parcel, response

COORDINATOR = "custom_components.nova_poshta.coordinator.NovaPoshtaCoordinator"


@pytest.fixture
def mock_api():
    """Stub the Nova Poshta API: Kyiv@5 has one parcel, Odesa@5 two."""
    api = SimpleNamespace(
        parcels=[
            parcel("1", KYIV, "5"),
            parcel("2", ODESA, "5"),
            parcel("3", ODESA, "5"),
        ],
        sent=[],
        created=[],
        timelines={},
        redirects={},
        latin_names={},
    )
    with (
        patch(f"{COORDINATOR}.async_validate_input", return_value=None),
        patch(
            f"{COORDINATOR}._get_data", side_effect=lambda: response(api.parcels)
        ) as api.get_data,
        patch(
            f"{COORDINATOR}._get_sent_data", side_effect=lambda: list(api.sent)
        ) as api.get_sent_data,
        patch(
            f"{COORDINATOR}._get_created_data", side_effect=lambda: list(api.created)
        ),
        patch(
            f"{COORDINATOR}._get_latin_name",
            side_effect=lambda ref: api.latin_names.get(ref),
        ) as api.get_latin_name,
        patch(
            f"{COORDINATOR}._get_redirects",
            side_effect=lambda numbers: {
                k: v for k, v in api.redirects.items() if k in numbers
            },
        ),
        patch(
            f"{COORDINATOR}._get_timeline",
            side_effect=lambda number: api.timelines.get(number, []),
        ),
        patch(
            f"{COORDINATOR}.async_search_settlements",
            return_value=[
                {
                    "ref": IVANO_FRANKIVSK[0],
                    "name": IVANO_FRANKIVSK[1],
                    "label": "м. Івано-Франківськ, Івано-Франківська обл.",
                }
            ],
        ) as api.search,
    ):
        yield api
