"""Tests for per-run short-lived, model-scoped, spend-capped sandbox gateway keys."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _platform_simulator_material
from simulate.services.sandbox_ephemeral_key import (
    _ACTIVE_KEY_IDS,
    _CACHE_KEY_PREFIX,
    issue_ephemeral_sandbox_key,
    remember_ephemeral_sandbox_key_alias,
    revoke_ephemeral_sandbox_key,
    revoke_ephemeral_sandbox_key_by_ref,
)


@pytest.fixture(autouse=True)
def _clean_ephemeral_state():
    _ACTIVE_KEY_IDS.clear()
    cache.clear()
    yield
    _ACTIVE_KEY_IDS.clear()
    cache.clear()


@pytest.fixture(autouse=True)
def _self_hosted_by_default(settings):
    """Run as a self-hosted install unless a test sets ``CLOUD_DEPLOYMENT``: on Cloud
    per-run keys are used and required only once configured, so the ambient
    deployment would otherwise change what these tests check."""
    settings.CLOUD_DEPLOYMENT = ""


def test_platform_simulator_material_issues_short_lived_scoped_key_instead_of_long_lived(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-long-lived-harness-key")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.setenv("AGENTCC_SANDBOX_KEY_MAX_SPEND_USD", "12.5")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "openai/gpt-4o-mini")
    monkeypatch.setenv("ALK_HOSTED_AGENTCC_MODEL", "vertex_ai/gemini-3.7-flash")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": "key-ephemeral-1",
        "key": "sk-agentcc-ephemeral-per-run",
    }

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
    ):
        env = _platform_simulator_material(
            run_id="attempt-abc-123",
            organization_id=READING_ORG,
            workspace_id="ws-abc-123",
            ttl_seconds=1800,
            extra_models=("openai/gpt-4o-mini", "*"),
        )

    assert env["AGENTCC_API_KEY"] == "sk-agentcc-ephemeral-per-run"
    assert env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-agentcc-ephemeral-per-run"
    assert env["AGENTCC_API_KEY"] != "sk-long-lived-harness-key"

    create_kwargs = fake_client.create_key.call_args.kwargs
    assert create_kwargs["owner"] == "simulate-sandbox"
    assert create_kwargs["key_type"] == "platform_sandbox"
    assert "*" not in create_kwargs["models"]
    assert "openai/gpt-4o-mini" in create_kwargs["models"]
    assert "openai/gpt-4o-mini" in create_kwargs["models"]
    assert create_kwargs["metadata"]["scope"] == "simulate_sandbox"
    assert create_kwargs["metadata"]["run_id"] == "attempt-abc-123"
    assert create_kwargs["metadata"]["org_id"] == PLATFORM_ORG
    assert "workspace_id" not in create_kwargs["metadata"]
    assert create_kwargs["metadata"]["customer_org_id"] == READING_ORG
    assert create_kwargs["metadata"]["customer_workspace_id"] == "ws-abc-123"
    assert create_kwargs["metadata"]["user_id"] == "sandbox:attempt-abc-123"
    assert create_kwargs["metadata"]["auth_platform_speech"] == "true"
    assert create_kwargs["metadata"]["billing"] == "platform_funded"
    assert create_kwargs["metadata"]["ephemeral"] == "true"
    assert create_kwargs["metadata"]["max_spend_usd"] == "12.50"
    # keyscope.ParseBudget enforces and reports the cap from these entries.
    assert create_kwargs["metadata"]["budget_limit_usd"] == "12.50"
    assert create_kwargs["metadata"]["budget_period"] == "grant"
    assert create_kwargs["metadata"]["ttl_seconds"] == "1800"
    assert create_kwargs["metadata"]["expires_at"]
    # The gateway refuses the key from its expiry on and holds it through key
    # sync only when the create carries the expiry itself, within 24 h.
    expires_at = create_kwargs["expires_at"]
    assert isinstance(expires_at, datetime)
    assert expires_at.utcoffset() is not None
    assert expires_at.isoformat() == create_kwargs["metadata"]["expires_at"]
    assert (
        timedelta(seconds=1790)
        <= expires_at - timezone.now()
        <= timedelta(seconds=1800)
    )

    # Simulate revocation from another worker (only cache has the key_id)
    _ACTIVE_KEY_IDS.clear()
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        revoked = revoke_ephemeral_sandbox_key("attempt-abc-123")

    assert revoked is True
    fake_client.revoke_key.assert_called_once_with("key-ephemeral-1")


def test_ephemeral_key_expiry_stays_within_gateway_hold_bound(monkeypatch):
    # The gateway holds an unlisted ephemeral key until its expiry only when
    # that expiry is at most 24 h (plus clock slack) after the mint.
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-1", "key": "sk-1"}

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        issued = issue_ephemeral_sandbox_key(
            run_id="run-long",
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
            ttl_seconds=10**7,
        )

    assert issued is not None
    expires_at = fake_client.create_key.call_args.kwargs["expires_at"]
    assert expires_at == issued.expires_at
    assert expires_at - timezone.now() <= timedelta(hours=24)


def test_an_org_key_names_only_its_org_and_no_billing(monkeypatch):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-8", "key": "sk-8"}

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        issue_ephemeral_sandbox_key(
            run_id="run-8",
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
            extra_metadata={"billing": "platform_funded", "org_id": PLATFORM_ORG},
        )

    metadata = fake_client.create_key.call_args.kwargs["metadata"]
    assert metadata["org_id"] == READING_ORG
    assert metadata["budget_period"] == "grant"
    assert "billing" not in metadata
    # Only the platform's own mint may reach the gateway's own providers.
    assert fake_client.create_key.call_args.kwargs["key_type"] is None


@pytest.mark.parametrize("configured", [None, ""], ids=["unset", "blank"])
def test_default_spend_cap_is_far_above_a_large_run(monkeypatch, configured):
    # The gateway refuses every model call past this budget, so a default near
    # a real run's cost would fail that run partway.
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    if configured is None:
        monkeypatch.delenv("AGENTCC_SANDBOX_KEY_MAX_SPEND_USD", raising=False)
    else:
        monkeypatch.setenv("AGENTCC_SANDBOX_KEY_MAX_SPEND_USD", configured)
    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-9", "key": "sk-9"}

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        issue_ephemeral_sandbox_key(
            run_id="run-9",
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
        )

    metadata = fake_client.create_key.call_args.kwargs["metadata"]
    assert metadata["budget_limit_usd"] == "1000.00"
    assert metadata["budget_period"] == "grant"


def test_strict_ephemeral_key_mode_refuses_when_admin_token_missing(monkeypatch):
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")

    with pytest.raises(HostedHarnessError) as exc_info:
        issue_ephemeral_sandbox_key(
            run_id="attempt-strict-1",
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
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
            organization_id=READING_ORG,
        )

    assert exc_info.value.code == "sandbox_ephemeral_key_issue_failed"
    assert exc_info.value.status_code == 503


# Readings receive a run token alongside a temporary gateway key in the secrets file;
# the reviewed scenario writer stays on its run token with no gateway key.
PLATFORM_ORG = "7d1f6c1e-0000-4000-8000-000000000001"
READING_ORG = "7d1f6c1e-0000-4000-8000-000000000004"


@pytest.mark.django_db
def test_reading_sandbox_gets_run_token_and_temporary_key_in_secrets_file_only(
    monkeypatch, settings
):
    import json

    from simulate.services import agent_reading_sandbox, reading_model_credentials

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-harness-key-reading")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-reading")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "openai/gpt-4o-mini")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": "key-reading-ephemeral-1",
        "key": "reading-ephemeral-val",
    }

    fake_sandbox = MagicMock()
    fake_sandbox.id = "sbx-reading-1"
    fake_sandbox.process.exec.return_value = MagicMock(exit_code=0, result="ok")
    fake_provider = MagicMock()
    fake_provider.name = "daytona"
    fake_provider.max_egress_domains = 64
    fake_provider.create_timeout_seconds = 30
    fake_provider.create.return_value = fake_sandbox

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._resolve_platform_org_id",
            return_value=PLATFORM_ORG,
        ),
        patch(
            "simulate.services.agent_reading_sandbox._provider",
            return_value=fake_provider,
        ),
        patch(
            "simulate.services.agent_reading_sandbox._alk_source_overlay",
            return_value=None,
        ),
    ):
        with agent_reading_sandbox._sandbox(
            b"tarbytes",
            {"run_id": "r1"},
            {"futureagi.reading": "test"},
            organization_id=READING_ORG,
        ) as ready:
            ready_env = ready.env
            secrets_material = ready.secrets_material
            token = ready_env["AGENTCC_API_KEY"]
            assert token.startswith(reading_model_credentials.TOKEN_PREFIX)
            assert ready_env["ALK_CLAUDE_GATEWAY_API_KEY"] == token
            assert reading_model_credentials.authorize(token).organization_id == (
                READING_ORG
            )
            assert agent_reading_sandbox.ALK_READING_DIRECT_GATEWAY_URL not in ready_env
            assert (
                agent_reading_sandbox.ALK_READING_DIRECT_GATEWAY_API_KEY
                not in ready_env
            )
            assert (
                secrets_material[
                    agent_reading_sandbox.ALK_READING_DIRECT_GATEWAY_API_KEY
                ]
                == "reading-ephemeral-val"
            )

    uploads = {
        call.args[1]: call.args[0]
        for call in fake_sandbox.fs.upload_file.call_args_list
    }
    uploaded_secrets = json.loads(uploads[agent_reading_sandbox.SIMULATOR_SECRETS_PATH])
    assert (
        uploaded_secrets[agent_reading_sandbox.ALK_READING_DIRECT_GATEWAY_URL]
        == "https://gateway.example"
    )
    assert (
        uploaded_secrets[agent_reading_sandbox.ALK_READING_DIRECT_GATEWAY_API_KEY]
        == "reading-ephemeral-val"
    )
    assert "reading-ephemeral-val" not in repr(ready_env)
    handed = repr(fake_sandbox.fs.upload_file.call_args_list) + repr(ready_env)
    assert "sk-shared-harness-key-reading" not in handed
    fake_client.create_key.assert_called_once()
    fake_client.revoke_key.assert_called_once_with("key-reading-ephemeral-1")
    with pytest.raises(HostedHarnessError):
        reading_model_credentials.authorize(token)


@pytest.mark.django_db
def test_harness_source_writer_gets_a_run_token_and_no_gateway_key(
    monkeypatch, settings, organization
):
    from simulate.services import harness_source_writer, reading_model_credentials

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-harness-key-writer")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-writer")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "openai/gpt-4o-mini")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": "key-writer-ephemeral-1",
        "key": "sk-writer-ephemeral-value",
    }

    fake_sandbox = MagicMock()
    fake_sandbox.id = "sbx-writer-1"
    fake_sandbox.process.exec.return_value = MagicMock(exit_code=0, result="")
    fake_sandbox.fs.download_file.return_value = b"archive-bytes"

    fake_provider = MagicMock()
    fake_provider.name = "daytona"
    fake_provider.max_egress_domains = 64
    fake_provider.create_timeout_seconds = 30
    fake_provider.create.return_value = fake_sandbox

    owner = MagicMock(
        pk="job-writer-99",
        payload={"runtime": {}},
        organization_id=organization.id,
    )

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
            return_value=MagicMock(client=fake_provider),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._alk_source_overlay",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_capacity.resolve_fixed_runtime_resources",
            return_value=(2, 4096, 10),
        ),
        patch(
            "simulate.services.harness_versioning.archives.pack_archive",
            return_value=b"packed",
        ),
        patch(
            "simulate.services.harness_versioning.archives.read_archive",
            return_value={"added.json": b"{}"},
        ),
    ):
        result = harness_source_writer.author_additions(
            owner,
            {"manifest.json": b"{}"},
            {"commit": "abc"},
            [],
        )

    assert result == {"added.json": b"{}"}
    exec_env = fake_sandbox.process.exec.call_args.kwargs["env"]
    token = exec_env["AGENTCC_API_KEY"]
    assert token.startswith(reading_model_credentials.TOKEN_PREFIX)
    assert exec_env["ALK_CLAUDE_GATEWAY_API_KEY"] == token
    assert "sk-shared-harness-key-writer" not in repr(exec_env)
    assert "sk-writer-ephemeral-value" not in repr(exec_env)
    fake_client.create_key.assert_not_called()
    with pytest.raises(HostedHarnessError):
        reading_model_credentials.authorize(token)


def test_scrub_reading_value_redacts_raw_encoded_variants_and_dict_keys():
    import base64
    from urllib.parse import quote

    from simulate.services.agent_reading_sandbox import _scrub_reading_value

    secret = "sk-test-secret/key+value=42"
    std_b64 = base64.b64encode(secret.encode()).decode("ascii")
    url_b64 = base64.urlsafe_b64encode(secret.encode()).decode("ascii").rstrip("=")
    url_enc = quote(secret, safe="")
    hex_low = secret.encode().hex()
    hex_up = hex_low.upper()

    doc = {
        f"key_{secret}": f"raw={secret}",
        f"b64_{std_b64}": [
            {"url": url_enc, "urlb64": url_b64},
            (hex_low, hex_up),
        ],
    }

    scrubbed = _scrub_reading_value(doc, [secret])
    serialized = str(scrubbed)
    for forbidden in (secret, std_b64, url_b64, url_enc, hex_low, hex_up):
        assert forbidden not in serialized
    assert "[REDACTED]" in serialized
    assert "key_[REDACTED]" in scrubbed
    assert "b64_[REDACTED]" in scrubbed


def test_finish_scan_scrubs_process_secrets_in_report_and_failure(monkeypatch):
    import base64

    from simulate.services import agent_reading_sandbox

    secret = "sk-scan-process-secret-999"
    b64_secret = base64.b64encode(secret.encode()).decode("ascii")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", secret)

    captured = {}

    class _FakeQS:
        def update(self, **kwargs):
            captured.update(kwargs)
            return 1

    fake_scan = MagicMock(id="scan-1")
    with patch.object(
        agent_reading_sandbox.AgentScan.no_workspace_objects,
        "filter",
        return_value=_FakeQS(),
    ):
        agent_reading_sandbox._finish_scan(
            fake_scan,
            "found",
            report={
                "status": "found",
                f"k-{secret}": f"encoded={b64_secret}",
                "agents": [],
            },
            failure={"code": "err", "message": f"leaked {secret} and {b64_secret}"},
        )

    assert secret not in str(captured["report"])
    assert b64_secret not in str(captured["report"])
    assert secret not in str(captured["failure"])
    assert b64_secret not in str(captured["failure"])


def test_revoke_with_explicit_key_id_preserves_newer_active_key_tracking(monkeypatch):
    from unittest.mock import call

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-fence")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.side_effect = [
        {"id": "key-old-1", "key": "sk-old-1"},
        {"id": "key-new-2", "key": "sk-new-2"},
    ]

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        first = issue_ephemeral_sandbox_key(
            run_id="job-race-1",
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
        )
        second = issue_ephemeral_sandbox_key(
            run_id="job-race-1",
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
        )
        assert first is not None and second is not None
        assert revoke_ephemeral_sandbox_key("job-race-1", key_id=first.key_id) is True

        # Revoking the older key_id must keep the newer active key tracked.
        assert _ACTIVE_KEY_IDS.get("job-race-1") == "key-new-2"
        assert cache.get("simulate:sandbox_ephemeral_key:job-race-1") == "key-new-2"
        fake_client.revoke_key.assert_called_once_with("key-old-1")

        assert revoke_ephemeral_sandbox_key("job-race-1") is True

    assert fake_client.revoke_key.call_args_list == [
        call("key-old-1"),
        call("key-new-2"),
    ]
    assert "job-race-1" not in _ACTIVE_KEY_IDS
    assert cache.get("simulate:sandbox_ephemeral_key:job-race-1") is None


def test_default_policy_launches_with_the_shared_key_without_admin_token(monkeypatch):
    """With the setting at its default, a launch without gateway admin credentials
    uses the deployment's harness key."""
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-static-harness-key")

    env = _platform_simulator_material(
        run_id="attempt-default-1", organization_id=READING_ORG, ttl_seconds=600
    )

    assert env["AGENTCC_API_KEY"] == "sk-shared-static-harness-key"
    assert env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-shared-static-harness-key"


