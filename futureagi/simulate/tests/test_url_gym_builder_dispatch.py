"""Regression tests ensuring Website URL builds bypass the code-agent builder session."""

from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.test_hosted_harness_gateway import _Daytona, _payload

_GATEWAY = "simulate.services.hosted_harness_gateway"


@pytest.mark.django_db
def test_website_build_skips_await_harness_when_builder_session_enabled(
    organization, settings, monkeypatch
) -> None:
    payload = _payload()
    payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/start",
            "mode": "replay",
            "extra_origins": ["cdn.example.com"],
            "max_states": 20,
            "capture_write_policy": "block",
            "authorization_attested": True,
            "target_is_test_tenant": False,
        },
    }
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["metadata"] = {}

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-website-direct-capture"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BUILDER_SESSION = True
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire",
        Mock(
            side_effect=AssertionError(
                "HostedSourceAcquirer.acquire must not be called for website jobs"
            )
        ),
    )
    seed_spy = Mock(
        side_effect=AssertionError(
            "_seed_contract_for must not be called for website jobs"
        )
    )
    monkeypatch.setattr(f"{_GATEWAY}._seed_contract_for", seed_spy)

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    command = client.sandbox.process.session_request.command
    assert "--await-harness" not in command
    assert "--adjustments" in command
    assert seed_spy.call_count == 0
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert dispatched["source"]["kind"] == "website"


@pytest.mark.django_db
def test_website_build_not_treated_as_builder_session_in_conversation_watchdog(
    organization, settings
) -> None:
    from simulate.models import HostedHarnessConversation
    from simulate.services.hosted_harness_conversation import (
        ensure_conversation,
        recover_stalled_conversations,
    )

    payload = _payload()
    payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/start",
            "mode": "replay",
            "max_states": 10,
            "capture_write_policy": "block",
            "authorization_attested": True,
            "target_is_test_tenant": False,
        },
    }
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["metadata"] = {}

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="website-watchdog-skip"
    )
    conversation = ensure_conversation(job)
    assert conversation.state == HostedHarnessConversation.State.COLD

    settings.ALK_HOSTED_BUILDER_SESSION = True
    scheduled: list[str] = []
    counts = recover_stalled_conversations(scheduled.append)
    assert str(conversation.id) not in scheduled
    assert counts["restarted"] == 0
