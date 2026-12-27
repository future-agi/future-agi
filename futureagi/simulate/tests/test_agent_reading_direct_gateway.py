"""Unit tests for temporary gateway key delivery in reading sandbox launches."""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import tarfile
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from simulate.models import AgentDefinition, AgentScan, HarnessAgentVersionRuntime
from simulate.services import (
    agent_reading_sandbox,
    reading_model_credentials,
    sandbox_admission,
    sandbox_ephemeral_key,
)
from simulate.services.agent_reading_sandbox import (
    ALK_READING_DIRECT_GATEWAY_API_KEY,
    ALK_READING_DIRECT_GATEWAY_URL,
    READ_ARGS,
    SCAN_ARGS,
    SIMULATOR_SECRETS_PATH,
    ReadingProgress,
    ScanStopped,
    _sandbox,
    read_version,
    read_version_contract,
    run_reading,
    scan_source,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import SandboxCommand, SandboxCommandLogs
from simulate.tests.sandbox_reads import reading_exec

pytestmark = pytest.mark.django_db

PLATFORM_ORG = "7d1f6c1e-0000-4000-8000-000000000011"
CUSTOMER_ORG = "7d1f6c1e-0000-4000-8000-000000000012"
PLATFORM_HOST = "platform.example.test"
PLATFORM_ENDPOINT = f"https://{PLATFORM_HOST}/simulate/api/agent-reading-model"
GATEWAY_HOST = "gateway.example.test"
GATEWAY_URL = f"https://{GATEWAY_HOST}"
READING_MODEL = "vertex_ai/gemini-3.7-flash"
SHARED_HARNESS_VAL = "shared-harness-sentinel"
EPHEMERAL_VAL = "ephemeral-direct-alpha"
EPHEMERAL_KEY_ID = "key-direct-alpha"


def _make_archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        raw = b"def agent(x): return x\n"
        info = tarfile.TarInfo(name="source/agent.py")
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class _RecordingSandbox:
    def __init__(
        self,
        *,
        sandbox_id: str = "sbx-direct-1",
        files_to_read: dict[str, bytes] | None = None,
        exec_output: str = "",
        async_mode: bool = False,
    ) -> None:
        self.id = sandbox_id
        self.uploads: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.envs: list[dict[str, str]] = []
        self.session_requests: list[tuple[str, Any]] = []
        self._files = dict(files_to_read or {})
        self._exec_output = exec_output
        self.fs = SimpleNamespace(
            upload_file=self._upload,
            download_file=self._download,
            download_file_stream=self._download_stream,
        )
        if async_mode:
            self.process = SimpleNamespace(
                exec=reading_exec(self._files, self._exec),
                create_session=lambda _sid: None,
                execute_session_command=self._execute_session_command,
                get_session_command=lambda _sid, _cid, **_kw: SandboxCommand(
                    cmd_id="cmd-1", status="finished", exit_code=0
                ),
                get_session_command_logs=lambda _sid, _cid, **_kw: SandboxCommandLogs(
                    output=self._exec_output
                ),
                delete_session=lambda _sid: None,
            )
        else:
            self.process = SimpleNamespace(exec=reading_exec(self._files, self._exec))

    def _upload(self, body: bytes, path: str) -> None:
        self.uploads[path] = body

    def _download(self, path: str, _timeout=None) -> bytes:
        from simulate.services.hosted_sandbox import SandboxFileNotFoundError

        if path in self._files:
            return self._files[path]
        raise SandboxFileNotFoundError(path)

    def _download_stream(self, path: str, _timeout=None):
        return iter([self._download(path)])

    def _exec(self, command: str, env: dict[str, str] | None = None, **_kw):
        self.commands.append(command)
        if env is not None:
            self.envs.append(dict(env))
        return SimpleNamespace(exit_code=0, result=self._exec_output)

    def _execute_session_command(self, session_id: str, request: Any):
        self.session_requests.append((session_id, request))
        self.commands.append(request.command)
        if request.env is not None:
            self.envs.append(dict(request.env))
        return SandboxCommand(cmd_id="cmd-1", status="finished", exit_code=0)


class _RecordingProvider:
    name = "daytona"
    max_egress_domains = 20
    create_timeout_seconds = 60

    def __init__(self, sandbox: _RecordingSandbox | None = None) -> None:
        self.sandbox = sandbox or _RecordingSandbox()
        self.specs: list[Any] = []
        self.deleted = False

    def create(self, spec: Any, timeout: int):
        del timeout
        self.specs.append(spec)
        return self.sandbox

    def delete(self, _sandbox: Any, **_kw) -> bool:
        self.deleted = True
        return True


def _configure_env(
    settings,
    monkeypatch,
    *,
    gateway_url: str = GATEWAY_URL,
    spend_cap: str = "5.00",
    require_ephemeral: str = "false",
) -> None:
    settings.HARNESS_PUBLIC_BASE_URL = f"https://{PLATFORM_HOST}"
    settings.AGENT_READING_SANDBOX_SPEND_CAP_USD = spend_cap
    settings.ALK_HOSTED_READING_TIMEOUT = 1200
    settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = None
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_BASE_URL", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", gateway_url)
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", SHARED_HARNESS_VAL)
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-tok-reading")
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("ALK_HARNESS_MODEL", READING_MODEL)
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "vertex_ai/gemini-3.8-flash")
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", require_ephemeral)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setattr(agent_reading_sandbox, "_alk_source_overlay", lambda: None)


