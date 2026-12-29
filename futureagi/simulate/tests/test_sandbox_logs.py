"""Tests for unified sandbox diagnostics capture, normalization, security, and API endpoints."""

from __future__ import annotations

import gzip
import io
import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from minio.error import S3Error
from rest_framework import status

from accounts.models import Organization, OrgApiKey, Workspace
from accounts.models.workspace import WorkspaceMembership
from accounts.tests.test_rbac_regressions import _jwt_client, _viewer_client
from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixRun,
    AgentScan,
    AgentVersion,
    CallExecution,
    CallLogEntry,
    CallTranscript,
    HarnessAgentVersionRuntime,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix import FixRequest, Surface
from simulate.serializers.harness_environment import HarnessVersionSerializer
from simulate.services import agent_fix_sandbox, agent_reading_sandbox
from simulate.services.harness_agent_versions import (
    preflight_agent_version,
    public_preflight_report,
)
from simulate.services.harness_versioning import read as version_reads
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_diagnostics import (
    _MAX_COMPRESSED_DIAGNOSTICS_BYTES,
    _MAX_DECOMPRESSED_DIAGNOSTICS_BYTES,
    cache_attempt_redaction_values,
    cached_attempt_redaction_values,
    load_sandbox_diagnostics,
    persist_ephemeral_diagnostics,
    redact_log_text,
)
from simulate.services.sandbox_logs import (
    VALID_HOST_KINDS,
    SandboxLogFilters,
    build_epoch_sandbox_logs,
    build_job_sandbox_logs,
    build_trial_sandbox_logs,
    clear_diagnostics_cache,
    finalize_steps,
    render_sandbox_log_json,
    render_sandbox_log_text,
)
from simulate.tests.test_hosted_harness_gateway import _payload
from simulate.views.sandbox_logs import refuse_coding_agent_logs, safe_download_filename
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import EEFeature, FeatureUnavailable

pytestmark = pytest.mark.django_db


class _FakeStoredObject(io.BytesIO):
    def release_conn(self):
        pass


class _FakeMemoryStorage:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.get_calls: int = 0

    def put_object(
        self,
        bucket_name,
        object_name,
        data,
        length,
        content_type=None,
        metadata=None,
    ):
        self.objects[object_name] = data.read(length)

    def get_object(self, bucket_name, object_name):
        self.get_calls += 1
        if object_name not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", object_name, "req", "host")
        return _FakeStoredObject(self.objects[object_name])


@pytest.fixture
def fake_storage(monkeypatch):
    clear_diagnostics_cache()
    fake = _FakeMemoryStorage()
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: fake,
    )
    yield fake
    clear_diagnostics_cache()


def _put_raw_diagnostics(
    fake_storage: _FakeMemoryStorage, object_key: str, document: dict
) -> bytes:
    body = gzip.compress(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        compresslevel=6,
        mtime=0,
    )
    fake_storage.objects[object_key] = body
    return body


def _pending_preflight_version(
    organization, workspace, name, *, report, check_started_at, preflighted_at
):
    agent = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = AgentVersion.objects.create(
        agent_definition=agent,
        version_number=1,
        version_name="v1",
        configuration_snapshot={},
        commit_message="test",
        organization=organization,
        workspace=workspace,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"repository": f"acme/{name}"},
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
        check_started_at=check_started_at,
        preflighted_at=preflighted_at,
        preflight_report=report,
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
    )
    return version


def _entry_texts(logs):
    return [
        f"{entry.get('message') or ''} {entry.get('detail') or ''}"
        for step in logs["steps"]
        for entry in step.get("entries") or []
    ]


def _make_coding_agent_key(user, workspace, environment):
    return OrgApiKey.no_workspace_objects.create(
        name="coding-agent-logs-test",
        organization=user.organization,
        workspace=workspace,
        type="coding_agent",
        minted_by=user,
        simulation_environment_id=environment.id,
    )


def _as_key(api_client, key, path, **params):
    return api_client.get(
        path,
        params,
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )


def _make_other_org_client():
    from accounts.models import User
    from accounts.models.organization_membership import OrganizationMembership

    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@example.test",
        password="testpassword123",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    other_ws = Workspace.no_workspace_objects.create(
        name="Other Default",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=other_user,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=other_user,
        workspace=other_ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_membership,
        is_active=True,
    )
    return _jwt_client(other_user, other_org, other_ws), other_org, other_ws


def _make_second_workspace_client(organization, user):
    from accounts.models import User
    from accounts.models.organization_membership import OrganizationMembership

    second_ws = Workspace.no_workspace_objects.create(
        name=f"Second WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws2_user = User.objects.create_user(
        email=f"ws2-{uuid.uuid4().hex[:8]}@example.test",
        password="testpassword123",
        organization=organization,
        organization_role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=ws2_user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=ws2_user,
        workspace=second_ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_membership,
        is_active=True,
    )
    return _jwt_client(ws2_user, organization, second_ws), second_ws


# ---------------------------------------------------------------------------
# 1. Diagnostics S3 storage, zip-bomb defense, and redaction
# ---------------------------------------------------------------------------


class TestDiagnosticsStorageAndRedaction:
    def test_persist_and_load_ephemeral_diagnostics_round_trip(
        self, organization, fake_storage
    ):
        resource_id = uuid.uuid4()
        secret_jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
            ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
            ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        # Assembled at run time so no literal key header sits in the source.
        pem_header = "-----" + "BEGIN RSA PRIVATE KEY-----"
        raw_log = "\n".join(
            [
                "Authorization: Bearer super-secret-bearer-token",
                f"jwt={secret_jwt}",
                "aws=AKIAIOSFODNN7EXAMPLE",
                "openai=sk-proj-1234567890abcdefghijklmnop",
                "livekit=pk_live_1234567890abcdefghijklmnop",
                "db=postgres://admin:superpass123@db.internal:5432/app",
                "url=https://api.example.com?access_token=tok_xyz987654321",
                f"{pem_header}\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
                "dynamic=custom-secret-fragment-999",
                "safe=visible-diagnostic-line",
            ]
        )

        meta = persist_ephemeral_diagnostics(
            scope="scan",
            organization_id=organization.id,
            resource_id=resource_id,
            sandbox_id="sbx-scan-1",
            entrypoint_log=raw_log,
            exit_code=0,
            command_status="finished",
            started_at=timezone.now() - timedelta(seconds=5),
            finished_at=timezone.now(),
            secret_values=["custom-secret-fragment-999"],
        )

        assert meta is not None
        assert meta["object_key"] == (
            f"harness-diagnostics/{organization.id}/scan/{resource_id}.json.gz"
        )
        assert meta["sandbox_id"] == "sbx-scan-1"
        assert meta["exit_code"] == 0
        assert meta["size"] > 0

        loaded = load_sandbox_diagnostics(meta["object_key"])
        assert loaded is not None
        text = loaded["entrypoint_log"]
        assert "visible-diagnostic-line" in text
        for leaked in (
            "super-secret-bearer-token",
            secret_jwt,
            "AKIAIOSFODNN7EXAMPLE",
            "sk-proj-1234567890abcdefghijklmnop",
            "pk_live_1234567890abcdefghijklmnop",
            "superpass123",
            "tok_xyz987654321",
            "MIIEowIBAAKCAQEA",
            "custom-secret-fragment-999",
        ):
            assert leaked not in text

    def test_load_sandbox_diagnostics_fails_open_on_missing_object(self, fake_storage):
        assert load_sandbox_diagnostics("harness-diagnostics/missing.json.gz") is None
        assert load_sandbox_diagnostics("") is None

    def test_load_sandbox_diagnostics_refuses_zip_bomb(self, fake_storage):
        key = "harness-diagnostics/zipbomb.json.gz"
        oversized = b"{" + (b" " * (_MAX_DECOMPRESSED_DIAGNOSTICS_BYTES + 1024)) + b"}"
        fake_storage.objects[key] = gzip.compress(oversized, compresslevel=9)

        assert load_sandbox_diagnostics(key) is None

    def test_redact_log_text_strips_ansi_and_provider_keys(self):
        raw = "\x1b[31merror: key sk-ant-1234567890abcdefghij leaked\x1b[0m"
        cleaned = redact_log_text(raw)
        assert "\x1b" not in cleaned
        assert "sk-ant-1234567890abcdefghij" not in cleaned
        assert "[REDACTED]" in cleaned


# ---------------------------------------------------------------------------
# 2. Normalization contract (5daa78b6a0, slowest step, pagination, downloads)
# ---------------------------------------------------------------------------