def test_default_policy_launches_when_a_control_plane_gateway_keeps_no_key(
    monkeypatch,
):
    """A gateway that loads its keys from the control plane answers 400
    person_required for a key without org_id and user_id (KeyStore.create,
    agentcc-gateway/internal/auth/keystore.go). With the setting at its default,
    the launch goes ahead with the deployment's harness key."""
    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-control-plane")
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-static-harness-key")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "openai/gpt-4o-mini")

    fake_client = MagicMock()
    fake_client.create_key.side_effect = GatewayClientError(
        "Gateway returned 400",
        status_code=400,
        error_code="person_required",
    )

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
    ):
        env = _platform_simulator_material(
            run_id="attempt-control-plane-1",
            organization_id=READING_ORG,
            ttl_seconds=600,
        )

    fake_client.create_key.assert_called_once()
    assert env["AGENTCC_API_KEY"] == "sk-shared-static-harness-key"
    assert env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-shared-static-harness-key"


def test_the_key_is_created_with_its_expiry(monkeypatch):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-expiry")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-expiry", "key": "sk-expiry"}

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        key = issue_ephemeral_sandbox_key(
            run_id="attempt-expiry-1",
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
            ttl_seconds=600,
        )

    assert key is not None
    create_kwargs = fake_client.create_key.call_args.kwargs
    sent = create_kwargs["expires_at"]
    assert sent.tzinfo is not None
    assert timedelta(seconds=590) < sent - timezone.now() <= timedelta(seconds=600)
    assert create_kwargs["metadata"]["expires_at"] == sent.isoformat()


