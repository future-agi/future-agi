"""Regression, replay, and end-to-end tests for fast simulation_only polling and terminal wake signals."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import threading
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.db import connections
from django.utils import timezone
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

import tfc.temporal as tfc_temporal
from simulate.models import (
    CallExecution,
    HarnessAssembledBundle,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.services import hosted_harness_gateway as gateway_module
from simulate.services.harness_versioning import assembly
from simulate.services.hosted_harness import (
    canonical_digest,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    _ENTRYPOINT_COMMAND_ID_FILE,
    HostedHarnessGateway,
    is_fast_simulation_poll_job,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_artifact,
    ingest_event_batch,
    ingest_manifest,
    ingest_result_receipt,
)
from simulate.temporal.activities.hosted_harness_gateway import (
    _bounded_poll_seconds,
    acquire_hosted_harness_slot,
    cancel_waiting_hosted_harness_job,
    launch_hosted_harness_job,
    poll_hosted_harness_attempt,
    recover_or_release_hosted_harness_launch,
)
from simulate.temporal.client import signal_hosted_harness_terminal
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessGatewayCheckpoint,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessPollOutput,
    HostedHarnessSlotAcquireInput,
    HostedHarnessSlotAcquireOutput,
)
from simulate.temporal.workflows import hosted_harness_gateway_workflow as wf_module
from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
    HostedHarnessGatewayWorkflow,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.sandbox_reads import Read, answer_read
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_versioning_assembly import (
    _environment,
    _fill_sandbox,
    _off_defaults,
    _row,
    _uncache,
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_versioning_record import _scenario
from simulate.tests.test_harness_versioning_runs import _run
from tfc.temporal.common.client import reset_client


class _RecordingFS:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.files.setdefault(_ENTRYPOINT_COMMAND_ID_FILE, b"cmd-1")
        self.downloads: list[str] = []
        self.uploads: dict[str, bytes] = {}

    def download_file(self, path: str, timeout: int | None = None) -> bytes:
        self.downloads.append(path)
        if path in self.files:
            return self.files[path]
        raise FileNotFoundError(path)

    def upload_file(self, data: bytes, path: str) -> None:
        self.uploads[path] = data


class _RecordingProcess:
    def __init__(self, fs: _RecordingFS) -> None:
        self.fs = fs
        self.command_exit_code: int | None = None
        self.command_status = "running"
        self.entrypoint_output = "entrypoint started\n"
        self.process_output = "worker ready\n"
        self.authored_output = "===== contract: /work/authoring/contract.json =====\n{}"
        self.sessions: list[str] = []
        self.exec_calls: list[str] = []
        self.command_polls = 0
        self.log_polls = 0

    def create_session(self, session_id: str) -> None:
        self.sessions.append(session_id)

    def execute_session_command(self, _session_id: str, _request):
        return SimpleNamespace(cmd_id="cmd-1", status="running")

    def get_session_command(
        self, _session_id: str, _command_id: str, request_timeout: int | None = None
    ):
        self.command_polls += 1
        return SimpleNamespace(
            status=self.command_status, exit_code=self.command_exit_code
        )

    def get_session_command_logs(
        self, _session_id: str, _command_id: str, request_timeout: int | None = None
    ):
        self.log_polls += 1
        return SimpleNamespace(output=self.entrypoint_output)

    def exec(self, command: str, timeout: int | None = None, env=None):
        reads: list[Read] = []
        if (answered := answer_read(self.fs.files, command, reads)) is not None:
            for read in reads:
                self.fs.downloads.append(read.path)
            return answered
        self.exec_calls.append(command)
        if "/work/authoring/contract.json" in command:
            return SimpleNamespace(exit_code=0, result=self.authored_output)
        if "*.log" in command:
            return SimpleNamespace(exit_code=0, result=self.process_output)
        return SimpleNamespace(exit_code=0, result="")


class _RecordingProvider:
    name = "e2b"
    runtime_name = "alk-hosted-v1"
    runtime_digest = ""
    max_egress_domains = 20
    create_timeout_seconds = 300
    supports_adjustments = True

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        fs = _RecordingFS(files)
        self.sandbox = SimpleNamespace(
            id="sandbox-rec-1",
            fs=fs,
            process=_RecordingProcess(fs),
        )
        self.get_calls = 0
        self.create_calls = 0
        self.deleted = False

    def create(self, _params, **_kwargs):
        self.create_calls += 1
        return self.sandbox

    def renew_ttl(self, _sandbox, _ttl_seconds: int) -> None:
        return None

    def get(self, _ref: str, request_timeout: int | None = None):
        self.get_calls += 1
        return self.sandbox

    def delete(self, _sandbox, **_kwargs) -> bool:
        self.deleted = True
        return True

    def reset_counts(self) -> None:
        self.get_calls = 0
        self.sandbox.fs.downloads.clear()
        self.sandbox.process.exec_calls.clear()
        self.sandbox.process.command_polls = 0
        self.sandbox.process.log_polls = 0

    def total_poll_calls(self) -> int:
        return (
            self.get_calls
            + len(self.sandbox.fs.downloads)
            + self.sandbox.process.command_polls
            + self.sandbox.process.log_polls
            + len(self.sandbox.process.exec_calls)
        )


def _memory_storage(uploaded: list[bytes]):
    class _Storage:
        def put_object(self, **kwargs):
            uploaded.append(kwargs["data"].read())

    return _Storage()


def _sim_only_payload(*, with_manifest: bool = True) -> dict:
    payload = hosted_job_payload()
    metadata: dict = {"simulation_only": True}
    if with_manifest:
        metadata["execution_manifest"] = [
            {
                "scenario_key": "one",
                "execution_key": "one__t1",
                "scenario_id": str(uuid.uuid4()),
                "trial_index": 1,
            }
        ]
    payload["metadata"] = metadata
    return payload


def _make_gateway(client: _RecordingProvider) -> HostedHarnessGateway:
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    return gateway


async def _wait_for_timer_count(
    handle, expected_count: int, *, timeout: float = 15.0
) -> list[int]:
    """Wait deterministically until the workflow history records ``expected_count`` timers."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        history = await handle.fetch_history()
        timers = [
            event.timer_started_event_attributes.start_to_fire_timeout.seconds
            for event in history.events
            if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
        ]
        if len(timers) >= expected_count:
            return timers
        await asyncio.sleep(0.05)
    raise TimeoutError(
        f"Timed out waiting for {expected_count} TIMER_STARTED events in workflow history"
    )


def _bind_real_temporal_client(monkeypatch, env: WorkflowEnvironment) -> None:
    """Point tfc.temporal's real sync/async client at the test server over real gRPC."""
    monkeypatch.setattr(
        tfc_temporal, "TEMPORAL_HOST", env.client.service_client.config.target_host
    )
    monkeypatch.setattr(tfc_temporal, "TEMPORAL_NAMESPACE", env.client.namespace)
    reset_client()


