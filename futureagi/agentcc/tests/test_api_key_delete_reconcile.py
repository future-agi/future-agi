"""Deleting an API key revokes it for good, and Sync never brings it back."""

from unittest.mock import MagicMock, patch

import pytest
import structlog
from django.db import transaction
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClientError
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = pytest.mark.django_db

GATEWAY_CLIENT = "agentcc.services.auth_bridge.get_gateway_client"


def _stored(gateway_key_id):
    """Every row stored under the ID, deleted ones included."""
    return list(AgentccAPIKey._base_manager.filter(gateway_key_id=gateway_key_id))


def _live(gateway_key_id):
    return list(
        AgentccAPIKey.no_workspace_objects.filter(gateway_key_id=gateway_key_id)
    )


def _key(organization, gateway_key_id, **fields):
    fields.setdefault("name", "synthetic-key")
    fields.setdefault("key_prefix", "sk-agentcc-s...")
    return AgentccAPIKey._base_manager.create(
        gateway_key_id=gateway_key_id,
        organization=organization,
        workspace=None,
        **fields,
    )


def _deleted_key(organization, gateway_key_id, **fields):
    return _key(
        organization,
        gateway_key_id,
        status=AgentccAPIKey.REVOKED,
        deleted=True,
        **fields,
    )


def _gateway_entry(gateway_key_id, org_id, source="sync", **fields):
    entry = {
        "id": gateway_key_id,
        "key_prefix": "sk-agentcc-s...",
        "name": "synthetic-key",
        "owner": "",
        "status": "active",
        "metadata": {"org_id": str(org_id)},
    }
    if source is not None:
        entry["source"] = source
    entry.update(fields)
    return entry


def _gateway(entries):
    client = MagicMock()
    client.list_keys.return_value = {"data": entries}
    client.import_keys.return_value = {"received": 0, "loaded": 0}
    return client