def _issue_for_revoke(fake_client, run_id):
    fake_client.create_key.return_value = {"id": f"key-{run_id}", "key": "sk-run"}
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        issue_ephemeral_sandbox_key(
            run_id=run_id,
            models=["openai/gpt-4o-mini"],
            organization_id=READING_ORG,
        )


@pytest.mark.parametrize(
    "first_error",
    [
        pytest.param("gateway", id="gateway-5xx"),
        pytest.param("transport", id="transport-error"),
    ],
)
def test_a_failed_revoke_keeps_the_key_id_for_the_next_attempt(
    monkeypatch, first_error
):
    import httpx

    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-revoke")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    _issue_for_revoke(fake_client, "attempt-revoke-1")
    error = (
        GatewayClientError("Gateway returned 503", status_code=503)
        if first_error == "gateway"
        else httpx.ReadError("connection reset")
    )
    fake_client.revoke_key.side_effect = [error, None]

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        first = revoke_ephemeral_sandbox_key("attempt-revoke-1")
        second = revoke_ephemeral_sandbox_key("attempt-revoke-1")
        third = revoke_ephemeral_sandbox_key("attempt-revoke-1")

    assert first is False
    assert second is True
    # Once the gateway confirms, the id is gone: nothing is left to revoke.
    assert third is False
    assert [c.args for c in fake_client.revoke_key.call_args_list] == [
        ("key-attempt-revoke-1",),
        ("key-attempt-revoke-1",),
    ]


def test_a_key_already_gone_from_the_gateway_counts_as_revoked(monkeypatch):
    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-revoke-404")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    _issue_for_revoke(fake_client, "attempt-revoke-404")
    fake_client.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 404", status_code=404
    )

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        assert revoke_ephemeral_sandbox_key("attempt-revoke-404") is True
        assert revoke_ephemeral_sandbox_key("attempt-revoke-404") is False

    fake_client.revoke_key.assert_called_once_with("key-attempt-revoke-404")


def test_a_revoke_recorded_for_every_replica_counts_as_revoked(monkeypatch):
    """A replica without a copy of the key records its revocation for every
    replica and answers 503 key_not_held_tombstoned."""
    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-revoke-unheld")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    _issue_for_revoke(fake_client, "attempt-revoke-unheld")
    fake_client.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 503",
        status_code=503,
        error_code="key_not_held_tombstoned",
    )

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        assert revoke_ephemeral_sandbox_key("attempt-revoke-unheld") is True
        assert revoke_ephemeral_sandbox_key("attempt-revoke-unheld") is False

    fake_client.revoke_key.assert_called_once_with("key-attempt-revoke-unheld")


def test_a_failed_revoke_leaves_no_entry_in_process_memory(monkeypatch):
    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-revoke-memory")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    _issue_for_revoke(fake_client, "attempt-revoke-memory")
    fake_client.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 503", status_code=503
    )

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        assert revoke_ephemeral_sandbox_key("attempt-revoke-memory") is False

    assert "attempt-revoke-memory" not in _ACTIVE_KEY_IDS
    # The cached id stays (it expires with the key) for a later attempt.
    cached = cache.get(f"{_CACHE_KEY_PREFIX}attempt-revoke-memory")
    assert cached == "key-attempt-revoke-memory"


def _not_broadcast_error():
    from agentcc.services.gateway_client import GatewayClientError

    return GatewayClientError(
        "Gateway returned 503",
        status_code=503,
        error_code="revocation_not_broadcast",
    )


def test_a_revoke_not_broadcast_is_retried_until_it_lands(monkeypatch):
    """A replica without a copy of the key answers 503 revocation_not_broadcast;
    the revoke is tried again until a replica that holds it revokes it."""
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-revoke-retry")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    _issue_for_revoke(fake_client, "attempt-revoke-retry")
    fake_client.revoke_key.side_effect = [
        _not_broadcast_error(),
        _not_broadcast_error(),
        None,
    ]

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch("simulate.services.sandbox_ephemeral_key.time.sleep") as sleep,
    ):
        assert revoke_ephemeral_sandbox_key("attempt-revoke-retry") is True

    assert fake_client.revoke_key.call_count == 3
    assert sleep.call_count == 2
    assert cache.get(f"{_CACHE_KEY_PREFIX}attempt-revoke-retry") is None


def test_a_revoke_never_broadcast_gives_up_after_bounded_retries(monkeypatch):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-revoke-exhausted")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    _issue_for_revoke(fake_client, "attempt-revoke-exhausted")
    fake_client.revoke_key.side_effect = _not_broadcast_error()

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch("simulate.services.sandbox_ephemeral_key.time.sleep") as sleep,
        patch("simulate.services.sandbox_ephemeral_key.logger") as log,
    ):
        assert revoke_ephemeral_sandbox_key("attempt-revoke-exhausted") is False

    assert fake_client.revoke_key.call_count == 4
    assert sleep.call_count == 3
    log.warning.assert_called_once()
    assert log.warning.call_args.args[0] == "sandbox_ephemeral_key_revoke_failed"
    assert log.warning.call_args.kwargs["error_code"] == "revocation_not_broadcast"
    # The cached id stays for a later attempt.
    cached = cache.get(f"{_CACHE_KEY_PREFIX}attempt-revoke-exhausted")
    assert cached == "key-attempt-revoke-exhausted"


def test_a_revoke_answered_404_is_not_retried(monkeypatch):
    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-revoke-404-once")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    _issue_for_revoke(fake_client, "attempt-revoke-404-once")
    fake_client.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 404", status_code=404
    )

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch("simulate.services.sandbox_ephemeral_key.time.sleep") as sleep,
    ):
        assert revoke_ephemeral_sandbox_key("attempt-revoke-404-once") is True

    fake_client.revoke_key.assert_called_once()
    sleep.assert_not_called()


@pytest.mark.parametrize("missing_org", [None, "", "   "])
def test_issue_ephemeral_sandbox_key_never_mints_without_organization(
    monkeypatch, missing_org
):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-no-org")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)

    fake_client = MagicMock()
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        assert (
            issue_ephemeral_sandbox_key(
                run_id="attempt-no-org",
                models=["openai/gpt-4o-mini"],
                organization_id=missing_org,
                extra_metadata={"org_id": READING_ORG},
            )
            is None
        )
    fake_client.create_key.assert_not_called()

    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        issue_ephemeral_sandbox_key(
            run_id="attempt-no-org-strict",
            models=["openai/gpt-4o-mini"],
            organization_id=missing_org,
        )
    assert exc_info.value.code == "sandbox_ephemeral_key_org_required"
    assert exc_info.value.status_code == 503
    fake_client.create_key.assert_not_called()