# ---------------------------------------------------------------------------
# 1. Fast simulation_only poll RPC count, diagnostics, predicate & certify safety
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_simulation_only_steady_state_poll_uses_at_most_three_provider_calls(
    organization, monkeypatch
):
    uploaded: list[bytes] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _memory_storage(uploaded),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda *_a, **_kw: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )

    sim_job, _ = create_hosted_job(
        organization, _sim_only_payload(), idempotency_key="sim-poll-fast-3rpc"
    )
    assert is_fast_simulation_poll_job(sim_job) is True
    sim_attempt = register_attempt(
        sim_job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-sim-1",
    ).attempt
    from simulate.services.harness_usage import record_sandbox_runtime

    record_sandbox_runtime(sim_attempt, started=True)

    sim_client = _RecordingProvider()
    sim_gateway = _make_gateway(sim_client)

    for _ in range(3):
        sim_client.reset_counts()
        assert sim_gateway.reconcile_completed(sim_attempt) is None
        assert sim_client.total_poll_calls() == 3
        assert sim_client.get_calls == 1
        assert sim_client.sandbox.fs.downloads == [_ENTRYPOINT_COMMAND_ID_FILE]
        assert sim_client.sandbox.process.command_polls == 1
        assert sim_client.sandbox.process.exec_calls == []
        assert sim_client.sandbox.process.log_polls == 0

    assert uploaded == []
    sim_attempt.refresh_from_db()
    assert sim_attempt.sandbox_runtime.get("observed_at") is not None

    # Compare against a full authoring run on the exact same stub: authoring
    # still performs its full progress + diagnostics sync unchanged.
    auth_job, _ = create_hosted_job(
        organization, hosted_job_payload(), idempotency_key="auth-poll-baseline"
    )
    assert is_fast_simulation_poll_job(auth_job) is False
    auth_attempt = register_attempt(
        auth_job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-auth-1",
    ).attempt
    auth_client = _RecordingProvider()
    auth_gateway = _make_gateway(auth_client)

    assert auth_gateway.reconcile_completed(auth_attempt) is None
    assert auth_client.total_poll_calls() >= 20
    assert sim_client.total_poll_calls() <= 3
    assert "/work/authoring/contract.json" in auth_client.sandbox.fs.downloads
    assert "/work/authoring/harness-events.jsonl" in auth_client.sandbox.fs.downloads
    assert "/work/authoring/scenarios.json" in auth_client.sandbox.fs.downloads
    assert any(
        "/work/outbound-spool/control" in cmd
        for cmd in auth_client.sandbox.process.exec_calls
    )
    assert any(
        "/work/authoring/contract.json" in cmd
        for cmd in auth_client.sandbox.process.exec_calls
    )
    assert len(uploaded) == 1


@pytest.mark.django_db
def test_simulation_only_without_execution_manifest_stays_on_full_poll_path(
    organization, monkeypatch
):
    """A synthetic simulation_only job without execution_manifest keeps offline control and full sync."""
    uploaded: list[bytes] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _memory_storage(uploaded),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda *_a, **_kw: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )

    job, _ = create_hosted_job(
        organization,
        _sim_only_payload(with_manifest=False),
        idempotency_key="sim-no-manifest",
    )
    assert is_fast_simulation_poll_job(job) is False

    for extra_key in ("provided_bundle", "scenario_extend"):
        excluded_payload = _sim_only_payload(with_manifest=True)
        excluded_payload["metadata"][extra_key] = True
        excluded_job, _ = create_hosted_job(
            organization,
            excluded_payload,
            idempotency_key=f"sim-excluded-{extra_key}",
        )
        assert is_fast_simulation_poll_job(excluded_job) is False
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-sim-nomanifest",
    ).attempt
    client = _RecordingProvider()
    gateway = _make_gateway(client)

    assert gateway.reconcile_completed(attempt) is None
    assert any(
        "/work/outbound-spool/control" in cmd
        for cmd in client.sandbox.process.exec_calls
    )
    assert "/work/authoring/scenarios.json" in client.sandbox.fs.downloads
    assert len(uploaded) == 1


@pytest.mark.django_db
def test_simulation_only_final_exit_captures_diagnostics_without_authored_files(
    user, workspace, storage, settings, monkeypatch
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    uploaded: list[bytes] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _memory_storage(uploaded),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda *_a, **_kw: {"SECRET_KEY": "super-secret-token-1234"},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )

    environment = _environment(user, workspace, "sim-poll-final-diag", storage)
    job = _run(environment)
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-sim-final",
    ).attempt
    attempt.terminal_event_received = True
    attempt.manifest_acked = True
    attempt.terminal_stage = "completed"
    attempt.save(
        update_fields=[
            "terminal_event_received",
            "manifest_acked",
            "terminal_stage",
            "updated_at",
        ]
    )

    client = _RecordingProvider()
    client.sandbox.process.command_exit_code = 0
    client.sandbox.process.command_status = "finished"
    client.sandbox.process.entrypoint_output = "done super-secret-token-1234\n"
    gateway = _make_gateway(client)

    ended = gateway.reconcile_completed(attempt)
    assert ended is not None
    assert ended.state == HostedHarnessJob.State.COMPLETED
    assert client.deleted is True
    assert len(uploaded) == 1

    final_doc = json.loads(gzip.decompress(uploaded[0]))
    assert final_doc["final"] is True
    assert final_doc["entrypoint_log"] == "done [REDACTED]\n"
    assert final_doc["process_logs"] == "worker ready\n"
    assert final_doc["authored_files"] == ""
    assert not any(
        "/work/authoring/contract.json" in cmd
        for cmd in client.sandbox.process.exec_calls
    )
    # Teardown still preserves spend-ledger recovery before sandbox deletion.
    assert "/work/authoring/cost.json" in client.sandbox.fs.downloads
    assert "/work/builder-cost.json" in client.sandbox.fs.downloads
    attempt.refresh_from_db()
    assert attempt.diagnostics_final is True


@pytest.mark.django_db
def test_simulation_only_long_running_diagnostics_respects_interval_and_disable_setting(
    organization, settings, monkeypatch
):
    uploaded: list[bytes] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _memory_storage(uploaded),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda *_a, **_kw: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )

    settings.HOSTED_HARNESS_SIM_DIAGNOSTICS_INTERVAL_SECONDS = 300
    job, _ = create_hosted_job(
        organization, _sim_only_payload(), idempotency_key="sim-long-diag"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-sim-long",
    ).attempt
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        created_at=timezone.now() - timedelta(seconds=305)
    )
    attempt.refresh_from_db()

    client = _RecordingProvider()
    gateway = _make_gateway(client)

    # Past 300s interval -> captures one lightweight diagnostics snapshot without authored_files.
    assert gateway.reconcile_completed(attempt) is None
    assert len(uploaded) == 1
    doc = json.loads(gzip.decompress(uploaded[0]))
    assert doc["final"] is False
    assert doc["authored_files"] == ""

    # Immediate next poll is within 300s of diagnostics_captured_at -> skipped.
    client.reset_counts()
    assert gateway.reconcile_completed(attempt) is None
    assert len(uploaded) == 1
    assert client.total_poll_calls() <= 3

    # Setting interval <= 0 disables mid-run diagnostics completely.
    settings.HOSTED_HARNESS_SIM_DIAGNOSTICS_INTERVAL_SECONDS = 0
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        diagnostics_captured_at=timezone.now() - timedelta(seconds=900)
    )
    client.reset_counts()
    assert gateway.reconcile_completed(attempt) is None
    assert len(uploaded) == 1
    assert client.total_poll_calls() <= 3


