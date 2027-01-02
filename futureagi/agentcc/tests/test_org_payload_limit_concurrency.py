"""Concurrent provider and org-config writes stay within the per-org limit."""

from __future__ import annotations

import hashlib
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection, connections
from rest_framework.test import APIClient

from agentcc.models import AgentccOrgConfig, AgentccProviderCredential
from agentcc.services import config_push
from agentcc.services.config_push import (
    ORG_PAYLOAD_GROWTH_ERROR,
    ORG_PAYLOAD_MAX_BYTES,
    lock_org_payload,
    measure_org_payload,
    remember_last_bulk_unbuilt,
)
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager

_ADMIN_TOKEN = "f4a9c2e7b1d80365f4a9c2e7b1d80365f4a9c2e7b1d80365"
_CREDENTIALS_URL = "/agentcc/provider-credentials/"
_ORG_CONFIGS_URL = "/agentcc/org-configs/"
_UPDATE_PROVIDER_URL = "/agentcc/gateways/default/update-provider/"
_REMOVE_PROVIDER_URL = "/agentcc/gateways/default/remove-provider/"
_UPDATE_CONFIG_URL = "/agentcc/gateways/default/update-config/"
_BULK_URL = "/agentcc/org-configs/bulk/"

_SAVED_URL = "https://api.provider.example/v1"
_SAVED_KEY = "sk-synthetic-saved-0001"
_NEW_KEY = "sk-synthetic-next-0002"
_CLIENT = "agentcc.services.config_push.get_gateway_client"

# Each renders to ~600 KB: fits comfortably under the 1 MiB per-org limit on
# its own, while any two together exceed ORG_PAYLOAD_MAX_BYTES.
_HALF_LIMIT_MODELS = [f"m{i:04d}-" + "x" * 994 for i in range(600)]
_HALF_LIMIT_MODEL_MAP = {f"m{i:04d}": "p" * 1000 for i in range(600)}


@pytest.fixture(autouse=True)
def dns(provider_dns):
    return provider_dns({})


@pytest.fixture(autouse=True)
def no_bulk_record():
    remember_last_bulk_unbuilt([])
    yield
    remember_last_bulk_unbuilt([])


def _expected_lock_id(org_id: object) -> int:
    return int.from_bytes(
        hashlib.sha256(f"agentcc-org-payload:{org_id}".encode()).digest()[:8],
        "big",
        signed=True,
    )


def _worker_client(user: Any, workspace: Any) -> WorkspaceAwareAPIClient:
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _wait_for_blocked_peer_or_done(
    future: Future[Any], *, timeout: float = 15.0
) -> bool:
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


def _bulk() -> Any:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {_ADMIN_TOKEN}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", _ADMIN_TOKEN):
        return client.get(_BULK_URL)


def _seed_credential(
    organization: Any,
    provider_name: str = "custom",
    *,
    models_list: list[str] | None = None,
) -> AgentccProviderCredential:
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name=provider_name,
        display_name=provider_name,
        encrypted_credentials=CredentialManager.encrypt({"api_key": _SAVED_KEY}),
        base_url=_SAVED_URL,
        api_format="openai",
        models_list=["model-a"] if models_list is None else models_list,
    )


def _provider_create_body(provider_name: str) -> dict[str, Any]:
    return {
        "provider_name": provider_name,
        "display_name": provider_name,
        "credentials": {"api_key": _NEW_KEY},
        "base_url": _SAVED_URL,
        "api_format": "openai",
        "models_list": _HALF_LIMIT_MODELS,
    }


def _assert_org_fits_and_is_served(org_id: uuid.UUID) -> None:
    size, reason = measure_org_payload(org_id)
    assert reason is None
    assert size is not None
    assert size <= ORG_PAYLOAD_MAX_BYTES
    bulk = _bulk()
    assert bulk.status_code == 200, bulk.json()
    body = bulk.json()
    assert str(org_id) in body["result"]
    assert str(org_id) not in body["unbuilt_org_ids"]


class _FakeCursor:
    def __init__(self, calls: list[tuple[str, list[int]]]) -> None:
        self._calls = calls

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: list[int]) -> None:
        self._calls.append((sql, params))


