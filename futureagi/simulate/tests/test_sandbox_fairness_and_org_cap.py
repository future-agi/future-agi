"""Tests for per-org ephemeral sandbox key fairness metadata and hosted world cap."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from simulate.services.harness_capacity import (
    InsufficientSandboxResourcesError,
    configured_capacity,
)
from simulate.services.hosted_harness_gateway import (
    _mint_ephemeral_sandbox_key,
    _require_ephemeral_sandbox_key,
    _require_scoped_model_sandbox_env,
)
from simulate.services.sandbox_ephemeral_key import (
    issue_ephemeral_sandbox_key,
    issue_platform_sandbox_key,
)


def _mock_client(key_id: str = "key-1", api_key: str = "ak-ephem") -> MagicMock:
    client = MagicMock()
    client.create_key.return_value = {"id": key_id, "key": api_key, "api_key": api_key}
    return client


@override_settings(
    AGENTCC_SANDBOX_KEY_MAX_RPM=90,
    AGENTCC_SANDBOX_KEY_MAX_TPM=150000,
    AGENTCC_SANDBOX_KEY_MAX_CONCURRENT_REQUESTS=12,
)
def test_issue_ephemeral_sandbox_key_includes_org_and_rate_metadata() -> None:
    client = _mock_client()
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._ephemeral_keys_enabled",
            return_value=True,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=client,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._remember_key_id",
        ),
    ):
        issued = issue_ephemeral_sandbox_key(
            run_id="run-123",
            models=["gpt-4o-mini"],
            organization_id="org-abc",
            extra_metadata={
                "organization_id": "spoofed-org",
                "max_rpm": "999999",
            },
        )

    assert issued is not None
    meta = client.create_key.call_args.kwargs["metadata"]
    assert meta["org_id"] == "org-abc"
    assert meta["organization_id"] == "org-abc"
    assert meta["max_rpm"] == "90"
    assert meta["max_tpm"] == "150000"
    assert meta["max_concurrent_requests"] == "12"


def test_issue_ephemeral_sandbox_key_accepts_explicit_rate_overrides_and_floors_to_one() -> (
    None
):
    client = _mock_client()
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._ephemeral_keys_enabled",
            return_value=True,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=client,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._remember_key_id",
        ),
    ):
        issued = issue_ephemeral_sandbox_key(
            run_id="run-456",
            models=["gpt-4o-mini"],
            organization_id="org-override",
            max_rpm=45,
            max_tpm=50000,
            max_concurrent_requests=0,
        )

    assert issued is not None
    meta = client.create_key.call_args.kwargs["metadata"]
    assert meta["org_id"] == "org-override"
    assert meta["organization_id"] == "org-override"
    assert meta["max_rpm"] == "45"
    assert meta["max_tpm"] == "50000"
    assert meta["max_concurrent_requests"] == "1"


@override_settings(
    AGENTCC_SANDBOX_KEY_MAX_RPM=75,
    AGENTCC_SANDBOX_KEY_MAX_TPM=125000,
    AGENTCC_SANDBOX_KEY_MAX_CONCURRENT_REQUESTS=8,
)
def test_issue_platform_sandbox_key_stamps_customer_fairness_metadata_on_platform_org() -> (
    None
):
    client = _mock_client(key_id="plat-1", api_key="ak-plat")
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._ephemeral_keys_enabled",
            return_value=True,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=client,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._resolve_platform_org_id",
            return_value="org-platform",
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._remember_key_id",
        ),
    ):
        issued = issue_platform_sandbox_key(
            run_id="job-123",
            models=["gpt-4o-mini"],
            customer_organization_id="org-customer",
            customer_workspace_id="ws-customer",
        )

    assert issued is not None
    meta = client.create_key.call_args.kwargs["metadata"]
    assert meta["org_id"] == "org-platform"
    assert meta["customer_org_id"] == "org-customer"
    assert meta["customer_workspace_id"] == "ws-customer"
    assert meta["organization_id"] == "org-customer"
    assert meta["max_rpm"] == "75"
    assert meta["max_tpm"] == "125000"
    assert meta["max_concurrent_requests"] == "8"
    assert meta["auth_platform_speech"] == "true"
    assert meta["billing"] == "platform_funded"


def test_issue_platform_sandbox_key_falls_back_to_platform_org_for_fairness_when_customer_missing() -> (
    None
):
    client = _mock_client(key_id="plat-2", api_key="ak-plat-2")
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._ephemeral_keys_enabled",
            return_value=True,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=client,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._resolve_platform_org_id",
            return_value="org-platform",
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._remember_key_id",
        ),
    ):
        issued = issue_platform_sandbox_key(
            run_id="job-no-cust",
            models=["gpt-4o-mini"],
            max_rpm=60,
            max_tpm=80000,
            max_concurrent_requests=4,
        )

    assert issued is not None
    meta = client.create_key.call_args.kwargs["metadata"]
    assert meta["org_id"] == "org-platform"
    assert meta["organization_id"] == "org-platform"
    assert "customer_org_id" not in meta
    assert meta["max_rpm"] == "60"
    assert meta["max_tpm"] == "80000"
    assert meta["max_concurrent_requests"] == "4"


def test_mint_ephemeral_sandbox_key_forwards_organization_id_to_platform_issuer() -> (
    None
):
    fake_ephemeral = SimpleNamespace(api_key="ak-org", key_id="kid-org")
    with patch(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
        return_value=fake_ephemeral,
    ) as issue_mock:
        updated, key_id = _mint_ephemeral_sandbox_key(
            {"SIMULATOR_LLM_MODEL": "gpt-4o-mini"},
            run_id="run-789",
            organization_id="org-xyz",
            workspace_id="ws-xyz",
        )

    assert key_id == "kid-org"
    assert updated["AGENTCC_API_KEY"] == "ak-org"
    assert issue_mock.call_args.kwargs["customer_organization_id"] == "org-xyz"
    assert issue_mock.call_args.kwargs["customer_workspace_id"] == "ws-xyz"


@override_settings(
    AGENTCC_SANDBOX_KEY_MAX_RPM=105,
    AGENTCC_SANDBOX_KEY_MAX_TPM=175000,
    AGENTCC_SANDBOX_KEY_MAX_CONCURRENT_REQUESTS=10,
)
def test_gateway_calling_and_scoped_non_calling_paths_attach_fairness_metadata() -> (
    None
):
    client = _mock_client(key_id="kid-split", api_key="ak-split")
    base_env = {
        "AGENTCC_API_KEY": "sk-shared-harness",
        "ALK_CLAUDE_GATEWAY_API_KEY": "sk-shared-harness",
        "SIMULATOR_LLM_MODEL": "gpt-4o-mini",
    }
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._ephemeral_keys_enabled",
            return_value=True,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=client,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._resolve_platform_org_id",
            return_value="org-platform",
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._remember_key_id",
        ),
    ):
        calling_env, calling_key_id = _require_ephemeral_sandbox_key(
            base_env,
            run_id="job-calling-1",
            ttl_seconds=900,
            organization_id="org-calling",
            workspace_id="ws-calling",
        )
        scoped_env, scoped_key_id, reading_token = _require_scoped_model_sandbox_env(
            base_env,
            run_id="author-1",
            ttl_seconds=900,
            organization_id="org-scoped",
            workspace_id="ws-scoped",
        )

    assert calling_key_id == "kid-split"
    assert calling_env["AGENTCC_API_KEY"] == "ak-split"
    assert scoped_key_id == "kid-split"
    assert reading_token is None
    assert scoped_env["AGENTCC_API_KEY"] == "ak-split"
    assert client.create_key.call_count == 2

    calling_meta = client.create_key.call_args_list[0].kwargs["metadata"]
    assert calling_meta["org_id"] == "org-platform"
    assert calling_meta["customer_org_id"] == "org-calling"
    assert calling_meta["organization_id"] == "org-calling"
    assert calling_meta["max_rpm"] == "105"
    assert calling_meta["max_tpm"] == "175000"
    assert calling_meta["max_concurrent_requests"] == "10"

    scoped_meta = client.create_key.call_args_list[1].kwargs["metadata"]
    assert scoped_meta["org_id"] == "org-platform"
    assert scoped_meta["customer_org_id"] == "org-scoped"
    assert scoped_meta["organization_id"] == "org-scoped"
    assert scoped_meta["max_rpm"] == "105"
    assert scoped_meta["max_tpm"] == "175000"
    assert scoped_meta["max_concurrent_requests"] == "10"


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_MAX_WORLD_SLOTS=8,
    HARNESS_MAX_ORG_CONCURRENT_WORLDS=4,
    HARNESS_RESOURCE_PROFILES=[],
)
def test_configured_capacity_clamps_to_org_concurrent_world_cap_with_slot_limit() -> (
    None
):
    payload = {
        "scenario_count": 6,
        "runtime": {"parallelism": 6, "cpu_units": 8, "memory_mb": 16384},
        "agent": {"connector": "chat"},
    }
    with patch(
        "simulate.services.harness_capacity.org_active_hosted_worlds",
        return_value=2,
    ):
        cap = configured_capacity(payload, organization_id="org-busy")

    assert cap.parallelism == 2
    assert cap.limited_by == "slot_limit"


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_MAX_WORLD_SLOTS=8,
    HARNESS_MAX_ORG_CONCURRENT_WORLDS=4,
    HARNESS_RESOURCE_PROFILES=[],
)
def test_configured_capacity_preserves_sandbox_capacity_limit_when_resources_tighter_than_org_cap() -> (
    None
):
    payload = {
        "scenario_count": 6,
        "runtime": {"parallelism": 6, "cpu_units": 2, "memory_mb": 2048},
        "agent": {"connector": "chat"},
    }
    with patch(
        "simulate.services.harness_capacity.org_active_hosted_worlds",
        return_value=0,
    ):
        cap = configured_capacity(payload, organization_id="org-small-vm")

    assert cap.parallelism == 1
    assert cap.limited_by == "sandbox_capacity"


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True,
    HARNESS_MAX_WORLD_SLOTS=8,
    HARNESS_MAX_ORG_CONCURRENT_WORLDS=4,
    HARNESS_RESOURCE_PROFILES=[],
)
def test_configured_capacity_raises_when_org_concurrent_world_budget_exhausted() -> (
    None
):
    payload = {
        "scenario_count": 4,
        "runtime": {"parallelism": 4, "cpu_units": 8, "memory_mb": 16384},
        "agent": {"connector": "chat"},
    }
    with (
        patch(
            "simulate.services.harness_capacity.org_active_hosted_worlds",
            return_value=4,
        ),
        pytest.raises(InsufficientSandboxResourcesError, match="world cap"),
    ):
        configured_capacity(payload, organization_id="org-full")
