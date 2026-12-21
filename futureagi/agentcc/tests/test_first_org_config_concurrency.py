"""Concurrent first-time org-config saves serialize without save errors."""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import connection, connections

from agentcc.models import AgentccOrgConfig, AgentccProviderCredential
from agentcc.services.config_push import clear_last_bulk_sync, remember_last_bulk_sync
from agentcc.views.gateway import AgentccGatewayViewSet
from conftest import WorkspaceAwareAPIClient

_CREDENTIAL_PAYLOAD = {
    "provider_name": "openai",
    "display_name": "OpenAI",
    "credentials": {"api_key": "sk-test-first-org-config-lock"},
    "api_format": "openai",
}


@pytest.fixture(autouse=True)
def _bulk_sync_served(organization):
    remember_last_bulk_sync([organization.id])
    try:
        yield
    finally:
        clear_last_bulk_sync()


def _worker_client(user, workspace) -> WorkspaceAwareAPIClient:
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _wait_for_blocked_peer_or_done(future: Future, *, timeout: float = 15.0) -> bool:
    """Wait until another PG backend waits on this connection or ``future`` ends."""
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
        while True:
            cursor.execute(
                "SELECT 1 FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
            if cursor.fetchone():
                return True
            if future.done():
                return False
            assert time.monotonic() < deadline, "peer did not block or finish in time"
            time.sleep(0.02)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
@patch("agentcc.services.config_push.get_gateway_client")
def test_concurrent_credential_and_first_org_config_create_serialize(
    gateway_client, auth_client, user, workspace, organization
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization
    ).exists()

    peer_client = _worker_client(user, workspace)
    triggered: list[bool] = []
    futures: list[Future] = []
    blocked: list[bool] = []

    def create_credential():
        try:
            return peer_client.post(
                "/agentcc/provider-credentials/", _CREDENTIAL_PAYLOAD, format="json"
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def pause_before_config_insert(execute, sql, params, many, context):
            if not triggered and 'INSERT INTO "agentcc_org_config"' in sql:
                triggered.append(True)
                futures.append(pool.submit(create_credential))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(pause_before_config_insert):
            org_response = auth_client.post(
                "/agentcc/org-configs/",
                {"guardrails": {"fail_open": True}},
                format="json",
            )
        assert len(futures) == 1
        cred_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert org_response.status_code == 200, org_response.json()
    assert cred_response.status_code == 201, cred_response.json()
    assert org_response.json()["result"]["version"] == 1
    assert org_response.json()["result"]["gateway_synced"] is True
    assert cred_response.json()["result"]["gateway_synced"] is True

    versions = list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, deleted=False
        ).order_by("version")
    )
    assert [(row.version, row.is_active) for row in versions] == [(1, True)]
    assert versions[0].guardrails["fail_open"] is True
    assert AgentccProviderCredential.no_workspace_objects.filter(
        organization=organization, provider_name="openai", deleted=False
    ).exists()
    assert gateway_client.return_value.set_org_config.call_count >= 2


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
@patch("agentcc.services.config_push.get_gateway_client")
def test_credential_first_config_serializes_concurrent_org_config_create(
    gateway_client, auth_client, user, workspace, organization
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization
    ).exists()

    peer_client = _worker_client(user, workspace)
    triggered: list[bool] = []
    futures: list[Future] = []
    blocked: list[bool] = []

    def create_org_config():
        try:
            return peer_client.post(
                "/agentcc/org-configs/",
                {"guardrails": {"fail_open": False}},
                format="json",
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def pause_before_config_insert(execute, sql, params, many, context):
            if not triggered and 'INSERT INTO "agentcc_org_config"' in sql:
                triggered.append(True)
                futures.append(pool.submit(create_org_config))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(pause_before_config_insert):
            cred_response = auth_client.post(
                "/agentcc/provider-credentials/", _CREDENTIAL_PAYLOAD, format="json"
            )
        assert len(futures) == 1
        org_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert cred_response.status_code == 201, cred_response.json()
    assert org_response.status_code == 200, org_response.json()
    assert cred_response.json()["result"]["gateway_synced"] is True
    assert org_response.json()["result"]["version"] == 2
    assert org_response.json()["result"]["gateway_synced"] is True

    versions = list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, deleted=False
        ).order_by("version")
    )
    assert [(row.version, row.is_active) for row in versions] == [
        (1, False),
        (2, True),
    ]
    assert versions[1].guardrails["fail_open"] is False
    assert gateway_client.return_value.set_org_config.call_count >= 2


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
@patch("agentcc.services.config_push.get_gateway_client")
def test_concurrent_first_gateway_update_and_org_config_create_serialize(
    gateway_client, user, workspace, organization
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization
    ).exists()

    peer_client = _worker_client(user, workspace)
    triggered: list[bool] = []
    futures: list[Future] = []
    blocked: list[bool] = []

    def create_org_config():
        try:
            return peer_client.post(
                "/agentcc/org-configs/",
                {"guardrails": {"fail_open": True}},
                format="json",
            )
        finally:
            connections.close_all()

    def mark_update(cfg):
        cfg.change_description = "gateway first"

    with ThreadPoolExecutor(max_workers=1) as pool:

        def pause_before_config_insert(execute, sql, params, many, context):
            if not triggered and 'INSERT INTO "agentcc_org_config"' in sql:
                triggered.append(True)
                futures.append(pool.submit(create_org_config))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(pause_before_config_insert):
            new_config, synced = AgentccGatewayViewSet()._update_org_config(
                organization, mark_update, user=user, desc="gateway first"
            )
        assert len(futures) == 1
        org_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert new_config.version == 1
    assert synced is True
    assert org_response.status_code == 200, org_response.json()
    assert org_response.json()["result"]["version"] == 2
    assert org_response.json()["result"]["gateway_synced"] is True

    versions = list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, deleted=False
        ).order_by("version")
    )
    assert [(row.version, row.is_active) for row in versions] == [
        (1, False),
        (2, True),
    ]
    assert versions[1].guardrails["fail_open"] is True
    assert gateway_client.return_value.set_org_config.call_count >= 2
