"""Tests for per-run short-lived, model-scoped, spend-capped sandbox gateway keys."""

from __future__ import annotations

from datetime import datetime, timedelta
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
    assert "openai/gpt-4o-mini" in create_kwargs["models"]
    assert "openai/gpt-4o-mini" in create_kwargs["models"]
    assert create_kwargs["metadata"]["scope"] == "simulate_sandbox"
    assert create_kwargs["metadata"]["run_id"] == "attempt-abc-123"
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
            run_id="run-long", models=["openai/gpt-4o-mini"], ttl_seconds=10**7
        )

    assert issued is not None
    expires_at = fake_client.create_key.call_args.kwargs["expires_at"]
    assert expires_at == issued.expires_at
    assert expires_at - timezone.now() <= timedelta(hours=24)


def test_a_key_minted_without_an_org_names_no_org_or_billing(monkeypatch):
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-123")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": "key-8", "key": "sk-8"}

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        issue_ephemeral_sandbox_key(run_id="run-8", models=["openai/gpt-4o-mini"])

    metadata = fake_client.create_key.call_args.kwargs["metadata"]
    assert not {"org_id", "user_id", "billing"} & set(metadata)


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


# Readings and the reviewed writer run beside customer source, so they reach models
# through the platform's endpoint on a per-run token and never hold a gateway key, not
# even a per-run one.
READING_ORG = "7d1f6c1e-0000-4000-8000-000000000004"


@pytest.mark.django_db
def test_reading_sandbox_gets_a_run_token_and_no_gateway_key(monkeypatch, settings):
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
        "key": "sk-reading-ephemeral-value",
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
        ) as (_sbx, ready_env, _timeout):
            token = ready_env["AGENTCC_API_KEY"]
            assert token.startswith(reading_model_credentials.TOKEN_PREFIX)
            assert ready_env["ALK_CLAUDE_GATEWAY_API_KEY"] == token
            assert reading_model_credentials.authorize(token).organization_id == (
                READING_ORG
            )

    handed = repr(fake_sandbox.fs.upload_file.call_args_list) + repr(ready_env)
    assert "sk-shared-harness-key-reading" not in handed
    assert "sk-reading-ephemeral-value" not in handed
    fake_client.create_key.assert_not_called()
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
        )
        second = issue_ephemeral_sandbox_key(
            run_id="job-race-1",
            models=["openai/gpt-4o-mini"],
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

    env = _platform_simulator_material(run_id="attempt-default-1", ttl_seconds=600)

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

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=fake_client,
    ):
        env = _platform_simulator_material(
            run_id="attempt-control-plane-1", ttl_seconds=600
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
        issue_ephemeral_sandbox_key(run_id=run_id, models=["openai/gpt-4o-mini"])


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
            run_id="chat-conv-2", models=["openai/gpt-4o-mini"], ttl_seconds=600
        )
        assert first is not None
        remember_ephemeral_sandbox_key_alias("sbx-old", first.key_id, ttl_seconds=600)

        second = issue_ephemeral_sandbox_key(
            run_id="chat-conv-2", models=["openai/gpt-4o-mini"], ttl_seconds=600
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
            run_id="chat-conv-3", models=["openai/gpt-4o-mini"], ttl_seconds=600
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
                run_id="chat-conv-3", models=["openai/gpt-4o-mini"], ttl_seconds=600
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