@pytest.mark.django_db
def test_simulation_only_certify_miss_preserves_wants_fill_claim_renewal_and_goes_fast_after_fill(
    user, workspace, storage, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    environment = _environment(user, workspace, "sim-certify-fast", storage)
    _uncache(environment)
    run = _off_defaults(_run(environment))
    assert is_fast_simulation_poll_job(run) is True
    assert not assembly.prepare_launch(run).hit
    attempt = register_attempt(
        run.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-cert-miss",
    ).attempt
    run.refresh_from_db()

    # Backdate claim expiry so we can verify renew_certify_claim runs while certifying.
    row = _row(environment)
    old_expiry = (timezone.now() + timedelta(seconds=30)).isoformat()
    cert = dict(row.certificate or {})
    cert[assembly.CERTIFY_CLAIM_KEY] = {
        **cert[assembly.CERTIFY_CLAIM_KEY],
        "expires_at": old_expiry,
    }
    HarnessAssembledBundle._base_manager.filter(id=row.id).update(certificate=cert)

    # Poll 1: still certifying (no manifest yet), suite index available.
    suite = [_scenario(name) for name in NAMES[:2]]
    pending_client = _RecordingProvider(
        files={assembly.SUITE_INDEX_PATH: json.dumps(suite).encode()}
    )
    HostedHarnessGateway._sync_authoring_progress(attempt, pending_client.sandbox)

    renewed_expiry = _row(environment).certificate[assembly.CERTIFY_CLAIM_KEY][
        "expires_at"
    ]
    assert renewed_expiry > old_expiry
    assert set(
        HostedHarnessScenario.no_workspace_objects.filter(job=run).values_list(
            "scenario_key", flat=True
        )
    ) == {_key(name) for name in NAMES[:2]}
    # Extraneous authoring files were NEVER downloaded.
    assert "/work/authoring/contract.json" not in pending_client.sandbox.fs.downloads
    assert "/work/authoring/cost.json" not in pending_client.sandbox.fs.downloads
    assert (
        "/work/authoring/harness-events.jsonl"
        not in pending_client.sandbox.fs.downloads
    )

    # Poll 2: certification finishes and fills the shared bundle cache.
    HostedHarnessGateway._sync_authoring_progress(attempt, _fill_sandbox())
    assert _row(environment).state == HarnessAssembledBundle.State.READY
    run.refresh_from_db()
    assert assembly.wants_fill(run, attempt.attempt_number) is False

    # Poll 3: steady-state post-fill poll makes <= 3 total provider calls (0 authoring downloads).
    steady_client = _RecordingProvider()
    steady_gateway = _make_gateway(steady_client)
    assert steady_gateway.reconcile_completed(attempt) is None
    assert steady_client.total_poll_calls() <= 3
    assert steady_client.sandbox.fs.downloads == [_ENTRYPOINT_COMMAND_ID_FILE]


# ---------------------------------------------------------------------------
# 2. Ingestion terminal wake signal emission & real Temporal signal client
# ---------------------------------------------------------------------------


def _make_event(
    attempt: HostedHarnessAttempt,
    sequence: int,
    event_type: str,
    stage: str,
    payload: dict,
) -> dict:
    return {
        "event_id": f"ev-{attempt.id}-{sequence}",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": datetime.now(UTC).isoformat(),
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


@pytest.mark.django_db(transaction=True)
def test_ingest_event_batch_signals_terminal_post_commit_once_and_fail_open(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization, _sim_only_payload(), idempotency_key="ingest-signal-once"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example.com"
    ).attempt

    signaled: list[tuple[str, str | None]] = []

    def _record_signal(job_id: str, *, attempt_id: str | None = None) -> None:
        fresh = HostedHarnessAttempt.no_workspace_objects.get(id=attempt_id)
        assert fresh.terminal_event_received is True
        signaled.append((job_id, attempt_id))

    monkeypatch.setattr(
        "simulate.temporal.client.signal_hosted_harness_terminal", _record_signal
    )

    stage_ev = _make_event(
        attempt, 1, "stage_changed", "running", {"from": "queued", "to": "running"}
    )
    assert ingest_event_batch(attempt, [stage_ev])["rejected"] == []
    assert signaled == []

    term_ev = _make_event(
        attempt,
        2,
        "terminal",
        "completed",
        {
            "stage": "completed",
            "reason": None,
            "failure": None,
            "scenario_counts": {"passed": 1, "failed": 0, "errored": 0, "skipped": 0},
        },
    )
    assert ingest_event_batch(attempt, [term_ev])["rejected"] == []
    assert signaled == [(str(job.id), str(attempt.id))]

    # Duplicate/replayed terminal batch does not emit a second signal.
    assert ingest_event_batch(attempt, [term_ev])["rejected"] == []
    assert signaled == [(str(job.id), str(attempt.id))]

    # Temporal failure during wake signal must NEVER fail ingestion.
    job2, _ = create_hosted_job(
        organization, _sim_only_payload(), idempotency_key="ingest-signal-failopen"
    )
    attempt2 = register_attempt(
        job2.id, endpoint_base_url="https://platform.example.com"
    ).attempt

    def _boom(*_args, **_kwargs):
        raise RuntimeError("temporal unavailable")

    monkeypatch.setattr(
        "simulate.temporal.client.signal_hosted_harness_terminal", _boom
    )
    term_ev2 = _make_event(
        attempt2,
        1,
        "terminal",
        "completed",
        {
            "stage": "completed",
            "reason": None,
            "failure": None,
            "scenario_counts": {"passed": 1, "failed": 0, "errored": 0, "skipped": 0},
        },
    )
    assert ingest_event_batch(attempt2, [term_ev2])["rejected"] == []
    attempt2.refresh_from_db()
    assert attempt2.terminal_event_received is True


@pytest.mark.django_db(transaction=True)
def test_ingest_manifest_signals_terminal_post_commit_and_fail_open(
    organization, monkeypatch
):
    uploaded: list[bytes] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        lambda: _memory_storage(uploaded),
    )

    job, _ = create_hosted_job(
        organization, _sim_only_payload(), idempotency_key="manifest-signal-failopen"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example.com"
    ).attempt

    signaled: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "simulate.temporal.client.signal_hosted_harness_terminal",
        lambda job_id, *, attempt_id=None: signaled.append((job_id, attempt_id)),
    )

    entries = []
    for kind in ("build", "result", "log"):
        raw = f"artifact-{kind}".encode()
        digest = hashlib.sha256(raw).hexdigest()
        ingest_artifact(
            attempt,
            digest=digest,
            kind=kind,
            size=len(raw),
            content_type="application/json",
            scenario_key=None,
            stream=io.BytesIO(raw),
        )
        entries.append(
            {"artifact_id": f"sha256:{digest}", "size": len(raw), "kind": kind}
        )

    term_ev = _make_event(
        attempt,
        1,
        "terminal",
        "completed",
        {
            "stage": "completed",
            "reason": None,
            "failure": None,
            "scenario_counts": {"passed": 0, "failed": 0, "errored": 0, "skipped": 1},
        },
    )
    ingest_event_batch(attempt, [term_ev])
    assert len(signaled) == 1

    manifest = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": 1,
        "entries": entries,
        "complete": True,
    }
    manifest["digest"] = canonical_digest(manifest)
    _, created = ingest_manifest(attempt, manifest)
    assert created is True
    assert signaled == [
        (str(job.id), str(attempt.id)),
        (str(job.id), str(attempt.id)),
    ]