def _wire_gateway_client(
    monkeypatch,
    *,
    key_id: str = EPHEMERAL_KEY_ID,
    api_key: str = EPHEMERAL_VAL,
    platform_org_id: str = PLATFORM_ORG,
) -> MagicMock:
    fake_client = MagicMock()
    fake_client.create_key.return_value = {"id": key_id, "key": api_key}
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_build_gateway_admin_client", lambda: fake_client
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_platform_org_id", lambda: platform_org_id
    )
    return fake_client


def _assert_direct_names_only_in_secrets_file(
    sandbox: _RecordingSandbox,
    *,
    expected_gateway_url: str = GATEWAY_URL,
    expected_key: str = EPHEMERAL_VAL,
) -> dict[str, Any]:
    uploaded = json.loads(sandbox.uploads[SIMULATOR_SECRETS_PATH])
    assert uploaded[ALK_READING_DIRECT_GATEWAY_URL] == expected_gateway_url
    assert uploaded[ALK_READING_DIRECT_GATEWAY_API_KEY] == expected_key
    token = uploaded["AGENTCC_API_KEY"]
    assert token.startswith(reading_model_credentials.TOKEN_PREFIX)
    assert uploaded["ALK_CLAUDE_GATEWAY_API_KEY"] == token
    assert uploaded["AGENTCC_BASE_URL"] == PLATFORM_ENDPOINT
    assert uploaded["ALK_CLAUDE_GATEWAY_URL"] == PLATFORM_ENDPOINT
    assert SHARED_HARNESS_VAL not in json.dumps(uploaded)

    assert sandbox.envs, "expected reading command environment"
    for env in sandbox.envs:
        assert ALK_READING_DIRECT_GATEWAY_URL not in env
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in env
        assert expected_key not in json.dumps(env)
        assert SHARED_HARNESS_VAL not in json.dumps(env)
        assert env["AGENTCC_API_KEY"] == token
        assert env["ALK_CLAUDE_GATEWAY_API_KEY"] == token
        assert env["AGENTCC_BASE_URL"] == PLATFORM_ENDPOINT
        assert env["ALK_CLAUDE_GATEWAY_URL"] == PLATFORM_ENDPOINT

    for command in sandbox.commands:
        assert ALK_READING_DIRECT_GATEWAY_URL not in command
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in command
        assert expected_key not in command
        assert SHARED_HARNESS_VAL not in command
    return uploaded


