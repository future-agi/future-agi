"""Coverage for the /agentcc/routing-policies/ endpoints."""

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction
from django.db.models import QuerySet

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    ROUTING_POLICY_NO_CONFIG_WARNING,
    clear_last_bulk_sync,
    remember_last_bulk_sync,
)
from agentcc.services.guardrail_sync import ActiveVersionConflictError


def _make_policy(user, name="fastest", is_active=True, version=1, **overrides):
    # AgentccRoutingPolicy has no workspace field; it is org-scoped only.
    kwargs = {
        "organization": user.organization,
        "created_by": user,
        "name": name,
        "version": version,
        "is_active": is_active,
        "config": {"strategy": "fastest"},
    }
    kwargs.update(overrides)
    return AgentccRoutingPolicy.objects.create(**kwargs)


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicyList:
    def test_list_returns_all_versions(self, auth_client, user):
        _make_policy(user, name="chatty", version=1, is_active=False)
        _make_policy(user, name="chatty", version=2, is_active=True)
        _make_policy(user, name="prompty", version=1, is_active=True)

        response = auth_client.get("/agentcc/routing-policies/")
        assert response.status_code == 200
        rows = response.json()["result"]
        assert len(rows) == 3

    def test_list_active_only_filter(self, auth_client, user):
        _make_policy(user, name="chatty", version=1, is_active=False)
        _make_policy(user, name="chatty", version=2, is_active=True)

        response = auth_client.get("/agentcc/routing-policies/?active_only=true")
        assert response.status_code == 200
        rows = response.json()["result"]
        assert len(rows) == 1
        assert rows[0]["version"] == 2

    def test_list_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/routing-policies/")
        assert response.status_code in (401, 403)


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicyRetrieve:
    def test_retrieve_returns_policy(self, auth_client, user):
        policy = _make_policy(user, name="lookup-me")
        response = auth_client.get(f"/agentcc/routing-policies/{policy.id}/")
        assert response.status_code == 200
        assert response.json()["result"]["id"] == str(policy.id)


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicyCreate:
    @patch(
        "agentcc.views.routing_policy.AgentccRoutingPolicyViewSet._sync_routing_to_gateway",
        return_value=True,
    )
    def test_create_new_version_deactivates_prior(self, mock_sync, auth_client, user):
        prior = _make_policy(user, name="fastest", version=1, is_active=True)

        response = auth_client.post(
            "/agentcc/routing-policies/",
            {"name": "fastest", "config": {"strategy": "fastest"}},
            format="json",
        )

        assert response.status_code == 200, response.json()
        prior.refresh_from_db()
        assert prior.is_active is False
        new_row = AgentccRoutingPolicy.no_workspace_objects.get(
            organization=user.organization,
            name="fastest",
            is_active=True,
            deleted=False,
        )
        assert new_row.version == 2
        mock_sync.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicyImmutable:
    def test_put_returns_400(self, auth_client, user):
        policy = _make_policy(user, name="frozen")
        response = auth_client.put(
            f"/agentcc/routing-policies/{policy.id}/",
            {"name": "frozen", "config": {"strategy": "round_robin"}},
            format="json",
        )
        assert response.status_code == 400
        assert "versioned" in response.json()["message"].lower()


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicyDestroy:
    @patch(
        "agentcc.views.routing_policy.AgentccRoutingPolicyViewSet._sync_routing_to_gateway",
        return_value=True,
    )
    def test_destroy_soft_deletes_and_syncs(self, mock_sync, auth_client, user):
        policy = _make_policy(user, name="to-delete")
        response = auth_client.delete(f"/agentcc/routing-policies/{policy.id}/")
        assert response.status_code == 200
        assert response.json()["result"]["deleted"] is True
        mock_sync.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicyActivate:
    @patch(
        "agentcc.views.routing_policy.AgentccRoutingPolicyViewSet._sync_routing_to_gateway",
        return_value=True,
    )
    def test_activate_swaps_active_within_same_name(self, mock_sync, auth_client, user):
        v1 = _make_policy(user, name="fastest", version=1, is_active=True)
        v2 = _make_policy(user, name="fastest", version=2, is_active=False)

        response = auth_client.post(f"/agentcc/routing-policies/{v2.id}/activate/")
        assert response.status_code == 200, response.json()
        v1.refresh_from_db()
        v2.refresh_from_db()
        assert v1.is_active is False
        assert v2.is_active is True
        mock_sync.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicySync:
    @patch(
        "agentcc.views.routing_policy.AgentccRoutingPolicyViewSet._sync_routing_to_gateway",
        return_value=True,
    )
    def test_sync_triggers_gateway_push(self, mock_sync, auth_client, user):
        _make_policy(user, name="fastest", is_active=True)
        response = auth_client.post("/agentcc/routing-policies/sync/")
        assert response.status_code == 200
        assert response.json()["result"]["synced"] is True
        mock_sync.assert_called_once()


def _seed_org_config(organization):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        routing={"strategy": "round_robin", "default_model": "o3"},
        guardrails={"fail_open": False},
    )


