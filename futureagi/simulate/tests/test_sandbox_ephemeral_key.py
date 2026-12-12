"""Tests for per-run short-lived, model-scoped, spend-capped sandbox gateway keys."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _platform_simulator_material
from simulate.services.sandbox_ephemeral_key import (
    _ACTIVE_KEY_IDS,
    issue_ephemeral_sandbox_key,
    revoke_ephemeral_sandbox_key,
)


@pytest.fixture(autouse=True)
def _clean_ephemeral_state():
    _ACTIVE_KEY_IDS.clear()
    cache.clear()
    yield
    _ACTIVE_KEY_IDS.clear()
    cache.clear()


def test_platform_simulator_material_issues_short_lived_scoped_key_instead_of_long_lived(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-long-lived-harness-key")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.setenv("AGENTCC_SANDBOX_KEY_MAX_SPEND_USD", "12.5")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "vertex_ai/gemini-3.8-flash")
    monkeypatch.setenv("ALK_HOSTED_AGENTCC_MODEL", "vertex_ai/gemini-3.7-flash")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": "key-ephemeral-1",
        "key": "sk-agentcc-ephemeral-per-run",
    }

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        env = _platform_simulator_material(
            run_id="attempt-abc-123",
            ttl_seconds=1800,
            extra_models=("openai/gpt-4o-mini", "*"),
        )

    assert env["AGENTCC_API_KEY"] == "sk-agentcc-ephemeral-per-run"
    assert env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-agentcc-ephemeral-per-run"
    assert env["AGENTCC_API_KEY"] != "sk-long-lived-harness-key"

    create_kwargs = fake_client.create_key.call_args.kwargs
    assert create_kwargs["owner"] == "simulate-sandbox"
    assert "*" not in create_kwargs["models"]
    assert "vertex_ai/gemini-3.8-flash" in create_kwargs["models"]
    assert "openai/gpt-4o-mini" in create_kwargs["models"]
    assert create_kwargs["metadata"]["scope"] == "simulate_sandbox"
    assert create_kwargs["metadata"]["run_id"] == "attempt-abc-123"
    assert create_kwargs["metadata"]["max_spend_usd"] == "12.50"
    assert create_kwargs["metadata"]["ttl_seconds"] == "1800"
    assert create_kwargs["metadata"]["expires_at"]

    # Simulate revocation from another worker (only cache has the key_id)
    _ACTIVE_KEY_IDS.clear()
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        revoked = revoke_ephemeral_sandbox_key("attempt-abc-123")

    assert revoked is True
    fake_client.revoke_key.assert_called_once_with("key-ephemeral-1")


def test_strict_ephemeral_key_mode_refuses_when_admin_token_missing(monkeypatch):
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")

    with pytest.raises(HostedHarnessError) as exc_info:
        issue_ephemeral_sandbox_key(
            run_id="attempt-strict-1",
            models=["openai/gpt-4o-mini"],
        )

    assert exc_info.value.code == "sandbox_ephemeral_key_unavailable"
    assert exc_info.value.status_code == 503


def test_strict_ephemeral_key_mode_refuses_on_gateway_failure(monkeypatch):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")

    fake_client = MagicMock()
    fake_client.create_key.side_effect = RuntimeError("gateway down")

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        issue_ephemeral_sandbox_key(
            run_id="attempt-strict-2",
            models=["openai/gpt-4o-mini"],
        )

    assert exc_info.value.code == "sandbox_ephemeral_key_issue_failed"
    assert exc_info.value.status_code == 503