class TestDirectNamesDeliveryForEachReadingKind:
    @pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
    def test_read_version_puts_direct_names_in_secrets_file_only_and_redacts_key(
        self, settings, monkeypatch, organization, workspace, async_mode
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        agent_def = AgentDefinition.objects.create(
            agent_name="demo",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        from simulate.models import AgentVersion

        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="init",
            organization=organization,
            workspace=workspace,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            agent_definition=agent_def,
            agent_version=version,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "kind": "github",
                "repository": "acme/demo",
                "commit_sha": "a" * 40,
            },
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
        )
        b64_key = base64.b64encode(EPHEMERAL_VAL.encode()).decode("ascii")
        failure_payload = json.dumps(
            {
                "domain": "agent",
                "stage": "understanding_agent",
                "code": "agent_unreadable",
                "message": f"saw {EPHEMERAL_VAL} and {b64_key}",
                "retryable": False,
                "details": {},
            }
        ).encode()
        sbx = _RecordingSandbox(
            files_to_read={
                f"{agent_reading_sandbox.READING_DIR}/failure.json": failure_payload,
            },
            exec_output=f"leaked {EPHEMERAL_VAL}",
            async_mode=async_mode,
        )
        provider = _RecordingProvider(sbx)
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        monkeypatch.setattr(
            agent_reading_sandbox, "require_harness_authoring", lambda _o: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "acquire_source_archive",
            lambda *_a, **_kw: (_make_archive(), "a" * 40),
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "detect_source_prebuild_gate",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(agent_reading_sandbox, "_offered_evals", lambda _rt: [])
        monkeypatch.setattr(agent_reading_sandbox, "_bill", lambda *_a, **_kw: None)
        persisted: list[ReadingProgress] = []
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_persist_live_diagnostics",
            lambda progress, **_kw: persisted.append(progress) or None,
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_persist_reading_diagnostics",
            lambda _run, **_kw: None,
        )

        outcome = read_version(version.id)

        assert outcome.status == "failed"
        assert outcome.code == "agent_unreadable"
        assert EPHEMERAL_VAL not in outcome.message
        assert b64_key not in outcome.message
        assert "[REDACTED]" in outcome.message
        assert persisted
        assert all(EPHEMERAL_VAL in item.secret_values for item in persisted)
        _assert_direct_names_only_in_secrets_file(sbx)
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)

    def test_read_version_document_only_puts_direct_names_in_secrets_file_only(
        self, settings, monkeypatch, organization, workspace
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        agent_def = AgentDefinition.objects.create(
            agent_name="doc-only-demo",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        from simulate.models import AgentVersion

        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="init",
            organization=organization,
            workspace=workspace,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            agent_definition=agent_def,
            agent_version=version,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "kind": "github",
                "repository": "acme/doc-only-demo",
                "commit_sha": "d" * 40,
            },
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        )
        sbx = _RecordingSandbox(
            files_to_read={
                f"{agent_reading_sandbox.READING_DIR}/failure.json": json.dumps(
                    {
                        "domain": "agent",
                        "stage": "understanding_agent",
                        "code": "agent_unreadable",
                        "message": "stop",
                        "retryable": False,
                        "details": {},
                    }
                ).encode()
            }
        )
        provider = _RecordingProvider(sbx)
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        monkeypatch.setattr(
            agent_reading_sandbox, "require_harness_authoring", lambda _o: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "acquire_source_archive",
            lambda *_a, **_kw: (_make_archive(), "d" * 40),
        )
        monkeypatch.setattr(agent_reading_sandbox, "_offered_evals", lambda _rt: [])
        monkeypatch.setattr(agent_reading_sandbox, "_bill", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            agent_reading_sandbox, "_persist_live_diagnostics", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_persist_reading_diagnostics",
            lambda *_a, **_kw: None,
        )

        outcome = read_version(version.id, document_only=True)

        assert outcome.status == "failed"
        assert outcome.code == "agent_unreadable"
        _assert_direct_names_only_in_secrets_file(sbx)
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)

    def test_read_version_contract_puts_direct_names_in_secrets_file_only(
        self, settings, monkeypatch, organization, workspace
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        agent_def = AgentDefinition.objects.create(
            agent_name="design-demo",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        from simulate.models import AgentVersion

        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="init",
            organization=organization,
            workspace=workspace,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            agent_definition=agent_def,
            agent_version=version,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "kind": "github",
                "repository": "acme/design-demo",
                "commit_sha": "b" * 40,
            },
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        )
        sbx = _RecordingSandbox(
            files_to_read={
                f"{agent_reading_sandbox.READING_DIR}/failure.json": json.dumps(
                    {
                        "domain": "agent",
                        "stage": "understanding_agent",
                        "code": "agent_unreadable",
                        "message": "stop",
                        "retryable": False,
                        "details": {},
                    }
                ).encode()
            }
        )
        provider = _RecordingProvider(sbx)
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        monkeypatch.setattr(
            agent_reading_sandbox, "require_harness_authoring", lambda _o: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "acquire_source_archive",
            lambda *_a, **_kw: (_make_archive(), "b" * 40),
        )
        monkeypatch.setattr(agent_reading_sandbox, "_offered_evals", lambda _rt: [])
        monkeypatch.setattr(agent_reading_sandbox, "_bill", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            agent_reading_sandbox, "_persist_live_diagnostics", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_persist_reading_diagnostics",
            lambda *_a, **_kw: None,
        )

        outcome = read_version_contract(version.id)

        assert outcome.status == "failed"
        assert outcome.code == "agent_unreadable"
        _assert_direct_names_only_in_secrets_file(sbx)
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)

    def test_scan_source_puts_direct_names_in_secrets_file_only(
        self, settings, monkeypatch, organization, workspace
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={
                "kind": "github",
                "repository": "acme/scan-demo",
                "commit_sha": "c" * 40,
            },
            status=AgentScan.Status.PENDING,
        )
        sbx = _RecordingSandbox(
            files_to_read={
                f"{agent_reading_sandbox.READING_DIR}/agents.json": json.dumps(
                    {
                        "schema_version": "futureagi.agent-scan.v1",
                        "status": "none",
                        "commit_sha": "c" * 40,
                        "agents": [],
                        "truncated": False,
                        "error": None,
                    }
                ).encode()
            }
        )
        provider = _RecordingProvider(sbx)
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        monkeypatch.setattr(
            agent_reading_sandbox, "require_harness_authoring", lambda _o: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "acquire_source_archive",
            lambda *_a, **_kw: (_make_archive(), "c" * 40),
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "detect_source_prebuild_gate",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            agent_reading_sandbox, "_persist_live_diagnostics", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_persist_reading_diagnostics",
            lambda *_a, **_kw: None,
        )

        scan_source(scan.id)

        scan.refresh_from_db()
        assert scan.status == AgentScan.Status.NONE
        _assert_direct_names_only_in_secrets_file(sbx)
        assert any(SCAN_ARGS in cmd for cmd in sbx.commands)
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)


