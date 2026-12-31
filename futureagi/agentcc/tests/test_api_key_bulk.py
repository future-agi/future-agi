"""Bulk API-key sync endpoint: expires_at wire format and expired-key filtering."""

import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey
from agentcc.serializers.contracts import (
    APIKeyBulkItemSerializer,
    APIKeyBulkResponseSerializer,
)
from agentcc.services.auth_bridge import (
    BULK_KEY_VALUE_FIELDS,
    BulkKeyRow,
    gateway_key_payload,
)
from agentcc.views.api_key_bulk import APIKeyBulkView
from tfc import routers

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def set_agentcc_admin_token():
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        yield


@pytest.fixture
def admin_client():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


def _make_key(organization, workspace, gateway_key_id, key_hash, expires_at):
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        organization=organization,
        workspace=workspace,
        key_hash=key_hash,
        status=AgentccAPIKey.ACTIVE,
        expires_at=expires_at,
    )


class TestAPIKeyBulkExpiresAt:
    def test_future_and_null_expiry_are_serialized_on_the_wire(
        self, admin_client, organization, workspace
    ):
        future = timezone.now() + timedelta(days=7)
        _make_key(organization, workspace, "gw-expiring", "a" * 64, future)
        _make_key(organization, workspace, "gw-perpetual", "b" * 64, None)

        response = admin_client.get("/agentcc/api-keys/bulk/")
        assert response.status_code == status.HTTP_200_OK

        # Assert on the rendered JSON the gateway actually receives, not the
        # pre-render Python datetime.
        by_id = {item["id"]: item for item in response.json()["result"]}

        # Future-expiry key: expires_at is an ISO 8601 string the gateway can
        # parse as RFC3339 (DRF renders aware datetimes with a 'Z'/offset).
        expiring = by_id["gw-expiring"]["expires_at"]
        assert isinstance(expiring, str)
        parsed = datetime.fromisoformat(expiring.replace("Z", "+00:00"))
        assert parsed.tzinfo is not None  # must be timezone-aware

        # Null expiry stays null (never-expiring keys).
        assert by_id["gw-perpetual"]["expires_at"] is None

    def test_expired_keys_are_not_shipped(self, admin_client, organization, workspace):
        past = timezone.now() - timedelta(days=1)
        _make_key(organization, workspace, "gw-expired", "c" * 64, past)
        _make_key(organization, workspace, "gw-live", "d" * 64, None)

        ids = {
            item["id"]
            for item in admin_client.get("/agentcc/api-keys/bulk/").json()["result"]
        }

        assert "gw-expired" not in ids  # filtered at the query level
        assert "gw-live" in ids

    def test_active_keys_of_a_deleted_workspace_are_still_shipped(
        self, admin_client, organization, user
    ):
        # The gateway drops every key this list leaves out, so a key that
        # applications still use stays on it after its workspace was deleted.
        closed = Workspace.no_workspace_objects.create(
            name="Deleted workspace",
            organization=organization,
            is_default=False,
            is_active=False,
            created_by=user,
        )
        _make_key(organization, closed, "gw-in-use", "1" * 64, None)
        revoked = _make_key(organization, closed, "gw-revoked", "2" * 64, None)
        revoked.status = AgentccAPIKey.REVOKED
        revoked.save(update_fields=["status"])

        body = admin_client.get("/agentcc/api-keys/bulk/").json()

        ids = {item["id"] for item in body["result"]}
        assert "gw-in-use" in ids
        assert "gw-revoked" not in ids