class TestNormalizationContract:
    def test_step_summary_and_warning_promotion_rules(self):
        raw_steps = [
            {
                "id": "error-step",
                "name": "Run agent",
                "status": "failed",
                "start_ms": 0,
                "duration_ms": 12_000,
                "entries": [
                    {
                        "id": "e1",
                        "ts": "00:00:01.000",
                        "ts_ms": 1000,
                        "level": "info",
                        "source": "agent",
                        "message": "boot",
                    },
                    {
                        "id": "e2",
                        "ts": "00:00:02.000",
                        "ts_ms": 2000,
                        "level": "error",
                        "source": "agent",
                        "message": "Traceback (most recent call last):",
                    },
                    {
                        "id": "e3",
                        "ts": "00:00:02.100",
                        "ts_ms": 2100,
                        "level": "error",
                        "source": "agent",
                        "message": "RuntimeError: first block tail",
                    },
                    {
                        "id": "e4",
                        "ts": "00:00:03.000",
                        "ts_ms": 3000,
                        "level": "info",
                        "source": "system",
                        "message": "retrying",
                    },
                    {
                        "id": "e5",
                        "ts": "00:00:04.000",
                        "ts_ms": 4000,
                        "level": "error",
                        "source": "agent",
                        "message": "Second error block",
                    },
                ],
            },
            {
                "id": "warn-closing-step",
                "name": "Try candidate 1",
                "status": "done",
                "start_ms": 12_000,
                "duration_ms": 8_000,
                "entries": [
                    {
                        "id": "w1",
                        "ts": "00:00:12.000",
                        "ts_ms": 12000,
                        "level": "info",
                        "source": "agent",
                        "message": "testing patch",
                    },
                    {
                        "id": "w2",
                        "ts": "00:00:19.000",
                        "ts_ms": 19000,
                        "level": "warn",
                        "source": "system",
                        "message": "Not kept: regressed refund case",
                    },
                    {
                        "id": "w3",
                        "ts": "00:00:19.500",
                        "ts_ms": 19500,
                        "level": "debug",
                        "source": "system",
                        "message": "cleanup tmp",
                    },
                ],
            },
            {
                "id": "cmd-step",
                "name": "Install deps",
                "status": "done",
                "start_ms": 20_000,
                "duration_ms": 20_000,
                "entries": [
                    {
                        "id": "c1",
                        "ts": "00:00:20.000",
                        "ts_ms": 20000,
                        "level": "info",
                        "source": "system",
                        "message": "$ pip install -r requirements.txt",
                    },
                ],
            },
        ]

        result = finalize_steps(raw_steps)
        by_id = {step["id"]: step for step in result["steps"]}

        # Contiguous error runs: 2 blocks, summary = tail of FIRST contiguous error block.
        assert by_id["error-step"]["error_count"] == 2
        assert by_id["error-step"]["summary"] == "RuntimeError: first block tail"

        # 5daa78b6a0 rule: closing non-debug entry is warn -> status promoted to warning.
        assert by_id["warn-closing-step"]["status"] == "warning"
        assert (
            by_id["warn-closing-step"]["summary"] == "Not kept: regressed refund case"
        )
        assert by_id["warn-closing-step"]["warning_count"] == 1

        # Ordinary info strips leading "$ ".
        assert by_id["cmd-step"]["status"] == "done"
        assert by_id["cmd-step"]["summary"] == "pip install -r requirements.txt"

        # Slowest step unique winner: cmd-step (20s > 12s > 8s), duration shares sum to 100.
        assert result["slowest_step_id"] == "cmd-step"
        assert by_id["cmd-step"]["duration_share_pct"] == 50.0
        assert by_id["error-step"]["duration_share_pct"] == 30.0
        assert by_id["warn-closing-step"]["duration_share_pct"] == 20.0
        assert result["error_count"] == 2
        assert result["warning_count"] == 1

    def test_slowest_step_tie_returns_none(self):
        # 12_100ms and 12_400ms both format as "12s" -> tie -> None.
        raw_steps = [
            {
                "id": "a",
                "name": "A",
                "status": "done",
                "duration_ms": 12_100,
                "entries": [],
            },
            {
                "id": "b",
                "name": "B",
                "status": "done",
                "duration_ms": 12_400,
                "entries": [],
            },
        ]
        assert finalize_steps(raw_steps)["slowest_step_id"] is None

    def test_pagination_and_filters(self):
        raw_steps = [
            {
                "id": "s1",
                "name": "Step 1",
                "status": "done",
                "duration_ms": 5000,
                "entries": [
                    {
                        "id": f"e{i}",
                        "ts": f"00:00:0{i}.000",
                        "ts_ms": i * 1000,
                        "level": "info",
                        "source": "agent",
                        "message": f"line {i}",
                        "world": "w1",
                    }
                    for i in range(5)
                ],
            }
        ]
        page1 = finalize_steps(
            raw_steps, filters=SandboxLogFilters(limit=2, cursor=0, world="w1")
        )
        assert page1["total_entries"] == 5
        assert page1["returned_entries"] == 2
        assert page1["truncated"] is True
        assert page1["next_cursor"] == 2
        assert [e["id"] for e in page1["steps"][0]["entries"]] == ["e0", "e1"]

        page2 = finalize_steps(
            raw_steps, filters=SandboxLogFilters(limit=10, cursor=2, world="w1")
        )
        assert page2["returned_entries"] == 3
        assert page2["truncated"] is False
        assert page2["next_cursor"] is None
        assert [e["id"] for e in page2["steps"][0]["entries"]] == ["e2", "e3", "e4"]

    def test_plain_text_format_and_bounded_download_truncation(self):
        payload = {
            "steps": [
                {
                    "name": "Run simulation",
                    "status": "failed",
                    "entries": [
                        {
                            "ts": "00:00:01.000",
                            "level": "info",
                            "source": "system",
                            "message": "booted",
                        },
                        {
                            "ts": "00:00:02.000",
                            "level": "warn",
                            "source": "agent",
                            "message": "retrying",
                        },
                        {
                            "ts": "00:00:03.000",
                            "level": "error",
                            "source": "agent",
                            "message": "crash",
                        },
                    ],
                }
            ]
        }
        rendered = render_sandbox_log_text(payload)
        assert rendered == (
            "## Run simulation (failed)\n"
            "00:00:01.000 INFO  [system] booted\n"
            "00:00:02.000 WARN  [agent] retrying\n"
            "00:00:03.000 ERROR [agent] crash\n"
        )

        # Bounded truncation test with tight cap.
        bounded = render_sandbox_log_text(payload, max_lines=2)
        assert "exceeded download limit" in bounded

        # Bounded JSON download test.
        huge_payload = {
            "total_entries": 100,
            "returned_entries": 100,
            "truncated": False,
            "next_cursor": None,
            "steps": [
                {
                    "id": "raw",
                    "name": "Raw sandbox log",
                    "entries": [
                        {"id": f"e{i}", "message": "x" * 200} for i in range(100)
                    ],
                }
            ],
        }
        bounded_json = json.loads(
            render_sandbox_log_json(huge_payload, max_bytes=20 * 1024)
        )
        assert bounded_json["truncated"] is True
        assert bounded_json["returned_entries"] < 100

    def test_filename_sanitization_prevents_header_injection(self):
        dirty = 'run-1"\r\nX-Injected: evil/../../etc/passwd'
        cleaned = safe_download_filename(dirty, "log")
        assert "\r" not in cleaned
        assert "\n" not in cleaned
        assert '"' not in cleaned
        assert "/" not in cleaned
        assert cleaned.endswith(".log")


# ---------------------------------------------------------------------------
# 3. Ephemeral capture hooks (agent_reading_sandbox & agent_fix_sandbox)
# ---------------------------------------------------------------------------


class TestEphemeralSandboxCapture:
    def test_scan_source_persists_full_redacted_diagnostics_without_truncating_at_2000(
        self, organization, workspace, fake_storage, monkeypatch
    ):
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={
                "kind": "github",
                "repository": "acme/agent",
                "commit_sha": "a" * 40,
            },
            status=AgentScan.Status.PENDING,
        )
        long_log = ("diagnostic-line\n" * 250) + "Bearer secret-scan-tok-12345\nDONE"
        assert len(long_log) > 2500

        from simulate.services.hosted_sandbox import SandboxFileNotFoundError
        from simulate.tests.sandbox_reads import reading_exec

        def _fake_download_file(path, _t=None):
            if str(path).endswith("failure.json"):
                raise SandboxFileNotFoundError(str(path))
            return json.dumps(
                {
                    "schema_version": "futureagi.agent-scan.v1",
                    "status": "none",
                    "commit_sha": "a" * 40,
                    "agents": [],
                    "truncated": False,
                    "error": None,
                }
            ).encode()

        class _FakeSandbox:
            id = "sbx-scan-cap"
            process = SimpleNamespace(
                exec=reading_exec(
                    {}, lambda *_a, **_kw: SimpleNamespace(exit_code=0, result=long_log)
                )
            )
            fs = SimpleNamespace(
                download_file=_fake_download_file,
                download_file_stream=lambda path, _t=None: iter(
                    [_fake_download_file(path)]
                ),
                upload_file=lambda *_a, **_kw: None,
            )

        from contextlib import contextmanager

        @contextmanager
        def _fake_sandbox(*_a, **_kw):
            yield agent_reading_sandbox._ReadyReadingSandbox(
                sandbox=_FakeSandbox(),
                env={"AGENTCC_API_KEY": "secret-env-key-98765"},
                timeout_seconds=60,
                secrets_material={},
            )

        monkeypatch.setattr(
            agent_reading_sandbox, "require_harness_authoring", lambda _o: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "acquire_source_archive",
            lambda *_a, **_kw: (b"tar", "a" * 40),
        )
        monkeypatch.setattr(agent_reading_sandbox, "_sandbox", _fake_sandbox)
        monkeypatch.setattr(agent_reading_sandbox, "_spend", lambda _sb: None)

        agent_reading_sandbox.scan_source(scan.id)

        scan.refresh_from_db()
        assert scan.status == AgentScan.Status.NONE
        meta = scan.report["_diagnostics"]
        assert meta["sandbox_id"] == "sbx-scan-cap"
        loaded = load_sandbox_diagnostics(meta["object_key"])
        assert loaded is not None
        assert len(loaded["entrypoint_log"]) > 2000
        assert "secret-scan-tok-12345" not in loaded["entrypoint_log"]
        assert "DONE" in loaded["entrypoint_log"]

    def test_fix_sandbox_capture_preserves_notes_and_never_overwrites_with_none(
        self, organization, workspace, user, fake_storage, monkeypatch
    ):
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"fix-cap-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent_def = AgentDefinition.objects.create(
            agent_name="fix-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=version,
            state=AgentFixRun.State.RUNNING,
            started_at=timezone.now(),
            heartbeat_at=timezone.now(),
            sandbox_ref="sbx-epoch-1",
            engine_notes={
                "lost_models": {"m1": "2026-12-03T00:00:00Z"},
                "last_error": "err",
            },
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )

        sandbox = SimpleNamespace(
            id="sbx-epoch-1",
            process=SimpleNamespace(
                get_session_command_logs=lambda *_a, **_kw: SimpleNamespace(
                    output="Epoch running with Bearer leak-token-12345\nstep ok"
                )
            ),
        )
        meta = agent_fix_sandbox._capture_fix_diagnostics(
            fix_run,
            sandbox,
            command_id="cmd-1",
            exit_code=0,
            command_status="exited",
        )
        assert meta is not None
        fix_run.refresh_from_db()
        assert fix_run.engine_notes["lost_models"] == {"m1": "2026-12-03T00:00:00Z"}
        assert fix_run.engine_notes["last_error"] == "err"
        assert fix_run.engine_notes["_diagnostics"]["object_key"] == meta["object_key"]

        # Failing log fetch on release must NEVER overwrite existing _diagnostics with None.
        broken_sandbox = SimpleNamespace(
            id="sbx-epoch-1",
            process=SimpleNamespace(
                get_session_command_logs=lambda *_a, **_kw: (_ for _ in ()).throw(
                    RuntimeError("sandbox already gone")
                )
            ),
        )
        assert (
            agent_fix_sandbox._capture_fix_diagnostics(
                fix_run, broken_sandbox, command_id="cmd-1"
            )
            is None
        )
        fix_run.refresh_from_db()
        assert fix_run.engine_notes["_diagnostics"]["object_key"] == meta["object_key"]


# ---------------------------------------------------------------------------
# 4. API endpoints, scoping, RBAC, coding agent key refusal, trial markers
# ---------------------------------------------------------------------------


