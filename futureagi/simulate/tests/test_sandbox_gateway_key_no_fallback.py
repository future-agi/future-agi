"""Regression tests proving reading, authoring, reviewed-build, and chat sandboxes
never fall back to the shared platform harness gateway key when ephemeral key
issuance returns None, on a Cloud deployment with per-run keys configured. The last
tests cover Cloud with none of the per-run key settings.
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
from simulate.services.hosted_sandbox import SandboxNotFoundError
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


class _AuthoringMeterGatewayClient:
    """In-memory gateway admin stub for the Cloud authoring usage meter.

    Reflects the real gateway admin key-sync contract used by
    ``harness_authoring_meter.bind_authoring_key`` when the authoring meter is
    configured: ``import_keys`` validates and stores active keys by id,
    ``get_key`` returns the installed record (or raises 404), and
    ``revoke_key`` removes it.
    """

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, Any]] = {}

    def import_keys(self, keys: list[dict[str, Any]]) -> dict[str, Any]:
        from agentcc.services.gateway_client import GatewayClientError

        for payload in keys:
            key_id = str(payload.get("id") or "").strip()
            key_hash = str(payload.get("key_hash") or "").strip()
            key_type = str(payload.get("key_type") or "").strip()
            if not key_id or not key_hash or not key_type:
                raise GatewayClientError(
                    "invalid key payload", status_code=400, error_code="invalid_key"
                )
            self.keys[key_id] = {**payload, "status": "active"}
        return {"imported": len(keys)}

    def get_key(self, key_id: str) -> dict[str, Any]:
        from agentcc.services.gateway_client import GatewayClientError

        record = self.keys.get(key_id)
        if record is None:
            raise GatewayClientError(
                "key not found", status_code=404, error_code="not_found"
            )
        return dict(record)

    def revoke_key(self, key_id: str) -> None:
        from agentcc.services.gateway_client import GatewayClientError

        if key_id not in self.keys:
            raise GatewayClientError(
                "key not found", status_code=404, error_code="not_found"
            )
        del self.keys[key_id]


@pytest.fixture(autouse=True)
def _platform_env(monkeypatch, settings):
    settings.CLOUD_DEPLOYMENT = "US"
    # Turns per-run keys on for Cloud (per_run_keys_configured).
    settings.RL_METERING_PLATFORM_ORG_ID = str(uuid.uuid4())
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
    meter_client = _AuthoringMeterGatewayClient()
    monkeypatch.setattr(
        "simulate.services.harness_authoring_meter.get_gateway_client",
        lambda: meter_client,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda _conversation_id, _base_url: None,
    )


def _authoring_job(
    organization_id: uuid.UUID | None,
    *,
    workspace_id: uuid.UUID | None = None,
) -> SimpleNamespace:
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
        workspace_id=workspace_id,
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
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
def test_cleanup_revokes_the_launched_attempts_token_and_not_its_replacements(
    organization, monkeypatch
):
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
        organization, payload, idempotency_key="cleanup-own-token"
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)
    gateway = _make_gateway(client)
    attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    [sim_body] = [b for p, b in sandbox.fs.uploads if p == _SIMULATOR_SECRETS_PATH]
    own = json.loads(sim_body)["AGENTCC_API_KEY"]
    assert reading_model_credentials.authorize(own)
    # A replacement's launch mints for the same job ahead of registering its attempt.
    replacing, _expires_at = reading_model_credentials.mint(
        organization_id=organization.id,
        models=["openai/gpt-4o-mini"],
        run_seconds=600,
        label=f"job-{job.id}",
    )
    reading_model_credentials.remember_run_token(f"job-{job.id}", replacing, 600)

    def gone(*_args, **_kwargs):
        raise SandboxNotFoundError("gone")

    monkeypatch.setattr(client, "get", gone)
    gateway._delete_and_record(attempt, retry_pending=True)

    with pytest.raises(HostedHarnessError):
        reading_model_credentials.authorize(own)
    assert reading_model_credentials.authorize(replacing)


@pytest.mark.django_db
def test_launch_with_slot_reading_refuses_with_503_before_create_when_token_store_unavailable(
    organization, monkeypatch
):
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
# None: the setting is unset, so the default of a configured Cloud region applies.
@pytest.mark.parametrize("require_value", ["true", None])
def test_launch_with_slot_normal_build_refuses_with_503_before_create_when_ephemeral_returns_none(
    organization, monkeypatch, connector, require_value
):
    if require_value is None:
        monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    else:
        monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", require_value)
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
        idempotency_key=f"no-fallback-normal-{connector}-503-{require_value}",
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
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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


class _ControlPlaneGatewayAdmin:
    """Fake gateway admin client enforcing agentcc-gateway's person_required rule.

    Matches ``agentcc-gateway/internal/server/admin_keys.go`` and
    ``internal/auth/key_sync_state.go:personMetadata``: ``POST /-/keys`` on a
    control-plane-synced gateway rejects any key request whose metadata omits
    non-empty ``org_id`` or ``user_id`` with HTTP 400 ``person_required``.
    """

    def __init__(self) -> None:
        self.created_calls: list[dict[str, Any]] = []
        self.revoked_ids: list[str] = []
        self._seq = 0

    def create_key(self, **kwargs):
        from agentcc.services.gateway_client import GatewayClientError

        metadata = kwargs.get("metadata") or {}
        if (
            not str(metadata.get("org_id") or "").strip()
            or not str(metadata.get("user_id") or "").strip()
        ):
            raise GatewayClientError(
                "org_id and user_id are required",
                status_code=400,
                error_code="person_required",
            )
        self._seq += 1
        self.created_calls.append(kwargs)
        return {
            "id": f"cp-ek-{self._seq}",
            "key": f"sk-ephemeral-cp-{self._seq}",
        }

    def revoke_key(self, key_id: str) -> None:
        self.revoked_ids.append(key_id)


def _install_control_plane_admin(monkeypatch) -> _ControlPlaneGatewayAdmin:
    from simulate.services import sandbox_ephemeral_key

    admin = _ControlPlaneGatewayAdmin()
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "control-plane-admin-token")
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_build_gateway_admin_client", lambda: admin
    )
    return admin


def _configure_launch_mode(monkeypatch, mode: str) -> tuple[dict[str, Any], str]:
    from simulate.services.harness_releases import ReleaseLaunch
    from simulate.services.harness_versioning.assembly import LaunchAssembly

    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    connector = "hosted_agent" if mode == "normal_build_hosted_agent" else "retell_chat"
    payload["agent"] = {"connector": connector, "config": {}, "secret_refs": {}}

    if mode == "certify_prove":
        payload["metadata"] = {"certify_only": True, "scenario_proving": "only"}
    elif mode == "certify_validation":
        payload["metadata"] = {"certify_only": True}
        monkeypatch.setattr(
            f"{_GATEWAY}._prepare_assembly",
            lambda _job, _launch: (
                LaunchAssembly(
                    outcome="miss",
                    key="assembled/test",
                    bundle_id="bundle-1",
                    source_digest="sha256:test",
                ),
                None,
            ),
        )
    elif mode == "release":
        monkeypatch.setattr(
            "simulate.services.harness_releases.release_launch_for",
            lambda _job: ReleaseLaunch(
                uploads=(),
                prepare_command="true",
                bundle_command="true",
                simulator={
                    "llm": {
                        "provider": "openai",
                        "model": "openai/gpt-4o-mini",
                    }
                },
                runtime={
                    "image_name": _RecordingClient.runtime_name,
                    "image_digest": _RecordingClient.runtime_digest,
                },
            ),
        )
    return payload, mode


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mode",
    [
        "normal_build_retell_chat",
        "normal_build_hosted_agent",
        "certify_prove",
        "certify_validation",
        "release",
    ],
)
def test_control_plane_person_required_allows_normal_build_certify_prove_and_release_with_ephemeral_key(
    organization, monkeypatch, mode
):
    platform_org_id = uuid.uuid4()
    admin = _install_control_plane_admin(monkeypatch)
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: SimpleNamespace(id=platform_org_id),
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload, label = _configure_launch_mode(monkeypatch, mode)
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"control-plane-person-required-{label}",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    attempt = _make_gateway(client).launch(
        job, endpoint_base_url="https://platform.example.com"
    )

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert len(admin.created_calls) == 1
    sent_metadata = admin.created_calls[0]["metadata"]
    assert sent_metadata["org_id"] == str(platform_org_id)
    assert "workspace_id" not in sent_metadata
    assert sent_metadata["customer_org_id"] == str(organization.id)
    assert sent_metadata["user_id"] == f"sandbox:job-{job.id}"
    assert sent_metadata["auth_platform_speech"] == "true"
    assert sent_metadata["billing"] == "platform_funded"
    _assert_no_shared_key(sandbox, client.specs)
    [sim_body] = [b for p, b in sandbox.fs.uploads if p == _SIMULATOR_SECRETS_PATH]
    sim_env = json.loads(sim_body)
    assert sim_env["AGENTCC_API_KEY"] == "sk-ephemeral-cp-1"
    assert sim_env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-ephemeral-cp-1"


@pytest.mark.django_db
def test_control_plane_person_required_binds_platform_org_and_customer_attribution(
    monkeypatch,
):
    platform_org_id = uuid.uuid4()
    admin = _install_control_plane_admin(monkeypatch)
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: SimpleNamespace(id=platform_org_id),
    )
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    job_stub = _authoring_job(org_id, workspace_id=workspace_id)

    # 1. _require_ephemeral_sandbox_key (may_call launch path)
    simulator_env = {
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": _SHARED_HARNESS_KEY,
        "ALK_CLAUDE_GATEWAY_API_KEY": _SHARED_HARNESS_KEY,
        "SIMULATOR_LLM_MODEL": "openai/gpt-4o-mini",
    }
    updated, key_id = hosted_harness_gateway._require_ephemeral_sandbox_key(
        simulator_env,
        run_id=f"job-{job_stub.id}",
        ttl_seconds=600,
        organization_id=job_stub.organization_id,
        workspace_id=job_stub.workspace_id,
    )
    assert key_id == "cp-ek-1"
    assert updated["AGENTCC_API_KEY"] == "sk-ephemeral-cp-1"
    assert updated["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-ephemeral-cp-1"
    launch_meta = admin.created_calls[0]["metadata"]
    assert launch_meta["org_id"] == str(platform_org_id)
    assert "workspace_id" not in launch_meta
    assert launch_meta["customer_org_id"] == str(org_id)
    assert launch_meta["customer_workspace_id"] == str(workspace_id)
    assert launch_meta["user_id"] == f"sandbox:job-{job_stub.id}"
    assert launch_meta["auth_platform_speech"] == "true"
    assert launch_meta["billing"] == "platform_funded"

    # 2. author() sandbox path (_require_scoped_model_sandbox_env)
    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material", lambda *_: ({}, "")
    )
    sandbox = _RecordingSandbox(stop_at="authoring_entrypoint")
    client = _RecordingClient(sandbox)

    with pytest.raises(_StopAuthoring):
        _make_gateway(client).author(cast(HostedHarnessJob, job_stub))

    assert len(admin.created_calls) == 2
    author_meta = admin.created_calls[1]["metadata"]
    assert author_meta["org_id"] == str(platform_org_id)
    assert "workspace_id" not in author_meta
    assert author_meta["customer_org_id"] == str(org_id)
    assert author_meta["customer_workspace_id"] == str(workspace_id)
    assert author_meta["user_id"] == f"sandbox:author-{job_stub.id}"
    assert author_meta["auth_platform_speech"] == "true"
    assert author_meta["billing"] == "platform_funded"
    assert sandbox.process.envs[-1]["AGENTCC_API_KEY"] == "sk-ephemeral-cp-2"
    _assert_no_shared_key(sandbox, client.specs)


def test_require_ephemeral_sandbox_key_still_fails_closed_when_platform_org_missing(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")
    admin = _install_control_plane_admin(monkeypatch)
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: None,
    )
    simulator_env = {
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": _SHARED_HARNESS_KEY,
        "ALK_CLAUDE_GATEWAY_API_KEY": _SHARED_HARNESS_KEY,
        "SIMULATOR_LLM_MODEL": "openai/gpt-4o-mini",
    }

    with pytest.raises(HostedHarnessError) as exc_info:
        hosted_harness_gateway._require_ephemeral_sandbox_key(
            simulator_env,
            run_id="job-missing-org",
            ttl_seconds=600,
            organization_id=uuid.uuid4(),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "sandbox_ephemeral_key_org_required"
    assert admin.created_calls == []


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["release", "certify_validation", "certify_prove"])
def test_release_and_certify_refuse_with_503_before_create_when_issuance_fails(
    organization, monkeypatch, mode
):
    from agentcc.services.gateway_client import GatewayClientError
    from simulate.services import sandbox_ephemeral_key

    class _FailingGatewayAdmin:
        def __init__(self) -> None:
            self.attempts = 0

        def create_key(self, **_kwargs):
            self.attempts += 1
            raise GatewayClientError(
                "gateway upstream failure",
                status_code=502,
                error_code="upstream_error",
            )

        def revoke_key(self, _key_id: str) -> None:
            return None

    failing_admin = _FailingGatewayAdmin()
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "failing-admin-token")
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_build_gateway_admin_client",
        lambda: failing_admin,
    )
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload, label = _configure_launch_mode(monkeypatch, mode)
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"issuance-failure-503-{label}",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    with pytest.raises(HostedHarnessError) as exc_info:
        _make_gateway(client).launch(
            job, endpoint_base_url="https://platform.example.com"
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "sandbox_ephemeral_key_issue_failed"
    assert failing_admin.attempts == 1
    assert client.create_calls == 0
    _assert_no_shared_key(sandbox, client.specs)


@pytest.mark.django_db(transaction=True)
def test_chat_sandboxes_refuse_with_503_when_ephemeral_and_reading_token_both_fail(
    organization, monkeypatch
):
    from simulate.services.hosted_harness_conversation import ensure_conversation

    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
        lambda **_kw: None,
    )
    token_store_error = HostedHarnessError(
        "reading_model_credential_unavailable",
        "credential store unavailable",
        status_code=503,
        retryable=True,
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
        organization, payload, idempotency_key="no-fallback-chat-in-503"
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

    with (
        patch.object(
            reading_model_credentials,
            "sandbox_model_material",
            side_effect=token_store_error,
        ),
        pytest.raises(HostedHarnessError) as exc_in,
    ):
        _make_gateway(client_in).ensure_conversation_runtime(
            job_in,
            conversation=conv_in,
            endpoint_base_url="https://platform.example.com",
        )

    assert exc_in.value.status_code == 503
    _assert_no_shared_key(sandbox_in, client_in.specs)

    # 2. _start_chat_sandbox (dedicated chat sandbox)
    job_own, _ = create_hosted_job(
        organization, payload, idempotency_key="no-fallback-chat-own-503"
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

    with (
        patch.object(
            reading_model_credentials,
            "sandbox_model_material",
            side_effect=token_store_error,
        ),
        pytest.raises(HostedHarnessError) as exc_own,
    ):
        _make_gateway(client_own).ensure_conversation_runtime(
            job_own,
            conversation=job_own.conversation,
            endpoint_base_url="https://platform.example.com",
        )

    assert exc_own.value.status_code == 503
    assert client_own.create_calls == 0
    _assert_no_shared_key(sandbox_own, client_own.specs)


def test_require_ephemeral_sandbox_key_true_fails_closed_with_503_when_mint_returns_none(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
        lambda **_kw: None,
    )
    simulator_env = {
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": _SHARED_HARNESS_KEY,
        "ALK_CLAUDE_GATEWAY_API_KEY": _SHARED_HARNESS_KEY,
        "SIMULATOR_LLM_MODEL": "openai/gpt-4o-mini",
    }

    with pytest.raises(HostedHarnessError) as exc_info:
        hosted_harness_gateway._require_ephemeral_sandbox_key(
            simulator_env,
            run_id="job-require-true-503",
            ttl_seconds=600,
            organization_id=uuid.uuid4(),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "sandbox_ephemeral_key_unavailable"


@pytest.mark.parametrize("require_value", [None, "false", "0"])
def test_require_ephemeral_sandbox_key_false_falls_back_to_harness_key(
    settings, monkeypatch, require_value
):
    if require_value is None:
        # Unset falls back only on a self-hosted install; Cloud requires the key.
        settings.CLOUD_DEPLOYMENT = ""
        monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    else:
        monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", require_value)
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
        lambda **_kw: None,
    )
    simulator_env = {
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": _SHARED_HARNESS_KEY,
        "ALK_CLAUDE_GATEWAY_API_KEY": _SHARED_HARNESS_KEY,
        "SIMULATOR_LLM_MODEL": "openai/gpt-4o-mini",
    }

    updated, key_id = hosted_harness_gateway._require_ephemeral_sandbox_key(
        simulator_env,
        run_id="job-require-false-fallback",
        ttl_seconds=600,
        organization_id=uuid.uuid4(),
    )

    assert key_id is None
    assert updated["AGENTCC_API_KEY"] == _SHARED_HARNESS_KEY
    assert updated["ALK_CLAUDE_GATEWAY_API_KEY"] == _SHARED_HARNESS_KEY


@pytest.mark.django_db
@pytest.mark.parametrize("connector", ["retell_chat", "hosted_agent"])
@pytest.mark.parametrize("require_value", [None, "false"])
def test_launch_with_slot_normal_build_falls_back_to_harness_key_when_ephemeral_not_required(
    organization, settings, monkeypatch, connector, require_value
):
    if require_value is None:
        # Unset falls back only on a self-hosted install; Cloud requires the key.
        settings.CLOUD_DEPLOYMENT = ""
        monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    else:
        monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", require_value)
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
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
        idempotency_key=f"fallback-normal-{connector}-{require_value}",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    attempt = _make_gateway(client).launch(
        job, endpoint_base_url="https://platform.example.com"
    )

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert client.create_calls == 1
    [sim_body] = [b for p, b in sandbox.fs.uploads if p == _SIMULATOR_SECRETS_PATH]
    sim_env = json.loads(sim_body)
    assert sim_env["AGENTCC_API_KEY"] == _SHARED_HARNESS_KEY
    assert sim_env["ALK_CLAUDE_GATEWAY_API_KEY"] == _SHARED_HARNESS_KEY


def test_require_ephemeral_sandbox_key_falls_back_when_platform_org_missing_and_not_required(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "false")
    admin = _install_control_plane_admin(monkeypatch)
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: None,
    )
    simulator_env = {
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": _SHARED_HARNESS_KEY,
        "ALK_CLAUDE_GATEWAY_API_KEY": _SHARED_HARNESS_KEY,
        "SIMULATOR_LLM_MODEL": "openai/gpt-4o-mini",
    }

    updated, key_id = hosted_harness_gateway._require_ephemeral_sandbox_key(
        simulator_env,
        run_id="job-missing-org-fallback",
        ttl_seconds=600,
        organization_id=uuid.uuid4(),
    )

    assert key_id is None
    assert updated["AGENTCC_API_KEY"] == _SHARED_HARNESS_KEY
    assert updated["ALK_CLAUDE_GATEWAY_API_KEY"] == _SHARED_HARNESS_KEY
    assert admin.created_calls == []


@pytest.mark.django_db
@pytest.mark.parametrize("platform_org_found", [True, False])
@pytest.mark.parametrize(
    "mode", ["normal_build_retell_chat", "release", "certify_prove", "reading"]
)
def test_cloud_without_per_run_key_settings_launches_on_the_harness_key(
    organization, settings, monkeypatch, mode, platform_org_found
):
    """With none of the per-run key settings, Cloud mints no key, not even where the
    harness key names a platform organization, and starts every launch."""
    settings.RL_METERING_PLATFORM_ORG_ID = ""
    admin = _install_control_plane_admin(monkeypatch)
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: SimpleNamespace(id=uuid.uuid4()) if platform_org_found else None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_a, **_kw: _CAPACITY,
    )
    payload, label = _configure_launch_mode(monkeypatch, mode)
    if mode == "reading":
        payload["metadata"] = {"certify_only": True, "agent_reading": "only"}
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"cloud-unconfigured-{label}-{platform_org_found}",
    )
    sandbox = _RecordingSandbox()
    client = _RecordingClient(sandbox)

    attempt = _make_gateway(client).launch(
        job, endpoint_base_url="https://platform.example.com"
    )

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert admin.created_calls == []
    [sim_body] = [b for p, b in sandbox.fs.uploads if p == _SIMULATOR_SECRETS_PATH]
    sim_env = json.loads(sim_body)
    assert sim_env["AGENTCC_API_KEY"] == _SHARED_HARNESS_KEY
    assert sim_env["ALK_CLAUDE_GATEWAY_API_KEY"] == _SHARED_HARNESS_KEY
    assert sim_env["AGENTCC_BASE_URL"] == "https://gateway.example.test"


@pytest.mark.parametrize("deployment", ["US", "EU"])
def test_cloud_without_per_run_key_settings_keeps_the_harness_key_for_chats(
    settings, monkeypatch, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment
    settings.RL_METERING_PLATFORM_ORG_ID = ""
    admin = _install_control_plane_admin(monkeypatch)
    simulator_env = {
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": _SHARED_HARNESS_KEY,
        "ALK_CLAUDE_GATEWAY_API_KEY": _SHARED_HARNESS_KEY,
        "SIMULATOR_LLM_MODEL": "openai/gpt-4o-mini",
    }

    assert hosted_harness_gateway._require_scoped_model_sandbox_env(
        dict(simulator_env),
        run_id="chat-unconfigured",
        ttl_seconds=600,
        organization_id=uuid.uuid4(),
    ) == (simulator_env, None, None)
    assert admin.created_calls == []