class TestAPIKeyBulkPayload:
    def test_restored_keys_keep_their_id_prefix_and_org(
        self, admin_client, organization, workspace
    ):
        key = _make_key(organization, workspace, "key_2", "e" * 64, None)
        key.key_prefix = "sk-agentcc-e..."
        key.save(update_fields=["key_prefix"])

        (item,) = [
            item
            for item in admin_client.get("/agentcc/api-keys/bulk/").json()["result"]
            if item["id"] == "key_2"
        ]

        assert item["key_hash"] == "e" * 64
        assert item["key_prefix"] == "sk-agentcc-e..."
        assert item["metadata"]["org_id"] == str(organization.id)

    def test_bulk_sync_carries_the_stored_created_at(
        self, admin_client, organization, workspace
    ):
        key = _make_key(organization, workspace, "key_created", "9" * 64, None)
        key.refresh_from_db()

        (item,) = [
            item
            for item in admin_client.get("/agentcc/api-keys/bulk/").json()["result"]
            if item["id"] == "key_created"
        ]

        sent = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
        assert sent == key.created_at

    def test_every_field_served_is_declared(
        self, admin_client, organization, workspace
    ):
        key = _make_key(organization, workspace, "key_3", "f" * 64, None)
        # A key inside a rotation grace period serves every declared field,
        # the optional rotation fields included (TH-14033).
        key.previous_key_hash = "0" * 64
        key.previous_key_expires_at = timezone.now() + timedelta(hours=1)
        key.save(update_fields=["previous_key_hash", "previous_key_expires_at"])

        body = admin_client.get("/agentcc/api-keys/bulk/").json()

        for item in body["result"]:
            assert set(item) == set(APIKeyBulkItemSerializer().fields) - {"key_type"}
            assert "key_type" not in item
        assert set(body) <= set(APIKeyBulkResponseSerializer().fields)
        response = APIKeyBulkResponseSerializer(data=body)
        assert response.is_valid(), response.errors

    def test_bulk_key_row_projects_all_gateway_payload_fields(self):
        org_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        user_id = uuid.uuid4()
        row = BulkKeyRow(
            id=uuid.uuid4(),
            gateway_key_id="gw-row-1",
            name="row-key",
            owner="owner@example.com",
            key_hash="a" * 64,
            key_prefix="sk-row...",
            allowed_models=["gpt-4o"],
            allowed_providers=["openai"],
            metadata={"env": "prod"},
            metadata_enforcement="reject",
            created_at=None,
            expires_at=None,
            organization_id=org_id,
            workspace_id=workspace_id,
            user_id=user_id,
            previous_key_hash="b" * 64,
            previous_key_expires_at=timezone.now() + timedelta(hours=1),
            is_platform_key=False,
        )

        assert set(BulkKeyRow.__slots__) == set(BULK_KEY_VALUE_FIELDS)
        payload = gateway_key_payload(row)
        assert set(payload) == set(APIKeyBulkItemSerializer().fields) - {"key_type"}
        assert "key_type" not in payload
        assert payload["metadata"]["org_id"] == str(org_id)
        assert payload["metadata"]["workspace_id"] == str(workspace_id)
        assert payload["metadata"]["user_id"] == str(user_id)
        assert payload["metadata_enforcement"] == "reject"