@pytest.mark.asyncio
async def test_real_signal_hosted_harness_terminal_wakes_workflow_and_ignores_not_found(
    temporal_test_server_options, monkeypatch
):
    """Exercise the real unmocked signal_hosted_harness_terminal client over real gRPC."""

    class _WaitActivities:
        def __init__(self) -> None:
            self.polls = 0

        @activity.defn(name="acquire_hosted_harness_slot")
        async def acquire(
            self, _input: HostedHarnessSlotAcquireInput
        ) -> HostedHarnessSlotAcquireOutput:
            return HostedHarnessSlotAcquireOutput(
                admitted=True, slot_id="slot-real-client"
            )

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            return HostedHarnessLaunchOutput(attempt_id="attempt-real-client")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls += 1
            if self.polls == 1:
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=60.0,
                    poll_max_seconds=60.0,
                )
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = _WaitActivities()
    job_id = f"real-client-{uuid.uuid4()}"
    try:
        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            _bind_real_temporal_client(monkeypatch, env)

            # 1. Missing workflow ID swallows RPCStatusCode.NOT_FOUND without raising.
            await asyncio.to_thread(
                signal_hosted_harness_terminal,
                f"nonexistent-{uuid.uuid4()}",
                attempt_id="attempt-missing",
            )

            # 2. Running workflow parked on a real 60s timer wakes immediately via real client.
            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[HostedHarnessGatewayWorkflow],
                activities=[acts.acquire, acts.launch, acts.poll],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                with env.auto_time_skipping_disabled():
                    t0 = time.monotonic()
                    handle = await env.client.start_workflow(
                        HostedHarnessGatewayWorkflow.run,
                        HostedHarnessGatewayInput(
                            job_id=job_id,
                            endpoint_base_url="https://example.test",
                            max_infrastructure_attempts=2,
                            initial_backoff_seconds=1,
                            max_backoff_seconds=4,
                        ),
                        id=f"hosted-harness-{job_id}",
                        task_queue=QUEUE_RUNNER,
                    )
                    timers = await _wait_for_timer_count(handle, 1)
                    assert timers == [60]

                    await asyncio.to_thread(
                        signal_hosted_harness_terminal,
                        job_id,
                        attempt_id="attempt-real-client",
                    )
                    result = await asyncio.wait_for(handle.result(), timeout=10)
                    elapsed = time.monotonic() - t0
                    history = await handle.fetch_history()

        assert result == HostedHarnessGatewayOutput(job_id, "completed")
        assert elapsed < 10.0
        assert acts.polls == 2
        assert any(
            event.event_type == EventType.EVENT_TYPE_TIMER_CANCELED
            for event in history.events
        )
    finally:
        reset_client()


def test_signal_hosted_harness_terminal_times_out_and_cancels_cleanly(
    monkeypatch, caplog
):
    """A degraded Temporal server cancels the signal coroutine within the bounded timeout and fails open."""
    from simulate.services.hosted_harness_ingestion import _signal_terminal_best_effort
    from simulate.temporal import client as temporal_client_module

    cancelled = threading.Event()

    class _HangingHandle:
        async def signal(self, *_args, **_kwargs) -> None:
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    class _HangingClient:
        def get_workflow_handle(self, _wf_id: str) -> _HangingHandle:
            return _HangingHandle()

    async def _fake_get_client() -> _HangingClient:
        return _HangingClient()

    monkeypatch.setattr(
        temporal_client_module, "_TERMINAL_SIGNAL_TIMEOUT_SECONDS", 0.05
    )
    monkeypatch.setattr("tfc.temporal.common.client.get_client", _fake_get_client)

    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        signal_hosted_harness_terminal("job-timeout", attempt_id="att-timeout")
    assert time.monotonic() - t0 < 1.0
    assert cancelled.wait(timeout=1.0) is True

    cancelled.clear()
    with caplog.at_level("WARNING"):
        _signal_terminal_best_effort("job-timeout", "att-timeout")
    assert cancelled.wait(timeout=1.0) is True
    assert any(
        "hosted harness terminal wake signal failed" in rec.getMessage()
        for rec in caplog.records
    )


# ---------------------------------------------------------------------------
# 3. Temporal workflow replay safety, mid-run upgrade, bounds & signal scoping
# ---------------------------------------------------------------------------


