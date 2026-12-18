"""Regression tests proving reading, authoring, reviewed-build, and chat sandboxes
never fall back to the shared platform harness gateway key when ephemeral key
issuance returns None.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import hosted_harness_gateway, reading_model_credentials
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.harness_reviewed_builds import ReviewedLaunch
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    _SIMULATOR_SECRETS_PATH,
    HostedHarnessGateway,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload

_GATEWAY = "simulate.services.hosted_harness_gateway"
_SHARED_HARNESS_KEY = "sk-shared-platform-harness-secret-do-not-leak"
_CAPACITY = SandboxCapacity("selected", 4, 8192, 20, 1)


class _StopAuthoring(Exception):
    pass


class _RecordingFS:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes]] = []

    def upload_file(self, content, path) -> None:
        body = content if isinstance(content, bytes) else str(content).encode("utf-8")
        self.uploads.append((str(path), body))


class _RecordingProcess:
    def __init__(self, *, stop_at: str | None = None) -> None:
        self.envs: list[dict[str, str]] = []
        self.commands: list[str] = []
        self.stop_at = stop_at

    def exec(self, command: str, **kwargs):
        self.commands.append(command)
        if kwargs.get("env") is not None:
            self.envs.append(dict(kwargs["env"]))
        if self.stop_at and self.stop_at in command:
            raise _StopAuthoring(self.stop_at)
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, _session_id: str) -> None:
        return None

    def execute_session_command(self, _session_id: str, request):
        self.commands.append(getattr(request, "command", ""))
        if getattr(request, "env", None) is not None:
            self.envs.append(dict(request.env))
        return SimpleNamespace(cmd_id="cmd-1")


class _RecordingSandbox:
    def __init__(self, *, stop_at: str | None = None) -> None:
        self.id = "sbx-no-fallback"
        self.fs = _RecordingFS()
        self.process = _RecordingProcess(stop_at=stop_at)

    def delete(self) -> None:
        return None


class _RecordingClient:
    name = "e2b"
    runtime_name = "alk-hosted-v1"
    runtime_digest = "digest-1"
    create_timeout_seconds = 60
    max_egress_domains = 64
    supports_adjustments = True

    def __init__(self, sandbox: _RecordingSandbox) -> None:
        self.sandbox = sandbox
        self.specs: list[Any] = []
        self.create_calls = 0

    def create(self, spec, **_kwargs):
        self.create_calls += 1
        self.specs.append(spec)
        return self.sandbox

    def get(self, _sandbox_id: str, **_kwargs):
        return self.sandbox

    def renew_ttl(self, _sandbox, _ttl_seconds: int) -> None:
        return None

    def delete(self, _sandbox, **_kwargs) -> bool:
        return True


def _make_gateway(client: _RecordingClient) -> HostedHarnessGateway:
    gw = object.__new__(HostedHarnessGateway)
    gw.client = client  # type: ignore[assignment]
    return gw


def _assert_no_shared_key(sandbox: _RecordingSandbox, specs: list[Any]) -> None:
    for path, body in sandbox.fs.uploads:
        assert _SHARED_HARNESS_KEY not in body.decode("utf-8", "replace"), path
    for env in sandbox.process.envs:
        assert _SHARED_HARNESS_KEY not in json.dumps(env, sort_keys=True), env
    for cmd in sandbox.process.commands:
        assert _SHARED_HARNESS_KEY not in cmd, cmd
    for spec in specs:
        assert _SHARED_HARNESS_KEY not in repr(spec)


@pytest.fixture(autouse=True)
def _platform_env(monkeypatch, settings):
    settings.CLOUD_DEPLOYMENT = "US"
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", _SHARED_HARNESS_KEY)
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "openai/gpt-4o-mini")
    monkeypatch.setenv("ALK_HOSTED_AGENTCC_MODEL", "vertex_ai/gemini-3.7-flash")
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda _conversation_id, _base_url: None,
    )


def _authoring_job(organization_id: uuid.UUID | None) -> SimpleNamespace:
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {"connector": "retell_chat", "config": {}, "secret_refs": {}}
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=organization_id,
        run_id=uuid.uuid4(),
        run_test_id=None,
        test_execution_id=None,
        payload=payload,
        environment=None,
    )


@pytest.mark.django_db
def test_authoring_sandbox_uses_reading_token_and_never_shared_key_when_ephemeral_returns_none(
    monkeypatch, settings
):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: None,
    )
    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material", lambda *_: ({}, "")
    )
    sandbox = _RecordingSandbox(stop_at="authoring_entrypoint")
    client = _RecordingClient(sandbox)
    org_id = uuid.uuid4()

    with pytest.raises(_StopAuthoring):
        _make_gateway(client).author(cast(HostedHarnessJob, _authoring_job(org_id)))

    assert sandbox.process.envs
    _assert_no_shared_key(sandbox, client.specs)
    authoring_env = sandbox.process.envs[-1]
    token = authoring_env["AGENTCC_API_KEY"]
    assert token.startswith(reading_model_credentials.TOKEN_PREFIX)
    assert authoring_env["ALK_CLAUDE_GATEWAY_API_KEY"] == token
    assert authoring_env["AGENTCC_BASE_URL"] == (
        f"https://platform.example.test{reading_model_credentials.ENDPOINT_PATH}"
    )
    assert "platform.example.test" in client.specs[0].allowed_domains
    # Token is revoked in author() finally block.
    with pytest.raises(HostedHarnessError):
        reading_model_credentials.authorize(token)


@pytest.mark.django_db
def test_authoring_sandbox_refuses_launch_with_503_when_no_scoped_credential_can_be_issued(
    monkeypatch, settings
):
    settings.HARNESS_PUBLIC_BASE_URL = ""
    monkeypatch.delenv("HARNESS_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: None,
    )
    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material", lambda *_: ({}, "")
    )
    sandbox = _RecordingSandbox(stop_at="authoring_entrypoint")
    client = _RecordingClient(sandbox)

    with pytest.raises(HostedHarnessError) as exc_info:
        _make_gateway(client).author(
            cast(HostedHarnessJob, _authoring_job(uuid.uuid4()))
        )

    assert exc_info.value.status_code == 503
    assert client.create_calls == 0
    _assert_no_shared_key(sandbox, client.specs)


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["validation", "reviewed"])
def test_launch_with_slot_reading_and_reviewed_never_inject_shared_key_when_ephemeral_returns_none(
    organization, monkeypatch, mode
):
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {"connector": "retell_chat", "config": {}, "secret_refs": {}}
    if mode == "validation":
        payload["metadata"] = {"certify_only": True, "agent_reading": "only"}
    else:
        monkeypatch.setattr(
            "simulate.services.harness_reviewed_builds.launch_material",
            lambda _job: ReviewedLaunch(
                b"reviewed-snapshot", {"snapshot_id": "snapshot-1"}, []
            ),
        )
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"no-fallback-{mode}",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    attempt = _make_gateway(client).launch(
        job, endpoint_base_url="https://platform.example.com"
    )

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    _assert_no_shared_key(sandbox, client.specs)
    [sim_body] = [b for p, b in sandbox.fs.uploads if p == _SIMULATOR_SECRETS_PATH]
    sim_env = json.loads(sim_body)
    token = sim_env["AGENTCC_API_KEY"]
    assert token.startswith(reading_model_credentials.TOKEN_PREFIX)
    assert sim_env["ALK_CLAUDE_GATEWAY_API_KEY"] == token
    assert sim_env["AGENTCC_BASE_URL"] == (
        f"https://platform.example.com{reading_model_credentials.ENDPOINT_PATH}"
    )
    assert reading_model_credentials.authorize(token).organization_id == str(
        organization.id
    )
    # Revoking the run credentials revokes the reading-model token too.
    hosted_harness_gateway._revoke_sandbox_credentials(f"job-{job.id}")
    with pytest.raises(HostedHarnessError):
        reading_model_credentials.authorize(token)


@pytest.mark.django_db
def test_launch_with_slot_reading_refuses_with_503_before_create_when_token_store_unavailable(
    organization, monkeypatch
):
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {"connector": "retell_chat", "config": {}, "secret_refs": {}}
    payload["metadata"] = {"certify_only": True, "agent_reading": "only"}
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key="no-fallback-validation-503",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    with (
        patch.object(
            reading_model_credentials,
            "sandbox_model_material",
            side_effect=HostedHarnessError(
                "reading_model_credential_unavailable",
                "credential store unavailable",
                status_code=503,
                retryable=True,
            ),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        _make_gateway(client).launch(
            job, endpoint_base_url="https://platform.example.com"
        )

    assert exc_info.value.status_code == 503
    assert client.create_calls == 0
    _assert_no_shared_key(sandbox, client.specs)


@pytest.mark.django_db(transaction=True)
def test_chat_sandboxes_never_fall_back_to_shared_harness_key_when_ephemeral_returns_none(
    organization, monkeypatch
):
    from simulate.services.hosted_harness_conversation import ensure_conversation

    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: None,
    )
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {"connector": "retell_chat", "config": {}, "secret_refs": {}}

    # 1. _start_chat_in_sandbox (beside running attempt)
    job_in, _ = create_hosted_job(
        organization, payload, idempotency_key="no-fallback-chat-in"
    )
    attempt = register_attempt(
        job_in.id, endpoint_base_url="https://platform.example.com"
    ).attempt
    attempt.provider_ref = "sbx-no-fallback"
    attempt.state = HostedHarnessAttempt.State.RUNNING
    attempt.save()
    job_in.refresh_from_db()
    conv_in = ensure_conversation(job_in)
    sandbox_in = _RecordingSandbox()
    client_in = _RecordingClient(sandbox_in)

    lease_in = _make_gateway(client_in).ensure_conversation_runtime(
        job_in,
        conversation=conv_in,
        endpoint_base_url="https://platform.example.com",
    )
    assert lease_in is not None
    assert lease_in.state == "starting"
    _assert_no_shared_key(sandbox_in, client_in.specs)
    assert sandbox_in.process.envs[-1]["AGENTCC_API_KEY"].startswith(
        reading_model_credentials.TOKEN_PREFIX
    )

    # 2. _start_chat_sandbox (dedicated chat sandbox)
    job_own, _ = create_hosted_job(
        organization, payload, idempotency_key="no-fallback-chat-own"
    )
    job_own.state = HostedHarnessJob.State.FAILED
    job_own.current_stage = "failed"
    job_own.save(update_fields=["state", "current_stage", "updated_at"])
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}._authoring_archive_for", lambda _j: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    sandbox_own = _RecordingSandbox()
    client_own = _RecordingClient(sandbox_own)

    lease_own = _make_gateway(client_own).ensure_conversation_runtime(
        job_own,
        conversation=job_own.conversation,
        endpoint_base_url="https://platform.example.com",
    )
    assert lease_own is not None
    assert lease_own.state == "starting"
    _assert_no_shared_key(sandbox_own, client_own.specs)
    assert sandbox_own.process.envs[-1]["AGENTCC_API_KEY"].startswith(
        reading_model_credentials.TOKEN_PREFIX
    )


@pytest.mark.django_db
@pytest.mark.parametrize("connector", ["retell_chat", "hosted_agent"])
def test_launch_with_slot_normal_build_refuses_with_503_before_create_when_ephemeral_returns_none(
    organization, monkeypatch, connector
):
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {"connector": connector, "config": {}, "secret_refs": {}}
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"no-fallback-normal-{connector}-503",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    with pytest.raises(HostedHarnessError) as exc_info:
        _make_gateway(client).launch(
            job, endpoint_base_url="https://platform.example.com"
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "sandbox_ephemeral_key_unavailable"
    assert client.create_calls == 0
    _assert_no_shared_key(sandbox, client.specs)


@pytest.mark.django_db
@pytest.mark.parametrize("connector", ["retell_chat", "hosted_agent"])
def test_launch_with_slot_normal_build_uses_ephemeral_key_and_never_shared_key(
    organization, monkeypatch, connector
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.services.sandbox_ephemeral_key import EphemeralSandboxKey

    ephemeral_secret = f"sk-ephemeral-run-{connector}"
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: EphemeralSandboxKey(
            run_id="job-test",
            key_id=f"ek-{connector}",
            api_key=ephemeral_secret,
            models=("openai/gpt-4o-mini",),
            expires_at=timezone.now() + timedelta(hours=1),
            max_spend_usd=25.0,
        ),
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {"connector": connector, "config": {}, "secret_refs": {}}
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"no-fallback-normal-{connector}-ok",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    attempt = _make_gateway(client).launch(
        job, endpoint_base_url="https://platform.example.com"
    )

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    _assert_no_shared_key(sandbox, client.specs)
    [sim_body] = [b for p, b in sandbox.fs.uploads if p == _SIMULATOR_SECRETS_PATH]
    sim_env = json.loads(sim_body)
    assert sim_env["AGENTCC_API_KEY"] == ephemeral_secret
    assert sim_env["ALK_CLAUDE_GATEWAY_API_KEY"] == ephemeral_secret


@pytest.mark.django_db
def test_launch_with_slot_prove_validation_refuses_with_503_before_create_when_ephemeral_returns_none(
    organization, monkeypatch
):
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {"connector": "retell_chat", "config": {}, "secret_refs": {}}
    payload["metadata"] = {"certify_only": True, "scenario_proving": "only"}
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key="no-fallback-prove-503",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    with pytest.raises(HostedHarnessError) as exc_info:
        _make_gateway(client).launch(
            job, endpoint_base_url="https://platform.example.com"
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "sandbox_ephemeral_key_unavailable"
    assert client.create_calls == 0
    _assert_no_shared_key(sandbox, client.specs)