def _run_while_config_replaced(organization, action):
    """Hold an uncommitted v1 -> v2 swap until ``action`` blocks on v1's lock."""
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            versions.update(is_active=False)
            versions.create(
                organization=organization,
                version=2,
                is_active=True,
                routing={"strategy": "round_robin", "default_model": "gpt-4o"},
                guardrails={"fail_open": True},
            )
            future = pool.submit(action)
            deadline = time.monotonic() + 15
            with connection.cursor() as cursor:
                while True:
                    cursor.execute(
                        "SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if cursor.fetchone():
                        break
                    assert not future.done(), "request did not wait on v1 lock"
                    assert time.monotonic() < deadline, "request did not reach lock"
                    time.sleep(0.02)
        return future.result(timeout=15)


@pytest.mark.integration
@pytest.mark.api
class TestRoutingPolicySyncConcurrency:
    @pytest.fixture(autouse=True)
    def _bulk_sync_served(self, organization):
        remember_last_bulk_sync([organization.id])
        try:
            yield
        finally:
            clear_last_bulk_sync()

    @pytest.mark.django_db(transaction=True)
    def test_create_relocks_active_config_after_overlapping_save(
        self, auth_client, organization
    ):
        if connection.vendor != "postgresql":
            pytest.skip("requires PostgreSQL row locks")
        _seed_org_config(organization)

        def create_policy():
            try:
                return auth_client.post(
                    "/agentcc/routing-policies/",
                    {"name": "fastest", "config": {"strategy": "fastest"}},
                    format="json",
                )
            finally:
                connections.close_all()

        with patch("agentcc.services.config_push.get_gateway_client") as client:
            response = _run_while_config_replaced(organization, create_policy)

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is True
        assert "gateway_warning" not in result

        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert active.version == 3
        assert active.routing == {"strategy": "round_robin", "default_model": "gpt-4o"}
        assert active.guardrails == {"fail_open": True}

        client.return_value.set_org_config.assert_called_once()
        pushed_payload = client.return_value.set_org_config.call_args.args[1]
        assert pushed_payload["routing"] == {
            "strategy": "fastest",
            "default_model": "gpt-4o",
        }
        assert pushed_payload["guardrails"]["fail_open"] is True

    @pytest.mark.django_db(transaction=True)
    def test_sync_relocks_active_config_after_overlapping_save(
        self, auth_client, user, organization
    ):
        if connection.vendor != "postgresql":
            pytest.skip("requires PostgreSQL row locks")
        _seed_org_config(organization)
        _make_policy(user, name="fastest", config={"strategy": "fastest"})

        def run_sync():
            try:
                return auth_client.post("/agentcc/routing-policies/sync/")
            finally:
                connections.close_all()

        with patch("agentcc.services.config_push.get_gateway_client") as client:
            response = _run_while_config_replaced(organization, run_sync)

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["synced"] is True
        assert result["gateway_synced"] is True
        assert "gateway_warning" not in result

        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert active.version == 3
        assert active.guardrails == {"fail_open": True}

        client.return_value.set_org_config.assert_called_once()
        pushed_payload = client.return_value.set_org_config.call_args.args[1]
        assert pushed_payload["routing"] == {
            "strategy": "fastest",
            "default_model": "gpt-4o",
        }
        assert pushed_payload["guardrails"]["fail_open"] is True

    def test_sync_returns_conflict_after_relock_cap(
        self, auth_client, user, organization
    ):
        _seed_org_config(organization)
        _make_policy(user, name="fastest", config={"strategy": "fastest"})
        versions = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        )
        first = QuerySet.first
        attempts = 0

        def miss_active_lock(queryset):
            nonlocal attempts
            if queryset.model is AgentccOrgConfig and queryset.query.select_for_update:
                attempts += 1
                if attempts > 4:
                    pytest.fail("Expected at most four active version lock attempts")
                return None
            return first(queryset)

        with (
            patch.object(QuerySet, "first", miss_active_lock),
            patch("agentcc.services.config_push.push_org_config") as mock_push,
        ):
            response = auth_client.post("/agentcc/routing-policies/sync/")

        assert attempts == 4
        assert response.status_code == 409, response.json()
        message = response.json()["message"]
        assert "retry" in message.lower()
        assert "no active gateway config" not in message.lower()
        assert list(versions.values_list("version", "is_active")) == [(1, True)]
        mock_push.assert_not_called()

    def test_create_reports_retryable_conflict_warning_after_relock_cap(
        self, auth_client, organization
    ):
        _seed_org_config(organization)
        versions = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        )
        first = QuerySet.first
        attempts = 0

        def miss_active_lock(queryset):
            nonlocal attempts
            if queryset.model is AgentccOrgConfig and queryset.query.select_for_update:
                attempts += 1
                if attempts > 4:
                    pytest.fail("Expected at most four active version lock attempts")
                return None
            return first(queryset)

        with (
            patch.object(QuerySet, "first", miss_active_lock),
            patch("agentcc.services.config_push.push_org_config") as mock_push,
        ):
            response = auth_client.post(
                "/agentcc/routing-policies/",
                {"name": "fastest", "config": {"strategy": "fastest"}},
                format="json",
            )

        assert attempts == 4
        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        warning = result["gateway_warning"]
        assert warning != ROUTING_POLICY_NO_CONFIG_WARNING
        assert "no active gateway config" not in warning.lower()
        assert "retry" in warning.lower()
        assert AgentccRoutingPolicy.no_workspace_objects.filter(
            organization=organization, name="fastest", is_active=True, deleted=False
        ).exists()
        assert list(versions.values_list("version", "is_active")) == [(1, True)]
        mock_push.assert_not_called()

    def test_create_reports_not_synced_when_delivery_conflicts(
        self, auth_client, organization
    ):
        _seed_org_config(organization)

        with patch(
            "agentcc.views.routing_policy.push_active_org_config",
            side_effect=ActiveVersionConflictError,
        ) as mock_push:
            response = auth_client.post(
                "/agentcc/routing-policies/",
                {"name": "fastest", "config": {"strategy": "fastest"}},
                format="json",
            )

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["gateway_synced"] is False
        assert result["gateway_warning"] == GATEWAY_SYNC_WARNING
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert active.version == 2
        mock_push.assert_called_once()