class TestDeleteKey:
    def test_delete_revokes_and_soft_deletes_before_the_gateway_is_told(
        self, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-delete")
        seen_at_notify = []

        def revoke(gateway_key_id):
            (row,) = _stored(gateway_key_id)
            seen_at_notify.append((row.status, row.deleted, row.deleted_at))

        client = MagicMock()
        client.revoke_key.side_effect = revoke
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                auth_bridge.delete_key(key)
                client.revoke_key.assert_not_called()

        assert len(callbacks) == 1
        client.revoke_key.assert_called_once_with("gw-delete")
        ((status_seen, deleted_seen, deleted_at_seen),) = seen_at_notify
        assert status_seen == AgentccAPIKey.REVOKED
        assert deleted_seen is True
        assert deleted_at_seen is not None

    def test_a_rolled_back_delete_tells_the_gateway_nothing(
        self, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-rollback")
        client = MagicMock()
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                with pytest.raises(RuntimeError, match="rollback"):
                    with transaction.atomic():
                        auth_bridge.delete_key(key)
                        raise RuntimeError("rollback")

        assert callbacks == []
        client.revoke_key.assert_not_called()
        (row,) = _stored("gw-rollback")
        assert row.status == AgentccAPIKey.ACTIVE
        assert row.deleted is False
        assert row.deleted_at is None

    @pytest.mark.parametrize(
        "error",
        [
            GatewayClientError("synthetic-marker-7c1e gateway body", status_code=500),
            RuntimeError("synthetic-marker-7c1e unexpected"),
        ],
    )
    def test_a_failed_notify_leaves_the_key_revoked_and_deleted(
        self, organization, error, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-notify-fails")
        client = MagicMock()
        client.revoke_key.side_effect = error
        with patch(GATEWAY_CLIENT, return_value=client):
            with structlog.testing.capture_logs() as logs:
                with django_capture_on_commit_callbacks(execute=True):
                    auth_bridge.delete_key(key)

        (row,) = _stored("gw-notify-fails")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True
        assert row.deleted_at is not None
        (failure,) = [
            log
            for log in logs
            if log["event"] == "api_key_delete_gateway_revoke_failed"
        ]
        assert failure["log_level"] == "warning"
        assert failure["key_id"] == str(key.id)
        assert failure["gateway_key_id"] == "gw-notify-fails"
        assert "synthetic-marker-7c1e" not in repr(logs)

    def test_an_unreachable_gateway_client_still_commits_the_delete(
        self, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-no-client")
        with patch(GATEWAY_CLIENT, side_effect=RuntimeError("no client")):
            with django_capture_on_commit_callbacks(execute=True):
                auth_bridge.delete_key(key)

        (row,) = _stored("gw-no-client")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True


class TestDeleteKeyEndpoint:
    def test_delete_returns_no_content_and_revokes_after_commit(
        self, auth_client, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-endpoint-delete")
        client = MagicMock()
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        client.revoke_key.assert_called_once_with("gw-endpoint-delete")
        (row,) = _stored("gw-endpoint-delete")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True
        listed = auth_client.get("/agentcc/api-keys/").json()["result"]
        assert str(key.id) not in {item["id"] for item in listed}

    def test_delete_succeeds_when_the_gateway_refuses(
        self, auth_client, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-endpoint-refused")
        client = MagicMock()
        client.revoke_key.side_effect = GatewayClientError("refused", 503)
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        (row,) = _stored("gw-endpoint-refused")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True

    def test_another_orgs_key_cannot_be_deleted(
        self, auth_client, django_capture_on_commit_callbacks
    ):
        other_org = Organization.objects.create(name="Synthetic Other Org")
        foreign = _key(other_org, "gw-endpoint-foreign")
        client = MagicMock()
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                response = auth_client.delete(f"/agentcc/api-keys/{foreign.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        client.revoke_key.assert_not_called()
        (row,) = _stored("gw-endpoint-foreign")
        assert row.status == AgentccAPIKey.ACTIVE
        assert row.deleted is False


class TestSyncAfterDelete:
    @pytest.mark.parametrize(
        "source, heals", [("sync", True), ("config", False), (None, False)]
    )
    def test_sync_never_stores_a_deleted_key_again(self, organization, source, heals):
        deleted = _deleted_key(organization, "gw-deleted")
        client = _gateway(
            [_gateway_entry("gw-deleted", organization.id, source=source)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        assert _live("gw-deleted") == []
        (row,) = _stored("gw-deleted")
        assert row.id == deleted.id
        assert row.deleted is True
        assert row.status == AgentccAPIKey.REVOKED
        if heals:
            client.revoke_key.assert_called_once_with("gw-deleted")
        else:
            client.revoke_key.assert_not_called()

    def test_sync_does_not_heal_a_key_the_gateway_already_revoked(self, organization):
        _deleted_key(organization, "gw-deleted-revoked")
        client = _gateway(
            [_gateway_entry("gw-deleted-revoked", organization.id, status="revoked")]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        assert _live("gw-deleted-revoked") == []
        client.revoke_key.assert_not_called()

    def test_sync_does_not_heal_a_different_key_under_a_reused_id(self, organization):
        _deleted_key(organization, "gw-reused", key_prefix="sk-agentcc-a...")
        client = _gateway(
            [_gateway_entry("gw-reused", organization.id, key_prefix="sk-agentcc-b...")]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        assert _live("gw-reused") == []
        client.revoke_key.assert_not_called()

    @pytest.mark.parametrize("gateway_status", ["active", "revoked"])
    def test_a_new_live_key_under_a_deleted_id_is_left_as_it_is(
        self, organization, gateway_status
    ):
        deleted = _deleted_key(organization, "gw-shared-id")
        live = _key(organization, "gw-shared-id", name="new-live-key")
        client = _gateway(
            [_gateway_entry("gw-shared-id", organization.id, status=gateway_status)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_not_called()
        rows = {row.id: row for row in _stored("gw-shared-id")}
        assert set(rows) == {deleted.id, live.id}
        assert rows[deleted.id].deleted is True
        assert rows[deleted.id].status == AgentccAPIKey.REVOKED
        assert rows[live.id].deleted is False
        assert rows[live.id].status == AgentccAPIKey.ACTIVE
        assert rows[live.id].name == "new-live-key"

    @pytest.mark.parametrize("source", ["sync", "config", None])
    @pytest.mark.parametrize("deleted_prefix", ["sk-agentcc-s...", "sk-agentcc-x..."])
    def test_a_revoked_live_key_under_a_deleted_id_is_revoked_on_the_gateway(
        self, organization, source, deleted_prefix
    ):
        _deleted_key(organization, "gw-both-revoked", key_prefix=deleted_prefix)
        _key(organization, "gw-both-revoked", status=AgentccAPIKey.REVOKED)
        client = _gateway(
            [_gateway_entry("gw-both-revoked", organization.id, source=source)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_called_once_with("gw-both-revoked")
        rows = _stored("gw-both-revoked")
        assert sorted(row.deleted for row in rows) == [False, True]
        assert {row.status for row in rows} == {AgentccAPIKey.REVOKED}

    @pytest.mark.parametrize("source", ["sync", "config", None])
    def test_an_active_live_key_under_a_deleted_id_is_never_revoked(
        self, organization, source
    ):
        _deleted_key(organization, "gw-active-live")
        live = _key(organization, "gw-active-live", key_prefix="sk-agentcc-x...")
        client = _gateway(
            [_gateway_entry("gw-active-live", organization.id, source=source)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_not_called()
        live.refresh_from_db()
        assert live.status == AgentccAPIKey.ACTIVE
        assert live.deleted is False

    def test_sync_sees_the_deleted_key_under_any_workspace_context(
        self, organization, user
    ):
        hidden_workspace = Workspace.no_workspace_objects.create(
            name="Synthetic non-default workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        _deleted_key(organization, "gw-deleted-ctx")
        set_workspace_context(
            workspace=hidden_workspace, organization=organization, user=user
        )
        client = _gateway([_gateway_entry("gw-deleted-ctx", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        assert _live("gw-deleted-ctx") == []
        client.revoke_key.assert_called_once_with("gw-deleted-ctx")

    def test_delete_then_sync_end_to_end(
        self, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-delete-then-sync")
        failing = MagicMock()
        failing.revoke_key.side_effect = GatewayClientError("down")
        with patch(GATEWAY_CLIENT, return_value=failing):
            with django_capture_on_commit_callbacks(execute=True):
                auth_bridge.delete_key(key)

        # The gateway missed the revoke and still lists the key as active.
        client = _gateway([_gateway_entry("gw-delete-then-sync", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        assert _live("gw-delete-then-sync") == []
        (row,) = _stored("gw-delete-then-sync")
        assert row.id == key.id
        assert row.deleted is True
        client.revoke_key.assert_called_once_with("gw-delete-then-sync")


class TestSyncLeavesOtherOrgsKeys:
    @pytest.mark.parametrize(
        "stored_status, gateway_status",
        [
            (AgentccAPIKey.ACTIVE, "active"),
            (AgentccAPIKey.ACTIVE, "revoked"),
            (AgentccAPIKey.REVOKED, "active"),
        ],
    )
    def test_another_orgs_live_key_is_untouched(
        self, organization, stored_status, gateway_status
    ):
        other_org = Organization.objects.create(name="Synthetic Foreign Org")
        foreign = _key(
            other_org,
            "gw-foreign",
            name="foreign-key",
            status=stored_status,
        )
        client = _gateway(
            [_gateway_entry("gw-foreign", organization.id, status=gateway_status)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_not_called()
        (row,) = _stored("gw-foreign")
        assert row.id == foreign.id
        assert row.organization_id == other_org.id
        assert row.status == stored_status
        assert row.name == "foreign-key"
        assert row.deleted is False

    def test_another_orgs_live_key_wins_over_this_orgs_deleted_key(self, organization):
        other_org = Organization.objects.create(name="Synthetic Foreign Org 2")
        _deleted_key(organization, "gw-foreign-and-deleted")
        foreign = _key(
            other_org,
            "gw-foreign-and-deleted",
            status=AgentccAPIKey.REVOKED,
        )
        client = _gateway([_gateway_entry("gw-foreign-and-deleted", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_not_called()
        (live,) = _live("gw-foreign-and-deleted")
        assert live.id == foreign.id
        assert live.organization_id == other_org.id
        assert len(_stored("gw-foreign-and-deleted")) == 2


class TestSyncStillWorks:
    def test_an_unknown_gateway_key_is_stored(self, organization):
        client = _gateway([_gateway_entry("gw-new", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            synced = auth_bridge.sync_keys(org=organization)

        assert synced == 1
        (row,) = _live("gw-new")
        assert row.organization_id == organization.id
        assert row.status == AgentccAPIKey.ACTIVE
        client.revoke_key.assert_not_called()

    def test_a_gateway_revoke_is_recorded(self, organization):
        _key(organization, "gw-gateway-revoked")
        client = _gateway(
            [_gateway_entry("gw-gateway-revoked", organization.id, status="revoked")]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        (row,) = _live("gw-gateway-revoked")
        assert row.status == AgentccAPIKey.REVOKED
        client.revoke_key.assert_not_called()

    def test_a_deleted_key_does_not_block_the_orgs_other_keys(self, organization):
        _deleted_key(organization, "gw-gone")
        _key(organization, "gw-lost", key_hash="a" * 64)
        client = _gateway(
            [
                _gateway_entry("gw-gone", organization.id),
                _gateway_entry("gw-fresh", organization.id),
            ]
        )
        client.import_keys.return_value = {"received": 1, "loaded": 1}
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        assert _live("gw-gone") == []
        assert len(_live("gw-fresh")) == 1
        (pushed,), _ = client.import_keys.call_args
        assert [entry["id"] for entry in pushed] == ["gw-lost"]
        client.revoke_key.assert_called_once_with("gw-gone")