class TestDirectKeyParametersAndMark:
    @pytest.mark.parametrize(
        "reading_timeout, activity_timeout, expected_ttl",
        [
            (1200, 3000, 1200 + 15 * 60),
            (10_000, 12_000, 2 * 60 * 60),
        ],
    )
    def test_key_uses_reader_spend_cap_one_model_ttl_and_no_speech_relay(
        self,
        settings,
        monkeypatch,
        reading_timeout,
        activity_timeout,
        expected_ttl,
    ):
        _configure_env(settings, monkeypatch, spend_cap="3.25")
        settings.ALK_HOSTED_READING_TIMEOUT = reading_timeout
        monkeypatch.setattr(
            agent_reading_sandbox,
            "READING_ACTIVITY_TIMEOUT_SECONDS",
            activity_timeout,
        )
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        logged: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "info",
            lambda event, **fields: logged.append((event, fields)),
        )

        marked_during_run: list[bool] = []

        def _collect(run):
            uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
            run_token = uploaded["AGENTCC_API_KEY"]
            grant = reading_model_credentials.authorize(run_token)
            marked_during_run.append(
                reading_model_credentials.claim_direct_route_backend_log(grant)
            )
            return run, run_token

        run, run_token = run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-params-1"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=_collect,
            organization_id=CUSTOMER_ORG,
        )

        assert EPHEMERAL_VAL in run.secret_values
        assert marked_during_run == [True]
        # After exit, token and direct-route mark are both cleaned up.
        with pytest.raises(HostedHarnessError):
            reading_model_credentials.authorize(run_token)
        digest = reading_model_credentials._digest(run_token)
        assert (
            reading_model_credentials.cache.get(
                reading_model_credentials._direct_route_key(digest)
            )
            is None
        )

        fake_client.create_key.assert_called_once()
        kwargs = fake_client.create_key.call_args.kwargs
        assert kwargs["models"] == [READING_MODEL]
        meta = kwargs["metadata"]
        assert meta["budget_limit_usd"] == "3.25"
        assert meta["max_spend_usd"] == "3.25"
        assert meta["budget_period"] == "grant"
        assert meta["customer_org_id"] == CUSTOMER_ORG
        assert meta["organization_id"] == CUSTOMER_ORG
        assert meta["org_id"] == PLATFORM_ORG
        assert meta["billing"] == "platform_funded"
        assert meta["ttl_seconds"] == str(expected_ttl)
        assert "auth_platform_speech" not in meta
        assert meta["run_id"].endswith("-run-params-1")
        assert len(meta["run_id"]) > len("-run-params-1")

        route_logs = [
            fields
            for event, fields in logged
            if event == "agent_reading_model_route_selected"
        ]
        assert len(route_logs) == 1
        assert route_logs[0]["route"] == "direct"
        assert EPHEMERAL_VAL not in json.dumps(logged, default=str)
        assert run_token not in json.dumps(logged, default=str)


class TestNoKeyFallback:
    @pytest.mark.parametrize("require_ephemeral", ["true", "false"])
    def test_no_key_falls_back_to_backend_route_whether_required_or_not(
        self, settings, monkeypatch, require_ephemeral
    ):
        _configure_env(settings, monkeypatch, require_ephemeral=require_ephemeral)
        fake_client = _wire_gateway_client(monkeypatch)
        fake_client.create_key.side_effect = RuntimeError("gateway down")
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        logged: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "info",
            lambda event, **fields: logged.append((event, fields)),
        )

        marked_during_run: list[bool] = []

        def _collect(run):
            uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
            grant = reading_model_credentials.authorize(uploaded["AGENTCC_API_KEY"])
            marked_during_run.append(
                reading_model_credentials.claim_direct_route_backend_log(grant)
            )
            return run

        run = run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-fallback-1"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=_collect,
            organization_id=CUSTOMER_ORG,
        )

        assert run.exit_code == 0
        assert marked_during_run == [False]
        uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
        assert ALK_READING_DIRECT_GATEWAY_URL not in uploaded
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in uploaded
        assert SHARED_HARNESS_VAL not in json.dumps(uploaded)
        assert uploaded["AGENTCC_BASE_URL"] == PLATFORM_ENDPOINT
        assert uploaded["ALK_CLAUDE_GATEWAY_URL"] == PLATFORM_ENDPOINT
        fake_client.revoke_key.assert_not_called()
        route_logs = [
            fields
            for event, fields in logged
            if event == "agent_reading_model_route_selected"
        ]
        assert len(route_logs) == 1
        assert route_logs[0]["route"] == "backend"
        assert route_logs[0].get("reason")

    @pytest.mark.parametrize("require_ephemeral", ["true", "false"])
    def test_missing_admin_token_falls_back_to_backend_route(
        self, settings, monkeypatch, require_ephemeral
    ):
        _configure_env(settings, monkeypatch, require_ephemeral=require_ephemeral)
        monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        run = run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-none-key"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        assert run.exit_code == 0
        uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
        assert ALK_READING_DIRECT_GATEWAY_URL not in uploaded
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in uploaded
        assert SHARED_HARNESS_VAL not in json.dumps(uploaded)