class _FakeConnection:
    def __init__(self, vendor: str, calls: list[tuple[str, list[int]]]) -> None:
        self.vendor = vendor
        self._calls = calls

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._calls)


def test_lock_org_payload_normalizes_org_uuid_and_str_to_same_key() -> None:
    org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    calls: list[tuple[str, list[int]]] = []
    pg_conn = _FakeConnection("postgresql", calls)

    with patch.object(config_push.transaction, "get_connection", return_value=pg_conn):
        lock_org_payload(SimpleNamespace(pk=org_id))
        lock_org_payload(SimpleNamespace(id=org_id))
        lock_org_payload(org_id)
        lock_org_payload(str(org_id))
        lock_org_payload(other_org_id)

    expected = _expected_lock_id(org_id)
    other_expected = _expected_lock_id(other_org_id)
    assert expected != other_expected
    assert calls == [
        ("SELECT pg_advisory_xact_lock(%s)", [expected]),
        ("SELECT pg_advisory_xact_lock(%s)", [expected]),
        ("SELECT pg_advisory_xact_lock(%s)", [expected]),
        ("SELECT pg_advisory_xact_lock(%s)", [expected]),
        ("SELECT pg_advisory_xact_lock(%s)", [other_expected]),
    ]

    sqlite_calls: list[tuple[str, list[int]]] = []
    sqlite_conn = _FakeConnection("sqlite", sqlite_calls)
    with patch.object(
        config_push.transaction, "get_connection", return_value=sqlite_conn
    ):
        lock_org_payload(org_id)
    assert sqlite_calls == []


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_concurrent_provider_creates_stay_within_org_payload_limit(
    auth_client, user, workspace, organization
) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    assert _bulk().status_code == 200

    peer_client = _worker_client(user, workspace)
    real_check = config_push.provider_write_error
    triggered: list[bool] = []
    futures: list[Future[Any]] = []
    blocked: list[bool] = []

    def create_second_provider() -> Any:
        try:
            return peer_client.post(
                _CREDENTIALS_URL,
                _provider_create_body("provider-b"),
                format="json",
            )
        finally:
            connections.close_all()

    with patch(_CLIENT), ThreadPoolExecutor(max_workers=1) as pool:

        def pause_after_first_measure(*args: Any, **kwargs: Any) -> Any:
            result = real_check(*args, **kwargs)
            if not triggered:
                triggered.append(True)
                futures.append(pool.submit(create_second_provider))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return result

        with patch(
            "agentcc.views.provider_credential.provider_write_error",
            side_effect=pause_after_first_measure,
        ):
            first_response = auth_client.post(
                _CREDENTIALS_URL,
                _provider_create_body("provider-a"),
                format="json",
            )
            assert len(futures) == 1
            second_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert first_response.status_code == 201, first_response.json()
    assert first_response.json()["result"]["gateway_synced"] is True
    assert second_response.status_code == 400, second_response.json()
    assert second_response.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR

    saved_names = list(
        AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization, deleted=False
        ).values_list("provider_name", flat=True)
    )
    assert saved_names == ["provider-a"]
    _assert_org_fits_and_is_served(organization.id)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_concurrent_provider_and_org_config_writes_stay_within_limit(
    auth_client, user, workspace, organization
) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    assert _bulk().status_code == 200

    peer_client = _worker_client(user, workspace)
    real_check = config_push.provider_write_error
    triggered: list[bool] = []
    futures: list[Future[Any]] = []
    blocked: list[bool] = []

    def create_large_org_config() -> Any:
        try:
            return peer_client.post(
                _ORG_CONFIGS_URL,
                {"model_map": _HALF_LIMIT_MODEL_MAP},
                format="json",
            )
        finally:
            connections.close_all()

    with patch(_CLIENT), ThreadPoolExecutor(max_workers=1) as pool:

        def pause_after_provider_measure(*args: Any, **kwargs: Any) -> Any:
            result = real_check(*args, **kwargs)
            if not triggered:
                triggered.append(True)
                futures.append(pool.submit(create_large_org_config))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return result

        with patch(
            "agentcc.views.provider_credential.provider_write_error",
            side_effect=pause_after_provider_measure,
        ):
            cred_response = auth_client.post(
                _CREDENTIALS_URL,
                _provider_create_body("provider-a"),
                format="json",
            )
            assert len(futures) == 1
            config_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert cred_response.status_code == 201, cred_response.json()
    assert cred_response.json()["result"]["gateway_synced"] is True
    assert config_response.status_code == 400, config_response.json()
    assert "1 MiB" in config_response.json()["message"]

    versions = list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, deleted=False
        )
        .order_by("version")
        .values_list("version", "is_active")
    )
    assert versions == [(1, True)]
    _assert_org_fits_and_is_served(organization.id)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_concurrent_org_config_and_gateway_update_provider_stay_within_limit(
    auth_client, user, workspace, organization
) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    assert _bulk().status_code == 200

    peer_client = _worker_client(user, workspace)
    real_validate = config_push.validate_org_config
    triggered: list[bool] = []
    futures: list[Future[Any]] = []
    blocked: list[bool] = []

    def update_gateway_provider() -> Any:
        try:
            return peer_client.post(
                _UPDATE_PROVIDER_URL,
                {
                    "name": "provider-b",
                    "config": {
                        "api_key": _NEW_KEY,
                        "base_url": _SAVED_URL,
                        "api_format": "openai",
                        "models": _HALF_LIMIT_MODELS,
                    },
                },
                format="json",
            )
        finally:
            connections.close_all()

    with patch(_CLIENT), ThreadPoolExecutor(max_workers=1) as pool:

        def pause_after_config_validate(*args: Any, **kwargs: Any) -> Any:
            result = real_validate(*args, **kwargs)
            if not triggered:
                triggered.append(True)
                futures.append(pool.submit(update_gateway_provider))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return result

        with patch(
            "agentcc.views.org_config.validate_org_config",
            side_effect=pause_after_config_validate,
        ):
            config_response = auth_client.post(
                _ORG_CONFIGS_URL,
                {"model_map": _HALF_LIMIT_MODEL_MAP},
                format="json",
            )
            assert len(futures) == 1
            provider_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert config_response.status_code == 200, config_response.json()
    assert config_response.json()["result"]["gateway_synced"] is True
    assert provider_response.status_code == 400, provider_response.json()
    assert provider_response.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR
    assert not AgentccProviderCredential.no_workspace_objects.filter(
        organization=organization, provider_name="provider-b", deleted=False
    ).exists()
    _assert_org_fits_and_is_served(organization.id)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_concurrent_org_config_activate_and_provider_create_stay_within_limit(
    auth_client, user, workspace, organization
) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    large_v1 = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        model_map=_HALF_LIMIT_MODEL_MAP,
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=2, is_active=True
    )
    assert _bulk().status_code == 200

    peer_client = _worker_client(user, workspace)
    real_validate = config_push.validate_org_config
    triggered: list[bool] = []
    futures: list[Future[Any]] = []
    blocked: list[bool] = []

    def create_provider() -> Any:
        try:
            return peer_client.post(
                _CREDENTIALS_URL,
                _provider_create_body("provider-a"),
                format="json",
            )
        finally:
            connections.close_all()

    with patch(_CLIENT), ThreadPoolExecutor(max_workers=1) as pool:

        def pause_after_activate_validate(*args: Any, **kwargs: Any) -> Any:
            result = real_validate(*args, **kwargs)
            if not triggered:
                triggered.append(True)
                futures.append(pool.submit(create_provider))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return result

        with patch(
            "agentcc.views.org_config.validate_org_config",
            side_effect=pause_after_activate_validate,
        ):
            activate_response = auth_client.post(
                f"{_ORG_CONFIGS_URL}{large_v1.id}/activate/"
            )
            assert len(futures) == 1
            cred_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert activate_response.status_code == 200, activate_response.json()
    assert activate_response.json()["result"]["gateway_synced"] is True
    assert cred_response.status_code == 400, cred_response.json()
    assert cred_response.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR

    versions = list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, deleted=False
        )
        .order_by("version")
        .values_list("version", "is_active")
    )
    assert versions == [(1, True), (2, False)]
    assert not AgentccProviderCredential.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).exists()
    _assert_org_fits_and_is_served(organization.id)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_concurrent_gateway_update_config_and_provider_patch_stay_within_limit(
    auth_client, user, workspace, organization
) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    cred = _seed_credential(organization, "custom")
    assert _bulk().status_code == 200

    peer_client = _worker_client(user, workspace)
    real_validate = config_push.validate_org_config
    triggered: list[bool] = []
    futures: list[Future[Any]] = []
    blocked: list[bool] = []

    def patch_provider() -> Any:
        try:
            return peer_client.patch(
                f"{_CREDENTIALS_URL}{cred.id}/",
                {"models_list": _HALF_LIMIT_MODELS},
                format="json",
            )
        finally:
            connections.close_all()

    with patch(_CLIENT), ThreadPoolExecutor(max_workers=1) as pool:

        def pause_after_update_config_validate(*args: Any, **kwargs: Any) -> Any:
            result = real_validate(*args, **kwargs)
            if not triggered:
                triggered.append(True)
                futures.append(pool.submit(patch_provider))
                blocked.append(_wait_for_blocked_peer_or_done(futures[0]))
            return result

        with patch(
            "agentcc.views.gateway.validate_org_config",
            side_effect=pause_after_update_config_validate,
        ):
            config_response = auth_client.post(
                _UPDATE_CONFIG_URL,
                {"model_map": _HALF_LIMIT_MODEL_MAP},
                format="json",
            )
            assert len(futures) == 1
            patch_response = futures[0].result(timeout=15)

    assert blocked == [True]
    assert config_response.status_code == 200, config_response.json()
    assert config_response.json()["result"]["gateway_synced"] is True
    assert patch_response.status_code == 400, patch_response.json()
    assert patch_response.json()["message"] == ORG_PAYLOAD_GROWTH_ERROR

    cred.refresh_from_db()
    assert cred.models_list == ["model-a"]
    _assert_org_fits_and_is_served(organization.id)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_every_write_path_acquires_org_payload_lock(auth_client, organization) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    cred_a = _seed_credential(organization, "provider-a")
    _seed_credential(organization, "provider-b")
    expected_key = _expected_lock_id(organization.id)

    def assert_locked(call: Any, expected_statuses: tuple[int, ...] = (200,)) -> Any:
        seen_keys: list[int] = []

        def capture(execute, sql, params, many, context):
            if "pg_advisory_xact_lock" in sql and params:
                seen_keys.append(params[0])
            return execute(sql, params, many, context)

        with connection.execute_wrapper(capture):
            response = call()
        assert response.status_code in expected_statuses, response.json()
        assert expected_key in seen_keys
        return response

    with patch(_CLIENT):
        assert_locked(
            lambda: auth_client.post(
                f"{_CREDENTIALS_URL}{cred_a.id}/rotate/",
                {"credentials": {"api_key": _NEW_KEY}},
                format="json",
            )
        )
        assert_locked(lambda: auth_client.delete(f"{_CREDENTIALS_URL}{cred_a.id}/"))
        assert_locked(
            lambda: auth_client.post(
                _REMOVE_PROVIDER_URL, {"name": "provider-b"}, format="json"
            )
        )
        assert_locked(
            lambda: auth_client.post(
                "/agentcc/guardrail-policies/",
                {
                    "name": "gp-lock",
                    "scope": "global",
                    "checks": [{"name": "pii-detector", "action": "block"}],
                    "mode": "enforce",
                    "is_active": True,
                },
                format="json",
            ),
            expected_statuses=(200, 201),
        )
        assert_locked(
            lambda: auth_client.post(
                "/agentcc/guardrail-policies/sync/", {}, format="json"
            )
        )
        rp_v1 = assert_locked(
            lambda: auth_client.post(
                "/agentcc/routing-policies/",
                {"name": "rp-lock", "config": {"strategy": "fastest"}},
                format="json",
            )
        )
        assert_locked(
            lambda: auth_client.post(
                "/agentcc/routing-policies/",
                {"name": "rp-lock", "config": {"strategy": "round_robin"}},
                format="json",
            )
        )
        rp_v1_id = rp_v1.json()["result"]["id"]
        assert_locked(
            lambda: auth_client.post(f"/agentcc/routing-policies/{rp_v1_id}/activate/")
        )
        assert_locked(lambda: auth_client.post("/agentcc/routing-policies/sync/"))
        assert_locked(
            lambda: auth_client.delete(f"/agentcc/routing-policies/{rp_v1_id}/")
        )