@workflow.defn(name="HostedHarnessGatewayWorkflow")
class _PrePatchHostedHarnessGatewayWorkflow:
    """Verbatim pre-patch workflow logic (origin/dev before terminal signaling) for replay tests."""

    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        turns = 0
        attempt_id = None
        backoff = input.initial_backoff_seconds
        if input.checkpoint is not None:
            attempt_id = input.checkpoint.attempt_id
            backoff = input.checkpoint.backoff_seconds
            if input.checkpoint.cancel_requested:
                self.cancel_requested = True
            input = replace(input, checkpoint=None)

        while True:
            try:
                if attempt_id is None:
                    launched = await workflow.execute_activity(
                        "launch_hosted_harness_job",
                        input,
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=45),
                        retry_policy=RetryPolicy(
                            maximum_attempts=input.max_infrastructure_attempts,
                            initial_interval=timedelta(seconds=1),
                            maximum_interval=timedelta(seconds=15),
                        ),
                        result_type=HostedHarnessLaunchOutput,
                    )
                    if launched.attempt_id is None:
                        wait_seconds = (
                            launched.wait_seconds
                            if launched.wait_seconds is not None
                            else 5.0
                        )
                        try:
                            await workflow.wait_condition(
                                lambda: self.cancel_requested,
                                timeout=timedelta(seconds=max(1.0, wait_seconds)),
                            )
                        except TimeoutError:
                            pass
                        if self.cancel_requested:
                            recovery = await workflow.execute_activity(
                                "record_hosted_harness_launch_failure",
                                HostedHarnessLaunchFailureInput(
                                    job_id=input.job_id,
                                    code="launch_stopped",
                                    message="canceled while waiting for bundle certification",
                                    domain="environment",
                                    retryable=False,
                                ),
                                task_queue=QUEUE_RUNNER,
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                                result_type=HostedHarnessLaunchRecoveryOutput,
                            )
                            if recovery.attempt_id is None:
                                return HostedHarnessGatewayOutput(
                                    job_id=input.job_id, state=recovery.state
                                )
                            attempt_id = recovery.attempt_id
                        else:
                            turns += 1
                            if (
                                turns >= wf_module._MAX_POLL_TURNS
                                or workflow.info().is_continue_as_new_suggested()
                            ):
                                workflow.continue_as_new(
                                    replace(
                                        input,
                                        checkpoint=HostedHarnessGatewayCheckpoint(
                                            attempt_id=None,
                                            backoff_seconds=backoff,
                                            cancel_requested=self.cancel_requested,
                                        ),
                                    )
                                )
                            continue
                    else:
                        attempt_id = launched.attempt_id
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                cause = {}
                if isinstance(exc.cause, ApplicationError) and exc.cause.details:
                    named = exc.cause.details[0]
                    cause = named if isinstance(named, dict) else {}
                recovery = await workflow.execute_activity(
                    "record_hosted_harness_launch_failure",
                    HostedHarnessLaunchFailureInput(
                        job_id=input.job_id,
                        code=str(cause.get("code") or ""),
                        message=str(cause.get("message") or ""),
                        domain=str(cause.get("domain") or ""),
                        retryable=cause.get("retryable") is not False,
                    ),
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    result_type=HostedHarnessLaunchRecoveryOutput,
                )
                if recovery.attempt_id is None:
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=recovery.state
                    )
                attempt_id = recovery.attempt_id
            attempt_input = HostedHarnessAttemptInput(attempt_id=attempt_id)
            while True:
                if (
                    turns > 0
                    and (
                        turns >= wf_module._MAX_POLL_TURNS
                        or workflow.info().is_continue_as_new_suggested()
                    )
                    and workflow.patched(f"hosted-harness-poll-rollover-{turns}")
                ):
                    workflow.continue_as_new(
                        replace(
                            input,
                            checkpoint=HostedHarnessGatewayCheckpoint(
                                attempt_id=attempt_id,
                                backoff_seconds=backoff,
                                cancel_requested=self.cancel_requested,
                            ),
                        )
                    )
                turns += 1
                if self.cancel_requested:
                    outcome = await workflow.execute_activity(
                        "cancel_hosted_harness_attempt",
                        attempt_input,
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=4),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                        result_type=HostedHarnessPollOutput,
                    )
                    if outcome.done:
                        return HostedHarnessGatewayOutput(
                            job_id=input.job_id, state=outcome.state
                        )
                    await workflow.sleep(timedelta(seconds=15))
                    continue
                try:
                    outcome = await workflow.execute_activity(
                        "poll_hosted_harness_attempt",
                        attempt_input,
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=RetryPolicy(
                            maximum_attempts=3,
                            initial_interval=timedelta(seconds=1),
                            maximum_interval=timedelta(seconds=15),
                        ),
                        result_type=HostedHarnessPollOutput,
                    )
                except ActivityError as exc:
                    if isinstance(exc.cause, CancelledError):
                        raise
                    workflow.logger.warning(
                        "Hosted harness poll temporarily unavailable for attempt %s: %s",
                        attempt_id,
                        exc,
                    )
                    await workflow.sleep(timedelta(seconds=15))
                    continue
                if outcome.done:
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=outcome.state
                    )
                if outcome.retryable:
                    break
                await workflow.sleep(timedelta(seconds=15))
            await workflow.sleep(timedelta(seconds=backoff))
            backoff = min(backoff * 2, input.max_backoff_seconds)
            attempt_id = None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["poll_and_retry", "activity_error", "cancel", "rollover"]
)
async def test_pre_patch_workflow_histories_replay_cleanly_across_all_paths(
    temporal_test_server_options, monkeypatch, scenario
):
    if scenario == "rollover":
        monkeypatch.setattr(wf_module, "_MAX_POLL_TURNS", 2, raising=False)

    class _ScenarioActivities:
        def __init__(self) -> None:
            self.launches = 0
            self.polls = 0
            self.cancels = 0
            self.run_ids: list[str] = []

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            self.launches += 1
            self.run_ids.append(activity.info().workflow_run_id)
            return HostedHarnessLaunchOutput(attempt_id=f"attempt-{self.launches}")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls += 1
            self.run_ids.append(activity.info().workflow_run_id)
            if scenario == "poll_and_retry":
                if self.polls in (1, 2):
                    return HostedHarnessPollOutput(done=False, state="running")
                if self.polls == 3:
                    return HostedHarnessPollOutput(
                        done=False, state="retry_wait", retryable=True
                    )
                if self.polls == 4:
                    return HostedHarnessPollOutput(done=False, state="running")
                return HostedHarnessPollOutput(done=True, state="completed")
            if scenario == "activity_error":
                if self.polls <= 3:
                    raise ApplicationError("temporary provider timeout")
                if self.polls == 4:
                    return HostedHarnessPollOutput(done=False, state="running")
                return HostedHarnessPollOutput(done=True, state="completed")
            if scenario == "rollover":
                if self.polls <= 4:
                    return HostedHarnessPollOutput(done=False, state="running")
                return HostedHarnessPollOutput(done=True, state="completed")
            return HostedHarnessPollOutput(done=False, state="running")

        @activity.defn(name="cancel_hosted_harness_attempt")
        async def cancel(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.cancels += 1
            if self.cancels == 1:
                return HostedHarnessPollOutput(done=False, state="cleaning_up")
            return HostedHarnessPollOutput(done=True, state="canceled")

    acts = _ScenarioActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_PrePatchHostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll, acts.cancel],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _PrePatchHostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id=f"job-legacy-{scenario}",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=2,
                    max_backoff_seconds=4,
                ),
                id=f"hosted-legacy-{scenario}-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            if scenario == "cancel":
                await handle.signal(_PrePatchHostedHarnessGatewayWorkflow.cancel)
            result = await asyncio.wait_for(handle.result(), timeout=30)
            ordered_run_ids = list(dict.fromkeys(acts.run_ids))
            if not ordered_run_ids:
                ordered_run_ids = [handle.first_execution_run_id]
            histories = [
                await env.client.get_workflow_handle(
                    handle.id, run_id=rid
                ).fetch_history()
                for rid in ordered_run_ids
            ]

    expected_state = "canceled" if scenario == "cancel" else "completed"
    assert result == HostedHarnessGatewayOutput(
        f"job-legacy-{scenario}", expected_state
    )
    if scenario == "rollover":
        assert len(histories) >= 2
        for prior_history in histories[:-1]:
            assert (
                prior_history.events[-1].event_type
                == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
            )
    replayer = Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    for history in histories:
        replay = await replayer.replay_workflow(history, raise_on_replay_failure=False)
        assert replay.replay_failure is None


