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
    assert create_kwargs["key_type"] == "platform_sandbox"
    assert "*" not in create_kwargs["models"]
    assert "openai/gpt-4o-mini" in create_kwargs["models"]
    assert "openai/gpt-4o-mini" in create_kwargs["models"]
    assert create_kwargs["metadata"]["scope"] == "simulate_sandbox"
    assert create_kwargs["metadata"]["run_id"] == "attempt-abc-123"
    assert create_kwargs["metadata"]["max_spend_usd"] == "12.50"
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


@pytest.mark.django_db
def test_reading_sandbox_mints_and_revokes_ephemeral_key(monkeypatch):
    from simulate.services import agent_reading_sandbox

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
        ) as (_sbx, ready_env, _timeout):
            assert ready_env["AGENTCC_API_KEY"] == "sk-reading-ephemeral-value"
            assert (
                ready_env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-reading-ephemeral-value"
            )
            assert ready_env["AGENTCC_API_KEY"] != "sk-shared-harness-key-reading"
            fake_client.revoke_key.assert_not_called()

    fake_client.revoke_key.assert_called_once_with("key-reading-ephemeral-1")


@pytest.mark.django_db
def test_harness_source_writer_mints_and_revokes_ephemeral_key(monkeypatch):
    from simulate.services import harness_source_writer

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
        organization_id=None,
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
    assert exec_env["AGENTCC_API_KEY"] == "sk-writer-ephemeral-value"
    assert exec_env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-writer-ephemeral-value"
    fake_client.revoke_key.assert_called_once_with("key-writer-ephemeral-1")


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
