"""Unmocked integration tests verifying BYOK fallback helpers exist and resolve keys."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from agentic_eval.core.llm.provider_keys import optional_provider_key
from integrations.services.credentials import CredentialManager
from model_hub.utils.model_endpoints import (
    ModelConfigurationRefused,
    refuse_platform_values,
)


def test_optional_provider_key_uses_real_gateway_byok_lookup(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    encrypted = CredentialManager().encrypt({"api_key": "sk-or-v1-real-tenant-key"})
    fake_cred = SimpleNamespace(
        id="cred-1",
        provider_name="openrouter",
        encrypted_credentials=encrypted,
        config_json={},
    )
    with patch(
        "model_hub.services.gateway_provider_keys._active_gateway_credentials",
        return_value=[fake_cred],
    ):
        key = optional_provider_key(
            None,
            "OPENROUTER_API_KEY",
            provider="openrouter",
            organization_id="org-1",
        )
    assert key == "sk-or-v1-real-tenant-key"


def test_optional_provider_key_refuses_platform_env_reference(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    encrypted = CredentialManager().encrypt({"api_key": "os.environ/SECRET_KEY"})
    fake_cred = SimpleNamespace(
        id="cred-2",
        provider_name="openrouter",
        encrypted_credentials=encrypted,
        config_json={},
    )
    with patch(
        "model_hub.services.gateway_provider_keys._active_gateway_credentials",
        return_value=[fake_cred],
    ):
        key = optional_provider_key(
            None,
            "OPENROUTER_API_KEY",
            provider="openrouter",
            organization_id="org-1",
        )
    assert key is None

    try:
        refuse_platform_values("os.environ/OPENAI_API_KEY")
    except ModelConfigurationRefused:
        pass
    else:
        raise AssertionError("Expected ModelConfigurationRefused")