class TestAPIKeyBulkComplete:
    """The gateway may drop every synced key only on a complete, empty list."""

    def test_full_list_is_marked_complete(self, admin_client, organization, workspace):
        _make_key(organization, workspace, "key_complete", "1" * 64, None)

        response = admin_client.get("/agentcc/api-keys/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True
        assert body["complete"] is True
        assert "key_complete" in {item["id"] for item in body["result"]}

    def test_no_keys_is_an_empty_list_marked_complete(self, admin_client, db):
        assert not AgentccAPIKey.no_workspace_objects.exists()

        response = admin_client.get("/agentcc/api-keys/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["result"] == []
        assert body["complete"] is True
        assert APIKeyBulkResponseSerializer(data=body).is_valid()

    def test_live_key_without_a_hash_leaves_the_marker_out(
        self, admin_client, organization, workspace
    ):
        # The gateway loads keys by hash only, so a live key with no stored
        # hash is not in the list, and the list is then not every key the
        # control plane holds. The keys with a hash are still served.
        _make_key(organization, workspace, "key_no_hash", "", None)
        _make_key(organization, workspace, "key_hashed", "3" * 64, None)

        response = admin_client.get("/agentcc/api-keys/bulk/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True
        ids = {item["id"] for item in body["result"]}
        assert "key_no_hash" not in ids
        assert "key_hashed" in ids
        assert "complete" not in body
        assert APIKeyBulkResponseSerializer(data=body).is_valid()

    def test_live_key_without_a_hash_in_another_org_leaves_the_marker_out(
        self, admin_client, organization, workspace
    ):
        # The export covers every organization, so a hashless key anywhere
        # counts.
        other_org = Organization.objects.create(name="Other Bulk Org")
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="key_other_no_hash",
            name="key_other_no_hash",
            organization=other_org,
            key_hash="",
            status=AgentccAPIKey.ACTIVE,
        )

        body = admin_client.get("/agentcc/api-keys/bulk/").json()

        assert "key_other_no_hash" not in {item["id"] for item in body["result"]}
        assert "complete" not in body

    @pytest.mark.parametrize(
        "row",
        [
            {"status": AgentccAPIKey.REVOKED},
            {"deleted": True},
            {"expires_at_offset": timedelta(days=-1)},
        ],
        ids=["revoked", "deleted", "expired"],
    )
    def test_hashless_key_that_is_not_live_keeps_the_marker(
        self, admin_client, organization, workspace, row
    ):
        # Only a live key counts: a revoked, deleted or expired one is not a
        # key the gateway should hold, with or without a hash.
        offset = row.get("expires_at_offset")
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="key_not_live_no_hash",
            name="key_not_live_no_hash",
            organization=organization,
            workspace=workspace,
            key_hash="",
            status=row.get("status", AgentccAPIKey.ACTIVE),
            deleted=row.get("deleted", False),
            expires_at=timezone.now() + offset if offset else None,
        )

        body = admin_client.get("/agentcc/api-keys/bulk/").json()

        assert "key_not_live_no_hash" not in {item["id"] for item in body["result"]}
        assert body["complete"] is True

    def test_export_and_eligibility_queries_read_the_primary(
        self, organization, workspace
    ):
        # Every query the view runs on the key table runs inside
        # force_primary, so neither the list nor the check for hashless keys
        # can read a lagging replica. The view is called without middleware,
        # so every such query is the view's own; the router has no replica in
        # tests, so the pin is checked while each query runs.
        _make_key(organization, workspace, "key_primary", "4" * 64, None)
        key_table = AgentccAPIKey._meta.db_table
        seen = []

        def record(execute, sql, params, many, context):
            if key_table in sql:
                seen.append((sql, routers._is_force_primary()))
            return execute(sql, params, many, context)

        request = APIRequestFactory().get(
            "/agentcc/api-keys/bulk/", HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}"
        )
        with connection.execute_wrapper(record):
            response = APIKeyBulkView.as_view()(request)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["complete"] is True
        assert len(seen) == 1  # payload and marker derive from the same rows
        assert all(pinned for _, pinned in seen), [
            sql for sql, pinned in seen if not pinned
        ]
        assert not routers._is_force_primary()  # the pin ends with the view

    def test_hash_added_after_snapshot_cannot_mark_an_omitted_key_complete(
        self, admin_client, organization, workspace
    ):
        from agentcc.services.auth_bridge import gateway_key_payload

        _make_key(organization, workspace, "key_late_hash", "", None)
        _make_key(organization, workspace, "key_in_snapshot", "5" * 64, None)
        changed = []

        def populate_hash_after_read(key):
            # Deterministic interleaving: both implementations have read their
            # export rows, but the old second eligibility query has not run.
            changed.append(
                AgentccAPIKey.no_workspace_objects.filter(
                    gateway_key_id="key_late_hash", key_hash=""
                ).update(key_hash="6" * 64)
            )
            return gateway_key_payload(key)

        with patch(
            "agentcc.views.api_key_bulk.gateway_key_payload",
            side_effect=populate_hash_after_read,
        ):
            response = admin_client.get("/agentcc/api-keys/bulk/")

        assert response.status_code == status.HTTP_200_OK
        assert changed == [1]
        body = response.json()
        assert {item["id"] for item in body["result"]} == {"key_in_snapshot"}
        assert "complete" not in body
        # A subsequent coherent export includes both keys and is complete.
        fresh = admin_client.get("/agentcc/api-keys/bulk/").json()
        assert {item["id"] for item in fresh["result"]} == {
            "key_in_snapshot",
            "key_late_hash",
        }
        assert fresh["complete"] is True

    def test_failed_export_is_never_marked_complete(
        self, admin_client, organization, workspace
    ):
        _make_key(organization, workspace, "key_unbuildable", "2" * 64, None)

        with patch(
            "agentcc.views.api_key_bulk.gateway_key_payload",
            side_effect=RuntimeError("synthetic failure"),
        ):
            response = admin_client.get("/agentcc/api-keys/bulk/")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "complete" not in response.json()


