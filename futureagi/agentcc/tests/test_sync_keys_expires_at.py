"""Tests that provision_key and sync_keys persist gateway key expires_at."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization import Organization
from agentcc.models.api_key import AgentccAPIKey
from agentcc.services import auth_bridge

pytestmark = [pytest.mark.django_db]


def test_provision_key_stores_expires_at_on_local_row():
    org = Organization.objects.create(name="ExpiryProvisionOrg")
    expiry = datetime(2030, 6, 15, 12, 30, 0, tzinfo=UTC)
    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": "gw-key-exp-1",
        "key": "sk-agentcc-test-expiry-key-0001",
        "key_prefix": "sk-agentcc-test",
        "models": [],
        "providers": [],
        "expires_at": expiry.isoformat(),
    }

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=fake_client
    ):
        api_key, _raw = auth_bridge.provision_key(
            name="Expiring Key",
            organization=org,
            expires_at=expiry,
        )

    api_key.refresh_from_db()
    assert api_key.expires_at == expiry


def test_sync_keys_refreshes_expires_at_on_existing_row():
    org = Organization.objects.create(name="ExpirySyncOrg")
    existing = AgentccAPIKey.no_workspace_objects.create(
        gateway_key_id="gw-key-exp-2",
        organization=org,
        name="Existing Key",
        key_prefix="sk-agentcc-sync",
        status=AgentccAPIKey.ACTIVE,
        expires_at=None,
    )
    gw_expiry = datetime(2030, 7, 1, 0, 0, 0, tzinfo=UTC)
    fake_client = MagicMock()
    fake_client.list_keys.return_value = {
        "data": [
            {
                "id": "gw-key-exp-2",
                "name": "Existing Key",
                "key_prefix": "sk-agentcc-sync",
                "status": "active",
                "source": "sync",
                "metadata": {"org_id": str(org.id)},
                "expires_at": gw_expiry.isoformat(),
            }
        ]
    }

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=fake_client
    ):
        auth_bridge.sync_keys(org=org)

    existing.refresh_from_db()
    assert existing.expires_at == gw_expiry


def test_sync_keys_normalizes_naive_expiry_and_keeps_earlier_local_expiry():
    org = Organization.objects.create(name="ExpiryMonotonicOrg")
    earlier_local = datetime(2030, 6, 1, 0, 0, 0, tzinfo=UTC)
    existing = AgentccAPIKey.no_workspace_objects.create(
        gateway_key_id="gw-key-exp-3",
        organization=org,
        name="Monotonic Key",
        key_prefix="sk-agentcc-mono",
        status=AgentccAPIKey.ACTIVE,
        expires_at=earlier_local,
    )
    fake_client = MagicMock()
    # Naive later timestamp from gateway must not raise TypeError or extend expiry.
    fake_client.list_keys.return_value = {
        "data": [
            {
                "id": "gw-key-exp-3",
                "name": "Monotonic Key",
                "key_prefix": "sk-agentcc-mono",
                "status": "active",
                "source": "sync",
                "metadata": {"org_id": str(org.id)},
                "expires_at": "2030-08-01T00:00:00",
            }
        ]
    }

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=fake_client
    ):
        auth_bridge.sync_keys(org=org)

    existing.refresh_from_db()
    assert existing.expires_at == earlier_local

    # Earlier naive timestamp from gateway shortens expiry as UTC-aware datetime.
    fake_client.list_keys.return_value["data"][0]["expires_at"] = "2030-05-01T00:00:00"
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=fake_client
    ):
        auth_bridge.sync_keys(org=org)

    existing.refresh_from_db()
    assert existing.expires_at == datetime(2030, 5, 1, 0, 0, 0, tzinfo=UTC)