class TestSandboxLogsEndpoints:
    def test_harness_job_and_environment_logs_and_security(
        self, organization, workspace, user, auth_client, api_client, fake_storage
    ):
        env_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"env-logs-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        attempt = register_attempt(
            env_job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-build-1",
        ).attempt
        env_job.refresh_from_db()
        env_job.state = HostedHarnessJob.State.COMPLETED
        env_job.terminal_at = timezone.now()
        env_job.save(update_fields=["state", "terminal_at", "updated_at"])
        now = timezone.now()
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"ev-{uuid.uuid4().hex[:12]}",
            attempt=attempt,
            sequence=1,
            stage="provisioning",
            event_type="stage_changed",
            payload={"message": "Provisioned sandbox"},
            digest="sha256:" + "1" * 64,
            emitted_at=now - timedelta(seconds=20),
        )
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"ev-{uuid.uuid4().hex[:12]}",
            attempt=attempt,
            sequence=2,
            stage="authoring",
            event_type="log",
            payload={
                "message": "Built bundle with sk-live-1234567890abcdefghij",
                "level": "info",
            },
            digest="sha256:" + "2" * 64,
            emitted_at=now - timedelta(seconds=5),
        )
        diag_key = (
            f"harness-diagnostics/{organization.id}/{env_job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-build-1",
                "exit_code": 0,
                "entrypoint_log": "2026-12-03T10:00:00Z INFO [system] ready Bearer hidden-secret-token",
                "process_logs": "===== build: /work/authoring/worlds-w1-agent.log =====\n2026-12-03T10:00:05Z INFO agent listening",
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.diagnostics_final = True
        attempt.sandbox_runtime = {
            "started_at": (now - timedelta(seconds=25)).isoformat(),
            "ended_at": now.isoformat(),
        }
        attempt.save(
            update_fields=[
                "diagnostics_object_key",
                "diagnostics_final",
                "sandbox_runtime",
                "updated_at",
            ]
        )

        # HarnessJobViewSet.logs
        res = auth_client.get(f"/simulate/api/harness-jobs/{env_job.id}/logs/")
        assert res.status_code == 200
        body = res.json()
        assert body["available"] is True
        assert body["scope"] == "build"
        assert body["sandbox_id"] == "sbx-build-1"
        assert body["outcome"] == "passed"
        assert body["status_line"] == "Exited 0"
        all_msgs = "\n".join(e["message"] for s in body["steps"] for e in s["entries"])
        assert "sk-live-1234567890abcdefghij" not in all_msgs
        assert "hidden-secret-token" not in all_msgs
        assert "[REDACTED]" in all_msgs

        # HarnessEnvironmentViewSet.logs
        env_res = auth_client.get(
            f"/simulate/api/harness-environments/{env_job.id}/logs/"
        )
        assert env_res.status_code == 200
        assert env_res.json()["scope"] == "build"

        # Plain-text download
        dl_text = auth_client.get(
            f"/simulate/api/harness-jobs/{env_job.id}/logs/?download=text"
        )
        assert dl_text.status_code == 200
        assert dl_text["Content-Type"].startswith("text/plain")
        assert 'attachment; filename="' in dl_text["Content-Disposition"]
        assert dl_text["X-Content-Type-Options"] == "nosniff"
        assert "## " in dl_text.content.decode("utf-8")

        # JSON download
        dl_json = auth_client.get(
            f"/simulate/api/harness-jobs/{env_job.id}/logs/?download=json"
        )
        assert dl_json.status_code == 200
        assert dl_json["Content-Type"].startswith("application/json")
        assert json.loads(dl_json.content)["sandbox_id"] == "sbx-build-1"

        # Viewer role IS allowed
        viewer = _viewer_client(organization, workspace)
        assert (
            viewer.get(f"/simulate/api/harness-jobs/{env_job.id}/logs/").status_code
            == 200
        )
        assert (
            viewer.get(
                f"/simulate/api/harness-environments/{env_job.id}/logs/"
            ).status_code
            == 200
        )

        # Coding agent key MUST be refused (403)
        coder_key = _make_coding_agent_key(user, workspace, env_job)
        assert (
            _as_key(
                api_client, coder_key, f"/simulate/api/harness-jobs/{env_job.id}/logs/"
            ).status_code
            == 403
        )
        assert (
            _as_key(
                api_client,
                coder_key,
                f"/simulate/api/harness-environments/{env_job.id}/logs/",
            ).status_code
            == 403
        )

        # Cross-org 404
        other_client, _, _ = _make_other_org_client()
        assert (
            other_client.get(
                f"/simulate/api/harness-jobs/{env_job.id}/logs/"
            ).status_code
            == 404
        )
        assert (
            other_client.get(
                f"/simulate/api/harness-environments/{env_job.id}/logs/"
            ).status_code
            == 404
        )

        # Cross-workspace 404
        ws2_client, _ = _make_second_workspace_client(organization, user)
        assert (
            ws2_client.get(f"/simulate/api/harness-jobs/{env_job.id}/logs/").status_code
            == 404
        )
        assert (
            ws2_client.get(
                f"/simulate/api/harness-environments/{env_job.id}/logs/"
            ).status_code
            == 404
        )

        # Verify run MUST be 404
        verify_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"verify-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=verify_job.id).update(
            verify_of=env_job
        )
        assert (
            auth_client.get(
                f"/simulate/api/harness-jobs/{verify_job.id}/logs/"
            ).status_code
            == 404
        )

    def test_unstructured_legacy_log_emits_single_honest_raw_step_and_not_started_is_200(
        self, organization, workspace, auth_client, fake_storage
    ):
        # Not-started queued job -> 200 with available=False (never 500)
        queued_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"queued-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        res = auth_client.get(f"/simulate/api/harness-jobs/{queued_job.id}/logs/")
        assert res.status_code == 200
        queued_body = res.json()
        assert queued_body["available"] is False
        assert queued_body["unavailable_reason"] == "not_started"
        assert queued_body["live"] is True
        assert queued_body["outcome"] == "running"
        assert queued_body["steps"] == []

        # Legacy unstructured log without stage markers or events -> single "Raw sandbox log" step
        attempt = register_attempt(
            queued_job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-raw",
        ).attempt
        diag_key = f"harness-diagnostics/{organization.id}/{queued_job.id}/{attempt.id}.json.gz"
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-raw",
                "exit_code": 1,
                "entrypoint_log": "starting process\nunexpected crash\n",
                "process_logs": "",
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.save(update_fields=["diagnostics_object_key", "updated_at"])
        queued_job.state = HostedHarnessJob.State.FAILED
        queued_job.save(update_fields=["state", "updated_at"])

        raw_res = auth_client.get(f"/simulate/api/harness-jobs/{queued_job.id}/logs/")
        assert raw_res.status_code == 200
        raw_body = raw_res.json()
        assert raw_body["available"] is True
        assert [s["id"] for s in raw_body["steps"]] == ["raw"]
        assert raw_body["steps"][0]["name"] == "Raw sandbox log"
        assert raw_body["status_line"] == "Exit 1"

    def test_run_and_trial_v3_logs_with_honest_turn_error_markers(
        self, organization, workspace, user, auth_client, api_client, fake_storage
    ):
        run_test = RunTest.objects.create(
            name="Refund Suite", organization=organization, workspace=workspace
        )
        call_start = timezone.now() - timedelta(seconds=30)
        call_end = call_start + timedelta(seconds=15)
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.FAILED,
            started_at=call_start,
            completed_at=call_end,
        )
        scenario = Scenarios.objects.create(
            name="Refund Scenario",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            started_at=call_start,
            ended_at=call_end,
            completed_at=call_end,
        )
        # Agent turn 0: [1000ms, 3000ms], Agent turn 1: [6000ms, 9000ms]
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
            content="Hello, how can I help?",
            start_time_ms=1000,
            end_time_ms=3000,
        )
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
            content="Let me process your refund.",
            start_time_ms=6000,
            end_time_ms=9000,
        )

        env_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"env-trial-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        run_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"run-trial-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
            environment=env_job,
            run_test=run_test,
            test_execution=execution,
            state=HostedHarnessJob.State.FAILED,
            terminal_at=call_end,
        )
        run_job.refresh_from_db()

        hh_scenario = HostedHarnessScenario.no_workspace_objects.create(
            job=env_job, scenario_key="refund_case", scenario=scenario
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=run_job,
            source_scenario=hh_scenario,
            execution_key="refund_case__t1",
            trial_index=1,
            call_execution=call,
        )
        attempt = register_attempt(
            run_job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-run-1",
        ).attempt
        t_in_turn1 = (call_start + timedelta(milliseconds=7500)).isoformat()
        t_outside = (call_start + timedelta(milliseconds=12000)).isoformat()
        diag_key = (
            f"harness-diagnostics/{organization.id}/{run_job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-run-1",
                "exit_code": 1,
                "entrypoint_log": "\n".join(
                    [
                        f"{t_in_turn1} ERROR [agent] [w1] execution_key=refund_case__t1 tool refund failed",
                        f"{t_outside} ERROR [agent] [w1] execution_key=refund_case__t1 late cleanup error outside turns",
                    ]
                ),
                "process_logs": "",
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.save(update_fields=["diagnostics_object_key", "updated_at"])

        # Also add a CallLogEntry with explicit turn_index=0
        CallLogEntry.no_workspace_objects.create(
            call_execution=call,
            source=CallLogEntry.LogSource.AGENT,
            provider=CallLogEntry.Provider.VAPI,
            logged_at=call_start + timedelta(milliseconds=2000),
            level=50,
            severity_text="ERROR",
            category="tool",
            body="Explicit turn 0 error",
            attributes={"turn_index": 0},
            payload={},
        )

        run_res = auth_client.get(
            f"/simulate/v3/test-executions/{execution.id}/sandbox-logs/"
        )
        assert run_res.status_code == 200
        assert run_res.json()["scope"] == "run"
        assert run_res.json()["available"] is True

        trial_res = auth_client.get(
            f"/simulate/v3/call-executions/{call.id}/sandbox-logs/"
        )
        assert trial_res.status_code == 200
        trial_body = trial_res.json()
        assert trial_body["scope"] == "trial"
        assert trial_body["available"] is True
        # Both turn 0 (explicit) and turn 1 (strictly inside [6000ms, 9000ms]) are mapped;
        # the error at 12000ms is NOT falsely guessed onto turn 1!
        assert set(trial_body["turn_error_markers"].keys()) == {"0", "1"}
        assert trial_body["span"]["err_turn"] == 0
        assert trial_body["span"]["world"] == "w1"

        # Coding agent key refused (403)
        coder_key = _make_coding_agent_key(user, workspace, env_job)
        assert (
            _as_key(
                api_client,
                coder_key,
                f"/simulate/v3/test-executions/{execution.id}/sandbox-logs/",
            ).status_code
            == 403
        )
        assert (
            _as_key(
                api_client,
                coder_key,
                f"/simulate/v3/call-executions/{call.id}/sandbox-logs/",
            ).status_code
            == 403
        )

        # Cross-org 404
        other_client, _, _ = _make_other_org_client()
        assert (
            other_client.get(
                f"/simulate/v3/test-executions/{execution.id}/sandbox-logs/"
            ).status_code
            == 404
        )
        assert (
            other_client.get(
                f"/simulate/v3/call-executions/{call.id}/sandbox-logs/"
            ).status_code
            == 404
        )

    def test_scan_and_version_preflight_logs_endpoints(
        self, organization, workspace, user, auth_client, api_client, fake_storage
    ):
        # Scan endpoint
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={
                "kind": "github",
                "repository": "acme/support",
                "commit_sha": "b" * 40,
            },
            status=AgentScan.Status.FOUND,
            started_at=timezone.now() - timedelta(seconds=10),
            finished_at=timezone.now(),
            report={"status": "found", "agents": [{"name": "support"}]},
        )
        scan_meta = persist_ephemeral_diagnostics(
            scope="scan",
            organization_id=organization.id,
            resource_id=scan.id,
            sandbox_id="sbx-scan-9",
            entrypoint_log="2026-12-03T10:00:00Z INFO scanned 12 files",
            exit_code=0,
        )
        scan.report = {**scan.report, "_diagnostics": scan_meta}
        scan.save(update_fields=["report", "updated_at"])

        scan_res = auth_client.get(f"/simulate/agents/scan/{scan.id}/logs/")
        assert scan_res.status_code == 200
        assert scan_res.json()["scope"] == "scan"
        assert scan_res.json()["available"] is True
        assert scan_res.json()["sandbox_id"] == "sbx-scan-9"
        scan_start = next(
            s for s in scan_res.json()["steps"] if s["id"] == "start-sandbox"
        )
        assert "sbx-scan-9" not in scan_start["summary"]
        assert scan_start["summary"] == "Sandbox started"

        # Version preflight endpoint
        agent = AgentDefinition.objects.create(
            agent_name="support-bot",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        pf_meta = persist_ephemeral_diagnostics(
            scope="connect",
            organization_id=organization.id,
            resource_id=version.id,
            sandbox_id="sbx-pf-1",
            entrypoint_log="2026-12-03T10:01:00Z INFO reading agent entrypoint",
            exit_code=0,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "a" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/support"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            preflight_report={
                "reading": {"status": "stored", "message": "Agent contract stored"},
                "_diagnostics": pf_meta,
            },
            check_started_at=timezone.now() - timedelta(seconds=8),
            preflighted_at=timezone.now(),
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )

        ver_res = auth_client.get(
            f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/logs/"
        )
        assert ver_res.status_code == 200
        assert ver_res.json()["scope"] == "connect"
        assert ver_res.json()["available"] is True
        assert ver_res.json()["sandbox_id"] == "sbx-pf-1"
        pf_start = next(
            s for s in ver_res.json()["steps"] if s["id"] == "start-sandbox"
        )
        assert "sbx-pf-1" not in pf_start["summary"]
        assert pf_start["summary"] == "Sandbox started"

        # Cross-org 404
        other_client, _, _ = _make_other_org_client()
        assert (
            other_client.get(f"/simulate/agents/scan/{scan.id}/logs/").status_code
            == 404
        )
        assert (
            other_client.get(
                f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/logs/"
            ).status_code
            == 404
        )

        # Cross-workspace 404
        ws2_client, _ = _make_second_workspace_client(organization, user)
        assert (
            ws2_client.get(f"/simulate/agents/scan/{scan.id}/logs/").status_code == 404
        )
        assert (
            ws2_client.get(
                f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/logs/"
            ).status_code
            == 404
        )

        # Viewer allowed
        viewer = _viewer_client(organization, workspace)
        assert viewer.get(f"/simulate/agents/scan/{scan.id}/logs/").status_code == 200
        assert (
            viewer.get(
                f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/logs/"
            ).status_code
            == 200
        )

    def test_epoch_logs_endpoint_warning_promotion_and_security(
        self, organization, workspace, user, auth_client, api_client, fake_storage
    ):
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"env-epoch-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent_def = AgentDefinition.objects.create(
            agent_name="epoch-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        base_ver = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        cand_ver = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=2,
            version_name="v2",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=base_ver,
            state=AgentFixRun.State.NO_IMPROVEMENT,
            started_at=timezone.now() - timedelta(minutes=2),
            finished_at=timezone.now(),
            sandbox_attempt=1,
            diagnosis={"summary": "Agent skips verification step"},
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        ep_meta = persist_ephemeral_diagnostics(
            scope="epoch",
            organization_id=organization.id,
            resource_id=fix_run.id,
            sandbox_id="sbx-epoch-9",
            entrypoint_log="2026-12-03T10:00:00Z INFO engine started",
            exit_code=0,
        )
        fix_run.engine_notes = {"_diagnostics": ep_meta}
        fix_run.save(update_fields=["engine_notes", "updated_at"])

        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=1,
            agent_version=cand_ver,
            patch_object_key="patches/c1.diff",
            summary="Tighten refund verification prompt",
            outcome=AgentFixCandidate.Outcome.REJECTED,
            verdict={"reason": "Regressed escalation case"},
        )

        with patch("simulate.views.agent_fix.check_ee_feature"):
            res = auth_client.get(f"/simulate/api/agent-fix-runs/{fix_run.id}/logs/")
            assert res.status_code == status.HTTP_200_OK
            body = res.json()
            assert body["scope"] == "epoch"
            assert body["available"] is True
            assert body["sandbox_id"] == "sbx-epoch-9"
            ep_start = next(s for s in body["steps"] if s["id"] == "start-sandbox")
            assert "sbx-epoch-9" not in ep_start["summary"]
            assert ep_start["summary"] == "Sandbox started (attempt 1)"
            cand_step = next(s for s in body["steps"] if s["id"] == "try-candidate-1")
            assert cand_step["status"] == "warning"
            assert cand_step["summary"] == "Not kept: Regressed escalation case"

            # Viewer allowed
            viewer = _viewer_client(organization, workspace)
            assert (
                viewer.get(
                    f"/simulate/api/agent-fix-runs/{fix_run.id}/logs/"
                ).status_code
                == 200
            )

            # Coding agent key refused (403)
            coder_key = _make_coding_agent_key(user, workspace, env)
            assert (
                _as_key(
                    api_client,
                    coder_key,
                    f"/simulate/api/agent-fix-runs/{fix_run.id}/logs/",
                ).status_code
                == 403
            )

            # Cross-org 404
            other_client, _, _ = _make_other_org_client()
            assert (
                other_client.get(
                    f"/simulate/api/agent-fix-runs/{fix_run.id}/logs/"
                ).status_code
                == 404
            )