class TestHostTable:
    def test_row_1_listable_gateway_host_is_listed_and_direct_route_active(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch, gateway_url=GATEWAY_URL)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-listable"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert GATEWAY_HOST in spec.allowed_domains
        assert PLATFORM_HOST in spec.allowed_domains
        assert len(spec.allowed_domains) <= 20
        _assert_direct_names_only_in_secrets_file(provider.sandbox)
        fake_client.create_key.assert_called_once()

    def test_row_2_non_listable_single_label_host_omitted_from_egress_but_direct_active(
        self, settings, monkeypatch
    ):
        compose_gateway = "http://agentcc-gateway:8080"
        _configure_env(settings, monkeypatch, gateway_url=compose_gateway)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-compose"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert "agentcc-gateway" not in spec.allowed_domains
        assert PLATFORM_HOST in spec.allowed_domains
        assert len(spec.allowed_domains) <= 20
        _assert_direct_names_only_in_secrets_file(
            provider.sandbox, expected_gateway_url=compose_gateway
        )
        fake_client.create_key.assert_called_once()

    @pytest.mark.parametrize(
        "private_url",
        [
            "http://127.0.0.1:8080",
            "http://127.1:8080",
            "https://10.0.0.5",
            "http://10.1:8080",
            "http://localhost:8080",
            "http://host.docker.internal:8080",
            "https://169.254.169.254",
            "https://[::1]:8080",
        ],
    )
    def test_row_3_private_or_reserved_host_omitted_and_makes_no_key(
        self, settings, monkeypatch, private_url
    ):
        _configure_env(settings, monkeypatch, gateway_url=private_url)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        logged: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "info",
            lambda event, **fields: logged.append((event, fields)),
        )

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-private"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert PLATFORM_HOST in spec.allowed_domains
        assert len(spec.allowed_domains) <= 20
        uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
        assert ALK_READING_DIRECT_GATEWAY_URL not in uploaded
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in uploaded
        fake_client.create_key.assert_not_called()
        route_logs = [
            fields
            for event, fields in logged
            if event == "agent_reading_model_route_selected"
        ]
        assert route_logs[0]["route"] == "backend"
        assert route_logs[0]["reason"] == "private_host"

    @pytest.mark.parametrize(
        "bad_url",
        [
            "not a url",
            "ftp://gateway.example.test",
            "http://",
            "http://not a host",
        ],
    )
    def test_non_http_or_malformed_gateway_url_omitted_and_makes_no_key(
        self, settings, monkeypatch, bad_url
    ):
        _configure_env(settings, monkeypatch, gateway_url=bad_url)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        logged: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "info",
            lambda event, **fields: logged.append((event, fields)),
        )

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-bad-url"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert PLATFORM_HOST in spec.allowed_domains
        assert GATEWAY_HOST not in spec.allowed_domains
        assert len(spec.allowed_domains) <= 20
        uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
        assert ALK_READING_DIRECT_GATEWAY_URL not in uploaded
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in uploaded
        fake_client.create_key.assert_not_called()
        route_logs = [
            fields
            for event, fields in logged
            if event == "agent_reading_model_route_selected"
        ]
        assert route_logs[0]["route"] == "backend"
        assert route_logs[0]["reason"] == "invalid_gateway_url"

    def test_row_4_host_past_cap_of_20_omitted_and_makes_no_key(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch, gateway_url=GATEWAY_URL)
        # 19 configured domains + platform_host = 20 already at cap.
        settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = [
            f"host-{i}.example.test" for i in range(19)
        ]
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        provider.max_egress_domains = 20
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        logged: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "info",
            lambda event, **fields: logged.append((event, fields)),
        )

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-cap"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert len(spec.allowed_domains) == 20
        assert GATEWAY_HOST not in spec.allowed_domains
        uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
        assert ALK_READING_DIRECT_GATEWAY_URL not in uploaded
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in uploaded
        fake_client.create_key.assert_not_called()
        route_logs = [
            fields
            for event, fields in logged
            if event == "agent_reading_model_route_selected"
        ]
        assert route_logs[0]["route"] == "backend"
        assert route_logs[0]["reason"] == "egress_cap"

    def test_nineteen_base_domains_plus_gateway_hits_exact_cap_of_20_and_mints_key(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch, gateway_url=GATEWAY_URL)
        # 18 configured domains + platform_host + gateway_host = 20.
        settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = [
            f"host-{i}.example.test" for i in range(18)
        ]
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        provider.max_egress_domains = 20
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-20"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert len(spec.allowed_domains) == 20
        assert GATEWAY_HOST in spec.allowed_domains
        fake_client.create_key.assert_called_once()

    def test_twenty_base_domains_already_including_gateway_keeps_direct_route_active(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch, gateway_url=GATEWAY_URL)
        # 18 other domains + gateway_host + platform_host = 20 base domains.
        settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = [
            GATEWAY_HOST,
            *(f"host-{i}.example.test" for i in range(18)),
        ]
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        provider.max_egress_domains = 20
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        logged: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "info",
            lambda event, **fields: logged.append((event, fields)),
        )

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-dedup"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert len(spec.allowed_domains) == 20
        assert GATEWAY_HOST in spec.allowed_domains
        _assert_direct_names_only_in_secrets_file(provider.sandbox)
        fake_client.create_key.assert_called_once()
        route_logs = [
            fields
            for event, fields in logged
            if event == "agent_reading_model_route_selected"
        ]
        assert route_logs[0]["route"] == "direct"

    def test_twenty_base_domains_with_covering_wildcard_keeps_direct_route_active(
        self, settings, monkeypatch
    ):
        wildcard_gateway = "https://gw.direct-fleet.test"
        _configure_env(settings, monkeypatch, gateway_url=wildcard_gateway)
        # 18 other domains + *.direct-fleet.test + platform_host = 20 base domains.
        settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = [
            "*.direct-fleet.test",
            *(f"host-{i}.other.test" for i in range(18)),
        ]
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        provider.max_egress_domains = 20
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        logged: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "info",
            lambda event, **fields: logged.append((event, fields)),
        )

        run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-host-wildcard"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            organization_id=CUSTOMER_ORG,
        )

        [spec] = provider.specs
        assert len(spec.allowed_domains) == 20
        assert "*.direct-fleet.test" in spec.allowed_domains
        assert "gw.direct-fleet.test" not in spec.allowed_domains
        _assert_direct_names_only_in_secrets_file(
            provider.sandbox, expected_gateway_url=wildcard_gateway
        )
        fake_client.create_key.assert_called_once()
        route_logs = [
            fields
            for event, fields in logged
            if event == "agent_reading_model_route_selected"
        ]
        assert route_logs[0]["route"] == "direct"