def test_extra_metadata_cannot_override_identity_or_reserved_fields(monkeypatch):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-reserved")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-res-1", "key": "sk-res-1"}

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        key = issue_ephemeral_sandbox_key(
            run_id="attempt-res-1",
            models=["vertex_ai/gemini-3.7-flash"],
            organization_id=READING_ORG,
            workspace_id="ws-real",
            user_id="user-real",
            extra_metadata={
                "org_id": "00000000-0000-4000-8000-000000000099",
                " org_id ": "00000000-0000-4000-8000-000000000099",
                "workspace_id": "ws-spoofed",
                "user_id": "user-spoofed",
                "billing": "platform_funded",
                "auth_platform_speech": "true",
                "ephemeral": "false",
                "rl_session_id": "sess-42",
            },
        )

    assert key is not None
    metadata = fake_client.create_key.call_args.kwargs["metadata"]
    assert metadata["org_id"] == READING_ORG
    assert metadata["workspace_id"] == "ws-real"
    assert metadata["user_id"] == "user-real"
    assert metadata["ephemeral"] == "true"
    assert "billing" not in metadata
    assert "auth_platform_speech" not in metadata
    assert metadata["rl_session_id"] == "sess-42"


def test_author_and_chat_in_sandbox_mint_keys_with_org_and_workspace(monkeypatch):
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-callers")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.side_effect = [
        {"id": "key-author-1", "key": "sk-author-1"},
        {"id": "key-chat-1", "key": "sk-chat-1"},
    ]
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(
        name="daytona",
        max_egress_domains=64,
        runtime_name="alk-hosted-v1",
        runtime_digest="sha256:test",
    )
    base_material = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        "AGENTCC_API_KEY": "sk-shared",
        "ALK_CLAUDE_GATEWAY_API_KEY": "sk-shared",
    }
    job = SimpleNamespace(
        id="job-org-1",
        organization_id=READING_ORG,
        workspace_id="ws-job-1",
        payload={"source": {"kind": "remote"}, "runtime": {}},
    )
    conversation = SimpleNamespace(
        id="conv-org-1",
        organization_id=READING_ORG,
        workspace_id="ws-chat-1",
    )

    class _StopAfterMint(RuntimeError):
        pass

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._platform_simulator_material",
            return_value=dict(base_material),
        ),
        patch("simulate.services.hosted_harness_gateway._mark_stage"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(b"src", ""),
        ),
        patch("simulate.services.hosted_harness_gateway._save_launch_payload"),
        patch("simulate.services.harness_agent_versions.stamp_built_commit"),
        patch(
            "simulate.services.hosted_harness_gateway._provider_import_authoring_material",
            return_value=({}, ""),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._authoring_egress_domains",
            side_effect=_StopAfterMint,
        ),
        pytest.raises(_StopAfterMint),
    ):
        gateway.author(job)

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._platform_simulator_material",
            return_value=dict(base_material),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._execution_ttl_seconds",
            return_value=1200,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.issue_conversation_capability",
            return_value=None,
        ),
    ):
        assert (
            gateway._start_chat_in_sandbox(
                job=job,
                conversation=conversation,
                attempt=SimpleNamespace(id="att-1"),
                sandbox=MagicMock(),
                endpoint_base_url="https://platform.example.test",
                claim_ref="claim-1",
                start_fence="fence-1",
            )
            is None
        )

    assert fake_client.create_key.call_count == 2
    author_meta = fake_client.create_key.call_args_list[0].kwargs["metadata"]
    assert author_meta["run_id"] == "author-job-org-1"
    assert author_meta["org_id"] == PLATFORM_ORG
    assert "workspace_id" not in author_meta
    assert author_meta["customer_org_id"] == READING_ORG
    assert author_meta["customer_workspace_id"] == "ws-job-1"
    assert author_meta["user_id"] == "sandbox:author-job-org-1"
    assert author_meta["auth_platform_speech"] == "true"
    assert author_meta["billing"] == "platform_funded"
    author_models = fake_client.create_key.call_args_list[0].kwargs["models"]
    assert not any(m.startswith(("deepgram/", "cartesia/")) for m in author_models)

    chat_meta = fake_client.create_key.call_args_list[1].kwargs["metadata"]
    assert chat_meta["run_id"] == "chat-conv-org-1"
    assert chat_meta["org_id"] == PLATFORM_ORG
    assert "workspace_id" not in chat_meta
    assert chat_meta["customer_org_id"] == READING_ORG
    assert chat_meta["customer_workspace_id"] == "ws-chat-1"
    assert chat_meta["user_id"] == "sandbox:chat-conv-org-1"
    assert chat_meta["auth_platform_speech"] == "true"
    assert chat_meta["billing"] == "platform_funded"
    chat_models = fake_client.create_key.call_args_list[1].kwargs["models"]
    assert not any(m.startswith(("deepgram/", "cartesia/")) for m in chat_models)


@pytest.mark.django_db
def test_customer_org_without_vertex_provider_uses_platform_org_or_falls_back(
    monkeypatch, settings
):
    import hashlib

    from accounts.models import Organization
    from agentcc.models import AgentccAPIKey, AgentccProviderCredential

    platform_organization = Organization.objects.create(name="Platform Sim Org")
    customer_organization = Organization.objects.create(name="Customer No Vertex Org")
    assert not AgentccProviderCredential.no_workspace_objects.filter(
        organization=customer_organization
    ).exists()

    settings.RL_METERING_PLATFORM_ORG_ID = ""
    harness_key = "sk-shared-platform-harness"
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", harness_key)
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-platform")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "vertex_ai/gemini-3.8-flash")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)

    stored_harness = AgentccAPIKey.no_workspace_objects.create(
        organization=platform_organization,
        gateway_key_id="gk-platform-harness-test",
        name="harness-test",
        key_hash=hashlib.sha256(harness_key.encode()).hexdigest(),
    )

    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-plat-1", "key": "sk-plat-1"}
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        env = _platform_simulator_material(
            run_id="job-no-vertex",
            organization_id=customer_organization.id,
            workspace_id="ws-customer",
        )

    assert env["AGENTCC_API_KEY"] == "sk-plat-1"
    metadata = fake_client.create_key.call_args.kwargs["metadata"]
    assert metadata["org_id"] == str(platform_organization.id)
    assert metadata["org_id"] != str(customer_organization.id)
    assert "workspace_id" not in metadata
    assert metadata["customer_org_id"] == str(customer_organization.id)
    assert metadata["customer_workspace_id"] == "ws-customer"
    assert metadata["auth_platform_speech"] == "true"
    assert metadata["billing"] == "platform_funded"

    AgentccAPIKey.no_workspace_objects.filter(id=stored_harness.id).update(deleted=True)
    fake_client.reset_mock()
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        fallback_env = _platform_simulator_material(
            run_id="job-no-platform-org",
            organization_id=customer_organization.id,
        )
    assert fallback_env["AGENTCC_API_KEY"] == harness_key
    fake_client.create_key.assert_not_called()

    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _platform_simulator_material(
            run_id="job-no-platform-org-strict",
            organization_id=customer_organization.id,
        )
    assert exc_info.value.code == "sandbox_ephemeral_key_org_required"
    assert exc_info.value.status_code == 503
    fake_client.create_key.assert_not_called()


@pytest.mark.django_db
def test_reading_sandbox_refuses_without_organization_and_mints_no_gateway_key(
    monkeypatch, settings
):
    from simulate.services import agent_reading_sandbox

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-harness-key-reading")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-reading")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "openai/gpt-4o-mini")

    fake_client = MagicMock()
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.agent_reading_sandbox._provider",
            return_value=MagicMock(name="daytona"),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        with agent_reading_sandbox._sandbox(
            b"tarbytes",
            {"run_id": "r-no-org"},
            {"futureagi.reading": "test"},
            organization_id=None,
        ):
            pass

    assert exc_info.value.code == "reading_model_credential_unavailable"
    fake_client.create_key.assert_not_called()