@pytest.mark.asyncio
async def test_mid_run_worker_upgrade_from_pre_patch_replays_and_finishes_cleanly(
    temporal_test_server_options,
):
    """Simulate a real deploy: pre-patch worker creates history prefix, new worker finishes the run."""
    reached_upgrade_point = asyncio.Event()
    allow_post_upgrade = asyncio.Event()

    class _UpgradeActivities:
        def __init__(self) -> None:
            self.polls = 0

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            return HostedHarnessLaunchOutput(attempt_id="attempt-upgrade-1")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls += 1
            if self.polls == 1:
                return HostedHarnessPollOutput(done=False, state="running")
            if self.polls == 2:
                # Signal the test to swap workers while workflow is parked on timer 2.
                reached_upgrade_point.set()
                await allow_post_upgrade.wait()
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=15.0,
                    poll_max_seconds=60.0,
                )
            if self.polls == 3:
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=15.0,
                    poll_max_seconds=60.0,
                )
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = _UpgradeActivities()
    wf_id = f"hosted-midrun-upgrade-{uuid.uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        # Phase 1: pre-patch worker executes launch + poll 1 + sleep(15) + starts poll 2.
        # Disable sticky caching on both workers so shutdown hands off cleanly to worker 2
        # and forces full replay from event 1 on the upgraded worker.
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_PrePatchHostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            handle = await env.client.start_workflow(
                _PrePatchHostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-midrun-upgrade",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                ),
                id=wf_id,
                task_queue=QUEUE_RUNNER,
            )
            await _wait_for_timer_count(handle, 1)
            await env.sleep(16)
            await asyncio.wait_for(reached_upgrade_point.wait(), timeout=15)
            allow_post_upgrade.set()
            # Wait until poll 2's timer (timer #2) is recorded by the pre-patch worker.
            await _wait_for_timer_count(handle, 2)

        # Phase 2: new worker picks up the live workflow with an empty workflow cache.
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            result = await asyncio.wait_for(handle.result(), timeout=30)
            full_history = await handle.fetch_history()

    assert result == HostedHarnessGatewayOutput("job-midrun-upgrade", "completed")
    assert acts.polls == 4
    # Pre-patch workflow memoized patched=False on turn 1, so all 3 timers stay at 15s.
    timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in full_history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert timers == [15, 15, 15]
    replay = await Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(full_history, raise_on_replay_failure=False)
    assert replay.replay_failure is None


@pytest.mark.asyncio
async def test_steady_state_backoff_caps_step_and_clamps_non_finite_poll_settings(
    temporal_test_server_options,
):
    """P0-1 / P0-2 regression: huge steady_poll_step or non-finite/huge poll settings never crash."""
    # Activity helper bounds non-finite, negative, invalid, and huge values safely.
    assert _bounded_poll_seconds(float("inf"), 15.0, low=1.0, high=60.0) == 15.0
    assert _bounded_poll_seconds(float("nan"), 15.0, low=1.0, high=60.0) == 15.0
    assert _bounded_poll_seconds(-5.0, 15.0, low=1.0, high=60.0) == 1.0
    assert _bounded_poll_seconds(1e9, 60.0, low=15.0, high=300.0) == 300.0
    assert _bounded_poll_seconds("bad", 15.0, low=1.0, high=60.0) == 15.0
    assert _bounded_poll_seconds(True, 15.0, low=1.0, high=60.0) == 15.0

    class _EdgePollActivities:
        def __init__(self) -> None:
            self.polls = 0

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            return HostedHarnessLaunchOutput(attempt_id="attempt-bounds")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls += 1
            if self.polls == 1:
                # Simulate an old/corrupt checkpoint with step=5000 (2**5000 would overflow float!)
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=15.0,
                    poll_max_seconds=60.0,
                )
            if self.polls == 2:
                # Non-finite + absurd activity values still clamped safely inside the workflow.
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=float("inf"),
                    poll_max_seconds=1e9,
                )
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = _EdgePollActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-bounds",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                    checkpoint=HostedHarnessGatewayCheckpoint(
                        attempt_id="attempt-bounds",
                        backoff_seconds=1.0,
                        cancel_requested=False,
                        steady_poll_step=5000,
                    ),
                ),
                id=f"hosted-bounds-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await asyncio.wait_for(handle.result(), timeout=30)
            history = await handle.fetch_history()

    assert result == HostedHarnessGatewayOutput("job-bounds", "completed")
    timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    # Poll 1: step clamped from 5000 -> 10, capped at 60s.
    # Poll 2: inf -> default 15s, 1e9 -> clamped to 300s max cap.
    assert timers == [60, 300]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steady_state", "expected_timers"),
    [
        (True, [15, 30, 60, 60, 60]),
        (False, [15, 15, 15, 15, 15]),
    ],
)
async def test_steady_state_poll_backoff_and_authoring_fixed_interval(
    temporal_test_server_options, steady_state, expected_timers
):
    class _BackoffActivities:
        def __init__(self) -> None:
            self.polls = 0

        @activity.defn(name="acquire_hosted_harness_slot")
        async def acquire(
            self, _input: HostedHarnessSlotAcquireInput
        ) -> HostedHarnessSlotAcquireOutput:
            return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-backoff")

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            return HostedHarnessLaunchOutput(attempt_id="attempt-1")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls += 1
            if self.polls <= 5:
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=steady_state,
                    poll_initial_seconds=15.0 if steady_state else None,
                    poll_max_seconds=60.0 if steady_state else None,
                )
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = _BackoffActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.acquire, acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id=f"job-backoff-{steady_state}",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                ),
                id=f"hosted-backoff-{steady_state}-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await asyncio.wait_for(handle.result(), timeout=30)
            history = await handle.fetch_history()

    assert result.state == "completed"
    timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert timers == expected_timers


