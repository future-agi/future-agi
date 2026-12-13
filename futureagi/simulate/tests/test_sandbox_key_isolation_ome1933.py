"""Tests for OME-1933 AC1 and AC3: sandbox key isolation & reading document scrubbing."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from simulate.services import agent_reading_sandbox as ars
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import platform_model_gateway


def test_non_hosted_sandbox_refuses_internal_key_fallback(settings, monkeypatch):
    """AC1: with CLOUD_DEPLOYMENT unset and only AGENTCC_INTERNAL_API_KEY set, sandbox refuses 503."""
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-operator-key-999")

    with pytest.raises(HostedHarnessError) as exc_info:
        platform_model_gateway(for_sandbox=True)

    assert exc_info.value.code == "agentcc_not_configured"
    assert exc_info.value.status_code == 503
    assert "internal-operator-key-999" not in str(exc_info.value)


def test_reading_collected_documents_scrub_raw_and_encoded_secrets(monkeypatch):
    """AC3: agent.json and contract.json never retain raw, base64, or URL-encoded secret values."""
    secret = "-".join(["sample", "reading", "token"]) + "+a/b="
    b64_std = base64.b64encode(secret.encode()).decode("ascii")
    b64_unpadded = b64_std.rstrip("=")
    b64_url = base64.urlsafe_b64encode(secret.encode()).decode("ascii")
    url_enc = quote(secret, safe="")

    fake_reading = SimpleNamespace(
        failure=None,
        agent={
            "name": "leaker",
            f"key_{secret}": f"raw={secret}",
            "nested": [
                {"b64": b64_std, "unpadded": b64_unpadded},
                {b64_url: url_enc},
            ],
        },
        contract={
            "summary": f"leaked {url_enc} and {b64_std}",
            f"header_{b64_url}": secret,
        },
    )
    monkeypatch.setattr(ars, "collect_reading", lambda _sb: fake_reading)
    monkeypatch.setattr(ars, "_spend", lambda _sb: None)

    run = ars.SandboxRun(
        exit_code=0,
        output="",
        sandbox_id="sb-1",
        sandbox=object(),
        secret_values=(secret,),
    )
    failure, agent, contract, _spend = ars._collected(run)

    assert failure is None
    serialized = f"{agent!r} {contract!r}"
    for leak in (secret, b64_std, b64_unpadded, b64_url, url_enc):
        assert leak not in serialized
    assert "[REDACTED]" in serialized