def test_remember_ephemeral_sandbox_key_alias_uses_cache_only_and_clamps_ttl():
    recorded: list[tuple[str, str, int]] = []
    real_set = cache.set

    def _capture_set(key, value, timeout=None, *args, **kwargs):
        recorded.append((key, value, timeout))
        return real_set(key, value, timeout, *args, **kwargs)

    with patch.object(cache, "set", side_effect=_capture_set):
        remember_ephemeral_sandbox_key_alias("sbx-clamp", "key-clamp", ttl_seconds=5)

    assert _ACTIVE_KEY_IDS == {}
    assert cache.get(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-clamp") == "key-clamp"
    assert recorded == [(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-clamp", "key-clamp", 3660)]


def test_revoke_by_ref_explicit_key_clears_alias_only_when_cached_value_matches(
    monkeypatch,
):
    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-explicit-alias")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    alias_key = f"{_CACHE_KEY_PREFIX}chat-ref-sbx-shared"

    # When the alias already points at a newer key, revoking an older key_id leaves it intact.
    remember_ephemeral_sandbox_key_alias("sbx-shared", "key-newer", ttl_seconds=600)
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-1",
                "sbx-shared",
                key_id="key-old",
                has_other_live_lease=lambda: False,
            )
            is True
        )
    fake_client.revoke_key.assert_called_once_with("key-old")
    assert cache.get(alias_key) == "key-newer"

    # When revocation fails, even a matching alias stays cached for retry.
    fake_client.revoke_key.reset_mock()
    fake_client.revoke_key.side_effect = GatewayClientError(
        "Gateway returned 503", status_code=503
    )
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-1",
                "sbx-shared",
                key_id="key-newer",
                has_other_live_lease=lambda: False,
            )
            is False
        )
    assert cache.get(alias_key) == "key-newer"

    # Once revocation succeeds for the matching key_id, the alias is cleared.
    fake_client.revoke_key.reset_mock()
    fake_client.revoke_key.side_effect = None
    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-1",
                "sbx-shared",
                key_id="key-newer",
                has_other_live_lease=lambda: False,
            )
            is True
        )
    fake_client.revoke_key.assert_called_once_with("key-newer")
    assert cache.get(alias_key) is None


def test_revoke_by_ref_alias_hit_revokes_only_old_key_and_handles_transient_failure(
    monkeypatch,
):
    from agentcc.services.gateway_client import GatewayClientError

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-alias-hit")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    fake_client.create_key.side_effect = [
        {"id": "key-old-1", "key": "sk-old-1"},
        {"id": "key-new-2", "key": "sk-new-2"},
    ]

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        first = issue_ephemeral_sandbox_key(
            run_id="chat-conv-2",
            models=["openai/gpt-4o-mini"],
            organization_id=PLATFORM_ORG,
            ttl_seconds=600,
        )
        assert first is not None
        remember_ephemeral_sandbox_key_alias("sbx-old", first.key_id, ttl_seconds=600)

        second = issue_ephemeral_sandbox_key(
            run_id="chat-conv-2",
            models=["openai/gpt-4o-mini"],
            organization_id=PLATFORM_ORG,
            ttl_seconds=600,
        )
        assert second is not None
        remember_ephemeral_sandbox_key_alias("sbx-new", second.key_id, ttl_seconds=600)

        # Transient failure keeps the old alias cached and preserves the newer key in memory.
        fake_client.revoke_key.side_effect = GatewayClientError(
            "Gateway returned 503", status_code=503
        )
        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-2", "sbx-old", has_other_live_lease=lambda: True
            )
            is False
        )
        assert cache.get(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-old") == "key-old-1"
        assert _ACTIVE_KEY_IDS.get("chat-conv-2") == "key-new-2"
        assert cache.get(f"{_CACHE_KEY_PREFIX}chat-conv-2") == "key-new-2"

        # Retry succeeds, clears only the old alias, and keeps the new key untouched.
        fake_client.revoke_key.side_effect = None
        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-2", "sbx-old", has_other_live_lease=lambda: True
            )
            is True
        )

    assert [c.args for c in fake_client.revoke_key.call_args_list] == [
        ("key-old-1",),
        ("key-old-1",),
    ]
    assert cache.get(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-old") is None
    assert cache.get(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-new") == "key-new-2"
    assert _ACTIVE_KEY_IDS.get("chat-conv-2") == "key-new-2"
    assert cache.get(f"{_CACHE_KEY_PREFIX}chat-conv-2") == "key-new-2"


def test_revoke_by_ref_cache_miss_checks_other_lease_and_avoids_check_then_act_race(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-cache-miss")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    fake_client.create_key.side_effect = [
        {"id": "key-predeploy-1", "key": "sk-predeploy-1"},
        {"id": "key-concurrent-2", "key": "sk-concurrent-2"},
    ]

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        # Empty tracking short-circuits before checking leases.
        lease_checked = []
        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-empty",
                "sbx-none",
                has_other_live_lease=lambda: lease_checked.append(True) or False,
            )
            is False
        )
        assert lease_checked == []

        first = issue_ephemeral_sandbox_key(
            run_id="chat-conv-3",
            models=["openai/gpt-4o-mini"],
            organization_id=PLATFORM_ORG,
            ttl_seconds=600,
        )
        assert first is not None

        # Another live lease skips fallback revocation.
        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-3", "sbx-old", has_other_live_lease=lambda: True
            )
            is False
        )
        fake_client.revoke_key.assert_not_called()
        assert _ACTIVE_KEY_IDS.get("chat-conv-3") == "key-predeploy-1"

        # If a successor mints a new key while has_other_live_lease() runs, only the
        # pre-captured fallback_id is revoked and the successor key stays tracked.
        def _concurrent_mint_then_false() -> bool:
            issue_ephemeral_sandbox_key(
                run_id="chat-conv-3",
                models=["openai/gpt-4o-mini"],
                organization_id=PLATFORM_ORG,
                ttl_seconds=600,
            )
            return False

        assert (
            revoke_ephemeral_sandbox_key_by_ref(
                "conv-3", "sbx-old", has_other_live_lease=_concurrent_mint_then_false
            )
            is True
        )

    fake_client.revoke_key.assert_called_once_with("key-predeploy-1")
    assert _ACTIVE_KEY_IDS.get("chat-conv-3") == "key-concurrent-2"
    assert cache.get(f"{_CACHE_KEY_PREFIX}chat-conv-3") == "key-concurrent-2"


@pytest.mark.parametrize(
    ("deployment", "value", "required"),
    [
        # Unset or blank: the deployment decides. A Cloud region with per-run keys
        # configured refuses rather than hand the shared key to a sandbox; a
        # self-hosted install keeps the fallback.
        ("US", None, True),
        ("EU", None, True),
        ("DEV", None, True),
        (" us ", None, True),
        ("US", "", True),
        ("US", "   ", True),
        ("", None, False),
        ("false", None, False),
        ("selfhosted", None, False),
        ("", "", False),
        # An explicit value wins in either direction.
        ("US", "false", False),
        ("EU", "0", False),
        ("DEV", "off", False),
        ("", "true", True),
        ("", "1", True),
        ("", " ON ", True),
        ("", "no", False),
    ],
)
def test_ephemeral_keys_required_default_follows_the_deployment(
    settings, monkeypatch, deployment, value, required
):
    from simulate.services.sandbox_ephemeral_key import _ephemeral_keys_required

    settings.CLOUD_DEPLOYMENT = deployment
    settings.RL_METERING_PLATFORM_ORG_ID = PLATFORM_ORG
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    if value is None:
        monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    else:
        monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", value)

    assert _ephemeral_keys_required() is required


_PER_RUN_KEY_ENV = (
    "AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY",
    "AGENTCC_SANDBOX_EPHEMERAL_KEYS",
)


@pytest.mark.parametrize("deployment", ["US", "EU", "DEV"])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_cloud_without_per_run_key_settings_mints_none_and_requires_none(
    settings, monkeypatch, deployment, value
):
    """A region with none of the settings keeps its harness key: nothing is minted,
    even with gateway admin access, and no launch is refused for it."""
    from simulate.services.sandbox_ephemeral_key import (
        _ephemeral_keys_required,
        issue_platform_sandbox_key,
    )

    settings.CLOUD_DEPLOYMENT = deployment
    settings.RL_METERING_PLATFORM_ORG_ID = value or ""
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-unconfigured")
    for name in _PER_RUN_KEY_ENV:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-static-harness-key")

    fake_client = MagicMock()
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
    ):
        assert _ephemeral_keys_required() is False
        assert issue_platform_sandbox_key(run_id="run-1", models=["m"]) is None
        # An RL session's key would otherwise be minted in the customer's own
        # organization, which need not have the simulator's provider.
        assert (
            issue_ephemeral_sandbox_key(
                run_id="rl-session-1", models=["m"], organization_id=READING_ORG
            )
            is None
        )
        env = _platform_simulator_material(
            run_id="run-2", organization_id=READING_ORG, ttl_seconds=600
        )

    assert env["AGENTCC_API_KEY"] == "sk-shared-static-harness-key"
    fake_client.create_key.assert_not_called()