class TestKeyMintTimingAndTeardown:
    def test_reading_waiting_for_capacity_makes_no_key(self, settings, monkeypatch):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        monkeypatch.setattr(
            sandbox_admission, "acquire_platform_slot", lambda *_a, **_kw: None
        )

        with (
            agent_reading_sandbox.capacity_wait_mode(yield_on_capacity=True),
            pytest.raises(sandbox_admission.SandboxCapacityDeferred),
        ):
            with _sandbox(
                b"source",
                {"job_id": "job-1", "run_id": "run-wait"},
                {},
                organization_id=CUSTOMER_ORG,
            ):
                pass

        fake_client.create_key.assert_not_called()

    def test_reading_stopped_during_on_created_makes_no_key(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        def _stop_on_created(_sandbox):
            raise ScanStopped("scan-stopped")

        with pytest.raises(ScanStopped):
            with _sandbox(
                b"source",
                {"job_id": "job-1", "run_id": "run-stop-created"},
                {},
                on_created=_stop_on_created,
                organization_id=CUSTOMER_ORG,
            ):
                pass

        fake_client.create_key.assert_not_called()
        assert provider.deleted is True

    def test_reading_stopped_before_secrets_upload_via_still_wanted_makes_no_key(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        wanted = [True]

        def _flip_unwanted(_sandbox):
            wanted[0] = False

        with pytest.raises(HostedHarnessError) as exc_info:
            with _sandbox(
                b"source",
                {"job_id": "job-1", "run_id": "run-stop-unwanted"},
                {},
                on_created=_flip_unwanted,
                still_wanted=lambda: wanted[0],
                organization_id=CUSTOMER_ORG,
            ):
                pass

        assert exc_info.value.code == agent_reading_sandbox.READING_STOPPED
        fake_client.create_key.assert_not_called()
        assert provider.sandbox.uploads == {}

    def test_failing_key_revoke_does_not_stop_token_revoke(self, settings, monkeypatch):
        _configure_env(settings, monkeypatch)
        _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        revoke_calls: list[tuple[str, str | None]] = []

        def _failing_revoke(run_id: str, *, key_id: str | None = None):
            revoke_calls.append((run_id, key_id))
            raise RuntimeError("revoke crashed")

        monkeypatch.setattr(
            agent_reading_sandbox, "revoke_ephemeral_sandbox_key", _failing_revoke
        )

        with _sandbox(
            b"source",
            {"job_id": "job-1", "run_id": "run-revoke-fail"},
            {},
            organization_id=CUSTOMER_ORG,
        ) as ready:
            assert isinstance(ready, agent_reading_sandbox._ReadyReadingSandbox)
            token = ready.env["AGENTCC_API_KEY"]
            assert (
                ready.secrets_material[ALK_READING_DIRECT_GATEWAY_API_KEY]
                == EPHEMERAL_VAL
            )
            assert reading_model_credentials.authorize(token).organization_id == (
                CUSTOMER_ORG
            )

        assert len(revoke_calls) == 1
        assert revoke_calls[0][0].endswith("-run-revoke-fail")
        assert revoke_calls[0][1] == EPHEMERAL_KEY_ID
        with pytest.raises(HostedHarnessError):
            reading_model_credentials.authorize(token)

    def test_run_token_is_revoked_before_gateway_key_revoke(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        order: list[str] = []
        real_token_revoke = agent_reading_sandbox.revoke_model_token
        real_key_revoke = agent_reading_sandbox.revoke_ephemeral_sandbox_key

        def _spy_token_revoke(tok: str) -> None:
            order.append("token")
            return real_token_revoke(tok)

        def _spy_key_revoke(run_id: str, *, key_id: str | None = None):
            order.append("key")
            return real_key_revoke(run_id, key_id=key_id)

        monkeypatch.setattr(
            agent_reading_sandbox, "revoke_model_token", _spy_token_revoke
        )
        monkeypatch.setattr(
            agent_reading_sandbox, "revoke_ephemeral_sandbox_key", _spy_key_revoke
        )

        with _sandbox(
            b"source",
            {"job_id": "job-1", "run_id": "run-revoke-order"},
            {},
            organization_id=CUSTOMER_ORG,
        ):
            uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
            token = uploaded["AGENTCC_API_KEY"]
            assert reading_model_credentials.authorize(token).organization_id == (
                CUSTOMER_ORG
            )

        assert order == ["token", "key"]
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)
        with pytest.raises(HostedHarnessError):
            reading_model_credentials.authorize(token)

    def test_keyboard_interrupt_during_gateway_key_revoke_leaves_token_revoked(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        def _interrupted_key_revoke(_run_id: str, *, key_id: str | None = None):
            del key_id
            raise KeyboardInterrupt("worker stopping")

        monkeypatch.setattr(
            agent_reading_sandbox,
            "revoke_ephemeral_sandbox_key",
            _interrupted_key_revoke,
        )

        token = ""
        with pytest.raises(KeyboardInterrupt):
            with _sandbox(
                b"source",
                {"job_id": "job-1", "run_id": "run-revoke-interrupt"},
                {},
                organization_id=CUSTOMER_ORG,
            ):
                uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
                token = uploaded["AGENTCC_API_KEY"]
                assert reading_model_credentials.authorize(token).organization_id == (
                    CUSTOMER_ORG
                )

        assert token
        with pytest.raises(HostedHarnessError):
            reading_model_credentials.authorize(token)

    def test_failing_token_revoke_still_revokes_gateway_key(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        token_calls: list[str] = []
        warnings: list[tuple[str, dict[str, Any]]] = []

        def _failing_token_revoke(tok: str) -> None:
            token_calls.append(tok)
            raise RuntimeError("cache unavailable")

        monkeypatch.setattr(
            agent_reading_sandbox, "revoke_model_token", _failing_token_revoke
        )
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "warning",
            lambda event, **fields: warnings.append((event, fields)),
        )

        with _sandbox(
            b"source",
            {"job_id": "job-1", "run_id": "run-token-revoke-fail"},
            {},
            organization_id=CUSTOMER_ORG,
        ):
            pass

        assert len(token_calls) == 1
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)
        assert any(
            event == "agent_reading_model_token_revoke_failed"
            for event, _fields in warnings
        )

    def test_still_wanted_error_after_on_created_warns_and_completes_launch(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        provider = _RecordingProvider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        warnings: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "warning",
            lambda event, **fields: warnings.append((event, fields)),
        )
        created = [False]

        def _mark_created(_sbx):
            created[0] = True

        def _flaky_still_wanted() -> bool:
            if created[0]:
                raise RuntimeError("transient db error")
            return True

        run = run_reading(
            b"source",
            {"job_id": "job-1", "run_id": "run-stop-check-err"},
            args=READ_ARGS,
            labels={"futureagi.reading": "agent"},
            collect=lambda r: r,
            on_created=_mark_created,
            still_wanted=_flaky_still_wanted,
            organization_id=CUSTOMER_ORG,
        )

        assert run.exit_code == 0
        fake_client.create_key.assert_called_once()
        _assert_direct_names_only_in_secrets_file(provider.sandbox)
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)
        stop_warnings = [
            fields
            for event, fields in warnings
            if event == "agent_reading_stop_check_failed"
        ]
        assert len(stop_warnings) == 1
        assert stop_warnings[0]["error_type"] == "RuntimeError"
        assert EPHEMERAL_VAL not in json.dumps(warnings, default=str)

    def test_run_reading_rejects_raw_tuple_sandbox_yield(self, monkeypatch):
        sbx = _RecordingSandbox()

        @contextmanager
        def _legacy_tuple_sandbox(*_args, **_kwargs):
            yield sbx, {"AGENTCC_API_KEY": "tok"}, 60

        monkeypatch.setattr(agent_reading_sandbox, "_sandbox", _legacy_tuple_sandbox)

        with pytest.raises(AttributeError):
            run_reading(
                b"source",
                {"job_id": "job-1"},
                args=READ_ARGS,
                labels={},
                collect=lambda r: r,
                organization_id=CUSTOMER_ORG,
            )

    def test_launch_helpers_return_explicit_frozen_dataclasses(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        provider = _RecordingProvider()
        launch_spec = agent_reading_sandbox._launch_spec(provider, {}, CUSTOMER_ORG)
        try:
            assert isinstance(launch_spec, agent_reading_sandbox._ReadingLaunchSpec)
            assert dataclasses.is_dataclass(launch_spec)
            assert launch_spec.direct_gateway_url == GATEWAY_URL
            assert launch_spec.direct_fallback_reason is None
            with pytest.raises(dataclasses.FrozenInstanceError):
                launch_spec.direct_gateway_url = None  # type: ignore[misc]
        finally:
            agent_reading_sandbox.revoke_model_token(launch_spec.token)

        reading_launch = agent_reading_sandbox._reading_launch(
            provider,
            {},
            {
                "AGENTCC_BASE_URL": PLATFORM_ENDPOINT,
                "ALK_CLAUDE_GATEWAY_URL": PLATFORM_ENDPOINT,
                "AGENTCC_API_KEY": "tok",
                "ALK_CLAUDE_GATEWAY_API_KEY": "tok",
                "ALK_HARNESS_MODEL": READING_MODEL,
            },
            1200,
            direct_gateway_url=GATEWAY_URL,
        )
        assert isinstance(reading_launch, agent_reading_sandbox._ReadingLaunch)
        assert dataclasses.is_dataclass(reading_launch)
        assert reading_launch.direct_gateway_url == GATEWAY_URL

        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_launch_spec",
            lambda *_a, **_kw: (SimpleNamespace(), {}, {}, 600, "tok"),
        )
        with pytest.raises(AttributeError):
            with _sandbox(
                b"source", {"job_id": "job-1"}, {}, organization_id=CUSTOMER_ORG
            ):
                pass

    def test_prepared_failure_after_key_mint_still_revokes_key_and_token(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        fake_client = _wire_gateway_client(monkeypatch)
        sbx = _RecordingSandbox()
        sbx.process = SimpleNamespace(
            exec=lambda *_a, **_kw: SimpleNamespace(exit_code=1, result="tar failed")
        )
        provider = _RecordingProvider(sbx)
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        revoke_calls: list[tuple[str, str | None]] = []
        real_revoke = agent_reading_sandbox.revoke_ephemeral_sandbox_key

        def _spy_revoke(run_id: str, *, key_id: str | None = None):
            revoke_calls.append((run_id, key_id))
            return real_revoke(run_id, key_id=key_id)

        monkeypatch.setattr(
            agent_reading_sandbox, "revoke_ephemeral_sandbox_key", _spy_revoke
        )

        with pytest.raises(HostedHarnessError) as exc_info:
            with _sandbox(
                b"source",
                {"job_id": "job-1", "run_id": "run-prepare-fail"},
                {},
                organization_id=CUSTOMER_ORG,
            ):
                pass

        assert exc_info.value.code == "reading_source_prepare_failed"
        assert provider.deleted is True
        assert len(revoke_calls) == 1
        assert revoke_calls[0][0].endswith("-run-prepare-fail")
        assert revoke_calls[0][1] == EPHEMERAL_KEY_ID
        fake_client.revoke_key.assert_called_once_with(EPHEMERAL_KEY_ID)
        uploaded = json.loads(sbx.uploads[SIMULATOR_SECRETS_PATH])
        token = uploaded["AGENTCC_API_KEY"]
        with pytest.raises(HostedHarnessError):
            reading_model_credentials.authorize(token)

    def test_two_overlapping_launches_of_same_run_keep_distinct_keys_and_revokes(
        self, settings, monkeypatch
    ):
        _configure_env(settings, monkeypatch)
        fake_client = MagicMock()
        fake_client.create_key.side_effect = [
            {"id": "key-overlap-1", "key": "direct-val-one"},
            {"id": "key-overlap-2", "key": "direct-val-two"},
        ]
        monkeypatch.setattr(
            sandbox_ephemeral_key, "_build_gateway_admin_client", lambda: fake_client
        )
        monkeypatch.setattr(
            sandbox_ephemeral_key, "_resolve_platform_org_id", lambda: PLATFORM_ORG
        )
        sbx_one = _RecordingSandbox(sandbox_id="sbx-1")
        sbx_two = _RecordingSandbox(sandbox_id="sbx-2")
        created = iter([sbx_one, sbx_two])
        provider = _RecordingProvider(sbx_one)
        provider.create = lambda spec, timeout: (
            provider.specs.append(spec) or next(created)
        )
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
        sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()

        shared_job = {"job_id": "job-shared", "run_id": "same-run-id"}
        cm1 = _sandbox(b"source", shared_job, {}, organization_id=CUSTOMER_ORG)
        cm2 = _sandbox(b"source", shared_job, {}, organization_id=CUSTOMER_ORG)

        ready1 = cm1.__enter__()
        try:
            ready2 = cm2.__enter__()
            try:
                assert (
                    ready1.secrets_material[ALK_READING_DIRECT_GATEWAY_API_KEY]
                    == "direct-val-one"
                )
                assert (
                    ready2.secrets_material[ALK_READING_DIRECT_GATEWAY_API_KEY]
                    == "direct-val-two"
                )
                active = dict(sandbox_ephemeral_key._ACTIVE_KEY_IDS)
                assert len(active) == 2
                assert set(active.values()) == {"key-overlap-1", "key-overlap-2"}
                assert all(k.endswith("-same-run-id") for k in active)
                token1 = ready1.env["AGENTCC_API_KEY"]
                token2 = ready2.env["AGENTCC_API_KEY"]

                # End launch 1 while launch 2 is still alive.
                cm1.__exit__(None, None, None)

                fake_client.revoke_key.assert_called_once_with("key-overlap-1")
                assert list(sandbox_ephemeral_key._ACTIVE_KEY_IDS.values()) == [
                    "key-overlap-2"
                ]
                with pytest.raises(HostedHarnessError):
                    reading_model_credentials.authorize(token1)
                assert reading_model_credentials.authorize(token2).organization_id == (
                    CUSTOMER_ORG
                )
            finally:
                cm2.__exit__(None, None, None)
        except BaseException:
            cm1.__exit__(None, None, None)
            raise

        assert [call.args[0] for call in fake_client.revoke_key.call_args_list] == [
            "key-overlap-1",
            "key-overlap-2",
        ]
        assert sandbox_ephemeral_key._ACTIVE_KEY_IDS == {}
        with pytest.raises(HostedHarnessError):
            reading_model_credentials.authorize(token2)