# ---------------------------------------------------------------------------
# 5. Round 1 Audit Regressions (P1-2, P1-3, P1-4, P1-5, Host, Honesty & RBAC)
# ---------------------------------------------------------------------------


class TestRound1AuditRegressions:
    def test_p1_2_preflight_preserves_diagnostics_on_db_and_strips_internal_keys_externally(
        self, organization, workspace, fake_storage, monkeypatch
    ):
        """P1-2: reading stores _diagnostics -> preflight_agent_version runs ->
        _diagnostics survives on DB row AND serialized preflight_report strips _ keys."""
        env_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"p1-2-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent = AgentDefinition.objects.create(
            agent_name="preflight-diag-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        diag_meta = persist_ephemeral_diagnostics(
            scope="connect",
            organization_id=organization.id,
            resource_id=version.id,
            sandbox_id="sbx-read-p12",
            entrypoint_log="2026-12-03T10:00:00Z INFO reading finished",
            exit_code=0,
            command_status="finished",
        )
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "d" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/support"},
            agent_payload={"connector": "auto", "config": {}},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
            preflight_report={
                "reading": {"status": "stored"},
                "_diagnostics": diag_meta,
            },
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )

        monkeypatch.setattr(
            "simulate.services.harness_agent_versions._run_preflight",
            lambda *_a, **_kw: (
                True,
                {"checks": [{"id": "source", "ok": True}], "error": None},
            ),
        )

        result = preflight_agent_version(version, activate=False)
        assert result.status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
        # External PreflightResult MUST strip internal _diagnostics metadata.
        assert "_diagnostics" not in (result.report or {})
        assert result.report["reading"] == {"status": "stored"}

        # DB row MUST keep _diagnostics intact so connect logs remain readable.
        runtime.refresh_from_db()
        assert (
            runtime.preflight_report["_diagnostics"]["object_key"]
            == diag_meta["object_key"]
        )
        assert runtime.preflight_report["_diagnostics"]["sandbox_id"] == "sbx-read-p12"

        # Serialized version list item and HarnessVersionSerializer MUST strip _ keys.
        item = version_reads._agent_item(
            version, runtime, version.id, {}, env_job, {version.id}
        )
        assert "_diagnostics" not in (item["preflight_report"] or {})
        assert all(not str(k).startswith("_") for k in (item["preflight_report"] or {}))

        # Even if raw dict containing _diagnostics is passed directly to HarnessVersionSerializer,
        # _PublicPreflightReportField strips it at serialization time.
        raw_item = {**item, "preflight_report": runtime.preflight_report}
        serialized = HarnessVersionSerializer(raw_item).data
        assert "_diagnostics" not in (serialized["preflight_report"] or {})
        assert public_preflight_report({"ok": True, "_secret_key": "x"}) == {"ok": True}

    def test_p1_3_epoch_release_preserves_exit_code_and_keys_per_attempt_with_token_redaction(
        self, organization, workspace, auth_client, fake_storage, monkeypatch
    ):
        """P1-3: exited capture records exit_code=137, command_status='exited' ->
        release() preserves them, stamps cleaned_at after delete, scrubs bare engine token,
        and keeps attempt 1 & attempt 2 on distinct S3 keys."""
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"p1-3-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent_def = AgentDefinition.objects.create(
            agent_name="epoch-p13-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=version,
            state=AgentFixRun.State.RUNNING,
            started_at=timezone.now() - timedelta(seconds=30),
            heartbeat_at=timezone.now(),
            sandbox_ref="sbx-epoch-a1",
            sandbox_attempt=1,
            engine_notes={"_sandbox_command_id": "cmd-a1"},
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )

        raw_engine_token = "bare_engine_secret_token_9876543210"
        cache_attempt_redaction_values(
            agent_fix_sandbox._redaction_cache_key(fix_run.id, 1),
            [raw_engine_token],
        )

        sandbox_a1 = SimpleNamespace(
            id="sbx-epoch-a1",
            process=SimpleNamespace(
                get_session_command_logs=lambda *_a, **_kw: SimpleNamespace(
                    output=f"attempt1 log printing {raw_engine_token} then OOM"
                )
            ),
        )
        meta_a1 = agent_fix_sandbox._capture_fix_diagnostics(
            fix_run,
            sandbox_a1,
            command_id="cmd-a1",
            exit_code=137,
            command_status="exited",
        )
        assert meta_a1 is not None
        assert meta_a1["object_key"].endswith(f"/epoch/{fix_run.id}/attempt-1.json.gz")
        assert meta_a1["exit_code"] == 137
        assert meta_a1["command_status"] == "exited"

        deleted_sandboxes: list[str] = []

        class _FakeProvider:
            name = "e2b"

            def get(self, ref, **_kw):
                assert ref == "sbx-epoch-a1"
                return sandbox_a1

            def delete(self, sb, **_kw):
                deleted_sandboxes.append(sb.id)

        monkeypatch.setattr(agent_fix_sandbox, "_provider", lambda: _FakeProvider())

        agent_fix_sandbox.release(str(fix_run.id))

        assert deleted_sandboxes == ["sbx-epoch-a1"]
        # Cached engine token must be forgotten on release.
        assert (
            cached_attempt_redaction_values(
                agent_fix_sandbox._redaction_cache_key(fix_run.id, 1)
            )
            is None
        )

        fix_run.refresh_from_db()
        assert fix_run.sandbox_ref == ""
        notes_a1 = fix_run.engine_notes["_diagnostics_attempts"]["1"]
        assert notes_a1["exit_code"] == 137
        assert notes_a1["command_status"] == "exited"
        assert notes_a1["cleaned_at"] is not None
        assert fix_run.engine_notes["_diagnostics"]["exit_code"] == 137
        assert fix_run.engine_notes["_diagnostics"]["command_status"] == "exited"

        # S3 object itself MUST retain exit_code=137 / command_status="exited" AND scrub bare token.
        doc_a1 = load_sandbox_diagnostics(notes_a1["object_key"])
        assert doc_a1 is not None
        assert doc_a1["exit_code"] == 137
        assert doc_a1["command_status"] == "exited"
        assert raw_engine_token not in doc_a1["entrypoint_log"]
        assert "[REDACTED]" in doc_a1["entrypoint_log"]

        # Attempt 2 gets a distinct S3 key and preserves attempt 1.
        fix_run.sandbox_attempt = 2
        fix_run.sandbox_ref = "sbx-epoch-a2"
        fix_run.save(update_fields=["sandbox_attempt", "sandbox_ref", "updated_at"])
        sandbox_a2 = SimpleNamespace(
            id="sbx-epoch-a2",
            process=SimpleNamespace(
                get_session_command_logs=lambda *_a, **_kw: SimpleNamespace(
                    output="2026-12-03T10:05:00Z INFO attempt2 recovered"
                )
            ),
        )
        meta_a2 = agent_fix_sandbox._capture_fix_diagnostics(
            fix_run,
            sandbox_a2,
            command_id="cmd-a2",
            exit_code=0,
            command_status="exited",
        )
        assert meta_a2 is not None
        assert meta_a2["object_key"].endswith(f"/epoch/{fix_run.id}/attempt-2.json.gz")
        assert meta_a2["object_key"] != notes_a1["object_key"]

        fix_run.refresh_from_db()
        log_a1 = build_epoch_sandbox_logs(fix_run, filters=SandboxLogFilters(attempt=1))
        log_a2 = build_epoch_sandbox_logs(fix_run, filters=SandboxLogFilters(attempt=2))
        assert log_a1["exit_code"] == 137
        assert log_a1["sandbox_id"] == "sbx-epoch-a1"
        assert log_a2["exit_code"] == 0
        assert log_a2["sandbox_id"] == "sbx-epoch-a2"

    def test_p1_4_strict_trial_attribution_zero_cross_trial_leak_for_s1_vs_s10(
        self, organization, workspace, fake_storage
    ):
        """P1-4: Two overlapping parallel trials (s1 and s10) -> ZERO cross-trial lines,
        ZERO time-window-only lines, ZERO free-text turn guesses, ZERO cross-trial turn_error_markers."""
        run_test = RunTest.objects.create(
            name="Parallel Suite", organization=organization, workspace=workspace
        )
        t0 = timezone.now() - timedelta(seconds=30)
        t_end = t0 + timedelta(seconds=15)
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.FAILED,
            started_at=t0,
            completed_at=t_end,
        )
        sc1 = Scenarios.objects.create(
            name="Scenario 1",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        sc10 = Scenarios.objects.create(
            name="Scenario 10",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        call1 = CallExecution.objects.create(
            test_execution=execution,
            scenario=sc1,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=t0,
            ended_at=t_end,
            completed_at=t_end,
        )
        call10 = CallExecution.objects.create(
            test_execution=execution,
            scenario=sc10,
            status=CallExecution.CallStatus.FAILED,
            started_at=t0,
            ended_at=t_end,
            completed_at=t_end,
        )
        # Both trials have an agent turn 0 in [1000ms, 5000ms].
        for call in (call1, call10):
            CallTranscript.objects.create(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
                content="Hello",
                start_time_ms=1000,
                end_time_ms=5000,
            )

        env_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"p1-4-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        run_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"p1-4-run-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
            environment=env_job,
            run_test=run_test,
            test_execution=execution,
            state=HostedHarnessJob.State.FAILED,
            terminal_at=t_end,
        )
        run_job.refresh_from_db()

        hh_sc1 = HostedHarnessScenario.no_workspace_objects.create(
            job=env_job, scenario_key="s1", name="Scenario 1", scenario=sc1
        )
        hh_sc10 = HostedHarnessScenario.no_workspace_objects.create(
            job=env_job, scenario_key="s10", name="Scenario 10", scenario=sc10
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=run_job,
            source_scenario=hh_sc1,
            execution_key="s1",
            trial_index=1,
            call_execution=call1,
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=run_job,
            source_scenario=hh_sc10,
            execution_key="s10",
            trial_index=1,
            call_execution=call10,
        )
        attempt = register_attempt(
            run_job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-parallel",
        ).attempt
        ts_turn0 = (t0 + timedelta(milliseconds=2500)).isoformat()
        ts_outside = (t0 + timedelta(milliseconds=9000)).isoformat()
        diag_key = (
            f"harness-diagnostics/{organization.id}/{run_job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-parallel",
                "exit_code": 1,
                "entrypoint_log": "\n".join(
                    [
                        f"{ts_turn0} INFO [agent] [w1] trial s1 healthy response",
                        f"{ts_outside} ERROR [agent] [w1] trial s1 note mentions turn 0 in free text",
                        f"{ts_turn0} ERROR [agent] [w2] trial s10 crashed badly",
                        f"{ts_turn0} ERROR [agent] [w2] execution_key=s10 fatal error",
                        f"{ts_turn0} ERROR [system] unattributed global heartbeat hiccup",
                    ]
                ),
                "process_logs": "",
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.save(update_fields=["diagnostics_object_key", "updated_at"])

        logs_s1 = build_trial_sandbox_logs(call1)
        logs_s10 = build_trial_sandbox_logs(call10)

        s1_msgs = [e["message"] for s in logs_s1["steps"] for e in s["entries"]]
        s10_msgs = [e["message"] for s in logs_s10["steps"] for e in s["entries"]]

        assert any("s1 healthy response" in m for m in s1_msgs)
        assert not any("s10" in m for m in s1_msgs)
        assert not any("unattributed global" in m for m in s1_msgs)
        # Free-text "turn 0" outside turn 0's timestamp window MUST NOT create turn_error_markers!
        assert logs_s1["turn_error_markers"] == {}

        # s10 gets its own error inside [1000ms, 5000ms] -> turn 0 marker, and zero s1 lines!
        assert any("s10 crashed badly" in m for m in s10_msgs)
        assert not any("s1 healthy" in m for m in s10_msgs)
        assert not any("unattributed global" in m for m in s10_msgs)
        assert set(logs_s10["turn_error_markers"].keys()) == {"0"}

        # Run-level trial_spans MUST include real call_execution_id and scenario title.
        run_logs = build_job_sandbox_logs(run_job, scope="run")
        assert run_logs["trial_spans"]["s10"]["call_execution_id"] == str(call10.id)
        assert run_logs["trial_spans"]["s10"]["title"] == "Scenario 10"

    def test_real_agent_host_never_emits_scope_names(
        self, organization, workspace, fake_storage
    ):
        """P1 UI #2: host.kind is always one of sandbox|platform|endpoint|builtin or None."""
        vapi_payload = _payload()
        vapi_payload["agent"] = {
            "connector": "vapi",
            "mode": "connect_only",
            "config": {"assistant_id": "asst_123"},
            "secret_refs": {},
        }
        vapi_payload["source"] = {"kind": "provider", "visibility": "public"}
        vapi_job, _ = create_hosted_job(
            organization,
            vapi_payload,
            idempotency_key=f"host-vapi-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        vapi_logs = build_job_sandbox_logs(vapi_job, scope="build")
        assert vapi_logs["host"] == {
            "kind": "platform",
            "label": "Vapi",
            "where": "asst_123",
        }
        assert vapi_logs["host"]["kind"] in VALID_HOST_KINDS

        builtin_payload = _payload()
        builtin_payload["agent"] = {
            "connector": "hosted_agent",
            "config": {
                "name": "helper",
                "instructions": "be nice",
                "model": "vertex_ai/gemini-3.8-flash",
            },
            "secret_refs": {},
        }
        builtin_payload["source"] = {"kind": "provider", "visibility": "public"}
        builtin_job, _ = create_hosted_job(
            organization,
            builtin_payload,
            idempotency_key=f"host-builtin-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        builtin_logs = build_job_sandbox_logs(builtin_job, scope="run")
        assert builtin_logs["host"]["kind"] == "builtin"
        assert builtin_logs["host"]["label"] == "Future AGI"

    def test_p1_5_compressed_cap_and_lru_diagnostics_cache(
        self, organization, workspace, fake_storage
    ):
        """P1-5: compressed body > 16 MiB refused; repeated reads with same (key, sha256) hit LRU cache."""
        big_key = "harness-diagnostics/oversized-compressed.json.gz"
        fake_storage.objects[big_key] = b"x" * (_MAX_COMPRESSED_DIAGNOSTICS_BYTES + 1)
        assert load_sandbox_diagnostics(big_key) is None

        job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"cache-job-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-cache-1",
        ).attempt
        diag_key = (
            f"harness-diagnostics/{organization.id}/{job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-cache-1",
                "exit_code": 0,
                "entrypoint_log": "2026-12-03T10:00:00Z INFO cached line",
                "process_logs": "",
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.diagnostics_sha256 = "a" * 64
        attempt.save(
            update_fields=["diagnostics_object_key", "diagnostics_sha256", "updated_at"]
        )

        before = fake_storage.get_calls
        first = build_job_sandbox_logs(job, scope="build")
        second = build_job_sandbox_logs(job, scope="build")
        assert first["available"] is True
        assert second["available"] is True
        assert fake_storage.get_calls == before + 1

    def test_p2_verify_run_404_soft_deleted_job_ee_denial_and_mcp_oauth_refusal(
        self, organization, workspace, user, auth_client, fake_storage
    ):
        """P2 security coverage: v3 verify-run 404, soft-deleted job 404, EEFeature denial,
        and restricted MCP OAuth coding_agent_reader 403 refusal."""
        run_test = RunTest.objects.create(
            name="Verify Suite", organization=organization, workspace=workspace
        )
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        scenario = Scenarios.objects.create(
            name="Verify Scenario",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
        )
        env_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"p2-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        verify_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"p2-verify-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=verify_job.id).update(
            verify_of=env_job,
            run_test=run_test,
            test_execution=execution,
        )

        # Verify-run MUST return 404 on both v3 run & trial routes.
        assert (
            auth_client.get(
                f"/simulate/v3/test-executions/{execution.id}/sandbox-logs/"
            ).status_code
            == 404
        )
        assert (
            auth_client.get(
                f"/simulate/v3/call-executions/{call.id}/sandbox-logs/"
            ).status_code
            == 404
        )

        # Soft-deleted job MUST return 404 on v3 run & trial routes.
        HostedHarnessJob.no_workspace_objects.filter(id=verify_job.id).update(
            verify_of=None,
            deleted=True,
        )
        assert (
            auth_client.get(
                f"/simulate/v3/test-executions/{execution.id}/sandbox-logs/"
            ).status_code
            == 404
        )
        assert (
            auth_client.get(
                f"/simulate/v3/call-executions/{call.id}/sandbox-logs/"
            ).status_code
            == 404
        )

        # Restricted MCP OAuth coding agent (coding_agent_reader) MUST be refused (403).
        mcp_req = SimpleNamespace(
            org_api_key=None, mcp_oauth_scopes=frozenset({"epoch"})
        )
        refused = refuse_coding_agent_logs(mcp_req)
        assert refused is not None
        assert refused.status_code == 403
        assert refused.data["status"] is False
        assert refused.data["type"] == "permission_error"
        assert refused.data["code"] == "sandbox_logs_forbidden"
        assert "Coding agents cannot read raw sandbox logs" in refused.data["message"]

        full_mcp_req = SimpleNamespace(
            org_api_key=None, mcp_oauth_scopes=frozenset({"epoch", "runs"})
        )
        assert refuse_coding_agent_logs(full_mcp_req) is None

        with patch(
            "simulate.views.sandbox_logs.coding_agent_reader",
            return_value="coding_agent_mcp",
        ):
            assert (
                auth_client.get(
                    f"/simulate/api/harness-jobs/{env_job.id}/logs/"
                ).status_code
                == 403
            )

        # EEFeature.FIX_MY_AGENT denial on Epoch logs endpoint.
        agent_def = AgentDefinition.objects.create(
            agent_name="ee-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        base_ver = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env_job,
            base_agent_version=base_ver,
            state=AgentFixRun.State.RUNNING,
            started_at=timezone.now(),
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        with patch(
            "simulate.views.agent_fix.check_ee_feature",
            side_effect=FeatureUnavailable(EEFeature.FIX_MY_AGENT),
        ) as entitled:
            ee_res = auth_client.get(f"/simulate/api/agent-fix-runs/{fix_run.id}/logs/")
            assert ee_res.status_code == status.HTTP_402_PAYMENT_REQUIRED
            assert entitled.call_args.args == (EEFeature.FIX_MY_AGENT,)

    def test_p2_honesty_null_timestamps_no_fake_cleanup_and_json_cursor_offset(
        self, organization, workspace, fake_storage
    ):
        """P2 honesty: missing timestamps stay ts='' / ts_ms=None; no fake cleanup step;
        Epoch candidates use duration_ms=None; JSON download preserves cursor offset."""
        # Missing timestamps -> ts="", ts_ms=None (never fabricated 0).
        result = finalize_steps(
            [
                {
                    "id": "raw",
                    "name": "Raw sandbox log",
                    "status": "done",
                    "entries": [{"id": "e1", "message": "plain line"}],
                }
            ]
        )
        entry = result["steps"][0]["entries"][0]
        assert entry["ts"] == ""
        assert entry["ts_ms"] is None

        # JSON download cursor offset: cursor + returned.
        huge_payload = {
            "total_entries": 200,
            "returned_entries": 100,
            "truncated": False,
            "next_cursor": None,
            "steps": [
                {
                    "id": "raw",
                    "name": "Raw sandbox log",
                    "entries": [
                        {"id": f"e{i}", "message": "x" * 200} for i in range(100)
                    ],
                }
            ],
        }
        bounded = json.loads(
            render_sandbox_log_json(huge_payload, max_bytes=20 * 1024, cursor=25)
        )
        assert bounded["truncated"] is True
        assert bounded["next_cursor"] == 25 + bounded["returned_entries"]

        # Scan with no real cleaned_at MUST NOT fabricate cleaned_at or "Clean up" step.
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "github", "repository": "acme/honest"},
            status=AgentScan.Status.FOUND,
            started_at=timezone.now() - timedelta(seconds=10),
            finished_at=timezone.now(),
            report={"status": "found", "agents": [{"name": "a"}]},
        )
        from simulate.services.sandbox_logs import build_scan_sandbox_logs

        scan_logs = build_scan_sandbox_logs(scan)
        assert scan_logs["cleaned_at"] is None
        assert "clean-up" not in [s["id"] for s in scan_logs["steps"]]
        assert scan_logs["host"] == {
            "kind": "sandbox",
            "label": "Sandbox",
            "where": "acme/honest",
        }

    def test_p1_sibling_trials_of_same_scenario_isolated(
        self, organization, workspace, fake_storage
    ):
        """R2 N2: Two trials of the SAME scenario must not share lines or turn markers,
        and _job_trial_metadata must not map ambiguous scenario_key to sibling 0."""
        from simulate.models import (
            CallTranscript,
            HostedHarnessExecution,
            HostedHarnessScenario,
        )
        from simulate.services.sandbox_logs import (
            _job_trial_metadata,
            build_trial_sandbox_logs,
        )

        now = timezone.now()
        run_test = RunTest.objects.create(
            name="Sibling Trial Run",
            organization=organization,
            workspace=workspace,
        )
        test_exec = TestExecution.objects.create(
            run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
        )
        scenario = Scenarios.objects.create(
            name="Refund Policy",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        call0 = CallExecution.objects.create(
            test_execution=test_exec,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=now,
            ended_at=now + timedelta(seconds=10),
        )
        call1 = CallExecution.objects.create(
            test_execution=test_exec,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            started_at=now,
            ended_at=now + timedelta(seconds=10),
        )
        CallTranscript.objects.create(
            call_execution=call0,
            speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
            content="Trial 0 reply",
            start_time_ms=1000,
            end_time_ms=5000,
        )
        CallTranscript.objects.create(
            call_execution=call1,
            speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
            content="Trial 1 reply",
            start_time_ms=1000,
            end_time_ms=5000,
        )

        env_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"sib-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        run_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"sib-run-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
            environment=env_job,
            run_test=run_test,
            test_execution=test_exec,
        )
        run_job.refresh_from_db()
        scen = HostedHarnessScenario.no_workspace_objects.create(
            job=env_job,
            scenario_key="refund_policy",
            scenario=scenario,
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=run_job,
            source_scenario=scen,
            trial_index=0,
            execution_key="refund_policy#0",
            call_execution=call0,
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=run_job,
            source_scenario=scen,
            trial_index=1,
            execution_key="refund_policy#1",
            call_execution=call1,
        )
        attempt = register_attempt(
            run_job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx_siblings",
        ).attempt
        HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
            state=HostedHarnessJob.State.COMPLETED,
        )
        run_job.refresh_from_db()
        attempt.sandbox_runtime = {"started_at": now.isoformat()}
        # Lines include: bare scenario_key error (ambiguous across siblings),
        # execution_key-scoped line for trial 0, and execution_key-scoped error for trial 1.
        t_inside = (now + timedelta(seconds=2)).isoformat()
        diag_key = (
            f"harness-diagnostics/{organization.id}/{run_job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx_siblings",
                "exit_code": 1,
                "entrypoint_log": "\n".join(
                    [
                        f"{t_inside} ERROR [agent] refund_policy ambiguous scenario-level error",
                        f"{t_inside} INFO [agent] refund_policy#0 healthy response",
                        f"{t_inside} ERROR [agent] refund_policy#1 sibling-1 failure",
                    ]
                ),
                "process_logs": "",
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.save(
            update_fields=["sandbox_runtime", "diagnostics_object_key", "updated_at"]
        )

        logs0 = build_trial_sandbox_logs(call0)
        logs1 = build_trial_sandbox_logs(call1)
        msgs0 = [e["message"] for s in logs0["steps"] for e in s["entries"]]
        msgs1 = [e["message"] for s in logs1["steps"] for e in s["entries"]]

        assert any("refund_policy#0 healthy" in m for m in msgs0)
        assert not any("refund_policy#1" in m for m in msgs0)
        assert not any("ambiguous scenario-level" in m for m in msgs0)
        assert logs0["turn_error_markers"] == {}

        assert any("refund_policy#1 sibling-1 failure" in m for m in msgs1)
        assert not any("refund_policy#0" in m for m in msgs1)
        assert not any("ambiguous scenario-level" in m for m in msgs1)
        assert set(logs1["turn_error_markers"].keys()) == {"0"}

        # _job_trial_metadata must map execution_keys, NOT bare ambiguous scenario_key.
        meta = _job_trial_metadata(run_job)
        assert meta["refund_policy#0"]["call_execution_id"] == str(call0.id)
        assert meta["refund_policy#1"]["call_execution_id"] == str(call1.id)
        assert "refund_policy" not in meta

    def test_r4_json_download_truncation_is_strict_prefix(self):
        """R2 R4: render_sandbox_log_json truncation must stop across subsequent steps."""
        from simulate.services.sandbox_logs import render_sandbox_log_json

        multi_step_payload = {
            "sandbox_id": "sbx_prefix",
            "scope": "run",
            "total_entries": 3,
            "returned_entries": 3,
            "truncated": False,
            "steps": [
                {
                    "id": "s1",
                    "name": "Step 1",
                    "entries": [
                        {"id": "a1", "message": "x" * 600},
                        {"id": "a2", "message": "x" * 600},
                    ],
                },
                {
                    "id": "s2",
                    "name": "Step 2",
                    "entries": [
                        {"id": "b1", "message": "tiny"},
                    ],
                },
            ],
        }
        # Payload serializes to ~1703 bytes; max_bytes=1500 forces truncation with
        # entry_budget floored at 1024 bytes so a1 fits, a2 overflows, and b1 is excluded.
        truncated_json = json.loads(
            render_sandbox_log_json(multi_step_payload, max_bytes=1500)
        )
        assert truncated_json["truncated"] is True
        assert truncated_json["returned_entries"] == 1
        assert truncated_json["next_cursor"] == 1
        assert [e["id"] for e in truncated_json["steps"][0]["entries"]] == ["a1"]
        assert truncated_json["steps"][1]["entries"] == []


# ---------------------------------------------------------------------------
# 6. PR #5700 CI & Review Regressions
# ---------------------------------------------------------------------------


class TestPR5700ReviewAndCIRegressions:
    def test_error_responses_use_common_error_envelope(
        self, organization, workspace, user, auth_client, api_client
    ):
        missing_id = uuid.uuid4()
        for url in (
            f"/simulate/api/harness-jobs/{missing_id}/logs/",
            f"/simulate/agents/scan/{missing_id}/logs/",
            f"/simulate/agent-definitions/{missing_id}/versions/{missing_id}/logs/",
        ):
            res = auth_client.get(url)
            assert res.status_code == 404
            body = res.json()
            assert body["status"] is False
            assert body["type"] == "not_found"
            assert body["code"] == "not_found"
            assert isinstance(body["message"], str) and body["message"]

        env_job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"err-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        coder_key = _make_coding_agent_key(user, workspace, env_job)
        refused = _as_key(
            api_client, coder_key, f"/simulate/api/harness-jobs/{env_job.id}/logs/"
        )
        assert refused.status_code == 403
        refused_body = refused.json()
        assert refused_body["status"] is False
        assert refused_body["type"] == "permission_error"
        assert refused_body["code"] == "coding_agent_route_refused"
        assert "coding agent" in refused_body["message"].lower()

    def test_queued_and_pending_not_started_stays_live_across_all_scopes(
        self, organization, workspace, fake_storage
    ):
        from simulate.services.sandbox_logs import (
            build_scan_sandbox_logs,
            build_version_preflight_sandbox_logs,
        )

        # 1. Queued job
        job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"live-job-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        job_logs = build_job_sandbox_logs(job, scope="build")
        assert job_logs["available"] is False
        assert job_logs["unavailable_reason"] == "not_started"
        assert job_logs["live"] is True
        assert job_logs["outcome"] == "running"

        # 2. Pending scan
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "github", "repository": "acme/queued"},
            status=AgentScan.Status.PENDING,
        )
        scan_logs = build_scan_sandbox_logs(scan)
        assert scan_logs["available"] is False
        assert scan_logs["unavailable_reason"] == "not_started"
        assert scan_logs["live"] is True
        assert scan_logs["outcome"] == "running"

        # 3. Pending version preflight
        agent = AgentDefinition.objects.create(
            agent_name="queued-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "c" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/queued"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
            preflight_report={},
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )
        version_logs = build_version_preflight_sandbox_logs(version)
        assert version_logs["available"] is False
        assert version_logs["unavailable_reason"] == "not_started"
        assert version_logs["live"] is True
        assert version_logs["outcome"] == "running"

        # 4. Queued Epoch
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=job,
            base_agent_version=version,
            state=AgentFixRun.State.QUEUED,
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        epoch_logs = build_epoch_sandbox_logs(fix_run)
        assert epoch_logs["available"] is False
        assert epoch_logs["unavailable_reason"] == "not_started"
        assert epoch_logs["live"] is True
        assert epoch_logs["outcome"] == "running"

    def test_a_retried_preflight_shows_only_the_running_attempt(
        self, organization, workspace, fake_storage
    ):
        from simulate.services.sandbox_logs import build_version_preflight_sandbox_logs

        agent = AgentDefinition.objects.create(
            agent_name="retried-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        restarted = timezone.now() - timedelta(seconds=20)
        old_start = restarted - timedelta(minutes=65)
        old_end = restarted - timedelta(minutes=62)
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "d" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/retried"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING,
            check_started_at=restarted,
            preflighted_at=old_end,
            preflight_report={
                "reading": {
                    "status": "failed",
                    "message": "Gateway timeout 504",
                    "code": "agent_reading_failed",
                    "details": {"calls": 6, "limit": 60},
                },
                "step": "reading",
                "error": "Gateway timeout 504",
                "message": "Gateway timeout 504",
                "checks": [{"id": "source", "status": "failed"}],
                "_diagnostics": {
                    "sandbox_id": "sbx-old-attempt",
                    "started_at": old_start.isoformat(),
                    "finished_at": old_end.isoformat(),
                },
            },
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )

        logs = build_version_preflight_sandbox_logs(version)

        assert logs["live"] is True
        assert logs["finished_at"] is None
        assert logs["sandbox_id"] != "sbx-old-attempt"
        texts = [
            f"{entry.get('message') or ''} {entry.get('detail') or ''}"
            for step in logs["steps"]
            for entry in step.get("entries") or []
        ]
        assert texts
        assert not [text for text in texts if "504" in text or "Model calls" in text]

    def test_a_running_attempt_keeps_its_sandbox_after_its_check_is_restamped(
        self, organization, workspace, fake_storage
    ):
        from simulate.services.sandbox_logs import build_version_preflight_sandbox_logs

        last_ended = timezone.now() - timedelta(hours=1)
        started = timezone.now() - timedelta(minutes=5)
        read_done = timezone.now() - timedelta(minutes=2)
        version = _pending_preflight_version(
            organization,
            workspace,
            "restamped-agent",
            check_started_at=timezone.now() - timedelta(seconds=30),
            preflighted_at=last_ended,
            report={
                "reading": {"status": "stored", "details": {"calls": 4, "limit": 60}},
                "step": "check",
                "_diagnostics": {
                    "sandbox_id": "sbx-running-attempt",
                    "started_at": started.isoformat(),
                    "finished_at": read_done.isoformat(),
                },
            },
        )

        logs = build_version_preflight_sandbox_logs(version)

        assert logs["live"] is True
        assert logs["sandbox_id"] == "sbx-running-attempt"
        assert datetime.fromisoformat(logs["finished_at"]) == read_done
        texts = _entry_texts(logs)
        assert any("Sandbox started" in text for text in texts)
        assert any("Model calls: 4 / 60" in text for text in texts)

    def test_a_reading_beside_an_earlier_attempts_sandbox_does_not_draw_while_live(
        self, organization, workspace, fake_storage
    ):
        from simulate.services.sandbox_logs import build_version_preflight_sandbox_logs

        last_ended = timezone.now() - timedelta(hours=1)
        version = _pending_preflight_version(
            organization,
            workspace,
            "stale-stored-agent",
            check_started_at=timezone.now() - timedelta(seconds=20),
            preflighted_at=last_ended,
            report={
                "reading": {"status": "stored", "details": {"calls": 6, "limit": 60}},
                "step": "check",
                "_diagnostics": {
                    "sandbox_id": "sbx-earlier-attempt",
                    "started_at": (last_ended - timedelta(minutes=3)).isoformat(),
                    "finished_at": last_ended.isoformat(),
                },
            },
        )

        logs = build_version_preflight_sandbox_logs(version)

        assert logs["live"] is True
        assert logs["sandbox_id"] == ""
        assert logs["finished_at"] is None
        texts = _entry_texts(logs)
        assert texts
        assert not [text for text in texts if "Model calls" in text]

    def test_malformed_log_dates_return_200_and_preserve_raw_prefix(
        self, organization, workspace, auth_client, fake_storage
    ):
        job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"bad-dt-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-bad-dt",
        ).attempt
        diag_key = (
            f"harness-diagnostics/{organization.id}/{job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-bad-dt",
                "exit_code": 0,
                "entrypoint_log": "\n".join(
                    [
                        "0000-00-00 00:00:00 kernel zero clock line",
                        "2025-02-30 10:00:00 impossible calendar date",
                        "2025-01-01T24:00:00 hour out of range",
                    ]
                ),
                "process_logs": "",
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.save(update_fields=["diagnostics_object_key", "updated_at"])
        job.state = HostedHarnessJob.State.COMPLETED
        job.terminal_at = timezone.now()
        job.save(update_fields=["state", "terminal_at", "updated_at"])

        res = auth_client.get(f"/simulate/api/harness-jobs/{job.id}/logs/")
        assert res.status_code == 200
        entries = res.json()["steps"][0]["entries"]
        assert len(entries) == 3
        for entry, expected_prefix in zip(
            entries,
            ("0000-00-00 00:00:00", "2025-02-30 10:00:00", "2025-01-01T24:00:00"),
            strict=True,
        ):
            assert entry["ts"] == ""
            assert entry["ts_ms"] is None
            assert entry["message"].startswith(expected_prefix)

    def test_epoch_stays_live_until_release_stamps_cleaned_at(
        self, organization, workspace, fake_storage
    ):
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"ep-live-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent_def = AgentDefinition.objects.create(
            agent_name="ep-live-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=version,
            state=AgentFixRun.State.READY,
            started_at=timezone.now() - timedelta(minutes=2),
            finished_at=timezone.now(),
            sandbox_ref="sbx-still-releasing",
            sandbox_attempt=1,
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        ep_meta = persist_ephemeral_diagnostics(
            scope="epoch",
            organization_id=organization.id,
            resource_id=f"{fix_run.id}/attempt-1",
            sandbox_id="sbx-still-releasing",
            entrypoint_log="2026-12-03T10:00:00Z INFO writing final report",
            exit_code=0,
        )
        fix_run.engine_notes = {"_diagnostics": ep_meta}
        fix_run.save(update_fields=["engine_notes", "updated_at"])

        # State is READY, but sandbox_ref is still held and cleaned_at is None -> stay live!
        while_releasing = build_epoch_sandbox_logs(fix_run)
        assert while_releasing["available"] is True
        assert while_releasing["live"] is True
        assert while_releasing["outcome"] == "running"

        # Once release() stamps cleaned_at and clears sandbox_ref -> live flips False!
        fix_run.engine_notes = {
            "_diagnostics": {**ep_meta, "cleaned_at": timezone.now().isoformat()}
        }
        fix_run.sandbox_ref = ""
        fix_run.save(update_fields=["engine_notes", "sandbox_ref", "updated_at"])
        after_release = build_epoch_sandbox_logs(fix_run)
        assert after_release["available"] is True
        assert after_release["live"] is False
        assert after_release["cleaned_at"] is not None

    def test_retention_expiry_returns_expired_without_fetching_s3(
        self, organization, workspace, fake_storage
    ):
        from simulate.services.sandbox_logs import (
            build_scan_sandbox_logs,
            build_version_preflight_sandbox_logs,
        )

        old_dt = timezone.now() - timedelta(days=31)

        # 1. Expired job
        job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"exp-job-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-expired",
        ).attempt
        diag_key = (
            f"harness-diagnostics/{organization.id}/{job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {"sandbox_id": "sbx-expired", "entrypoint_log": "old log"},
        )
        attempt.diagnostics_object_key = diag_key
        attempt.diagnostics_captured_at = old_dt
        attempt.save(
            update_fields=[
                "diagnostics_object_key",
                "diagnostics_captured_at",
                "updated_at",
            ]
        )
        job.state = HostedHarnessJob.State.COMPLETED
        job.terminal_at = old_dt
        job.save(update_fields=["state", "terminal_at", "updated_at"])

        before_gets = fake_storage.get_calls
        exp_job = build_job_sandbox_logs(job, scope="build")
        assert exp_job["available"] is False
        assert exp_job["unavailable_reason"] == "expired"
        assert exp_job["live"] is False
        assert exp_job["kept_days"] == 30
        assert fake_storage.get_calls == before_gets

        # 2. Expired scan
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "github", "repository": "acme/old"},
            status=AgentScan.Status.FOUND,
            started_at=old_dt - timedelta(seconds=10),
            finished_at=old_dt,
            report={
                "status": "found",
                "agents": [],
                "_diagnostics": {
                    "object_key": diag_key,
                    "captured_at": old_dt.isoformat(),
                    "sandbox_id": "sbx-exp-scan",
                },
            },
        )
        exp_scan = build_scan_sandbox_logs(scan)
        assert exp_scan["available"] is False
        assert exp_scan["unavailable_reason"] == "expired"
        assert fake_storage.get_calls == before_gets

        # 3. Expired version preflight
        agent = AgentDefinition.objects.create(
            agent_name="exp-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "e" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/old"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            preflight_report={
                "_diagnostics": {
                    "object_key": diag_key,
                    "captured_at": old_dt.isoformat(),
                    "sandbox_id": "sbx-exp-ver",
                }
            },
            preflighted_at=old_dt,
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )
        exp_ver = build_version_preflight_sandbox_logs(version)
        assert exp_ver["available"] is False
        assert exp_ver["unavailable_reason"] == "expired"
        assert fake_storage.get_calls == before_gets

        # 4. Expired Epoch
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=job,
            base_agent_version=version,
            state=AgentFixRun.State.READY,
            started_at=old_dt - timedelta(minutes=1),
            finished_at=old_dt,
            engine_notes={
                "_diagnostics": {
                    "object_key": diag_key,
                    "captured_at": old_dt.isoformat(),
                    "cleaned_at": old_dt.isoformat(),
                    "sandbox_id": "sbx-exp-ep",
                }
            },
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        exp_epoch = build_epoch_sandbox_logs(fix_run)
        assert exp_epoch["available"] is False
        assert exp_epoch["unavailable_reason"] == "expired"
        assert fake_storage.get_calls == before_gets

        # 5. Expired trial
        run_test = RunTest.objects.create(
            name="Expired Suite", organization=organization, workspace=workspace
        )
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            started_at=old_dt - timedelta(seconds=10),
            completed_at=old_dt,
        )
        scenario = Scenarios.objects.create(
            name="Expired Scenario",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=old_dt - timedelta(seconds=10),
            ended_at=old_dt,
            completed_at=old_dt,
        )
        exp_trial = build_trial_sandbox_logs(call)
        assert exp_trial["available"] is False
        assert exp_trial["unavailable_reason"] == "expired"
        assert fake_storage.get_calls == before_gets

    def test_cross_worker_epoch_token_redaction_without_cache(
        self, organization, workspace, fake_storage
    ):
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"tok-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent_def = AgentDefinition.objects.create(
            agent_name="tok-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=version,
            state=AgentFixRun.State.RUNNING,
            started_at=timezone.now(),
            heartbeat_at=timezone.now(),
            sandbox_ref="sbx-cross-worker",
            sandbox_attempt=1,
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        creds = agent_fix_sandbox.rotate_credentials(str(fix_run.id))
        assert creds is not None
        assert creds.token.startswith("fagi_ep_")

        # Simulate a different Temporal worker with empty _redaction_cache.
        assert (
            cached_attempt_redaction_values(
                agent_fix_sandbox._redaction_cache_key(fix_run.id, 1)
            )
            is None
        )
        raw_trace = f"Traceback: failed request with bare {creds.token} in stderr"
        scrubbed = redact_log_text(raw_trace)
        assert creds.token not in scrubbed
        assert "[REDACTED]" in scrubbed

    def test_look_throttles_running_captures_but_captures_on_stage_change_interval_and_exit(
        self, organization, workspace, fake_storage, monkeypatch
    ):
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"throttle-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent_def = AgentDefinition.objects.create(
            agent_name="throttle-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        now = timezone.now()
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=version,
            state=AgentFixRun.State.RUNNING,
            stage="diagnosing",
            started_at=now,
            heartbeat_at=now,
            sandbox_ref="sbx-throttle",
            sandbox_attempt=1,
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )

        cmd_state = {"exit_code": None}
        capture_calls: list[str] = []

        class _FakeProcess:
            def get_session_command(self, *_a, **_kw):
                return SimpleNamespace(exit_code=cmd_state["exit_code"])

            def get_session_command_logs(self, *_a, **_kw):
                capture_calls.append(str(cmd_state["exit_code"]))
                return SimpleNamespace(output="2026-12-03T10:00:00Z INFO tick")

        fake_sb = SimpleNamespace(id="sbx-throttle", process=_FakeProcess())

        class _FakeProvider:
            name = "e2b"

            def get(self, *_a, **_kw):
                return fake_sb

            def renew_ttl(self, *_a, **_kw):
                return None

        monkeypatch.setattr(agent_fix_sandbox, "_provider", lambda: _FakeProvider())

        # Tick 1 (no existing capture): captures immediately.
        assert agent_fix_sandbox._look(str(fix_run.id), "cmd-1") == (
            agent_fix_sandbox.Observation.RUNNING
        )
        assert len(capture_calls) == 1

        # Tick 2 (<60s later, same stage/state/attempt): throttled (no S3 capture).
        assert agent_fix_sandbox._look(str(fix_run.id), "cmd-1") == (
            agent_fix_sandbox.Observation.RUNNING
        )
        assert len(capture_calls) == 1

        # Tick 3 (stage changed within <60s): captures immediately.
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(stage="patching")
        assert agent_fix_sandbox._look(str(fix_run.id), "cmd-1") == (
            agent_fix_sandbox.Observation.RUNNING
        )
        assert len(capture_calls) == 2

        # Tick 4 (>=60s elapsed since last capture): captures immediately.
        fix_run.refresh_from_db()
        stale_ts = (timezone.now() - timedelta(seconds=65)).isoformat()
        notes = dict(fix_run.engine_notes or {})
        notes["_diagnostics"] = {**notes["_diagnostics"], "captured_at": stale_ts}
        notes["_diagnostics_attempts"]["1"] = {
            **notes["_diagnostics_attempts"]["1"],
            "captured_at": stale_ts,
        }
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            engine_notes=notes
        )
        assert agent_fix_sandbox._look(str(fix_run.id), "cmd-1") == (
            agent_fix_sandbox.Observation.RUNNING
        )
        assert len(capture_calls) == 3

        # Tick 5 (exited within <60s): ALWAYS captures immediately.
        cmd_state["exit_code"] = 1
        assert agent_fix_sandbox._look(str(fix_run.id), "cmd-1") == (
            agent_fix_sandbox.Observation.ENGINE_GONE
        )
        assert len(capture_calls) == 4

    def test_step_name_redaction_and_160_char_cap(
        self, organization, workspace, fake_storage
    ):
        long_suffix = "a" * 220
        secret_heading = f"## Deploy Bearer sk-live-1234567890abcdefghij {long_suffix}"
        job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"step-cap-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-step-cap",
        ).attempt
        diag_key = (
            f"harness-diagnostics/{organization.id}/{job.id}/{attempt.id}.json.gz"
        )
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-step-cap",
                "exit_code": 0,
                "entrypoint_log": f"{secret_heading}\n2026-12-03T10:00:00Z INFO deployed",
                "process_logs": (
                    "===== run: /work/sk-proj-1234567890abcdefghijklmnop-"
                    + ("z" * 200)
                    + ".log =====\n2026-12-03T10:00:01Z INFO ok"
                ),
            },
        )
        attempt.diagnostics_object_key = diag_key
        attempt.save(update_fields=["diagnostics_object_key", "updated_at"])
        job.state = HostedHarnessJob.State.COMPLETED
        job.terminal_at = timezone.now()
        job.save(update_fields=["state", "terminal_at", "updated_at"])

        logs = build_job_sandbox_logs(job, scope="build")
        assert logs["available"] is True
        assert len(logs["steps"]) == 2
        for step in logs["steps"]:
            assert len(step["name"]) <= 160
            assert "sk-live-1234567890abcdefghij" not in step["name"]
            assert "sk-live-1234567890abcdefghij" not in step["id"]
            assert "sk-proj-1234567890abcdefghijklmnop" not in step["name"]
            assert "sk-proj-1234567890abcdefghijklmnop" not in step["id"]
            assert "[REDACTED]" in step["name"]

    def test_epoch_logs_strip_internal_engine_footers_and_sandbox_paths(
        self, organization, workspace, fake_storage
    ):
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"ep-clean-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        agent_def = AgentDefinition.objects.create(
            agent_name="ep-clean-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=version,
            state=AgentFixRun.State.FAILED,
            failure={
                "code": "fix_engine_failed",
                "message": "the engine hit an error it could not recover from",
            },
            started_at=timezone.now() - timedelta(minutes=2),
            finished_at=timezone.now(),
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        diag_key = f"harness-diagnostics/{organization.id}/epoch/{fix_run.id}/attempt-1.json.gz"
        _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "sandbox_id": "sbx-ep-clean",
                "exit_code": 0,
                "entrypoint_log": "\n".join(
                    [
                        "✓ Bind source (0s, $0.00 spent) agent-version/abc@HEAD",
                        'Failed for infrastructure reasons: 179 of 180 scenario runs in "baseline" failed to run: the trial ended errored',
                        "  spend $1.60 of $50: platform $1.596, baseline $0.000",
                        "  receipts: 3 sealed, chain verifies, an edited copy is detected",
                        "  record: /home/svc-control/agent-fix/home/runs/fix-launch-0/improvement.json",
                        "improve.mjs exited (1) before the fix ended: 504",
                        "A platform call failed; trying again on the next turn: POST report/ answered 504",
                        "Reported the ending: failed",
                        "Error reading /home/svc-control/agent-fix/tmp/work.txt",
                    ]
                ),
                "process_logs": "",
            },
        )
        fix_run.engine_notes = {
            "_diagnostics": {
                "object_key": diag_key,
                "sandbox_id": "sbx-ep-clean",
                "attempt": 1,
                "exit_code": 0,
                "cleaned_at": timezone.now().isoformat(),
            }
        }
        fix_run.save(update_fields=["engine_notes", "updated_at"])

        logs = build_epoch_sandbox_logs(fix_run)
        assert logs["available"] is True
        messages = [
            entry["message"] for step in logs["steps"] for entry in step["entries"]
        ]
        joined = "\n".join(messages)
        assert "✓ Bind source" in joined
        assert '179 of 180 scenario runs in "baseline" failed to run' in joined
        assert "reading [sandbox]" in joined
        for leaked in (
            "improvement.json",
            "/home/svc-control/",
            "Reported the ending:",
            "spend $1.60 of $50",
            "receipts: 3 sealed",
            "improve.mjs exited",
            "A platform call failed; trying again",
        ):
            assert leaked not in joined

    def test_epoch_logs_number_relaunched_candidates_sequentially(
        self, organization, workspace, fake_storage
    ):
        env, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"epoch-seq-env-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        env.state = HostedHarnessJob.State.COMPLETED
        env.save(update_fields=["state", "updated_at"])
        agent_def = AgentDefinition.objects.create(
            agent_name="EpochSeqAgent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        base_ver = AgentVersion.objects.create(
            agent_definition=agent_def,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="base",
            organization=organization,
            workspace=workspace,
        )
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env,
            base_agent_version=base_ver,
            state=AgentFixRun.State.READY,
            started_at=timezone.now() - timedelta(minutes=2),
            finished_at=timezone.now(),
            sandbox_attempt=2,
            request=FixRequest(
                target_scenario_keys=["s1"],
                failing_sub_goals=["g1"],
                surfaces=[Surface.PROMPT],
                budget_usd=5,
                max_minutes=30,
            ).model_dump(mode="json"),
        )
        for idx, attempt in enumerate((1, 102, 104), start=2):
            ver = AgentVersion.objects.create(
                agent_definition=agent_def,
                version_number=idx,
                version_name=f"v{idx}",
                configuration_snapshot={},
                commit_message=f"cand {attempt}",
                organization=organization,
                workspace=workspace,
            )
            AgentFixCandidate.no_workspace_objects.create(
                fix_run=fix_run,
                attempt=attempt,
                agent_version=ver,
                patch_object_key=f"patches/c{attempt}.diff",
                outcome=(
                    AgentFixCandidate.Outcome.WINNER
                    if attempt == 104
                    else AgentFixCandidate.Outcome.REJECTED
                ),
            )

        payload = build_epoch_sandbox_logs(fix_run)
        cand_steps = [
            (s["id"], s["name"])
            for s in payload["steps"]
            if s["id"].startswith("try-candidate-")
        ]
        assert cand_steps == [
            ("try-candidate-1", "Try candidate 1"),
            ("try-candidate-102", "Try candidate 2"),
            ("try-candidate-104", "Try candidate 3"),
        ]


class TestHeldBuildLogs:
    def test_a_build_that_failed_while_held_names_the_check_step(
        self, organization, workspace
    ):
        job, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"held-fail-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        job.state = HostedHarnessJob.State.FAILED
        job.terminal_at = timezone.now()
        job.failure = {
            "stage": "waiting_for_agent_check",
            "code": "credentials_rejected",
            "message": "This version failed its check: Rejected by the provider:"
            " VAPI_API_KEY",
        }
        job.save(update_fields=["state", "terminal_at", "failure", "updated_at"])

        logs = build_job_sandbox_logs(job, scope="build")

        assert logs["available"] is True
        failed = [step for step in logs["steps"] if step["status"] == "failed"]
        assert [step["name"] for step in failed] == [
            "Wait for the agent version's check"
        ]
