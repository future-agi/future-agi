"""Per-reader read-time secret scrubbing and withholding tests for stored hosted-harness job data."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from minio.error import S3Error
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.tests.test_rbac_regressions import _jwt_client
from simulate.constants.live_view import LiveViewEventType
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    CallLogEntry,
    HarnessAgentVersionRuntime,
    HarnessBenchmarkImport,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationMessage,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    HostedHarnessSecret,
    HostedHarnessStageOutput,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.selectors.live_events import list_live_run_events
from simulate.services import rl_ui
from simulate.services.harness_environment import _receipts, _results
from simulate.services.harness_fit import adaptation_failure
from simulate.services.harness_provider import serialize_job
from simulate.services.hosted_harness import (
    canonical_digest,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_conversation import (
    conversation_history,
    conversation_overview,
    conversation_runs,
    serialize_conversation,
)
from simulate.services.hosted_harness_diagnostics import (
    _redaction_cache,
    load_sandbox_diagnostics,
)
from simulate.services.hosted_harness_read_scrub import (
    HELD_SECRETS_WITHHELD_MARKER,
    resolve_job_read_scrub_context,
)
from simulate.services.public_benchmarks import (
    _PUBLIC_BENCHMARK_SPECS,
    serialize_benchmark_import,
)
from simulate.services.sandbox_logs import (
    SandboxLogFilters,
    build_job_sandbox_logs,
    build_trial_sandbox_logs,
    build_version_preflight_sandbox_logs,
    clear_diagnostics_cache,
    render_sandbox_log_json,
    render_sandbox_log_text,
)
from simulate.tests.test_hosted_harness_gateway import _payload
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


class _FakeStoredObject(io.BytesIO):
    def release_conn(self):
        pass


class _FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def get_object(self, bucket_name: str, object_name: str) -> _FakeStoredObject:
        if object_name not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", object_name, "req", "host")
        return _FakeStoredObject(self.objects[object_name])


def _put_raw_diagnostics(
    storage: _FakeStorage, object_key: str, document: dict
) -> tuple[bytes, str]:
    body = gzip.compress(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        compresslevel=6,
        mtime=0,
    )
    storage.objects[object_key] = body
    return body, hashlib.sha256(body).hexdigest()


@pytest.fixture
def fake_storage(monkeypatch):
    clear_diagnostics_cache()
    _redaction_cache.clear()
    storage = _FakeStorage()
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: storage,
    )
    yield storage
    clear_diagnostics_cache()
    _redaction_cache.clear()


def _random_sentinel(label: str) -> str:
    """High-entropy arbitrary value with no recognizable secret prefix."""
    return f"opaque-{label}-{uuid.uuid4().hex}"


def _make_other_org_client():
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
    return _jwt_client(other_user, other_org, other_ws)


def _make_second_workspace_client(organization: Organization, owner: User):
    second_ws = Workspace.no_workspace_objects.create(
        name=f"Second WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=owner,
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
    return _jwt_client(ws2_user, organization, second_ws)


def _seed_legacy_job_records(
    *,
    organization: Organization,
    workspace: Workspace,
    user: User,
    storage: _FakeStorage,
    sentinel: str,
    benign: str,
    pattern_secret: str,
    create_secret_row: bool = True,
):
    """Seed legacy stored records across every hosted-harness reader surface directly."""
    secret_key = f"legacy-secret-{uuid.uuid4().hex[:10]}"
    if create_secret_row:
        HostedHarnessSecret.no_workspace_objects.create(
            organization=organization,
            name=secret_key,
            version="1",
            encrypted_value=sentinel,
        )

    payload = _payload()
    payload["agent"]["secret_refs"] = {
        "CUSTOM_AGENT_TOKEN": {
            "manager": "platform-vault",
            "key": secret_key,
            "version": "1",
            "purpose": "target_provider",
        }
    }
    payload["metadata"]["adjustments"] = [
        {
            "id": "adj-1",
            "reason": f"adjustment saw {sentinel} and {benign}",
        }
    ]
    payload["metadata"]["draft_basis"] = {"token": "a" * 32}
    payload["metadata"]["draft_saves"] = {
        "k1": {"pieces": ["suite"], "at": "2026-12-20T10:00:00Z"}
    }

    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"legacy-read-scrub-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="sbx-legacy-read-1",
    ).attempt
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.FAILED
    job.failure = {
        "code": "agent_error",
        "stage": "running",
        "message": f"failure saw {sentinel} and {pattern_secret} and {benign}",
    }
    job.save(update_fields=["state", "failure", "updated_at"])

    diag_key = (
        f"orgs/{organization.id}/jobs/{job.id}/attempts/{attempt.id}/diag.json.gz"
    )
    raw_doc = {
        "schema_version": "futureagi.sandbox-diagnostics.v1",
        "scope": "run",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sandbox_id": "sbx-legacy-read-1",
        "captured_at": timezone.now().isoformat(),
        "final": True,
        "command_status": "finished",
        "exit_code": 1,
        "entrypoint_log": (
            f"## Run simulation\n"
            f"2026-12-20T10:00:00Z INFO [system] {benign}\n"
            f"2026-12-20T10:00:01Z ERROR [agent] leaked={sentinel} key={pattern_secret}\n"
        ),
        "process_logs": (
            f"===== run: /work/agent.log =====\n"
            f"2026-12-20T10:00:02Z INFO [agent] trial=scen-1 {benign} token={sentinel}\n"
        ),
        "authored_files": f"SECRET={sentinel}\nSAFE={benign}\n",
        "collection_errors": [f"collect failed with {sentinel}"],
    }
    diag_bytes, diag_sha = _put_raw_diagnostics(storage, diag_key, raw_doc)
    attempt.diagnostics_object_key = diag_key
    attempt.diagnostics_sha256 = diag_sha
    attempt.diagnostics_size = len(diag_bytes)
    attempt.diagnostics_final = True
    attempt.diagnostics_captured_at = timezone.now()
    attempt.diagnostics_error = f"diag upload warning {sentinel} {benign}"
    attempt.save(
        update_fields=[
            "diagnostics_object_key",
            "diagnostics_sha256",
            "diagnostics_size",
            "diagnostics_final",
            "diagnostics_captured_at",
            "diagnostics_error",
            "updated_at",
        ]
    )

    run_test = RunTest.objects.create(
        name="Legacy Read Scrub Run",
        organization=organization,
        workspace=workspace,
    )
    call_start = timezone.now() - timedelta(seconds=10)
    call_end = timezone.now()
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.FAILED,
        started_at=call_start,
        completed_at=call_end,
    )
    job.run_test = run_test
    job.test_execution = test_execution
    job.save(update_fields=["run_test", "test_execution", "updated_at"])

    scenario_obj = Scenarios.objects.create(
        name="Legacy Scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    call_exec = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario_obj,
        status=CallExecution.CallStatus.FAILED,
        started_at=call_start,
        ended_at=call_end,
        completed_at=call_end,
        error_message=f"call failed with {sentinel} and {benign}",
    )
    scenario_reg = HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="scen-1",
        name="Legacy Scenario",
        scenario=scenario_obj,
        call_execution=call_exec,
    )
    hh_exec = HostedHarnessExecution.no_workspace_objects.create(
        job=job,
        execution_key="exec-1",
        trial_index=1,
        source_scenario=scenario_reg,
        call_execution=call_exec,
    )
    CallLogEntry.no_workspace_objects.create(
        call_execution=call_exec,
        provider=CallLogEntry.Provider.VAPI,
        source=CallLogEntry.LogSource.AGENT,
        level=50,
        severity_text="ERROR",
        category="tool",
        body=f"call log line {benign} raw={sentinel} pat={pattern_secret}",
        attributes={},
        payload={},
        logged_at=call_end,
    )

    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-log-{uuid.uuid4().hex[:10]}",
        attempt=attempt,
        sequence=1,
        stage="running",
        event_type="log",
        payload={
            "level": "error",
            "source": "agent",
            "scenario_key": "scen-1",
            "execution_key": "exec-1",
            "message": f"event log {benign} leaked={sentinel} pat={pattern_secret}",
            "detail": f"detail={sentinel}",
        },
        digest=canonical_digest({"seq": 1}),
        emitted_at=timezone.now(),
        accepted=True,
    )
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-live-{uuid.uuid4().hex[:10]}",
        attempt=attempt,
        sequence=2,
        live_seq=1,
        stage="running",
        event_type=str(LiveViewEventType.SCENARIO_TURN),
        payload={
            "scenario_key": "scen-1",
            "role": "assistant",
            "text": f"live turn {benign} secret={sentinel} pat={pattern_secret}",
        },
        digest=canonical_digest({"seq": 2}),
        emitted_at=timezone.now(),
        accepted=True,
    )

    HostedHarnessStageOutput.no_workspace_objects.create(
        job=job,
        title=f"Build output {benign} {sentinel}",
        summary=f"Summary {benign} {sentinel}",
        kind="environment",
        data={
            "status": "ready",
            "notes": f"stage note {benign} {sentinel} {pattern_secret}",
        },
    )

    HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scenario=scenario_reg,
        execution=hh_exec,
        attempt_number=attempt.attempt_number,
        digest=canonical_digest({"receipt": 1}),
        status="failed",
        body={
            "scenario_key": "scen-1",
            "status": "failed",
            "summary": f"receipt {benign} {sentinel} {pattern_secret}",
        },
    )

    conv, _ = HostedHarnessConversation.no_workspace_objects.update_or_create(
        job=job,
        defaults={
            "organization": organization,
            "workspace": workspace,
            "state": HostedHarnessConversation.State.WARM_IDLE,
            "current_stage": "build",
            "next_message_sequence": 2,
            "next_event_sequence": 2,
        },
    )
    HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conv,
        sequence=1,
        role=HostedHarnessConversationMessage.Role.ASSISTANT,
        kind=HostedHarnessConversationMessage.Kind.MESSAGE,
        state=HostedHarnessConversationMessage.State.COMPLETED,
        stage="build",
        content=f"builder reply {benign} {sentinel} {pattern_secret}",
        payload={"note": f"msg payload {benign} {sentinel}"},
    )
    HostedHarnessConversationEvent.no_workspace_objects.create(
        event_id=f"cev-{uuid.uuid4().hex[:10]}",
        conversation=conv,
        sequence=1,
        kind="assistant_note",
        stage="build",
        payload={"detail": f"conv event {benign} {sentinel} {pattern_secret}"},
        digest=canonical_digest({"cev": 1}),
        emitted_at=timezone.now(),
    )

    # Simulate a fresh worker process where the in-memory attempt cache is cold.
    _redaction_cache.clear()
    clear_diagnostics_cache()

    return SimpleNamespace(
        job=job,
        attempt=attempt,
        diag_key=diag_key,
        secret_key=secret_key,
        test_execution=test_execution,
        call_exec=call_exec,
        hh_exec=hh_exec,
        conversation=conv,
    )


def _trial_url(seeded) -> str:
    return (
        f"/simulate/v3/test-executions/{seeded.test_execution.id}"
        f"/live/trials/{seeded.call_exec.id}/"
    )


def _seed_live_turn(seeded, *, sentinel: str, benign: str, pattern_secret: str) -> None:
    """A trial still without a receipt, with one stored turn and its tool call."""
    HostedHarnessReceipt.no_workspace_objects.filter(job=seeded.job).delete()
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-turn-{uuid.uuid4().hex[:10]}",
        attempt=seeded.attempt,
        sequence=3,
        live_seq=2,
        stage="running",
        event_type=str(LiveViewEventType.SCENARIO_TURN),
        payload={
            "scenario_key": "exec-1",
            "turn": 1,
            "role": "assistant",
            "participant": "Agent",
            # The value lies across the length at which a turn's text is cut.
            "text": f"{benign} {pattern_secret} ".ljust(3990, ".") + sentinel,
            "tool_calls": [
                {
                    "id": "tool-1",
                    "name": "lookup",
                    "arguments": {"query": f"{benign} {sentinel}"},
                    "result": f"{benign} {sentinel} {pattern_secret}",
                }
            ],
        },
        digest=canonical_digest({"seq": 3}),
        emitted_at=timezone.now(),
        accepted=True,
    )


def _seed_graded_receipt(
    seeded, *, sentinel: str, benign: str, pattern_secret: str
) -> None:
    text = f"{benign} {sentinel} {pattern_secret}"
    receipt = HostedHarnessReceipt.no_workspace_objects.get(job=seeded.job)
    receipt.body = {
        **receipt.body,
        "scenario_key": "exec-1",
        "sub_goals": [
            {"name": "greets", "held": False, "judged": True, "reason": text}
        ],
        "evaluations": [
            {"name": "politeness", "score": 0.5, "passed": False, "reason": text}
        ],
    }
    receipt.save(update_fields=["body", "updated_at"])


class TestHostedHarnessReadTimeScrub:
    def test_load_sandbox_diagnostics_scrubs_patterns_held_values_and_withholds(
        self, fake_storage
    ):
        sentinel = _random_sentinel("diag")
        benign = "benign-diag-control-value"
        pattern_secret = "-".join(["sk", "proj", "1234567890abcdefghijklmnop"])
        object_key = f"orgs/1/diag-{uuid.uuid4().hex}.json.gz"
        raw_doc = {
            "schema_version": "futureagi.sandbox-diagnostics.v1",
            "sandbox_id": "sbx-direct-1",
            "exit_code": 2,
            "entrypoint_log": f"{benign}\ntoken={sentinel}\napi={pattern_secret}\n",
            "process_logs": f"proc {benign} {sentinel}",
            "authored_files": f"cfg={sentinel}",
            "collection_errors": [f"err {sentinel}"],
        }
        _put_raw_diagnostics(fake_storage, object_key, raw_doc)

        # Pattern scrubbing runs even when no held values are passed.
        pattern_only = load_sandbox_diagnostics(object_key)
        assert pattern_only is not None
        assert pattern_secret not in json.dumps(pattern_only)
        assert benign in pattern_only["entrypoint_log"]

        # Held-value scrubbing masks arbitrary sentinel while preserving benign control text.
        scrubbed = load_sandbox_diagnostics(object_key, secret_values=(sentinel,))
        assert scrubbed is not None
        serialized = json.dumps(scrubbed)
        assert sentinel not in serialized
        assert pattern_secret not in serialized
        assert benign in scrubbed["entrypoint_log"]
        assert scrubbed["exit_code"] == 2
        assert scrubbed["sandbox_id"] == "sbx-direct-1"

        # Withholding mode preserves safe metadata and withholds free-form payloads.
        withheld = load_sandbox_diagnostics(object_key, withhold_unscrubbable=True)
        assert withheld is not None
        assert sentinel not in json.dumps(withheld)
        assert withheld["exit_code"] == 2
        assert withheld["sandbox_id"] == "sbx-direct-1"
        assert withheld["entrypoint_log"] == HELD_SECRETS_WITHHELD_MARKER
        assert withheld["process_logs"] == HELD_SECRETS_WITHHELD_MARKER
        assert withheld["authored_files"] == HELD_SECRETS_WITHHELD_MARKER
        assert withheld["scrub_withheld"] is True

        # Underlying stored object was never mutated.
        stored_again = json.loads(
            gzip.decompress(fake_storage.objects[object_key]).decode("utf-8")
        )
        assert sentinel in stored_again["entrypoint_log"]

    @override_settings(SIMULATE_LIVE_VIEW_ENABLED=True)
    def test_every_reader_scrubs_resolvable_held_secret_without_mutating_storage(
        self, auth_client, user, organization, workspace, fake_storage
    ):
        sentinel = _random_sentinel("resolvable")
        benign = "benign-control-readable-marker"
        pattern_secret = "-".join(["sk", "proj", "9999888877776666555544443333"])
        seeded = _seed_legacy_job_records(
            organization=organization,
            workspace=workspace,
            user=user,
            storage=fake_storage,
            sentinel=sentinel,
            benign=benign,
            pattern_secret=pattern_secret,
            create_secret_row=True,
        )

        # 1. Job serializer (both customer and staff audiences).
        for audience in ("customer", "staff"):
            dto = serialize_job(seeded.job, audience=audience)
            dumped = json.dumps(dto)
            assert sentinel not in dumped
            assert pattern_secret not in dumped
            assert benign in dumped
            assert dto["job"]["metadata"]["draft_basis"]["token"] == "a" * 32

        # 2. Job retrieve & conversation history HTTP endpoints.
        job_res = auth_client.get(f"/simulate/api/harness-jobs/{seeded.job.id}/")
        assert job_res.status_code == status.HTTP_200_OK
        job_body = json.dumps(job_res.json())
        assert sentinel not in job_body
        assert pattern_secret not in job_body
        assert benign in job_body

        conv_dto = serialize_conversation(seeded.conversation, audience="staff")
        assert sentinel not in json.dumps(conv_dto)
        assert benign in json.dumps(conv_dto)

        for hist_kind in ("messages", "events"):
            hist_dto = conversation_history(
                seeded.conversation, kind=hist_kind, audience="staff"
            )
            hist_text = json.dumps(hist_dto)
            assert sentinel not in hist_text
            assert pattern_secret not in hist_text
            assert benign in hist_text

            hist_res = auth_client.get(
                f"/simulate/api/harness-jobs/{seeded.job.id}/conversation/history/",
                {"kind": hist_kind, "before": 1000},
            )
            assert hist_res.status_code == status.HTTP_200_OK
            assert sentinel not in json.dumps(hist_res.json())
            assert benign in json.dumps(hist_res.json())

        # 3. Job sandbox logs (service + HTTP JSON + text/json downloads, staff + customer).
        for audience in ("customer", "staff"):
            logs = build_job_sandbox_logs(seeded.job, audience=audience)
            assert logs["available"] is True
            logs_dump = json.dumps(logs)
            assert sentinel not in logs_dump
            assert pattern_secret not in logs_dump
            assert benign in logs_dump
            assert sentinel not in render_sandbox_log_text(logs)
            assert sentinel not in render_sandbox_log_json(logs)

        for query in ({}, {"download": "text"}, {"download": "json"}):
            res = auth_client.get(
                f"/simulate/api/harness-jobs/{seeded.job.id}/logs/", query
            )
            assert res.status_code == status.HTTP_200_OK
            body = res.content.decode("utf-8", errors="replace")
            assert sentinel not in body
            assert pattern_secret not in body
            assert benign in body

        run_logs_res = auth_client.get(
            f"/simulate/v3/test-executions/{seeded.test_execution.id}/sandbox-logs/"
        )
        assert run_logs_res.status_code == status.HTTP_200_OK
        assert sentinel not in json.dumps(run_logs_res.json())
        assert benign in json.dumps(run_logs_res.json())

        # 4. Trial sandbox logs (service + HTTP).
        trial_logs = build_trial_sandbox_logs(seeded.call_exec)
        assert trial_logs["available"] is True
        trial_dump = json.dumps(trial_logs)
        assert sentinel not in trial_dump
        assert pattern_secret not in trial_dump
        assert benign in trial_dump

        call_logs_res = auth_client.get(
            f"/simulate/v3/call-executions/{seeded.call_exec.id}/sandbox-logs/"
        )
        assert call_logs_res.status_code == status.HTTP_200_OK
        assert sentinel not in json.dumps(call_logs_res.json())
        assert benign in json.dumps(call_logs_res.json())

        # 5. Live run events selector + HTTP view.
        live_page = list_live_run_events(seeded.test_execution)
        live_dump = json.dumps(live_page)
        assert sentinel not in live_dump
        assert pattern_secret not in live_dump
        assert benign in live_dump

        live_res = auth_client.get(
            f"/simulate/v3/test-executions/{seeded.test_execution.id}/live/events/"
        )
        assert live_res.status_code == status.HTTP_200_OK
        assert sentinel not in json.dumps(live_res.json())
        assert benign in json.dumps(live_res.json())

        # 6. RL UI attempt log reader.
        rl_lines, _ = rl_ui._hosted_attempt_log_lines(seeded.hh_exec)
        rl_dump = json.dumps(rl_lines)
        assert sentinel not in rl_dump
        assert pattern_secret not in rl_dump
        assert benign in rl_dump

        # Verify read-time scrubbing never rewrote stored DB rows or S3 blobs.
        seeded.job.refresh_from_db()
        assert sentinel in (seeded.job.failure or {}).get("message", "")
        stored_blob = json.loads(
            gzip.decompress(fake_storage.objects[seeded.diag_key]).decode("utf-8")
        )
        assert sentinel in stored_blob["entrypoint_log"]

    @override_settings(SIMULATE_LIVE_VIEW_ENABLED=True)
    def test_every_reader_withholds_payloads_when_declared_secret_is_unavailable(
        self, auth_client, user, organization, workspace, fake_storage
    ):
        sentinel = _random_sentinel("unavailable")
        benign = "benign-text-withheld-when-unverifiable"
        pattern_secret = "-".join(["sk", "proj", "1111222233334444555566667777"])
        seeded = _seed_legacy_job_records(
            organization=organization,
            workspace=workspace,
            user=user,
            storage=fake_storage,
            sentinel=sentinel,
            benign=benign,
            pattern_secret=pattern_secret,
            create_secret_row=True,
        )

        # Warm the diagnostics cache once while the secret is still present, then delete
        # the secret row to prove warm caches still fail closed on subsequent reads.
        warmed = build_job_sandbox_logs(seeded.job, audience="staff")
        assert sentinel not in json.dumps(warmed)

        HostedHarnessSecret.no_workspace_objects.filter(
            organization=organization, name=seeded.secret_key
        ).delete()
        _redaction_cache.clear()

        ctx = resolve_job_read_scrub_context(seeded.job, attempt_id=seeded.attempt.id)
        assert ctx.held_values_unavailable is True

        # 1. Job serializer (customer & staff).
        for audience in ("customer", "staff"):
            dto = serialize_job(seeded.job, audience=audience)
            dumped = json.dumps(dto)
            assert sentinel not in dumped
            assert pattern_secret not in dumped
            assert HELD_SECRETS_WITHHELD_MARKER in dumped
            assert dto["job"]["job_id"] == str(seeded.job.id)
            assert dto["status"]["state"] == HostedHarnessJob.State.FAILED
            assert dto["job"]["metadata"]["draft_basis"]["token"] == "a" * 32
            assert dto["job"]["metadata"]["draft_saves"]["k1"]["pieces"] == ["suite"]
            assert (
                dto["job"]["metadata"]["adjustments"][0]["reason"]
                == HELD_SECRETS_WITHHELD_MARKER
            )

        # 2. Conversation & history.
        conv_dto = serialize_conversation(seeded.conversation, audience="staff")
        assert sentinel not in json.dumps(conv_dto)
        assert HELD_SECRETS_WITHHELD_MARKER in json.dumps(conv_dto)
        assert conv_dto["conversation_id"] == str(seeded.conversation.id)

        for hist_kind in ("messages", "events"):
            hist_dto = conversation_history(
                seeded.conversation, kind=hist_kind, audience="staff"
            )
            assert sentinel not in json.dumps(hist_dto)
            assert HELD_SECRETS_WITHHELD_MARKER in json.dumps(hist_dto)

        # 3. Job sandbox logs — including `?q=<sentinel>` search oracle resistance.
        for audience in ("customer", "staff"):
            logs = build_job_sandbox_logs(seeded.job, audience=audience)
            dumped = json.dumps(logs)
            assert sentinel not in dumped
            assert pattern_secret not in dumped
            assert HELD_SECRETS_WITHHELD_MARKER in dumped
            assert logs["exit_code"] == 1

            oracle_probe = build_job_sandbox_logs(
                seeded.job,
                filters=SandboxLogFilters(q=sentinel),
                audience=audience,
            )
            assert oracle_probe["total_entries"] == 0
            assert oracle_probe["returned_entries"] == 0
            assert sentinel not in json.dumps(oracle_probe)

        for query in ({}, {"download": "text"}, {"download": "json"}):
            res = auth_client.get(
                f"/simulate/api/harness-jobs/{seeded.job.id}/logs/", query
            )
            assert res.status_code == status.HTTP_200_OK
            body = res.content.decode("utf-8", errors="replace")
            assert sentinel not in body
            assert HELD_SECRETS_WITHHELD_MARKER in body

        # 4. Trial sandbox logs.
        trial_logs = build_trial_sandbox_logs(seeded.call_exec)
        trial_dump = json.dumps(trial_logs)
        assert sentinel not in trial_dump
        assert pattern_secret not in trial_dump
        assert HELD_SECRETS_WITHHELD_MARKER in trial_dump

        # 5. Live run events.
        live_page = list_live_run_events(seeded.test_execution)
        live_dump = json.dumps(live_page)
        assert sentinel not in live_dump
        assert pattern_secret not in live_dump
        assert HELD_SECRETS_WITHHELD_MARKER in live_dump
        assert live_page["events"][0]["scenario_key"] == "scen-1"

        # 6. RL UI hosted attempt log lines.
        rl_lines, _ = rl_ui._hosted_attempt_log_lines(seeded.hh_exec)
        rl_dump = json.dumps(rl_lines)
        assert sentinel not in rl_dump
        assert HELD_SECRETS_WITHHELD_MARKER in rl_dump

    @override_settings(SIMULATE_LIVE_VIEW_ENABLED=True)
    def test_unauthorized_readers_are_denied_and_never_receive_sentinel(
        self, user, organization, workspace, fake_storage
    ):
        sentinel = _random_sentinel("authz")
        benign = "benign-authz-control"
        pattern_secret = "-".join(["sk", "proj", "aaaa1111bbbb2222cccc3333dddd"])
        seeded = _seed_legacy_job_records(
            organization=organization,
            workspace=workspace,
            user=user,
            storage=fake_storage,
            sentinel=sentinel,
            benign=benign,
            pattern_secret=pattern_secret,
            create_secret_row=True,
        )

        anon_client = APIClient()
        other_org_client = _make_other_org_client()
        other_ws_client = _make_second_workspace_client(organization, user)
        coder_key = OrgApiKey.no_workspace_objects.create(
            name="coding-agent-read-scrub-test",
            organization=organization,
            workspace=workspace,
            type="coding_agent",
            minted_by=user,
            simulation_environment_id=seeded.job.id,
        )

        protected_urls = [
            f"/simulate/api/harness-jobs/{seeded.job.id}/",
            f"/simulate/api/harness-jobs/{seeded.job.id}/logs/",
            f"/simulate/api/harness-jobs/{seeded.job.id}/logs/?download=text",
            f"/simulate/api/harness-jobs/{seeded.job.id}/conversation/history/?kind=messages&before=1000",
            f"/simulate/v3/test-executions/{seeded.test_execution.id}/sandbox-logs/",
            f"/simulate/v3/call-executions/{seeded.call_exec.id}/sandbox-logs/",
            f"/simulate/v3/test-executions/{seeded.test_execution.id}/live/events/",
            _trial_url(seeded),
        ]

        for url in protected_urls:
            anon_res = anon_client.get(url)
            assert anon_res.status_code in {
                status.HTTP_401_UNAUTHORIZED,
                status.HTTP_403_FORBIDDEN,
            }
            assert sentinel not in anon_res.content.decode("utf-8", errors="replace")

            for foreign_client in (other_org_client, other_ws_client):
                res = foreign_client.get(url)
                assert res.status_code in {
                    status.HTTP_403_FORBIDDEN,
                    status.HTTP_404_NOT_FOUND,
                }
                assert sentinel not in res.content.decode("utf-8", errors="replace")

        for log_url in (
            f"/simulate/api/harness-jobs/{seeded.job.id}/logs/",
            f"/simulate/v3/test-executions/{seeded.test_execution.id}/sandbox-logs/",
            f"/simulate/v3/call-executions/{seeded.call_exec.id}/sandbox-logs/",
        ):
            coder_res = anon_client.get(
                log_url,
                HTTP_X_API_KEY=coder_key.api_key,
                HTTP_X_SECRET_KEY=coder_key.secret_key,
            )
            assert coder_res.status_code == status.HTTP_403_FORBIDDEN
            assert sentinel not in coder_res.content.decode("utf-8", errors="replace")

    def test_version_preflight_sandbox_logs_withholds_when_credential_blob_missing(
        self, organization, workspace, fake_storage
    ):
        sentinel = _random_sentinel("preflight")
        agent = AgentDefinition.objects.create(
            agent_name="Preflight Scrub Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Preflight scrub test agent",
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            description="Preflight scrub test version",
            configuration_snapshot={},
            commit_message="test",
            organization=organization,
            workspace=workspace,
        )
        diag_key = f"orgs/{organization.id}/preflight-{uuid.uuid4().hex}.json.gz"
        _, diag_sha = _put_raw_diagnostics(
            fake_storage,
            diag_key,
            {
                "schema_version": "futureagi.sandbox-diagnostics.v1",
                "sandbox_id": "sbx-preflight-1",
                "exit_code": 0,
                "entrypoint_log": f"2026-12-20T10:00:00Z INFO leaked={sentinel}\n",
            },
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/preflight-scrub"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            credential_names=["CUSTOM_SECRET"],
            credential_set_hash="sha256:" + "a" * 64,
            credential_blob=None,
            preflight_report={
                "_diagnostics": {
                    "object_key": diag_key,
                    "sha256": diag_sha,
                    "sandbox_id": "sbx-preflight-1",
                    "exit_code": 0,
                }
            },
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )

        logs = build_version_preflight_sandbox_logs(version)
        dumped = json.dumps(logs)
        assert logs["available"] is True
        assert sentinel not in dumped
        assert HELD_SECRETS_WITHHELD_MARKER in dumped

    def test_prelaunch_job_without_attempts_does_not_withhold_stage_outputs(
        self, organization, workspace
    ):
        payload = _payload()
        payload["agent"]["secret_refs"] = {
            "UNSEEDED_KEY": {
                "manager": "platform-vault",
                "key": f"unseeded-{uuid.uuid4().hex[:8]}",
                "version": "1",
                "purpose": "target_provider",
            }
        }
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"prelaunch-{uuid.uuid4().hex}",
            workspace=workspace,
        )
        HostedHarnessStageOutput.no_workspace_objects.create(
            job=job,
            title="Contract",
            summary="ride-voice agent",
            kind="contract",
            data={"agent": "ride-voice"},
        )
        dto = serialize_job(job)
        assert dto["stage_outputs"][0]["data"]["agent"] == "ride-voice"

    def test_legacy_backfilled_runtime_resolves_stored_secrets_without_withholding(
        self, organization, workspace
    ):
        sentinel = _random_sentinel("legacy-a1")
        benign = "benign-legacy-a1-marker"
        secret_key = f"legacy-a1-secret-{uuid.uuid4().hex[:10]}"
        HostedHarnessSecret.no_workspace_objects.create(
            organization=organization,
            name=secret_key,
            version="1",
            encrypted_value=sentinel,
        )
        agent = AgentDefinition.objects.create(
            agent_name="Legacy Backfill Scrub Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Legacy backfill scrub test agent",
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            description="Legacy backfill scrub test version",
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
            source={"repository": "acme/legacy-a1"},
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.LEGACY,
            credential_names=["CUSTOM_AGENT_TOKEN"],
            credential_set_hash=None,
            credential_blob=None,
            trigger=HarnessAgentVersionRuntime.Trigger.BACKFILL,
        )
        payload = _payload()
        payload["agent"]["secret_refs"] = {
            "CUSTOM_AGENT_TOKEN": {
                "manager": "platform-vault",
                "key": secret_key,
                "version": "1",
                "purpose": "target_provider",
            }
        }
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"legacy-a1-job-{uuid.uuid4().hex}",
            workspace=workspace,
        )
        job.agent_version = version
        job.state = HostedHarnessJob.State.FAILED
        job.failure = {
            "code": "agent_error",
            "stage": "running",
            "message": f"failed with {sentinel} and {benign}",
        }
        job.save(update_fields=["agent_version", "state", "failure", "updated_at"])
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref="sbx-legacy-a1-1",
        ).attempt
        _redaction_cache.clear()

        ctx = resolve_job_read_scrub_context(
            job, attempt_id=attempt.id, has_attempt=True
        )
        assert ctx.held_values_unavailable is False
        assert sentinel in ctx.secret_values

        dto = serialize_job(job, audience="staff")
        dumped = json.dumps(dto)
        assert sentinel not in dumped
        assert benign in dumped
        assert HELD_SECRETS_WITHHELD_MARKER not in dumped

    def test_resolve_context_uses_zero_queries_without_secret_refs_or_version(
        self, organization, workspace
    ):
        payload = _payload()
        payload["agent"]["secret_refs"] = {}
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"zero-query-{uuid.uuid4().hex}",
            workspace=workspace,
        )
        with CaptureQueriesContext(connection) as queries:
            ctx = resolve_job_read_scrub_context(job, has_attempt=True)
        assert len(queries) == 0
        assert ctx.held_values_unavailable is False
        assert ctx.secret_values == ()

    def test_rl_ui_session_log_reader_redacts_secret_patterns(self, monkeypatch):
        pattern_secret = "-".join(["sk", "proj", "zzzz9999yyyy8888xxxx7777wwww"])
        payload = (
            json.dumps(
                {"at": "12:00:00", "level": "error", "text": f"key={pattern_secret}"}
            )
            + "\n"
            + "Authorization: Bearer super-secret-token-12345\n"
            + "plain readable log line\n"
        ).encode("utf-8")

        fake_client = MagicMock()
        monkeypatch.setattr(
            "tfc.utils.storage_client.get_storage_client", lambda: fake_client
        )
        monkeypatch.setattr(
            "tfc.utils.private_storage.get_private_object",
            lambda _key, client=None: _FakeStoredObject(payload),
        )

        lines = rl_ui._read_session_log_lines("sessions/test/log.jsonl")
        rendered = json.dumps(lines)
        assert pattern_secret not in rendered
        assert "super-secret-token-12345" not in rendered
        assert "plain readable log line" in rendered

    @pytest.mark.parametrize("available", [True, False])
    @pytest.mark.parametrize("graded", [False, True])
    @override_settings(SIMULATE_LIVE_VIEW_ENABLED=True)
    def test_live_trial_reader_scrubs_or_withholds_stored_text(
        self,
        auth_client,
        user,
        organization,
        workspace,
        fake_storage,
        graded,
        available,
    ):
        sentinel = _random_sentinel("trial")
        benign = "benign-trial-control"
        pattern_secret = "-".join(["sk", "proj", "5555666677778888999900001111"])
        seeded = _seed_legacy_job_records(
            organization=organization,
            workspace=workspace,
            user=user,
            storage=fake_storage,
            sentinel=sentinel,
            benign=benign,
            pattern_secret=pattern_secret,
            create_secret_row=available,
        )
        seed = _seed_graded_receipt if graded else _seed_live_turn
        seed(seeded, sentinel=sentinel, benign=benign, pattern_secret=pattern_secret)

        response = auth_client.get(_trial_url(seeded))

        assert response.status_code == status.HTTP_200_OK
        evidence = response.json()
        assert evidence["final"] is graded
        if graded:
            (subgoal,) = evidence["subgoals"]
            (evaluation,) = evidence["evals"]
            assert (subgoal["name"], subgoal["result"]) == ("greets", "failed")
            assert (evaluation["name"], evaluation["score"]) == ("politeness", 0.5)
            texts = [subgoal["reason"], evaluation["reason"]]
        else:
            (turn,) = evidence["turns"]
            assert (turn["turn"], turn["role"]) == (1, "agent")
            (tool,) = turn["tool_calls"]
            texts = [turn["text"], tool["args_preview"], tool["result_preview"]]
        body = json.dumps(evidence)
        assert sentinel[:9] not in body
        assert pattern_secret not in body
        for text in texts:
            assert (benign if available else HELD_SECRETS_WITHHELD_MARKER) in text
            assert available or benign not in text

    @pytest.mark.parametrize("available", [True, False])
    @pytest.mark.parametrize(
        ("recorded", "state"),
        [
            (False, HostedHarnessJob.State.FAILED),
            (True, HostedHarnessJob.State.FAILED),
            (True, HostedHarnessJob.State.COMPLETED),
            (True, HostedHarnessJob.State.RUNNING),
        ],
    )
    def test_benchmark_import_reader_scrubs_or_withholds_the_failure_message(
        self, user, organization, workspace, fake_storage, recorded, state, available
    ):
        sentinel = _random_sentinel("import")
        benign = "benign-import-control"
        pattern_secret = "-".join(["sk", "proj", "2222333344445555666677778888"])
        seeded = _seed_legacy_job_records(
            organization=organization,
            workspace=workspace,
            user=user,
            storage=fake_storage,
            sentinel=sentinel,
            benign=benign,
            pattern_secret=pattern_secret,
            create_secret_row=available,
        )
        seeded.job.state = state
        seeded.job.save(update_fields=["state"])
        benchmark_import = HarnessBenchmarkImport.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            benchmark_id=_PUBLIC_BENCHMARK_SPECS[0].id,
            upstream_revision="r1",
            release_id="legacy-release",
            name="Legacy import",
            parity_job=seeded.job,
            job_failure=dict(seeded.job.failure) if recorded else None,
        )

        failure = serialize_benchmark_import(benchmark_import)["job_failure"]

        assert (failure["code"], failure["stage"]) == ("agent_error", "running")
        assert sentinel not in failure["message"]
        assert pattern_secret not in failure["message"]
        expected = benign if available else HELD_SECRETS_WITHHELD_MARKER
        assert expected in failure["message"]

    @pytest.mark.parametrize("available", [True, False])
    def test_chat_overview_messages_are_scrubbed_or_withheld(
        self, user, organization, workspace, fake_storage, available
    ):
        sentinel = _random_sentinel("excerpt")
        benign = "benign-excerpt-control"
        pattern_secret = "-".join(["sk", "proj", "3333444455556666777788889999"])
        seeded = _seed_legacy_job_records(
            organization=organization,
            workspace=workspace,
            user=user,
            storage=fake_storage,
            sentinel=sentinel,
            benign=benign,
            pattern_secret=pattern_secret,
            create_secret_row=available,
        )

        (earlier,) = conversation_overview(seeded.conversation)["earlier_messages"]

        assert sentinel not in earlier["text"]
        assert pattern_secret not in earlier["text"]
        expected = benign if available else HELD_SECRETS_WITHHELD_MARKER
        assert expected in earlier["text"]

    @pytest.mark.parametrize("audience", ["customer", "staff"])
    @pytest.mark.parametrize("available", [True, False])
    def test_result_readers_scrub_or_withhold_stored_reasons(
        self, user, organization, workspace, fake_storage, available, audience
    ):
        sentinel = _random_sentinel("result")
        benign = "benign-result-control"
        pattern_secret = "-".join(["sk", "proj", "4444555566667777888899990000"])
        seed = {
            "sentinel": sentinel,
            "benign": benign,
            "pattern_secret": pattern_secret,
        }
        seeded = _seed_legacy_job_records(
            organization=organization,
            workspace=workspace,
            user=user,
            storage=fake_storage,
            create_secret_row=available,
            **seed,
        )
        _seed_graded_receipt(seeded, **seed)
        run = seeded.job
        environment, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"legacy-read-environment-{uuid.uuid4().hex}",
            workspace=workspace,
        )
        run.environment = environment
        run.save(update_fields=["environment", "updated_at"])
        conversation = HostedHarnessConversation(job=environment)

        listed = conversation_runs(conversation, audience=audience)
        detail = conversation_runs(conversation, run_id=str(run.id), audience=audience)
        results = _results(run, _receipts(run))
        failure = adaptation_failure(run, audience=audience)

        assert [row["run_id"] for row in listed["runs"]] == [str(run.id)]
        (call,) = detail["calls"]
        (subgoal,) = call["sub_goals"]
        (evaluation,) = call["evaluations"]
        assert (subgoal["name"], subgoal["held"]) == ("greets", False)
        assert (evaluation["name"], evaluation["score"]) == ("politeness", 0.5)
        ((greets, politeness),) = [one["evaluations"] for one in results]
        assert (greets["name"], greets["passed"]) == ("greets", False)
        assert failure["code"] == "agent_error"
        rendered = json.dumps([listed, detail, results, failure], default=str)
        assert sentinel not in rendered
        assert pattern_secret not in rendered
        for text in (
            subgoal["reason"],
            evaluation["reason"],
            greets["reason"],
            politeness["reason"],
        ):
            assert (benign if available else HELD_SECRETS_WITHHELD_MARKER) in text
            assert available or benign not in text

    @pytest.mark.parametrize("audience", ["customer", "staff"])
    @pytest.mark.parametrize("attribution", [False, True])
    def test_run_that_failed_before_any_attempt_reads_as_on_the_job_page(
        self, organization, workspace, settings, attribution, audience
    ):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = attribution
        pattern_secret = "-".join(["sk", "proj", "6666777788889999000011112222"])
        environment, _ = create_hosted_job(
            organization,
            _payload(),
            idempotency_key=f"unstarted-environment-{uuid.uuid4().hex}",
            workspace=workspace,
        )
        payload = _payload()
        payload["agent"]["secret_refs"] = {
            "UNSEEDED_KEY": {
                "manager": "platform-vault",
                "key": f"unseeded-{uuid.uuid4().hex[:8]}",
                "version": "1",
                "purpose": "target_provider",
            }
        }
        payload["metadata"]["adjustments"] = [
            {"id": "adj-1", "instruction": f"use the test key {pattern_secret}"}
        ]
        run, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"unstarted-run-{uuid.uuid4().hex}",
            workspace=workspace,
        )
        run.environment = environment
        run.state = HostedHarnessJob.State.FAILED
        run.failure = {
            "domain": "configuration",
            "stage": "acquiring_source",
            "code": "secret_not_found",
            "message": (
                f"platform secret not found for alias UNSEEDED_KEY ({pattern_secret})"
            ),
        }
        run.save(update_fields=["environment", "state", "failure", "updated_at"])
        conversation, _ = (
            HostedHarnessConversation.no_workspace_objects.update_or_create(
                job=run,
                defaults={
                    "organization": organization,
                    "workspace": workspace,
                    "current_stage": "build",
                    "next_message_sequence": 2,
                },
            )
        )
        HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=1,
            role=HostedHarnessConversationMessage.Role.USER,
            kind=HostedHarnessConversationMessage.Kind.MESSAGE,
            state=HostedHarnessConversationMessage.State.FAILED,
            stage="build",
            content=f"please build it with {pattern_secret}",
        )
        benchmark_import = HarnessBenchmarkImport.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            benchmark_id=_PUBLIC_BENCHMARK_SPECS[0].id,
            upstream_revision="r1",
            release_id="unstarted-release",
            name="Unstarted import",
            parity_job=run,
        )

        page = serialize_job(run, audience=audience)
        overview = conversation_overview(conversation, audience=audience)
        detail = conversation_runs(conversation, run_id=str(run.id), audience=audience)
        adaptation = adaptation_failure(run, audience=audience)
        imported = serialize_benchmark_import(benchmark_import)["job_failure"]

        shown = {
            key: page["status"][key]
            for key in ("failure", "public_failure")
            if key in page["status"]
        }
        own = "public_failure" if attribution and audience != "staff" else "failure"
        (listed,) = overview["recent_runs"]
        assert {
            "list": {key: listed[key] for key in shown},
            "detail": {key: detail[key] for key in shown},
            "adaptation": adaptation,
            "change": overview["build_changes"][0]["instruction"],
            "chat": overview["earlier_messages"][0]["text"],
            "import": imported["message"],
        } == {
            "list": shown,
            "detail": shown,
            "adaptation": shown[own],
            "change": page["adjustments"][0]["instruction"],
            "chat": page["conversation"]["messages"][0]["content"],
            "import": "platform secret not found for alias UNSEEDED_KEY ([REDACTED])",
        }
        rendered = json.dumps([page["status"], overview, detail, imported], default=str)
        assert HELD_SECRETS_WITHHELD_MARKER not in rendered
        assert pattern_secret not in rendered
