"""Deleting an API key revokes it for good, and Sync never brings it back."""

from unittest.mock import MagicMock, patch

import pytest
import structlog
from django.contrib import admin as django_admin
from django.contrib import messages
from django.contrib.messages.storage.cookie import CookieStorage
from django.db import transaction
from django.test import RequestFactory
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.services.auth_bridge import GatewayRevokeOutcome
from agentcc.services.gateway_client import GatewayClientError
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = pytest.mark.django_db

GATEWAY_CLIENT = "agentcc.services.auth_bridge.get_gateway_client"
UNCONFIRMED = "Key record deleted; gateway confirmation pending."
CONFIG_MANAGED = (
    "The gateway loads this key from its own configuration; remove it there."
)


def _committing_delete(capture_on_commit_callbacks):
    """``delete_key`` as it runs with no outer transaction: the gateway is
    asked as soon as the delete commits, before the call returns. Tests run
    inside a transaction, so the commit callbacks are run here instead."""
    real_delete_key = auth_bridge.delete_key

    def delete(api_key):
        with capture_on_commit_callbacks(execute=True):
            result = real_delete_key(api_key)
        return result

    return delete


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
                returned, outcome = auth_bridge.delete_key(key)
                client.list_keys.assert_not_called()
                client.revoke_key.assert_not_called()
                # Inside an outer transaction the gateway has not been asked.
                assert outcome.state == GatewayRevokeOutcome.PENDING
                assert outcome.confirmed is False

        assert returned is key
        assert len(callbacks) == 1
        client.list_keys.assert_called_once_with()
        client.revoke_key.assert_called_once_with("gw-delete")
        assert outcome.state == GatewayRevokeOutcome.CONFIRMED
        assert outcome.confirmed is True
        assert outcome.reason is None
        ((status_seen, deleted_seen, deleted_at_seen),) = seen_at_notify
        assert status_seen == AgentccAPIKey.REVOKED
        assert deleted_seen is True
        assert deleted_at_seen is not None

    def test_a_rolled_back_delete_tells_the_gateway_nothing(
        self, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-rollback")
        client = _gateway([_gateway_entry("gw-rollback", organization.id)])
        outcomes = []
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                with pytest.raises(RuntimeError, match="rollback"):
                    with transaction.atomic():
                        outcomes.append(auth_bridge.delete_key(key)[1])
                        raise RuntimeError("rollback")

        assert callbacks == []
        client.list_keys.assert_not_called()
        client.revoke_key.assert_not_called()
        (outcome,) = outcomes
        assert outcome.state == GatewayRevokeOutcome.PENDING
        assert outcome.confirmed is False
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
                    _, outcome = auth_bridge.delete_key(key)

        client.list_keys.assert_called_once_with()
        client.revoke_key.assert_not_called()
        assert outcome.confirmed is False
        if entry_fields.get("source") == "config":
            assert outcome.state == GatewayRevokeOutcome.CONFIG_MANAGED
            assert outcome.reason == CONFIG_MANAGED
        else:
            assert outcome.state == GatewayRevokeOutcome.SKIPPED
            assert outcome.reason is None
        (skipped,) = _events(logs, "api_key_delete_gateway_revoke_skipped")
        assert set(skipped) == {"event", "log_level", "key_id", "gateway_key_id"}
        assert skipped["key_id"] == str(key.id)
        assert skipped["gateway_key_id"] == "gw-notify-check"
        (row,) = _stored("gw-notify-check")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True

    @pytest.mark.parametrize("metadata", ["other-org", "no-org"])
    def test_a_config_key_of_no_or_another_org_gets_no_config_reason(
        self, organization, metadata, django_capture_on_commit_callbacks
    ):
        other_org = Organization.objects.create(name="Synthetic Config Org")
        key = _key(organization, "gw-config-mismatch")
        fields = {"metadata": {}} if metadata == "no-org" else {}
        entry_org = other_org.id if metadata == "other-org" else organization.id
        client = _gateway(
            [_gateway_entry("gw-config-mismatch", entry_org, source="config", **fields)]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                _, outcome = auth_bridge.delete_key(key)

        client.revoke_key.assert_not_called()
        assert outcome.state == GatewayRevokeOutcome.SKIPPED
        assert outcome.confirmed is False
        assert outcome.reason is None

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
                    _, outcome = auth_bridge.delete_key(key)

        assert outcome.state == GatewayRevokeOutcome.FAILED
        assert outcome.confirmed is False
        assert outcome.reason is None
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
    def test_delete_returns_no_content_once_the_gateway_confirms(
        self, auth_client, organization, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-endpoint-delete")
        client = _gateway([_gateway_entry("gw-endpoint-delete", organization.id)])
        delete = _committing_delete(django_capture_on_commit_callbacks)
        with patch(GATEWAY_CLIENT, return_value=client):
            with patch.object(auth_bridge, "delete_key", side_effect=delete):
                response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert response.content == b""
        client.revoke_key.assert_called_once_with("gw-endpoint-delete")
        (row,) = _stored("gw-endpoint-delete")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True
        listed = auth_client.get("/agentcc/api-keys/").json()["result"]
        assert str(key.id) not in {item["id"] for item in listed}

    @pytest.mark.parametrize(
        "gateway, reason",
        [
            pytest.param("refused-gateway-error", None, id="gateway-refuses"),
            pytest.param("refused-unexpected", None, id="unexpected-error"),
            pytest.param("unlisted", None, id="not-listed"),
            pytest.param("other-org", None, id="other-org-metadata"),
            pytest.param("config", CONFIG_MANAGED, id="config-source"),
        ],
    )
    def test_delete_warns_when_the_gateway_does_not_confirm(
        self,
        auth_client,
        organization,
        gateway,
        reason,
        django_capture_on_commit_callbacks,
    ):
        other_org = Organization.objects.create(name="Synthetic Endpoint Org")
        key = _key(organization, "gw-endpoint-warn")
        if gateway == "unlisted":
            entries = [_gateway_entry("gw-some-other-id", organization.id)]
        elif gateway == "other-org":
            entries = [_gateway_entry("gw-endpoint-warn", other_org.id)]
        elif gateway == "config":
            entries = [
                _gateway_entry("gw-endpoint-warn", organization.id, source="config")
            ]
        else:
            entries = [_gateway_entry("gw-endpoint-warn", organization.id)]
        client = _gateway(entries)
        if gateway == "refused-gateway-error":
            client.revoke_key.side_effect = GatewayClientError(
                "synthetic-marker-9e3a gateway body", 503
            )
        elif gateway == "refused-unexpected":
            client.revoke_key.side_effect = RuntimeError("synthetic-marker-9e3a")
        delete = _committing_delete(django_capture_on_commit_callbacks)
        with patch(GATEWAY_CLIENT, return_value=client):
            with patch.object(auth_bridge, "delete_key", side_effect=delete):
                response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_200_OK
        expected = {"warning": UNCONFIRMED}
        if reason:
            expected["reason"] = reason
        assert response.json()["result"] == expected
        assert "synthetic-marker-9e3a" not in response.content.decode()
        assert "sk-agentcc-s" not in response.content.decode()
        (row,) = _stored("gw-endpoint-warn")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True
        assert row.deleted_at is not None

    def test_delete_inside_an_open_transaction_is_not_reported_as_confirmed(
        self, auth_client, organization, django_capture_on_commit_callbacks
    ):
        # The test's own transaction stays open across the request, as an
        # outer transaction would: the gateway is asked only after the
        # response is built, so the response must not claim it confirmed.
        key = _key(organization, "gw-endpoint-pending")
        client = _gateway([_gateway_entry("gw-endpoint-pending", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")
                client.revoke_key.assert_not_called()

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == {"warning": UNCONFIRMED}
        client.revoke_key.assert_called_once_with("gw-endpoint-pending")
        (row,) = _stored("gw-endpoint-pending")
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
        request._messages = CookieStorage(request)
        return request

    @staticmethod
    def _messages(request):
        return [(message.level, message.message) for message in request._messages]

    def test_admin_delete_keeps_a_revoked_tombstone(
        self, organization, user, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-admin-one")
        client = _gateway([_gateway_entry("gw-admin-one", organization.id)])
        request = self._request(user)
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                self._model_admin().delete_model(request, key)
                client.revoke_key.assert_not_called()

        # The admin's delete page holds a transaction open around
        # delete_model, as the test's does: the gateway is asked only after
        # it returns, so the page says confirmation is pending.
        assert self._messages(request) == [(messages.WARNING, UNCONFIRMED)]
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
        request = self._request(user)
        with patch(GATEWAY_CLIENT, return_value=client):
            with django_capture_on_commit_callbacks(execute=True):
                self._model_admin().delete_queryset(request, queryset)

        # The test's transaction is still open when delete_queryset returns.
        assert self._messages(request) == [(messages.WARNING, UNCONFIRMED)]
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

    @pytest.mark.parametrize("bulk", [False, True])
    def test_admin_delete_shows_no_warning_once_the_gateway_confirms(
        self, organization, user, bulk, django_capture_on_commit_callbacks
    ):
        key = _key(organization, "gw-admin-confirmed")
        client = _gateway([_gateway_entry("gw-admin-confirmed", organization.id)])
        request = self._request(user)
        delete = _committing_delete(django_capture_on_commit_callbacks)
        with patch(GATEWAY_CLIENT, return_value=client):
            with patch.object(auth_bridge, "delete_key", side_effect=delete):
                if bulk:
                    self._model_admin().delete_queryset(
                        request,
                        AgentccAPIKey.no_workspace_objects.filter(pk=key.id),
                    )
                else:
                    self._model_admin().delete_model(request, key)

        client.revoke_key.assert_called_once_with("gw-admin-confirmed")
        assert self._messages(request) == []
        (row,) = _stored("gw-admin-confirmed")
        assert row.status == AgentccAPIKey.REVOKED
        assert row.deleted is True

    @pytest.mark.parametrize("bulk", [False, True])
    @pytest.mark.parametrize(
        "gateway, reason",
        [
            pytest.param("refused", None, id="gateway-refuses"),
            pytest.param("config", CONFIG_MANAGED, id="config-source"),
        ],
    )
    def test_admin_delete_warns_when_the_gateway_does_not_confirm(
        self,
        organization,
        user,
        bulk,
        gateway,
        reason,
        django_capture_on_commit_callbacks,
    ):
        key = _key(organization, "gw-admin-warn")
        confirmed = _key(organization, "gw-admin-warn-ok")
        client = _gateway(
            [
                _gateway_entry(
                    "gw-admin-warn",
                    organization.id,
                    source="config" if gateway == "config" else "sync",
                ),
                _gateway_entry("gw-admin-warn-ok", organization.id),
            ]
        )
        if gateway == "refused":

            def revoke(gateway_key_id):
                if gateway_key_id == "gw-admin-warn":
                    raise GatewayClientError("synthetic-marker-5f1b", 503)
                return {}

            client.revoke_key.side_effect = revoke
        request = self._request(user)
        delete = _committing_delete(django_capture_on_commit_callbacks)
        with patch(GATEWAY_CLIENT, return_value=client):
            with patch.object(auth_bridge, "delete_key", side_effect=delete):
                if bulk:
                    self._model_admin().delete_queryset(
                        request,
                        AgentccAPIKey.no_workspace_objects.filter(
                            pk__in=[key.id, confirmed.id]
                        ),
                    )
                else:
                    self._model_admin().delete_model(request, key)

        expected = [(messages.WARNING, UNCONFIRMED)]
        if reason:
            expected.append((messages.WARNING, reason))
        assert self._messages(request) == expected
        assert "synthetic-marker-5f1b" not in repr(self._messages(request))
        deleted_ids = ["gw-admin-warn"]
        if bulk:
            deleted_ids.append("gw-admin-warn-ok")
        for gateway_key_id in deleted_ids:
            (row,) = _stored(gateway_key_id)
            assert row.status == AgentccAPIKey.REVOKED
            assert row.deleted is True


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

    @pytest.mark.parametrize(
        "gateway_status, live_status",
        [
            ("active", AgentccAPIKey.ACTIVE),
            ("revoked", AgentccAPIKey.REVOKED),
        ],
    )
    def test_a_new_live_key_under_a_deleted_id_follows_the_gateway(
        self, organization, gateway_status, live_status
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
        assert rows[live.id].status == live_status
        assert rows[live.id].name == "new-live-key"

    def test_a_gateway_revoke_of_a_replacement_key_is_recorded_despite_a_tombstone(
        self, organization
    ):
        # An older gateway reissued the ID: the old key is deleted here and a
        # new key of the same org now holds the ID. Both have stored hashes,
        # so the new key is one the gateway would load back.
        tombstone = _deleted_key(organization, "gw-replaced", key_hash="a" * 64)
        replacement = _key(
            organization, "gw-replaced", name="replacement", key_hash="b" * 64
        )
        loadable = auth_bridge.gateway_loadable_keys(organization)
        assert loadable.filter(id=replacement.id).exists()
        client = _gateway(
            [_gateway_entry("gw-replaced", organization.id, status="revoked")]
        )
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_not_called()
        client.import_keys.assert_not_called()
        replacement.refresh_from_db()
        assert replacement.status == AgentccAPIKey.REVOKED
        assert replacement.deleted is False
        loadable = auth_bridge.gateway_loadable_keys(organization)
        assert not loadable.filter(id=replacement.id).exists()
        everyones = auth_bridge.gateway_loadable_keys()
        assert not everyones.filter(gateway_key_id="gw-replaced").exists()
        tombstone.refresh_from_db()
        assert tombstone.deleted is True
        assert tombstone.status == AgentccAPIKey.REVOKED
        assert tombstone.key_hash == "a" * 64
        assert len(_stored("gw-replaced")) == 2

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

    @pytest.mark.parametrize(
        "foreign_status", [AgentccAPIKey.REVOKED, AgentccAPIKey.ACTIVE]
    )
    def test_another_orgs_tombstone_does_not_withdraw_this_orgs_key(
        self, organization, foreign_status
    ):
        # Only the other org deleted a key under this ID; this org has no row.
        other_org = Organization.objects.create(name="Synthetic Foreign Org 3")
        tombstone = _key(
            other_org,
            "gw-foreign-tombstone",
            name="foreign-tombstone",
            status=foreign_status,
            deleted=True,
        )
        client = _gateway([_gateway_entry("gw-foreign-tombstone", organization.id)])
        with patch(GATEWAY_CLIENT, return_value=client):
            auth_bridge.sync_keys(org=organization)

        client.revoke_key.assert_not_called()
        (live,) = _live("gw-foreign-tombstone")
        assert live.id != tombstone.id
        assert live.organization_id == organization.id
        assert live.status == AgentccAPIKey.ACTIVE
        rows = {row.id: row for row in _stored("gw-foreign-tombstone")}
        assert set(rows) == {tombstone.id, live.id}
        foreign = rows[tombstone.id]
        assert foreign.organization_id == other_org.id
        assert foreign.status == foreign_status
        assert foreign.deleted is True
        assert foreign.deleted_at == tombstone.deleted_at
        assert foreign.name == "foreign-tombstone"
        assert foreign.updated_at == tombstone.updated_at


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
