"""Deleting an API key revokes it for good, and Sync never brings it back."""

from unittest.mock import MagicMock, patch

import pytest
import structlog
from django.contrib import admin as django_admin
from django.db import transaction
from django.test import RequestFactory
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


def _events(logs, event):
    return [log for log in logs if log["event"] == event]


class TestDeleteKey:
    def test_delete_revokes_and_soft_deletes_before_the_gateway_is_told(
        self, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-delete")
        seen_at_notify = []
        entries = [_gateway_entry("gw-delete", organization.id)]

        def list_keys():
            (row,) = _stored("gw-delete")
            seen_at_notify.append((row.status, row.deleted, row.deleted_at))
            return {"data": entries}

        client = MagicMock()
        client.list_keys.side_effect = list_keys
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                auth_bridge.delete_key(key)
                client.list_keys.assert_not_called()
                client.revoke_key.assert_not_called()

        assert len(callbacks) == 1
        client.list_keys.assert_called_once_with()
        client.revoke_key.assert_called_once_with("gw-delete")
        ((status_seen, deleted_seen, deleted_at_seen),) = seen_at_notify
        assert status_seen == AgentccAPIKey.REVOKED
        assert deleted_seen is True
        assert deleted_at_seen is not None

    def test_a_rolled_back_delete_tells_the_gateway_nothing(
        self, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-rollback")
        client = _gateway([_gateway_entry("gw-rollback", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                with pytest.raises(RuntimeError, match="rollback"):
                    with transaction.atomic():
                        auth_bridge.delete_key(key)
                        raise RuntimeError("rollback")

        assert callbacks == []
        client.list_keys.assert_not_called()
        client.revoke_key.assert_not_called()
        (row,) = _stored("gw-rollback")
        assert row.status == AgentccAPIKey.ACTIVE
        assert row.deleted is False
        assert row.deleted_at is None

    @pytest.mark.parametrize(
        "entry_fields",
        [
            pytest.param({"source": "config"}, id="config-source"),
            pytest.param({"source": None}, id="no-source"),
            pytest.param({"other_org": True}, id="other-org-metadata"),
            pytest.param({"no_org": True}, id="no-org-metadata"),
            pytest.param({"unlisted": True}, id="not-listed"),
        ],
    )
    def test_the_revoke_is_sent_only_for_the_orgs_control_plane_key(
        self, organization, entry_fields, django_capture_on_commit_callbacks
    ):
        other_org = Organization.objects.create(name="Synthetic Notify Org")
        key = _key(organization, "gw-notify-check")
        if entry_fields.get("unlisted"):
            entries = [_gateway_entry("gw-some-other-id", organization.id)]
        elif entry_fields.get("other_org"):
            entries = [_gateway_entry("gw-notify-check", other_org.id)]
        elif entry_fields.get("no_org"):
            entries = [_gateway_entry("gw-notify-check", organization.id, metadata={})]
        else:
            entries = [
                _gateway_entry(
                    "gw-notify-check", organization.id, source=entry_fields["source"]
                )
            ]
        client = _gateway(entries)
        with patch(GATEWAY_CLIENT, return_value=client):
            with structlog.testing.capture_logs() as logs:
                with django_capture_on_commit_callbacks(execute=True):
                    auth_bridge.delete_key(key)

        client.list_keys.assert_called_once_with()
        client.revoke_key.assert_not_called()
        (skipped,) = _events(logs, "api_key_delete_gateway_revoke_skipped")
        assert set(skipped) == {"event", "log_level", "key_id", "gateway_key_id"}
        assert skipped["key_id"] == str(key.id)
        assert skipped["gateway_key_id"] == "gw-notify-check"
        (row,) = _stored("gw-notify-check")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True

    @pytest.mark.parametrize("stage", ["constructor", "list", "revoke"])
    @pytest.mark.parametrize(
        "error",
        [
            GatewayClientError("synthetic-marker-7c1e gateway body", status_code=500),
            RuntimeError("synthetic-marker-7c1e unexpected"),
        ],
    )
    def test_a_failed_notify_leaves_the_key_revoked_and_deleted(
        self, organization, stage, error, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-notify-fails")
        client = _gateway([_gateway_entry("gw-notify-fails", organization.id)])
        if stage == "list":
            client.list_keys.side_effect = error
        elif stage == "revoke":
            client.revoke_key.side_effect = error
        factory = {"side_effect": error} if stage == "constructor" else {}
        factory.setdefault("return_value", client)
        with patch(GATEWAY_CLIENT, **factory):
            with structlog.testing.capture_logs() as logs:
                with django_capture_on_commit_callbacks(execute=True):
                    auth_bridge.delete_key(key)

        (row,) = _stored("gw-notify-fails")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True
        assert row.deleted_at is not None
        (failure,) = _events(logs, "api_key_delete_gateway_revoke_failed")
        assert failure["log_level"] == "warning"
        assert set(failure) == {"event", "log_level", "key_id", "gateway_key_id"}
        assert failure["key_id"] == str(key.id)
        assert failure["gateway_key_id"] == "gw-notify-fails"
        assert "synthetic-marker-7c1e" not in repr(logs)
        assert "sk-agentcc-s" not in repr(logs)


class TestDeleteKeyEndpoint:
    def test_delete_returns_no_content_and_revokes_after_commit(
        self, auth_client, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-endpoint-delete")
        client = _gateway([_gateway_entry("gw-endpoint-delete", organization.id)])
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
        client = _gateway([_gateway_entry("gw-endpoint-refused", organization.id)])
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
        client = _gateway([_gateway_entry("gw-endpoint-foreign", other_org.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                response = auth_client.delete(f"/agentcc/api-keys/{foreign.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        client.list_keys.assert_not_called()
        client.revoke_key.assert_not_called()
        (row,) = _stored("gw-endpoint-foreign")
        assert row.status == AgentccAPIKey.ACTIVE
        assert row.deleted is False


class TestAdminDelete:
    @staticmethod
    def _model_admin():
        return django_admin.site._registry[AgentccAPIKey]

    @staticmethod
    def _request(user):
        request = RequestFactory().post("/")
        request.user = user
        return request

    def test_admin_delete_keeps_a_revoked_tombstone(
        self, organization, user, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-admin-one")
        client = _gateway([_gateway_entry("gw-admin-one", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                self._model_admin().delete_model(self._request(user), key)

        (row,) = _stored("gw-admin-one")
        assert row.id == key.id
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True
        assert row.deleted_at is not None
        client.revoke_key.assert_called_once_with("gw-admin-one")

        sync_client = _gateway([_gateway_entry("gw-admin-one", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=sync_client):
            auth_bridge.sync_keys(org=organization)
        assert _live("gw-admin-one") == []
        assert len(_stored("gw-admin-one")) == 1

    def test_admin_bulk_delete_keeps_revoked_tombstones(
        self, organization, user, django_capture_on_commit_callbacks
    ):
        first = _key(organization, "gw-admin-bulk-a")
        second = _key(organization, "gw-admin-bulk-b")
        kept = _key(organization, "gw-admin-bulk-kept")
        client = _gateway(
            [
                _gateway_entry("gw-admin-bulk-a", organization.id),
                _gateway_entry("gw-admin-bulk-b", organization.id),
                _gateway_entry("gw-admin-bulk-kept", organization.id),
            ]
        )
        queryset = AgentccAPIKey.no_workspace_objects.filter(
            pk__in=[first.id, second.id]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                self._model_admin().delete_queryset(self._request(user), queryset)

        for gateway_key_id, key in (
            ("gw-admin-bulk-a", first),
            ("gw-admin-bulk-b", second),
        ):
            (row,) = _stored(gateway_key_id)
            assert row.id == key.id
            assert row.status == AgentccAPIKey.REVOKED
            assert row.deleted is True
            assert row.deleted_at is not None
        assert sorted(call.args[0] for call in client.revoke_key.call_args_list) == [
            "gw-admin-bulk-a",
            "gw-admin-bulk-b",
        ]
        kept.refresh_from_db()
        assert kept.status == AgentccAPIKey.ACTIVE
        assert kept.deleted is False

        sync_client = _gateway(
            [
                _gateway_entry("gw-admin-bulk-a", organization.id),
                _gateway_entry("gw-admin-bulk-b", organization.id),
            ]
        )
        with patch(GATEWAY_CLIENT, return_value=sync_client):
            auth_bridge.sync_keys(org=organization)
        assert _live("gw-admin-bulk-a") == []
        assert _live("gw-admin-bulk-b") == []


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

    @pytest.mark.parametrize(
        "source, heals", [("sync", True), ("config", False), (None, False)]
    )
    def test_a_deleted_row_left_active_still_withdraws_its_key(
        self, organization, source, heals
    ):
        deleted = _key(organization, "gw-deleted-active", deleted=True)
        assert deleted.status == AgentccAPIKey.ACTIVE
        client = _gateway(
            [_gateway_entry("gw-deleted-active", organization.id, source=source)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        assert _live("gw-deleted-active") == []
        (row,) = _stored("gw-deleted-active")
        assert row.id == deleted.id
        assert row.deleted is True
        if heals:
            client.revoke_key.assert_called_once_with("gw-deleted-active")
        else:
            client.revoke_key.assert_not_called()
        client.import_keys.assert_not_called()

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

    @pytest.mark.parametrize(
        "source, heals", [("sync", True), ("config", False), (None, False)]
    )
    @pytest.mark.parametrize("deleted_prefix", ["sk-agentcc-s...", "sk-agentcc-x..."])
    def test_revoked_live_and_deleted_rows_heal_only_control_plane_keys(
        self, organization, source, heals, deleted_prefix
    ):
        _deleted_key(organization, "gw-both-revoked", key_prefix=deleted_prefix)
        _key(organization, "gw-both-revoked", status=AgentccAPIKey.REVOKED)
        client = _gateway(
            [_gateway_entry("gw-both-revoked", organization.id, source=source)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        if heals:
            client.revoke_key.assert_called_once_with("gw-both-revoked")
        else:
            client.revoke_key.assert_not_called()
        rows = _stored("gw-both-revoked")
        assert sorted(row.deleted for row in rows) == [False, True]
        assert {row.status for row in rows} == {AgentccAPIKey.REVOKED}

    @pytest.mark.parametrize(
        "source, heals", [("sync", True), ("config", False), (None, False)]
    )
    def test_a_revoked_live_key_is_revoked_only_from_the_control_plane(
        self, organization, source, heals
    ):
        revoked = _key(organization, "gw-live-revoked", status=AgentccAPIKey.REVOKED)
        client = _gateway(
            [_gateway_entry("gw-live-revoked", organization.id, source=source)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        if heals:
            client.revoke_key.assert_called_once_with("gw-live-revoked")
        else:
            client.revoke_key.assert_not_called()
        (row,) = _stored("gw-live-revoked")
        assert row.id == revoked.id
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is False

    @pytest.mark.parametrize(
        "source, heals", [("sync", True), ("config", False), (None, False)]
    )
    def test_an_all_orgs_sync_revokes_only_control_plane_keys(
        self, organization, source, heals
    ):
        # With no org given and no org_id on the gateway entry, the revoked
        # row is matched by ID alone.
        _key(organization, "gw-no-org-revoked", status=AgentccAPIKey.REVOKED)
        client = _gateway(
            [
                _gateway_entry(
                    "gw-no-org-revoked", organization.id, source=source, metadata={}
                )
            ]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=None)

        if heals:
            client.revoke_key.assert_called_once_with("gw-no-org-revoked")
        else:
            client.revoke_key.assert_not_called()
        (row,) = _stored("gw-no-org-revoked")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is False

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
        failing = _gateway([_gateway_entry("gw-delete-then-sync", organization.id)])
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

    @pytest.mark.parametrize("foreign_first", [False, True])
    @pytest.mark.parametrize(
        "foreign_status", [AgentccAPIKey.ACTIVE, AgentccAPIKey.REVOKED]
    )
    def test_another_orgs_live_key_wins_over_this_orgs_deleted_key(
        self, organization, foreign_first, foreign_status
    ):
        other_org = Organization.objects.create(name="Synthetic Foreign Org 2")
        if foreign_first:
            foreign = _key(other_org, "gw-foreign-and-deleted", status=foreign_status)
            _deleted_key(organization, "gw-foreign-and-deleted")
        else:
            _deleted_key(organization, "gw-foreign-and-deleted")
            foreign = _key(other_org, "gw-foreign-and-deleted", status=foreign_status)
        client = _gateway([_gateway_entry("gw-foreign-and-deleted", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_not_called()
        (live,) = _live("gw-foreign-and-deleted")
        assert live.id == foreign.id
        assert live.organization_id == other_org.id
        assert live.status == foreign_status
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

    def test_a_refused_revoke_does_not_stop_the_rest_of_sync(self, organization):
        _deleted_key(organization, "gw-gone-a")
        _deleted_key(organization, "gw-gone-b")
        _key(organization, "gw-lost", key_hash="a" * 64)
        client = _gateway(
            [
                _gateway_entry("gw-gone-a", organization.id),
                _gateway_entry("gw-fresh", organization.id),
                _gateway_entry("gw-gone-b", organization.id),
            ]
        )

        def revoke(gateway_key_id):
            if gateway_key_id == "gw-gone-a":
                raise GatewayClientError(
                    "Gateway returned 404: synthetic-marker-4b2d", status_code=404
                )
            return {}

        client.revoke_key.side_effect = revoke
        client.import_keys.return_value = {"received": 1, "loaded": 1}
        with patch(GATEWAY_CLIENT, return_value=client):
            with structlog.testing.capture_logs() as logs:
                auth_bridge.sync_keys(org=organization)

        assert sorted(call.args[0] for call in client.revoke_key.call_args_list) == [
            "gw-gone-a",
            "gw-gone-b",
        ]
        assert _live("gw-gone-a") == []
        assert _live("gw-gone-b") == []
        assert len(_live("gw-fresh")) == 1
        (pushed,), _ = client.import_keys.call_args
        assert [entry["id"] for entry in pushed] == ["gw-lost"]
        (failure,) = _events(logs, "sync_keys_revoke_failed")
        assert failure["log_level"] == "warning"
        assert set(failure) == {"event", "log_level", "gateway_key_id"}
        assert failure["gateway_key_id"] == "gw-gone-a"
        assert "synthetic-marker-4b2d" not in repr(logs)
