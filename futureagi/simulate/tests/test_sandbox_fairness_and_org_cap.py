"""Tests for per-org ephemeral sandbox key rate metadata and hosted world cap."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from simulate.services.harness_capacity import (
    InsufficientSandboxResourcesError,
    configured_capacity,
)
from simulate.services.hosted_harness_gateway import _mint_ephemeral_sandbox_key
from simulate.services.sandbox_ephemeral_key import issue_ephemeral_sandbox_key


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
        )

    assert issued is not None
    kwargs = client.create_key.call_args.kwargs
    meta = kwargs["metadata"]
    assert meta["organization_id"] == "org-abc"
    assert meta["max_rpm"] == "90"
    assert meta["max_tpm"] == "150000"
    assert meta["max_concurrent_requests"] == "12"


def test_issue_ephemeral_sandbox_key_uses_defaults_and_stays_backward_compatible() -> (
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
            max_rpm=45,
            max_tpm=50000,
            max_concurrent_requests=6,
        )

    assert issued is not None
    meta = client.create_key.call_args.kwargs["metadata"]
    assert "organization_id" not in meta
    assert meta["max_rpm"] == "45"
    assert meta["max_tpm"] == "50000"
    assert meta["max_concurrent_requests"] == "6"


def test_mint_ephemeral_sandbox_key_forwards_organization_id() -> None:
    fake_ephemeral = SimpleNamespace(api_key="ak-org", key_id="kid-org")
    with patch(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        return_value=fake_ephemeral,
    ) as issue_mock:
        updated, key_id = _mint_ephemeral_sandbox_key(
            {"SIMULATOR_LLM_MODEL": "gpt-4o-mini"},
            run_id="run-789",
            organization_id="org-xyz",
        )

    assert key_id == "kid-org"
    assert updated["AGENTCC_API_KEY"] == "ak-org"
    assert issue_mock.call_args.kwargs["organization_id"] == "org-xyz"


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