class TestAPIKeyBulkPaginationAndQueryShape:
    def test_bulk_export_orders_by_id_and_projects_values(
        self, organization, workspace
    ):
        _make_key(organization, workspace, "key_shape_1", "7" * 64, None)
        key_table = AgentccAPIKey._meta.db_table
        seen = []

        def record(execute, sql, params, many, context):
            if key_table in sql:
                seen.append(sql)
            return execute(sql, params, many, context)

        request = APIRequestFactory().get(
            "/agentcc/api-keys/bulk/", HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}"
        )
        with connection.execute_wrapper(record):
            response = APIKeyBulkView.as_view()(request)

        assert response.status_code == status.HTTP_200_OK
        assert len(seen) == 1
        sql_lower = seen[0].lower()
        assert 'order by "agentcc_api_key"."id" asc' in sql_lower or (
            sql_lower.startswith('select "agentcc_api_key"."id"')
            and "order by 1 asc" in sql_lower
        )
        # The export projects created_at so the gateway keeps it, but never
        # sorts by it.
        assert "created_at" not in sql_lower.rsplit("order by", 1)[-1]
        assert '"last_used_at"' not in sql_lower

    def test_keyset_pagination_traverses_all_live_keys_without_gaps_or_dupes(
        self, admin_client, organization, workspace
    ):
        created_ids = {f"key_page_{i}" for i in range(5)}
        for gid in sorted(created_ids):
            _make_key(organization, workspace, gid, (gid[-1]) * 64, None)

        seen_ids = []
        after_id = None
        pages = 0
        while True:
            url = "/agentcc/api-keys/bulk/?limit=2"
            if after_id:
                url += f"&after_id={after_id}"
            resp = admin_client.get(url)
            assert resp.status_code == status.HTTP_200_OK
            body = resp.json()
            assert APIKeyBulkResponseSerializer(data=body).is_valid()
            assert body["complete"] is True
            seen_ids.extend(item["id"] for item in body["result"])
            pages += 1
            after_id = body.get("next_after_id")
            if not after_id:
                break

        assert pages == 3
        assert len(seen_ids) == len(set(seen_ids))
        assert created_ids <= set(seen_ids)

    def test_keyset_page_with_hashless_key_omits_complete_marker(
        self, admin_client, organization, workspace
    ):
        _make_key(organization, workspace, "key_pg_hash", "8" * 64, None)
        _make_key(organization, workspace, "key_pg_no_hash", "", None)

        complete_flags = []
        after_id = None
        while True:
            url = "/agentcc/api-keys/bulk/?limit=1"
            if after_id:
                url += f"&after_id={after_id}"
            resp = admin_client.get(url)
            assert resp.status_code == status.HTTP_200_OK
            body = resp.json()
            complete_flags.append(body.get("complete") is True)
            after_id = body.get("next_after_id")
            if not after_id:
                break

        assert any(flag is False for flag in complete_flags)
        assert any(flag is True for flag in complete_flags)

    @pytest.mark.parametrize(
        "query",
        [
            "limit=0",
            "limit=-5",
            "limit=5001",
            "limit=abc",
            "after_id=not-a-uuid",
        ],
    )
    def test_invalid_pagination_params_return_400(self, admin_client, query):
        resp = admin_client.get(f"/agentcc/api-keys/bulk/?{query}")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


