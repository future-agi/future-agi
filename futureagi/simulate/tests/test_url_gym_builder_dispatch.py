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
    monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", "test-bb-key")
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
    assert dispatched["metadata"]["remote_browser"] == {
        "provider": "browserbase",
        "credential_alias": "BROWSERBASE_API_KEY",
    }
    assert (
        dispatched["agent"]["secret_refs"]["BROWSERBASE_API_KEY"]["purpose"]
        == "browser_provider"
    )
    job.refresh_from_db()
    assert "remote_browser" not in (job.payload.get("metadata") or {})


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


@pytest.mark.django_db
def test_website_build_launch_fails_fast_without_remote_browser_before_sandbox_create(
    organization, settings, monkeypatch
) -> None:
    from simulate.services.hosted_harness import HostedHarnessError

    for env_name in (settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV or {}).values():
        monkeypatch.delenv(str(env_name), raising=False)

    payload = _payload()
    payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/start",
            "mode": "replay",
            "authorization_attested": True,
            "target_is_test_tenant": False,
        },
    }
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["metadata"] = {}

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-website-missing-rb"
    )
    client = _Daytona()
    client.create = Mock(
        side_effect=AssertionError("Sandbox create must not run without remote browser")
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert exc_info.value.code == "website_capture_requires_remote_browser"
    assert exc_info.value.status_code == 422
    assert client.create.call_count == 0


@pytest.mark.django_db
def test_website_authoring_skips_live_web_budget_and_acquires_single_semaphore_slot(
    organization, settings, monkeypatch
) -> None:
    from simulate.services.hosted_harness_gateway import prepare_dispatch_payload
    from simulate.services.remote_browser_ops import (
        LiveWebBudgetExceededError,
        RemoteBrowserAccountSemaphore,
        release_remote_browser_semaphore_for_job,
    )

    monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", "test-bb-key")
    monkeypatch.setenv("ALK_LIVE_WEB_DEFAULT_BUDGET_USD", "0.10")
    payload = _payload()
    payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/start",
            "mode": "replay",
            "authorization_attested": True,
            "target_is_test_tenant": False,
        },
    }
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["metadata"] = {}
    payload["scenario_count"] = 50
    payload["runtime"] = {**(payload.get("runtime") or {}), "parallelism": 4}

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-website-budget-and-sem"
    )
    sem = RemoteBrowserAccountSemaphore(use_default_redis=False)
    monkeypatch.setattr("simulate.services.remote_browser_ops._DEFAULT_SEMAPHORE", sem)
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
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

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    prefix = f"{job.id}:"
    job_leases_per_key = [
        [m for m in leases if m == str(job.id) or m.startswith(prefix)]
        for leases in sem._local._leases.values()
    ]
    non_empty = [group for group in job_leases_per_key if group]
    assert non_empty
    assert all(len(group) == 1 for group in non_empty)

    # Fallback release resolves platform default when by-job index misses.
    sem._local._job_index.clear()
    released = release_remote_browser_semaphore_for_job(job, semaphore=sem)
    assert released >= 1
    assert all(
        not any(m == str(job.id) or m.startswith(prefix) for m in leases)
        for leases in sem._local._leases.values()
    )

    # Non-authoring dispatch (release runs) still enforces live-web budget guard.
    with_rb = {
        **payload,
        "metadata": {
            "remote_browser": {
                "provider": "browserbase",
                "credential_alias": "BROWSERBASE_API_KEY",
            }
        },
    }
    with pytest.raises(LiveWebBudgetExceededError):
        prepare_dispatch_payload(with_rb, {}, job=job, authoring=False)


def test_with_website_remote_browser_respects_surface_overrides(monkeypatch) -> None:
    from simulate.services.url_gym import with_website_remote_browser

    monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", "test-bb-key")
    payload = {
        "source": {"kind": "website", "website": {"url": "https://docs.example.com"}},
        "metadata": {},
        "surface_overrides": {
            "remote_browser": {
                "provider": "steel",
                "credential_alias": "STEEL_API_KEY",
            }
        },
    }
    result = with_website_remote_browser(payload)
    assert "remote_browser" not in result["metadata"]
    assert result["surface_overrides"]["remote_browser"]["provider"] == "steel"


@pytest.mark.django_db
def test_website_sealed_release_launch_does_not_require_or_attach_remote_browser(
    organization, settings, monkeypatch
) -> None:
    from simulate.services.harness_releases import ReleaseLaunch

    for env_name in (settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV or {}).values():
        monkeypatch.delenv(str(env_name), raising=False)

    payload = _payload()
    payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/start",
            "mode": "replay",
            "authorization_attested": True,
            "target_is_test_tenant": False,
        },
    }
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["metadata"] = {}

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-website-sealed-release"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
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
        "simulate.services.harness_releases.release_launch_for",
        lambda _job: ReleaseLaunch(
            uploads=(),
            prepare_command="true",
            bundle_command="true",
            simulator={"llm": {"provider": "openai", "model": "openai/gpt-4o-mini"}},
            runtime={
                "image_name": client.runtime_name,
                "image_digest": client.runtime_digest,
            },
        ),
    )

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert "remote_browser" not in (dispatched.get("metadata") or {})