@pytest.mark.parametrize("name", ["RL_METERING_PLATFORM_ORG_ID", *_PER_RUN_KEY_ENV])
def test_any_per_run_key_setting_turns_them_on_and_requires_them_on_cloud(
    settings, monkeypatch, name
):
    from simulate.services.sandbox_ephemeral_key import (
        _ephemeral_keys_enabled,
        _ephemeral_keys_required,
    )

    settings.CLOUD_DEPLOYMENT = "US"
    settings.RL_METERING_PLATFORM_ORG_ID = ""
    for env_name in _PER_RUN_KEY_ENV:
        monkeypatch.delenv(env_name, raising=False)
    if name in _PER_RUN_KEY_ENV:
        monkeypatch.setenv(name, "true")
    else:
        setattr(settings, name, PLATFORM_ORG)

    assert _ephemeral_keys_enabled() is True
    assert _ephemeral_keys_required() is True


def test_cloud_default_refuses_a_launch_without_admin_token(settings, monkeypatch):
    """On Future AGI Cloud with per-run keys configured, a launch that cannot mint
    its key is refused instead of receiving the shared harness key."""
    settings.CLOUD_DEPLOYMENT = "US"
    settings.RL_METERING_PLATFORM_ORG_ID = PLATFORM_ORG
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-static-harness-key")

    with pytest.raises(HostedHarnessError) as exc_info:
        _platform_simulator_material(
            run_id="attempt-cloud-default-1",
            organization_id=READING_ORG,
            ttl_seconds=600,
        )

    assert exc_info.value.code == "sandbox_ephemeral_key_unavailable"
    assert exc_info.value.status_code == 503
    assert "sk-shared-static-harness-key" not in str(exc_info.value)


def test_cloud_rollback_value_keeps_the_shared_key_fallback(settings, monkeypatch):
    """``AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY=false`` turns the Cloud default off."""
    settings.CLOUD_DEPLOYMENT = "US"
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "false")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-shared-static-harness-key")

    env = _platform_simulator_material(
        run_id="attempt-cloud-rollback-1",
        organization_id=READING_ORG,
        ttl_seconds=600,
    )

    assert env["AGENTCC_API_KEY"] == "sk-shared-static-harness-key"


def test_build_gateway_admin_client_routes_admin_requests_to_admin_url(monkeypatch):
    from simulate.services.sandbox_ephemeral_key import _build_gateway_admin_client

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", "http://agentcc-gateway:8080")
    monkeypatch.setenv("AGENTCC_ADMIN_URL", "http://agentcc-gateway:8081")

    client = _build_gateway_admin_client()

    assert client is not None
    assert client.base_url == "http://agentcc-gateway:8080"
    assert client.admin_base_url == "http://agentcc-gateway:8081"

    captured_urls: list[str] = []

    class _FakeResp:
        status_code = 200
        content = b'{"id": "gk-1", "key": "sk-test"}'

        def json(self):
            return {"id": "gk-1", "key": "sk-test"}

    def _fake_request(_self, method, url, **_kwargs):
        captured_urls.append(f"{method} {url}")
        return _FakeResp()

    with patch("httpx.Client.request", _fake_request):
        client.create_key(name="sandbox-key", owner="org-1")

    assert captured_urls == ["POST http://agentcc-gateway:8081/-/keys"]


def test_build_gateway_admin_client_falls_back_to_internal_url_without_admin_url(
    monkeypatch,
):
    from simulate.services.sandbox_ephemeral_key import _build_gateway_admin_client

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", "http://agentcc-gateway:8080")
    monkeypatch.delenv("AGENTCC_ADMIN_URL", raising=False)

    client = _build_gateway_admin_client()

    assert client is not None
    assert client.base_url == "http://agentcc-gateway:8080"
    assert client.admin_base_url == "http://agentcc-gateway:8080"


def test_issue_platform_sandbox_key_speech_relay_flag_controls_metadata(monkeypatch):
    from simulate.services.sandbox_ephemeral_key import issue_platform_sandbox_key

    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    fake_client.create_key.side_effect = [
        {"id": "key-speech-default", "key": "ephemeral-speech-default"},
        {"id": "key-speech-off", "key": "ephemeral-speech-off"},
    ]

    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.sandbox_ephemeral_key._resolve_platform_org_id",
            return_value=PLATFORM_ORG,
        ),
    ):
        default_key = issue_platform_sandbox_key(
            run_id="run-speech-default",
            models=["vertex_ai/gemini-3.7-flash"],
            customer_organization_id=READING_ORG,
        )
        no_speech_key = issue_platform_sandbox_key(
            run_id="run-speech-off",
            models=["vertex_ai/gemini-3.7-flash"],
            customer_organization_id=READING_ORG,
            speech_relay=False,
        )

    assert default_key is not None and default_key.key_id == "key-speech-default"
    assert no_speech_key is not None and no_speech_key.key_id == "key-speech-off"
    default_meta = fake_client.create_key.call_args_list[0].kwargs["metadata"]
    no_speech_meta = fake_client.create_key.call_args_list[1].kwargs["metadata"]
    assert default_meta["auth_platform_speech"] == "true"
    assert "auth_platform_speech" not in no_speech_meta
    assert no_speech_meta["billing"] == "platform_funded"


def _tar_gz_with_contract(contract: dict) -> bytes:
    import io
    import json
    import tarfile

    buf = io.BytesIO()
    raw = json.dumps(contract).encode("utf-8")
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="contract.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def test_resolved_livekit_voice_launch_includes_default_speech_models(monkeypatch):
    """Post-authoring resolved LiveKit voice run (unset SIMULATOR_STT_*/TTS_*)
    mints ephemeral key allowing Deepgram STT + Deepgram/Cartesia TTS models
    without cartesia/ink-2 or wildcards."""
    from simulate.services.hosted_harness_gateway import (
        _launch_may_use_speech,
        _require_ephemeral_sandbox_key,
        resolve_authored_connector,
    )

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-voice-lk")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_MODEL", raising=False)

    raw_payload = {
        "agent": {
            "connector": "auto",
            "secret_refs": {
                "LIVEKIT_URL": "s1",
                "LIVEKIT_API_KEY": "s2",
                "LIVEKIT_API_SECRET": "s3",
            },
        },
        "metadata": {},
    }
    archive = _tar_gz_with_contract({"modality": "voice"})
    payload = resolve_authored_connector(raw_payload, archive)
    assert payload["agent"]["connector"] == "livekit"
    assert payload["metadata"]["connector_resolved_from_auto"] is True

    assert _launch_may_use_speech(payload, {}) is True

    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-lk-voice", "key": "sk-lk-voice"}
    simulator_env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        "AGENTCC_API_KEY": "sk-shared",
        "ALK_CLAUDE_GATEWAY_API_KEY": "sk-shared",
    }
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
    ):
        updated, key_id = _require_ephemeral_sandbox_key(
            simulator_env,
            run_id="job-livekit-voice-1",
            ttl_seconds=1800,
            organization_id=READING_ORG,
            include_speech=_launch_may_use_speech(payload, {}),
        )

    assert key_id == "key-lk-voice"
    assert updated["AGENTCC_API_KEY"] == "sk-lk-voice"
    models = fake_client.create_key.call_args.kwargs["models"]
    for required in (
        "vertex_ai/gemini-3.8-flash",
        "vertex_ai/gemini-3.7-flash",
        "deepgram/nova-3",
        "deepgram/aura",
        "deepgram/aura-2",
        "cartesia/sonic-3.6",
        "cartesia/sonic-3",
    ):
        assert required in models
    assert "cartesia/ink-2" not in models
    assert "*" not in models


@pytest.mark.parametrize("connector", ["livekit", "phone", "vapi", "retell"])
def test_explicit_voice_connectors_include_speech_models(monkeypatch, connector):
    from simulate.services.hosted_harness_gateway import (
        _launch_may_use_speech,
        _require_ephemeral_sandbox_key,
    )

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", f"admin-token-{connector}")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    payload = {"agent": {"connector": connector}}

    assert _launch_may_use_speech(payload, {}) is True

    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": f"key-{connector}",
        "key": f"sk-{connector}",
    }
    simulator_env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "AGENTCC_API_KEY": "sk-shared",
    }
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
    ):
        _updated, key_id = _require_ephemeral_sandbox_key(
            simulator_env,
            run_id=f"job-{connector}-1",
            ttl_seconds=1800,
            organization_id=READING_ORG,
            include_speech=_launch_may_use_speech(payload, {}),
        )

    assert key_id == f"key-{connector}"
    models = fake_client.create_key.call_args.kwargs["models"]
    assert {
        "deepgram/nova-3",
        "deepgram/aura",
        "deepgram/aura-2",
        "cartesia/sonic-3.6",
        "cartesia/sonic-3",
    } <= set(models)
    assert "cartesia/ink-2" not in models


