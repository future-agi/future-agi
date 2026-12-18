"""Unit tests for ported management commands and smaller gateway helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from agentcc.management.commands import agentcc_check_request_log_indexes as idx_cmd
from agentcc.services import (
    managed_models_default,
    model_fallback_bounds,
    provider_public_projection,
    provider_secret_policy,
    provider_url_auth,
    provider_validation,
)
from agentcc.services.provider_model_safety import InvalidProviderCredentialContext

# --- Management commands ------------------------------------------------------


def test_agentcc_check_eval_backend_aligned_and_misaligned():
    out = StringIO()
    with override_settings(BASE_URL="https://api.futureagi.com"):
        call_command(
            "agentcc_check_eval_backend",
            "--gateway-fi-base-url",
            "https://api.futureagi.com/",
            stdout=out,
        )
    assert "aligned" in out.getvalue()

    with (
        override_settings(BASE_URL="https://api.futureagi.com"),
        pytest.raises(CommandError),
    ):
        call_command(
            "agentcc_check_eval_backend",
            "--gateway-fi-base-url",
            "https://other.example.com",
        )


def test_agentcc_check_request_log_indexes_helpers(monkeypatch):
    # Hosted profile without PG_DIRECT_HOST refuses before opening any query.
    monkeypatch.delenv("PG_DIRECT_HOST", raising=False)
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    with pytest.raises(CommandError, match="default_direct"):
        idx_cmd.check_connection()

    assert "recorded as applied" in idx_cmd.remedy(True)
    assert "not recorded as applied" in idx_cmd.remedy(False)

    # Walk AddIndex operations in order.
    op1 = SimpleNamespace(index=SimpleNamespace(name="idx_one"), state_operations=())
    op2 = SimpleNamespace(
        index=None,
        state_operations=(
            SimpleNamespace(index=SimpleNamespace(name="idx_two"), state_operations=()),
        ),
    )
    fake_loader = MagicMock()
    fake_loader.get_migration.return_value = SimpleNamespace(operations=[op1, op2])
    assert idx_cmd.index_names(fake_loader) == ["idx_one", "idx_two"]

    # Non-postgres connection is rejected.
    with pytest.raises(CommandError, match="PostgreSQL"):
        idx_cmd.check_request_log_indexes(
            SimpleNamespace(vendor="sqlite"), lambda _: None
        )

    # Valid vs invalid index report.
    fake_cursor = MagicMock()
    fake_cursor.__enter__.return_value = fake_cursor
    fake_cursor.fetchone.side_effect = [(True,), (False,)]
    fake_conn = MagicMock()
    fake_conn.vendor = "postgresql"
    fake_conn.cursor.return_value = fake_cursor

    lines: list[str] = []
    with (
        patch.object(idx_cmd, "MigrationLoader", return_value=fake_loader),
        pytest.raises(CommandError, match="idx_two invalid"),
    ):
        fake_loader.applied_migrations = set()
        idx_cmd.check_request_log_indexes(fake_conn, lines.append)
    assert lines == [
        "request-log index idx_one: valid",
        "request-log index idx_two: invalid",
        "request-log indexes: 1 of 2 valid",
    ]


# --- managed_models_default ---------------------------------------------------


def test_managed_models_default_rules(monkeypatch):
    new_org = SimpleNamespace(
        id="org-new",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    old_org = SimpleNamespace(
        id="org-old",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    monkeypatch.delenv(managed_models_default.SETTING, raising=False)
    assert managed_models_default.declared_by_deployment() is False
    assert managed_models_default.is_new_org(new_org) is True
    assert managed_models_default.is_new_org(old_org) is False
    assert managed_models_default.initial_managed_models(new_org) == {}

    monkeypatch.setenv(managed_models_default.SETTING, "true")
    assert managed_models_default.declared_by_deployment() is True
    assert managed_models_default.initial_managed_models(old_org) == {}

    fake_client = MagicMock()
    fake_client.get_org_credits.return_value = {"balance_usd": 0}
    with patch(
        "agentcc.services.managed_models_default.get_gateway_client",
        return_value=fake_client,
    ):
        assert managed_models_default.initial_managed_models(new_org) == {
            "enabled": True
        }

    fake_client.get_org_credits.side_effect = RuntimeError("404 disabled")
    with patch(
        "agentcc.services.managed_models_default.get_gateway_client",
        return_value=fake_client,
    ):
        assert managed_models_default.initial_managed_models(new_org) == {}


# --- provider_url_auth, provider_validation, provider_secret_policy, projection


def test_provider_url_auth_and_secret_policy():
    provider_url_auth.reject_provider_url_userinfo("https://api.openai.com/v1")
    with pytest.raises(ValueError, match="username or password"):
        provider_url_auth.reject_provider_url_userinfo(
            "https://user:pass@api.openai.com/v1"
        )

    vals = provider_url_auth.provider_url_auth_values(
        "https://alice:s%3Dcret@example.com/v1"
    )
    assert "alice:s=cret" in vals
    assert "s=cret" in vals
    assert (
        provider_url_auth.public_provider_base_url(
            "https://alice:secret@example.com/v1"
        )
        == "https://example.com/v1"
    )
    assert provider_url_auth.public_provider_base_url("not a url") == ""
    with pytest.raises(InvalidProviderCredentialContext):
        provider_url_auth.provider_url_auth_values("ftp://example.com")

    # provider_validation
    names = provider_validation.provider_credential_input_names()
    assert "api_key" in names
    assert "apiKey" in names
    with pytest.raises(ValueError):
        provider_validation.ensure_provider_configuration(
            "custom-acme", "invalid-format", "https://api.example.com"
        )

    # provider_secret_policy
    with pytest.raises(ValueError, match="Credential fields"):
        provider_secret_policy.reject_secret_extra_config({"api_key": "sk-123"})
    provider_secret_policy.reject_secret_extra_config(
        {"timeout": 30, "base_url": "https://api.example.com"}
    )

    redacted = provider_secret_policy.public_provider_settings(
        {
            "api_key": "sk-secret",
            "timeout": 30,
            "base_url": "https://u:p@api.example.com/v1",
        }
    )
    assert "api_key" not in redacted
    assert redacted["timeout"] == 30
    assert redacted["base_url"] == "https://api.example.com/v1"

    safe = provider_secret_policy.safe_model_identifiers(
        ["gpt-4o", "contains-mysecret-token"],
        ["mysecret"],
    )
    assert safe == ["gpt-4o"]

    # provider_public_projection
    fake_instance = SimpleNamespace(
        provider_name="openai",
        api_format="openai",
        models_list=["gpt-4o", "leaked-sk-12345678"],
        base_url="https://api.openai.com/v1",
        extra_config={},
        credentials="{}",
    )
    projected = provider_public_projection.public_provider_models(
        fake_instance,
        credentials={"api_key": "sk-12345678"},
    )
    assert projected == {"models": ["gpt-4o"], "dropped_model_count": 1}


# --- model_fallback_bounds ----------------------------------------------------


def test_model_fallback_bounds_and_collapse():
    routing = {
        "model_fallbacks": {"gpt-4o": ["claude-3-5-sonnet", "gemini-2.5-pro"]},
    }
    model_fallback_bounds.validate_model_fallback_bounds(routing)

    too_many = [
        f"provider/model-{i}" for i in range(model_fallback_bounds._MAX_FALLBACKS + 2)
    ]
    with pytest.raises(ValueError):
        model_fallback_bounds.validate_model_fallback_bounds(
            {"model_fallbacks": {"gpt-4o": too_many}}
        )

    # Unchanged pre-limit chain in stored config is preserved.
    stored = {"model_fallbacks": {"gpt-4o": too_many}}
    model_fallback_bounds.validate_model_fallback_bounds(
        {"model_fallbacks": {"gpt-4o": list(too_many)}},
        stored=stored,
    )

    # Alias collapse removes camelCase duplicate when snake_case patch is sent.
    collapsed = model_fallback_bounds.collapse_stored_fallback_aliases(
        {"modelFallbacks": {"gpt-4o": ["a"]}, "model_fallbacks": {"gpt-4o": ["b"]}},
        {"model_fallbacks": {"gpt-4o": ["c"]}},
    )
    assert "modelFallbacks" not in collapsed

    dumped = model_fallback_bounds.dump_stored_org_config(
        {"routing": {"model_fallbacks": {"gpt-4o": too_many}}}
    )
    assert dumped["routing"]["model_fallbacks"]["gpt-4o"] == too_many
