"""Two edits of one gateway key that are saved at the same moment both stay."""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from agentcc.models import AgentccAPIKey
from agentcc.services.auth_bridge import update_key
from agentcc.services.key_metadata import PLATFORM_ALLOWED_IPS, key_allowed_ips

WIDE = ["198.51.100.0/24"]
NARROW = ["198.51.100.7"]

pytestmark = pytest.mark.django_db


@pytest.fixture
def key(organization):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"key_{uuid.uuid4().hex[:12]}",
        name="Support bot",
        metadata={"team_name": "support", PLATFORM_ALLOWED_IPS: WIDE},
    )


def _edit(key, during=None, **change):
    """Edit ``key``; ``during`` runs while the gateway is asked."""
    gateway = MagicMock()
    if during is not None:
        gateway.update_key.side_effect = lambda *_, **__: during()
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=gateway
    ):
        return update_key(
            AgentccAPIKey.no_workspace_objects.get(pk=key.pk), **change
        )


def _team_and_addresses(key):
    key.refresh_from_db()
    return key.metadata.get("team_name"), key_allowed_ips(key.metadata)


def test_an_address_list_edited_during_a_metadata_edit_stays(key):
    answer = _edit(
        key,
        during=lambda: _edit(key, allowed_ips=NARROW),
        metadata={"team_name": "sales"},
    )

    assert _team_and_addresses(key) == ("sales", NARROW)
    assert key_allowed_ips(answer.metadata) == NARROW


def test_an_address_list_removed_during_a_metadata_edit_stays_removed(key):
    _edit(
        key,
        during=lambda: _edit(key, allowed_ips=[]),
        metadata={"team_name": "sales"},
    )

    assert _team_and_addresses(key) == ("sales", [])


def test_metadata_edited_during_an_address_edit_stays(key):
    _edit(
        key,
        during=lambda: _edit(key, metadata={"team_name": "sales"}),
        allowed_ips=NARROW,
    )

    assert _team_and_addresses(key) == ("sales", NARROW)


@pytest.mark.parametrize(
    ("change", "stored"),
    [
        ({"allowed_ips": NARROW}, ("support", NARROW)),
        ({"allowed_ips": []}, ("support", [])),
        ({"metadata": {"team_name": "sales"}}, ("sales", WIDE)),
        ({"metadata": {}}, (None, WIDE)),
        (
            {"metadata": {"team_name": "sales"}, "allowed_ips": NARROW},
            ("sales", NARROW),
        ),
        ({"name": "Sales bot"}, ("support", WIDE)),
    ],
)
def test_an_edit_alone_changes_its_own_part_only(key, change, stored):
    _edit(key, **change)

    assert _team_and_addresses(key) == stored