@pytest.mark.asyncio
async def test_terminal_signal_wakes_backed_off_wait_immediately_and_fast_polls_until_exit(
    temporal_test_server_options,
):
    poll2_done = asyncio.Event()

    class _WakeActivities:
        def __init__(self) -> None:
            self.polls = 0

        @activity.defn(name="acquire_hosted_harness_slot")
        async def acquire(
            self, _input: HostedHarnessSlotAcquireInput
        ) -> HostedHarnessSlotAcquireOutput:
            return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-wake")

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            return HostedHarnessLaunchOutput(attempt_id="attempt-wake-1")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls += 1
            if self.polls == 1:
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=60.0,
                    poll_max_seconds=60.0,
                )
            if self.polls == 2:
                poll2_done.set()
                return HostedHarnessPollOutput(
                    done=False,
                    state="cleaning_up",
                    steady_state=True,
                    terminal_pending=True,
                    poll_initial_seconds=60.0,
                    poll_max_seconds=60.0,
                )
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = _WakeActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.acquire, acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with env.auto_time_skipping_disabled():
                t0 = time.monotonic()
                handle = await env.client.start_workflow(
                    HostedHarnessGatewayWorkflow.run,
                    HostedHarnessGatewayInput(
                        job_id="job-wake-fast",
                        endpoint_base_url="https://example.test",
                        max_infrastructure_attempts=2,
                        initial_backoff_seconds=1,
                        max_backoff_seconds=4,
                    ),
                    id=f"hosted-wake-fast-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
                # Wait deterministically until the 60s timer is recorded in history.
                assert await _wait_for_timer_count(handle, 1) == [60]
                await handle.signal(
                    HostedHarnessGatewayWorkflow.terminal_received, "attempt-wake-1"
                )
                await asyncio.wait_for(poll2_done.wait(), timeout=5)
                assert await _wait_for_timer_count(handle, 2) == [60, 3]
                wake_elapsed = time.monotonic() - t0
            # Re-enable time-skipping so the 3s fast-poll timer completes immediately.
            result = await asyncio.wait_for(handle.result(), timeout=15)
            history = await handle.fetch_history()

    assert result == HostedHarnessGatewayOutput("job-wake-fast", "completed")
    assert acts.polls == 3
    assert wake_elapsed < 10.0
    timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert timers == [60, 3]
    assert any(
        event.event_type == EventType.EVENT_TYPE_TIMER_CANCELED
        for event in history.events
    )


@pytest.mark.asyncio
async def test_retry_attempt_ignores_stale_terminal_signal_from_prior_attempt(
    temporal_test_server_options,
):
    attempt2_poll2_done = asyncio.Event()

    class _RetryScopeActivities:
        def __init__(self) -> None:
            self.launches = 0
            self.polls: list[str] = []

        @activity.defn(name="acquire_hosted_harness_slot")
        async def acquire(
            self, _input: HostedHarnessSlotAcquireInput
        ) -> HostedHarnessSlotAcquireOutput:
            return HostedHarnessSlotAcquireOutput(
                admitted=True, slot_id=f"slot-retry-{self.launches + 1}"
            )

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            self.launches += 1
            return HostedHarnessLaunchOutput(attempt_id=f"attempt-{self.launches}")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls.append(input.attempt_id)
            if input.attempt_id == "attempt-1":
                return HostedHarnessPollOutput(
                    done=False, state="retry_wait", retryable=True
                )
            attempt2_count = sum(1 for a in self.polls if a == "attempt-2")
            if attempt2_count == 1:
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=30.0,
                    poll_max_seconds=60.0,
                )
            attempt2_poll2_done.set()
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = _RetryScopeActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.acquire, acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-retry-scope",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                ),
                id=f"hosted-retry-scope-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            # Timer 1 is the 1s retry backoff; timer 2 is attempt-2's 30s steady poll wait.
            with env.auto_time_skipping_disabled():
                # Advance past the 1s retry backoff first, then observe attempt-2 parked on 30s.
                await env.sleep(1.5)
                timers = await _wait_for_timer_count(handle, 2)
                assert timers == [1, 30]
                # Stale signal for attempt-1 must NOT wake attempt-2's 30s wait.
                await handle.signal(
                    HostedHarnessGatewayWorkflow.terminal_received, "attempt-1"
                )
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(attempt2_poll2_done.wait(), timeout=1.0)
                # Signal for attempt-2 wakes it immediately.
                await handle.signal(
                    HostedHarnessGatewayWorkflow.terminal_received, "attempt-2"
                )
                result = await asyncio.wait_for(handle.result(), timeout=10)

    assert result == HostedHarnessGatewayOutput("job-retry-scope", "completed")
    assert acts.polls == ["attempt-1", "attempt-2", "attempt-2"]


@pytest.mark.asyncio
async def test_rollover_preserves_steady_state_poll_backoff_step(
    temporal_test_server_options, monkeypatch
):
    monkeypatch.setattr(wf_module, "_MAX_POLL_TURNS", 2, raising=False)
    run_ids: list[str] = []

    class _RolloverSteadyActivities:
        def __init__(self) -> None:
            self.polls = 0

        @activity.defn(name="acquire_hosted_harness_slot")
        async def acquire(
            self, _input: HostedHarnessSlotAcquireInput
        ) -> HostedHarnessSlotAcquireOutput:
            return HostedHarnessSlotAcquireOutput(
                admitted=True, slot_id="slot-rollover"
            )

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            return HostedHarnessLaunchOutput(attempt_id="attempt-roll-1")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(
            self, _input: HostedHarnessAttemptInput
        ) -> HostedHarnessPollOutput:
            self.polls += 1
            run_ids.append(activity.info().workflow_run_id)
            if self.polls <= 3:
                return HostedHarnessPollOutput(
                    done=False,
                    state="running",
                    steady_state=True,
                    poll_initial_seconds=15.0,
                    poll_max_seconds=60.0,
                )
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = _RolloverSteadyActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.acquire, acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-rollover-steady",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                ),
                id=f"hosted-rollover-steady-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await asyncio.wait_for(handle.result(), timeout=30)
            ordered_run_ids = list(dict.fromkeys(run_ids))
            histories = [
                await env.client.get_workflow_handle(
                    handle.id, run_id=rid
                ).fetch_history()
                for rid in ordered_run_ids
            ]

    assert result == HostedHarnessGatewayOutput("job-rollover-steady", "completed")
    assert len(histories) == 2
    first_history, last_history = histories
    assert (
        first_history.events[-1].event_type
        == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
    )
    # Run 1 slept 15s and 30s; run 2 resumes at step 2 (60s), never resetting to 15s.
    first_timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in first_history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert first_timers == [15, 30]
    last_timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in last_history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert last_timers == [60]
    replayer = Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    for history in histories:
        replay = await replayer.replay_workflow(history, raise_on_replay_failure=False)
        assert replay.replay_failure is None