class TestAPIKeyBulkAndRebuildServerMetadata:
    """EE agent keys and deployment-grant keys must retain server-owned
    scopes and spend budgets across every gateway key rebuild path:
    startup bulk sync, notify_gateway_key_change 404 import, and
    _restore_missing_keys."""

    def _create_key_trio(self, organization, workspace):
        from decimal import Decimal

        from accounts.models.workspace import Workspace
        from agentcc.models.deployment_grant import AgentccDeploymentGrant
        from agentcc.models.ee_agent_key_policy import AgentccEEWorkspacePolicy
        from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey

        default_ws = Workspace.objects.create(
            name="Default Policy WS", organization=organization
        )
        AgentccEEWorkspacePolicy.objects.create(
            organization=organization,
            workspace=workspace,
            agent_key_budget_usd=Decimal("25.50"),
            budget_period=AgentccEEWorkspacePolicy.Period.WEEKLY,
        )

        plain_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-plain-rebuild",
            name="plain-key",
            organization=organization,
            workspace=workspace,
            key_hash="1" * 64,
            status=AgentccAPIKey.ACTIVE,
            metadata={
                "env": "prod",
                "scopes": "forged",
                "budget_limit_usd": "999999",
                "budget_period": "yearly",
            },
        )
        agent_key_custom = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-agent-custom",
            name="agent-key-custom",
            organization=organization,
            workspace=workspace,
            key_hash="2" * 64,
            status=AgentccAPIKey.ACTIVE,
            expires_at=timezone.now() + timedelta(days=30),
            metadata={"scopes": "forged", "budget_limit_usd": "999999"},
        )
        AgentccEEAgentKey.objects.create(
            organization=organization,
            workspace=workspace,
            api_key=agent_key_custom,
        )
        agent_key_default = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-agent-default",
            name="agent-key-default",
            organization=organization,
            workspace=default_ws,
            key_hash="3" * 64,
            status=AgentccAPIKey.ACTIVE,
            expires_at=timezone.now() + timedelta(days=30),
        )
        AgentccEEAgentKey.objects.create(
            organization=organization,
            workspace=default_ws,
            api_key=agent_key_default,
        )
        grant_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-grant-rebuild",
            name="grant-key",
            organization=organization,
            workspace=workspace,
            key_hash="4" * 64,
            status=AgentccAPIKey.ACTIVE,
            expires_at=timezone.now() + timedelta(days=2),
            metadata={
                "scopes": "mcp,models",
                "budget_limit_usd": "999999",
                "budget_period": "monthly",
            },
        )
        AgentccDeploymentGrant.objects.create(
            api_key=grant_key,
            parent_key=agent_key_custom,
            organization=organization,
            workspace=workspace,
            deployment_id="dep/rebuild-1",
            spend_cap_micros=1_250_000,
            expires_at=timezone.now() + timedelta(days=2),
            idempotency_key_sha256="a" * 64,
            request_sha256="b" * 64,
        )
        return plain_key, agent_key_custom, agent_key_default, grant_key

    def test_bulk_sync_preserves_agent_and_grant_scopes_and_budget_in_batch(
        self, admin_client, organization, workspace
    ):
        self._create_key_trio(organization, workspace)

        seen_queries = []

        def record(execute, sql, params, many, context):
            seen_queries.append((sql, routers._is_force_primary()))
            return execute(sql, params, many, context)

        request = APIRequestFactory().get(
            "/agentcc/api-keys/bulk/", HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}"
        )
        with connection.execute_wrapper(record):
            response = APIKeyBulkView.as_view()(request)

        assert response.status_code == status.HTTP_200_OK
        # keys + bindings + policies + grants, plus one query for the hosted authoring
        # key source on the last page (no N+1).
        assert len(seen_queries) == 5
        assert "simulate_harness_authoring_key" in seen_queries[-1][0]
        assert all(pinned for _, pinned in seen_queries)
        assert not routers._is_force_primary()

        wire = admin_client.get("/agentcc/api-keys/bulk/")
        assert wire.status_code == status.HTTP_200_OK
        body = wire.json()
        assert APIKeyBulkResponseSerializer(data=body).is_valid()
        by_id = {item["id"]: item for item in body["result"]}

        plain_meta = by_id["gw-plain-rebuild"]["metadata"]
        assert plain_meta["env"] == "prod"
        assert plain_meta["org_id"] == str(organization.id)
        assert "scopes" not in plain_meta
        assert "budget_limit_usd" not in plain_meta
        assert "budget_period" not in plain_meta

        agent_custom_meta = by_id["gw-agent-custom"]["metadata"]
        assert agent_custom_meta["scopes"] == "mcp,models"
        assert agent_custom_meta["budget_limit_usd"] == "25.50"
        assert agent_custom_meta["budget_period"] == "weekly"

        agent_default_meta = by_id["gw-agent-default"]["metadata"]
        assert agent_default_meta["scopes"] == "mcp,models"
        assert agent_default_meta["budget_limit_usd"] == "50.00"
        assert agent_default_meta["budget_period"] == "monthly"

        grant_meta = by_id["gw-grant-rebuild"]["metadata"]
        assert grant_meta["scopes"] == "models"
        assert grant_meta["budget_limit_usd"] == "1.25"
        assert grant_meta["budget_period"] == "grant"

    def test_notify_gateway_key_change_import_preserves_agent_and_grant_metadata(
        self, organization, workspace
    ):
        from unittest.mock import MagicMock

        from agentcc.services import auth_bridge
        from agentcc.services.gateway_client import GatewayClientError

        plain_key, agent_key_custom, _agent_default, grant_key = self._create_key_trio(
            organization, workspace
        )

        imported = {}
        mock_client = MagicMock()
        mock_client.update_key.side_effect = GatewayClientError(
            "not found", status_code=404
        )

        def capture_import(payload):
            for item in payload:
                imported[item["id"]] = item
            return {"loaded": len(payload)}

        mock_client.import_keys.side_effect = capture_import

        with patch(
            "agentcc.services.auth_bridge.get_gateway_client",
            return_value=mock_client,
        ):
            for key in (plain_key, agent_key_custom, grant_key):
                assert (
                    auth_bridge.notify_gateway_key_change(
                        key_pk=key.pk, gateway_key_id=key.gateway_key_id
                    )
                    is True
                )

        plain_meta = imported["gw-plain-rebuild"]["metadata"]
        assert "scopes" not in plain_meta
        assert "budget_limit_usd" not in plain_meta
        assert "budget_period" not in plain_meta

        agent_meta = imported["gw-agent-custom"]["metadata"]
        assert agent_meta["scopes"] == "mcp,models"
        assert agent_meta["budget_limit_usd"] == "25.50"
        assert agent_meta["budget_period"] == "weekly"

        grant_meta = imported["gw-grant-rebuild"]["metadata"]
        assert grant_meta["scopes"] == "models"
        assert grant_meta["budget_limit_usd"] == "1.25"
        assert grant_meta["budget_period"] == "grant"

    def test_restore_missing_keys_preserves_agent_and_grant_metadata(
        self, organization, workspace
    ):
        from unittest.mock import MagicMock

        from agentcc.services import auth_bridge

        self._create_key_trio(organization, workspace)
        mock_client = MagicMock()
        mock_client.import_keys.return_value = {"loaded": 4}

        restored = auth_bridge._restore_missing_keys(mock_client, organization, set())

        assert restored == 4
        mock_client.import_keys.assert_called_once()
        payload = mock_client.import_keys.call_args.args[0]
        by_id = {item["id"]: item for item in payload}

        plain_meta = by_id["gw-plain-rebuild"]["metadata"]
        assert "scopes" not in plain_meta
        assert "budget_limit_usd" not in plain_meta
        assert "budget_period" not in plain_meta

        agent_custom_meta = by_id["gw-agent-custom"]["metadata"]
        assert agent_custom_meta["scopes"] == "mcp,models"
        assert agent_custom_meta["budget_limit_usd"] == "25.50"
        assert agent_custom_meta["budget_period"] == "weekly"

        agent_default_meta = by_id["gw-agent-default"]["metadata"]
        assert agent_default_meta["scopes"] == "mcp,models"
        assert agent_default_meta["budget_limit_usd"] == "50.00"
        assert agent_default_meta["budget_period"] == "monthly"

        grant_meta = by_id["gw-grant-rebuild"]["metadata"]
        assert grant_meta["scopes"] == "models"
        assert grant_meta["budget_limit_usd"] == "1.25"
        assert grant_meta["budget_period"] == "grant"