def test_simulator_speech_models_explicit_deepgram_stt_and_tts():
    from simulate.services.hosted_harness_gateway import (
        _canonical_speech_model,
        _sandbox_model_allowlist,
        _simulator_speech_models,
    )

    env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "SIMULATOR_STT_PROVIDER": "deepgram",
        "SIMULATOR_STT_MODEL": "nova-2",
        "SIMULATOR_TTS_PROVIDER": "deepgram",
        "SIMULATOR_TTS_MODEL": "aura-2-thalia-en",
    }
    speech = _simulator_speech_models(env)
    assert speech == [
        "deepgram/nova-3",
        "deepgram/nova-2",
        "deepgram/aura",
        "deepgram/aura-2",
    ]
    assert "deepgram/aura-2-thalia-en" not in speech
    assert not any(m.startswith("cartesia/") for m in speech)

    allowlist = _sandbox_model_allowlist(env, include_speech=True)
    for expected in speech:
        assert expected in allowlist

    # Aura-1 persona voice names collapse to deepgram/aura; placeholders and wildcards ignored.
    assert _canonical_speech_model("deepgram", "aura-luna-en") == "deepgram/aura"
    assert (
        _canonical_speech_model("deepgram", "aura-2-andromeda-en") == "deepgram/aura-2"
    )
    assert _canonical_speech_model("deepgram", "gpt-4o-mini-transcribe") == ""
    assert _canonical_speech_model("cartesia", "gpt-4o-mini-tts") == ""
    assert _canonical_speech_model("deepgram", "*") == ""
    # Never strips or switches mismatched vendor prefixes (mirrors speech.go RequestModel).
    assert (
        _canonical_speech_model("deepgram", "cartesia/sonic-3")
        == "deepgram/cartesia/sonic-3"
    )


def test_simulator_speech_models_explicit_deepgram_stt_and_cartesia_tts():
    from simulate.services.hosted_harness_gateway import _simulator_speech_models

    env = {
        "SIMULATOR_STT_PROVIDER": "deepgram",
        "SIMULATOR_TTS_PROVIDER": "cartesia",
        "SIMULATOR_TTS_MODEL": "sonic-2",
    }
    speech = _simulator_speech_models(env)
    assert speech == [
        "deepgram/nova-3",
        "cartesia/sonic-3.6",
        "cartesia/sonic-3",
        "cartesia/sonic-2",
    ]
    assert not any(m.startswith("deepgram/aura") for m in speech)
    assert "cartesia/ink-2" not in speech


def test_simulator_speech_models_explicit_cartesia_stt():
    from simulate.services.hosted_harness_gateway import _simulator_speech_models

    env = {
        "SIMULATOR_STT_PROVIDER": "cartesia",
        "SIMULATOR_TTS_PROVIDER": "cartesia",
    }
    speech = _simulator_speech_models(env)
    assert speech == [
        "cartesia/ink-2",
        "cartesia/sonic-3.6",
        "cartesia/sonic-3",
    ]
    assert not any(m.startswith("deepgram/") for m in speech)


@pytest.mark.parametrize(
    "connector",
    [
        "chat_endpoint",
        "cua_endpoint",
        "http",
        "mcp_client",
        "retell_chat",
        "hosted_agent",
        "unknown_connector",
    ],
)
def test_non_voice_and_unknown_connectors_exclude_speech_models(connector):
    from simulate.services.hosted_harness_gateway import _launch_may_use_speech

    assert _launch_may_use_speech({"agent": {"connector": connector}}, {}) is False


def test_auto_connector_speech_decision_uses_secrets_and_contract_priority():
    import json

    from simulate.services.hosted_harness_gateway import (
        _launch_may_use_speech,
        _resolve_launch_contract,
    )

    auto_payload = {"agent": {"connector": "auto"}}

    # LiveKit URL in secrets_map resolves auto -> livekit -> True even without a contract.
    assert (
        _launch_may_use_speech(auto_payload, {"LIVEKIT_URL": "wss://lk.example"})
        is True
    )

    # Contract modality decides unresolved auto launches; no contract stays True.
    assert (
        _launch_may_use_speech(auto_payload, {}, contract={"modality": "voice"}) is True
    )
    assert (
        _launch_may_use_speech(auto_payload, {}, contract={"modality": "text"}) is False
    )
    assert (
        _launch_may_use_speech(auto_payload, {}, contract={"modality": "chat"}) is False
    )
    assert _launch_may_use_speech(auto_payload, {}, contract=None) is True

    # Priority order: authoring_archive/build_checkpoint_archive -> job stage outputs -> seed_contract.
    empty_job = SimpleNamespace(stage_outputs=[])
    text_archive = _tar_gz_with_contract({"modality": "text"})
    seed_voice = json.dumps({"modality": "voice"}).encode("utf-8")
    seed_text = json.dumps({"modality": "text"}).encode("utf-8")

    # Replayed authoring archive with text contract beats empty job & seed contract.
    resolved_from_archive = _resolve_launch_contract(
        authoring_archive=text_archive,
        job=empty_job,
        seed_contract=seed_voice,
    )
    assert resolved_from_archive == {"modality": "text"}
    assert (
        _launch_may_use_speech(auto_payload, {}, contract=resolved_from_archive)
        is False
    )

    # Checkpoint archive works when authoring_archive is None.
    resolved_from_checkpoint = _resolve_launch_contract(
        build_checkpoint_archive=text_archive,
        job=empty_job,
        seed_contract=seed_voice,
    )
    assert resolved_from_checkpoint == {"modality": "text"}

    # Job stage outputs beat seed_contract when no archive is present.
    with patch(
        "simulate.services.hosted_harness_gateway.authored_contract_data",
        return_value={"modality": "text"},
    ):
        resolved_from_job = _resolve_launch_contract(
            job=empty_job,
            seed_contract=seed_voice,
        )
    assert resolved_from_job == {"modality": "text"}
    assert _launch_may_use_speech(auto_payload, {}, contract=resolved_from_job) is False

    # Seed contract fallback applies when neither archive nor job has a contract.
    with patch(
        "simulate.services.hosted_harness_gateway.authored_contract_data",
        return_value={},
    ):
        resolved_from_seed = _resolve_launch_contract(
            job=empty_job,
            seed_contract=seed_text,
        )
    assert resolved_from_seed == {"modality": "text"}
    assert (
        _launch_may_use_speech(auto_payload, {}, contract=resolved_from_seed) is False
    )


def test_frozen_releases_voice_and_non_voice_speech_allowlist(monkeypatch):
    from simulate.services.harness_releases import apply_frozen_simulator
    from simulate.services.hosted_harness_gateway import (
        _launch_may_use_speech,
        _require_ephemeral_sandbox_key,
    )

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-frozen")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    voice_release = SimpleNamespace(
        simulator={
            "llm": {"provider": "vertex", "model": "vertex_ai/gemini-3.8-flash"},
            "voice": {
                "stt": "deepgram/nova-2",
                "tts": "cartesia/sonic-3.6",
                "voice": "voice-id-1",
            },
        }
    )
    text_release = SimpleNamespace(
        simulator={
            "llm": {"provider": "vertex", "model": "vertex_ai/gemini-3.8-flash"},
            "voice": None,
        }
    )

    assert _launch_may_use_speech({}, {}, release=voice_release) is True
    assert _launch_may_use_speech({}, {}, release=text_release) is False

    simulator_env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "AGENTCC_API_KEY": "sk-shared",
    }
    apply_frozen_simulator(simulator_env, voice_release.simulator)

    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": "key-frozen-voice",
        "key": "sk-frozen-voice",
    }
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
    ):
        _updated, key_id = _require_ephemeral_sandbox_key(
            simulator_env,
            run_id="job-frozen-voice-1",
            ttl_seconds=1800,
            organization_id=READING_ORG,
            include_speech=_launch_may_use_speech({}, {}, release=voice_release),
        )

    assert key_id == "key-frozen-voice"
    models = fake_client.create_key.call_args.kwargs["models"]
    assert {
        "vertex_ai/gemini-3.8-flash",
        "deepgram/nova-2",
        "deepgram/nova-3",
        "cartesia/sonic-3.6",
        "cartesia/sonic-3",
    } <= set(models)
    assert not any(m.startswith("deepgram/aura") for m in models)
    assert "cartesia/ink-2" not in models