# ---------------------------------------------------------------------------
# 4. End-to-End Proof (#879): Real Temporal gRPC + Real Postgres + Real Django
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_e2e_simulation_only_workflow_real_temporal_postgres_and_django_activities(
    temporal_test_server_options, user, workspace, storage, settings, monkeypatch
):
    """End-to-end proof exercising real Temporal, real signal client, real Postgres, and real Django activities."""
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    settings.HOSTED_HARNESS_SIM_POLL_INITIAL_SECONDS = 60.0
    settings.HOSTED_HARNESS_SIM_POLL_MAX_SECONDS = 60.0
    settings.HOSTED_HARNESS_SIM_DIAGNOSTICS_INTERVAL_SECONDS = 300

    def _create_sim_run() -> tuple[HostedHarnessJob, HostedHarnessExecution]:
        environment = _environment(user, workspace, "e2e-sim-poll-fast", storage)
        run = _run(environment)
        execution = HostedHarnessExecution.no_workspace_objects.select_related(
            "source_scenario", "call_execution"
        ).get(job=run)
        return run, execution

    run, execution = await asyncio.to_thread(_create_sim_run)
    assert await asyncio.to_thread(is_fast_simulation_poll_job, run) is True
    assert run.test_execution_id is not None

    provider = _RecordingProvider()
    uploaded_diag: list[bytes] = []
    running_poll_snapshots: list[dict[str, object]] = []

    original_reconcile = HostedHarnessGateway.reconcile_completed

    def _observed_reconcile(self, attempt):
        provider.reset_counts()
        result = original_reconcile(self, attempt)
        if result is None:
            running_poll_snapshots.append(
                {
                    "total": provider.total_poll_calls(),
                    "downloads": list(provider.sandbox.fs.downloads),
                    "command_polls": provider.sandbox.process.command_polls,
                    "log_polls": provider.sandbox.process.log_polls,
                    "execs": list(provider.sandbox.process.exec_calls),
                }
            )
        return result

    monkeypatch.setattr(
        HostedHarnessGateway, "reconcile_completed", _observed_reconcile
    )
    monkeypatch.setattr(
        gateway_module,
        "get_sandbox_provider",
        lambda *_a, **_kw: provider,
    )
    monkeypatch.setattr(
        gateway_module.HostedSourceAcquirer,
        "acquire",
        lambda *_a, **_kw: (b"source-archive", "e" * 64),
    )
    monkeypatch.setattr(gateway_module, "_platform_simulator_material", lambda: {})
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda *_a, **_kw: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _memory_storage(uploaded_diag),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        lambda: _memory_storage([]),
    )

    try:
        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            # Wire the REAL unmocked signal_hosted_harness_terminal client to this test server.
            _bind_real_temporal_client(monkeypatch, env)

            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[HostedHarnessGatewayWorkflow],
                activities=[
                    acquire_hosted_harness_slot,
                    cancel_waiting_hosted_harness_job,
                    recover_or_release_hosted_harness_launch,
                    launch_hosted_harness_job,
                    poll_hosted_harness_attempt,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                with env.auto_time_skipping_disabled():
                    t0 = time.monotonic()
                    handle = await env.client.start_workflow(
                        HostedHarnessGatewayWorkflow.run,
                        HostedHarnessGatewayInput(
                            job_id=str(run.id),
                            endpoint_base_url="https://platform.example.com",
                            max_infrastructure_attempts=2,
                            initial_backoff_seconds=1,
                            max_backoff_seconds=4,
                        ),
                        id=f"hosted-harness-{run.id}",
                        task_queue=QUEUE_RUNNER,
                    )

                    # Wait deterministically until Poll 1 completes and parks on the 60s timer.
                    timers = await _wait_for_timer_count(handle, 1)
                    assert timers == [60]
                    assert len(running_poll_snapshots) == 1
                    assert running_poll_snapshots[0] == {
                        "total": 2,
                        "downloads": [],
                        "command_polls": 1,
                        "log_polls": 0,
                        "execs": [],
                    }
                    assert uploaded_diag == []

                    # Simulate the real guest finishing: deliver receipt, artifacts,
                    # terminal event, and manifest through real Django ingestion.
                    # Set command_exit_code=0 right after manifest commits so the
                    # manifest-ack wake signal reconciles cleanly with no race.
                    def _deliver_guest_results() -> None:
                        attempt = HostedHarnessAttempt.no_workspace_objects.get(job=run)
                        entries = []
                        for kind in ("build", "result", "log"):
                            raw = f"e2e-{kind}".encode()
                            digest = hashlib.sha256(raw).hexdigest()
                            ingest_artifact(
                                attempt,
                                digest=digest,
                                kind=kind,
                                size=len(raw),
                                content_type="application/json",
                                scenario_key=None,
                                stream=io.BytesIO(raw),
                            )
                            entries.append(
                                {
                                    "artifact_id": f"sha256:{digest}",
                                    "size": len(raw),
                                    "kind": kind,
                                }
                            )

                        receipt_body = {
                            "schema_version": "futureagi.harness-result.v1",
                            "job_id": str(run.id),
                            "attempt_id": str(attempt.id),
                            "attempt_number": attempt.attempt_number,
                            "scenario_key": execution.execution_key,
                            "scenario_id": str(execution.source_scenario.scenario_id),
                            "scenario_attempt": 1,
                            "world_index": 0,
                            "status": "passed",
                            "sub_goals": [
                                {"name": "resolved", "passed": True, "reason": "ok"}
                            ],
                            "evaluations": [],
                            "call": {
                                "started_at": "2026-12-11T05:00:00Z",
                                "ended_at": "2026-12-11T05:00:05Z",
                                "duration_ms": 5000,
                                "turns": 2,
                                "recording_artifacts": [],
                                "transcript_artifact": None,
                            },
                            "failure": None,
                        }
                        receipt_body["digest"] = canonical_digest(receipt_body)
                        ingest_result_receipt(attempt, receipt_body)

                        terminal_ev = _make_event(
                            attempt,
                            1,
                            "terminal",
                            "completed",
                            {
                                "stage": "completed",
                                "reason": None,
                                "failure": None,
                                "scenario_counts": {
                                    "passed": 1,
                                    "failed": 0,
                                    "errored": 0,
                                    "skipped": 0,
                                },
                            },
                        )
                        assert (
                            ingest_event_batch(attempt, [terminal_ev])["rejected"] == []
                        )

                        manifest = {
                            "schema_version": "futureagi.harness-manifest.v1",
                            "job_id": str(run.id),
                            "attempt_id": str(attempt.id),
                            "attempt_number": attempt.attempt_number,
                            "entries": entries,
                            "complete": True,
                        }
                        manifest["digest"] = canonical_digest(manifest)
                        _, created = ingest_manifest(attempt, manifest)
                        assert created is True
                        # Guest exits only after manifest is committed so reconcile never
                        # observes exit_code=0 before manifest_acked=True.
                        provider.sandbox.process.command_exit_code = 0
                        provider.sandbox.process.command_status = "finished"

                    await asyncio.to_thread(_deliver_guest_results)
                    result = await asyncio.wait_for(handle.result(), timeout=15)
                    elapsed = time.monotonic() - t0
                    history = await handle.fetch_history()

        assert result == HostedHarnessGatewayOutput(str(run.id), "completed")
        # Real signal woke the 60s timer immediately in wall-clock time.
        assert elapsed < 15.0
        assert any(
            event.event_type == EventType.EVENT_TYPE_TIMER_CANCELED
            for event in history.events
        )
        assert provider.deleted is True
        assert len(uploaded_diag) == 1
        final_diag = json.loads(gzip.decompress(uploaded_diag[0]))
        assert final_diag["final"] is True
        assert final_diag["authored_files"] == ""

        def _assert_postgres_state() -> None:
            run.refresh_from_db()
            assert run.state == HostedHarnessJob.State.COMPLETED
            attempt = HostedHarnessAttempt.no_workspace_objects.get(job=run)
            assert attempt.state == HostedHarnessAttempt.State.COMPLETED
            assert attempt.terminal_event_received is True
            assert attempt.manifest_acked is True
            assert attempt.diagnostics_final is True
            assert attempt.cleanup_verified_at is not None

            test_exec = TestExecution.no_workspace_objects.get(id=run.test_execution_id)
            # With the real Temporal test server wired, ingest_result_receipt moves the
            # run out of transport statuses into EVALUATING and dispatches CSAT scoring
            # on the tasks_xl queue.
            assert test_exec.status == TestExecution.ExecutionStatus.EVALUATING
            assert test_exec.completed_calls == 1
            call = CallExecution.no_workspace_objects.get(
                id=execution.call_execution_id
            )
            assert call.status == CallExecution.CallStatus.COMPLETED
            receipt = HostedHarnessReceipt.no_workspace_objects.get(job=run)
            assert receipt.status == "passed"

        await asyncio.to_thread(_assert_postgres_state)
    finally:
        reset_client()
        await asyncio.to_thread(connections.close_all)