def test_non_calling_and_reading_fallback_stay_llm_only(monkeypatch, settings):
    from simulate.services.hosted_harness_gateway import (
        _require_scoped_model_sandbox_env,
    )

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    simulator_env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        "SIMULATOR_STT_PROVIDER": "deepgram",
        "SIMULATOR_TTS_PROVIDER": "cartesia",
        "AGENTCC_BASE_URL": "https://gateway.example",
        "AGENTCC_API_KEY": "sk-shared",
        "ALK_CLAUDE_GATEWAY_API_KEY": "sk-shared",
    }

    captured: dict[str, object] = {}

    def _fake_sandbox_model_material(env, **kwargs):
        captured["models"] = list(kwargs["models"])
        return dict(env), "tok-reading-1"

    with (
        patch(
            "simulate.services.reading_model_credentials.sandbox_model_material",
            side_effect=_fake_sandbox_model_material,
        ),
        patch("simulate.services.reading_model_credentials.remember_run_token"),
    ):
        _env, key_id, reading_token = _require_scoped_model_sandbox_env(
            simulator_env,
            run_id="author-non-calling-1",
            ttl_seconds=1200,
            organization_id=READING_ORG,
        )

    assert key_id is None
    assert reading_token == "tok-reading-1"
    models = captured["models"]
    assert "vertex_ai/gemini-3.8-flash" in models
    assert not any(str(m).startswith(("deepgram/", "cartesia/")) for m in models)


def test_platform_simulator_material_include_speech_preserves_default_agentcc_model(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-long-lived-harness-key")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-material-speech")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "vertex_ai/gemini-3.8-flash")
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_MODEL", raising=False)
    monkeypatch.delenv("ALK_HARNESS_MODEL", raising=False)
    monkeypatch.delenv("SIMULATOR_STT_PROVIDER", raising=False)
    monkeypatch.delenv("SIMULATOR_TTS_PROVIDER", raising=False)
    monkeypatch.delenv("SIMULATOR_STT_MODEL", raising=False)
    monkeypatch.delenv("SIMULATOR_TTS_MODEL", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    fake_client = MagicMock()
    fake_client.create_key.side_effect = [
        {"id": "key-mat-llm-only", "key": "sk-mat-llm-only"},
        {"id": "key-mat-speech", "key": "sk-mat-speech"},
    ]
    with (
        patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=fake_client,
        ),
        patch(
            "simulate.services.rl_gateway_metering.platform_org",
            return_value=SimpleNamespace(id=PLATFORM_ORG),
        ),
    ):
        _platform_simulator_material(
            run_id="attempt-mat-llm-only",
            organization_id=READING_ORG,
            ttl_seconds=1800,
        )
        _platform_simulator_material(
            run_id="attempt-mat-speech",
            organization_id=READING_ORG,
            ttl_seconds=1800,
            include_speech=True,
        )

    llm_only_models = fake_client.create_key.call_args_list[0].kwargs["models"]
    assert "vertex_ai/gemini-3.8-flash" in llm_only_models
    assert "vertex_ai/gemini-3.7-flash" in llm_only_models
    assert not any(m.startswith(("deepgram/", "cartesia/")) for m in llm_only_models)

    speech_models = fake_client.create_key.call_args_list[1].kwargs["models"]
    for required in (
        "vertex_ai/gemini-3.8-flash",
        "vertex_ai/gemini-3.7-flash",
        "deepgram/nova-3",
        "deepgram/aura",
        "deepgram/aura-2",
        "cartesia/sonic-3.6",
        "cartesia/sonic-3",
    ):
        assert required in speech_models
    assert "cartesia/ink-2" not in speech_models
    assert "*" not in speech_models


def test_simulator_speech_models_unset_tts_provider_routes_model_by_family_and_cartesia_stt():
    from simulate.services.hosted_harness_gateway import (
        _launch_may_use_speech,
        _resolve_launch_contract,
        _simulator_speech_models,
    )

    aura_env = {"SIMULATOR_TTS_MODEL": "aura-2-thalia-en"}
    aura_models = _simulator_speech_models(aura_env)
    assert "deepgram/aura-2" in aura_models
    assert "cartesia/aura-2-thalia-en" not in aura_models

    sonic_env = {"SIMULATOR_TTS_MODEL": "sonic-2"}
    sonic_models = _simulator_speech_models(sonic_env)
    assert "cartesia/sonic-2" in sonic_models
    assert "deepgram/sonic-2" not in sonic_models

    cartesia_stt = _simulator_speech_models(
        {"SIMULATOR_STT_PROVIDER": "cartesia", "SIMULATOR_STT_MODEL": "ink-3"}
    )
    assert "cartesia/ink-2" in cartesia_stt
    assert "cartesia/ink-3" in cartesia_stt
    assert "deepgram/nova-3" not in cartesia_stt

    # _resolve_launch_contract priority: archive -> job -> seed_contract
    voice_archive = _tar_gz_with_contract({"modality": "voice"})
    text_seed = '{"modality": "text"}'
    contract_from_archive = _resolve_launch_contract(
        authoring_archive=voice_archive,
        seed_contract=text_seed,
    )
    assert (
        _launch_may_use_speech(
            {"agent": {"connector": "auto"}}, {}, contract=contract_from_archive
        )
        is True
    )

    contract_from_seed = _resolve_launch_contract(seed_contract=text_seed)
    assert (
        _launch_may_use_speech(
            {"agent": {"connector": "auto"}}, {}, contract=contract_from_seed
        )
        is False
    )
    assert (
        _launch_may_use_speech(
            {"agent": {"connector": "auto"}},
            {},
            contract=_resolve_launch_contract(seed_contract="not-json"),
        )
        is True
    )


def test_extend_ephemeral_sandbox_key_updates_gateway_and_registry(monkeypatch):
    from datetime import UTC

    from simulate.services.sandbox_ephemeral_key import (
        extend_ephemeral_sandbox_key,
        list_tracked_sandbox_keys,
        sweep_sandbox_ephemeral_keys,
    )

    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    fake_client.create_key.return_value = {
        "id": "key-extend-1",
        "key": "ephemeral-extend-1",
    }

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        minted = issue_ephemeral_sandbox_key(
            run_id="run-extend-1",
            models=["openai/gpt-4o-mini"],
            organization_id="org-1",
            ttl_seconds=600,
        )
        assert minted is not None
        create_kwargs = fake_client.create_key.call_args.kwargs
        assert create_kwargs["expires_at"] == minted.expires_at

        renew_at = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
        new_expiry = extend_ephemeral_sandbox_key(
            "run-extend-1",
            1800,
            now=renew_at,
        )

        expected = renew_at + timedelta(seconds=1800)
        assert new_expiry == expected
        fake_client.update_key.assert_called_once_with(
            "key-extend-1",
            expires_at=expected,
        )
        tracked = list_tracked_sandbox_keys()
        assert tracked["key-extend-1"]["expires_at"] == expected.isoformat()

        stats = sweep_sandbox_ephemeral_keys(now=renew_at + timedelta(seconds=900))
        assert stats["revoked"] == 0
        assert stats["kept_active"] == 1


def test_extend_ephemeral_sandbox_key_by_ref_uses_alias_and_handles_gateway_error():
    from datetime import UTC

    from agentcc.services.gateway_client import GatewayClientError
    from simulate.services.sandbox_ephemeral_key import (
        extend_ephemeral_sandbox_key_by_ref,
    )

    remember_ephemeral_sandbox_key_alias("sbx-chat-1", "key-chat-1", 600)
    fake_client = MagicMock()
    renew_at = datetime(2026, 5, 1, 13, 0, 0, tzinfo=UTC)

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        updated = extend_ephemeral_sandbox_key_by_ref(
            "conv-1",
            "sbx-chat-1",
            1800,
            now=renew_at,
        )
        assert updated == renew_at + timedelta(seconds=1800)
        fake_client.update_key.assert_called_once_with(
            "key-chat-1",
            expires_at=renew_at + timedelta(seconds=1800),
        )

        fake_client.update_key.side_effect = GatewayClientError(
            "gateway unavailable",
            status_code=503,
            error_code="unavailable",
        )
        assert (
            extend_ephemeral_sandbox_key_by_ref(
                "conv-1",
                "sbx-chat-1",
                1800,
                now=renew_at,
            )
            is None
        )
