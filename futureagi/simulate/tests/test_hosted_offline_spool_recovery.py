from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import tarfile
import threading
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from rest_framework.test import APIClient
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.models import HostedHarnessAttempt, HostedHarnessReceipt
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_harness_ingestion import ingest_result_receipt
from simulate.temporal.activities import hosted_harness_gateway
from simulate.temporal.activities.hosted_harness_gateway import (
    poll_hosted_harness_attempt,
    recover_hosted_harness_offline_delivery,
)
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessCancelWaitingInput,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryInput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessOfflineRecoveryInput,
    HostedHarnessOfflineRecoveryOutput,
    HostedHarnessPollOutput,
    HostedHarnessSlotAcquireInput,
    HostedHarnessSlotAcquireOutput,
)
from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
    HostedHarnessGatewayWorkflow,
)

BASE = "/simulate/api/harness/attempts"


def _payload(**overrides):
    value = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": 1,
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }
    value.update(overrides)
    return value


def _headers(capability):
    return {
        "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
        "HTTP_X_HARNESS_FENCE": capability.fence,
    }


def _build_spool_archive(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.django_db
def test_same_digest_receipt_replay_skips_reapply_unless_repair_requested(
    monkeypatch,
    organization,
):
    from simulate.services import hosted_harness_ingestion as ingestion

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="same-digest-noop-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    attempt = capability.attempt
    client = APIClient()
    provision = client.post(
        f"{BASE}/{attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Same digest replay",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "sc-1",
                    "name": "Caller",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    assert provision.status_code == 200
    provisioned = provision.json()["result"]
    scenario = provisioned["scenarios"][0]
    begin = client.post(
        f"{BASE}/{attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["sc-1"],
        },
        format="json",
        **_headers(capability),
    )
    assert begin.status_code == 200

    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": 1,
        "scenario_key": "sc-1",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": None,
        "status": "skipped",
        "sub_goals": [],
        "evaluations": [],
        "artifacts": [],
    }
    receipt["digest"] = canonical_digest(receipt)

    first, created = ingest_result_receipt(attempt, receipt, replay_usage=False)
    assert created is True

    apply_calls = 0
    count_calls = 0
    orig_apply = ingestion._apply_receipt_to_call
    orig_counts = ingestion.update_execution_counts

    def spy_apply(*args, **kwargs):
        nonlocal apply_calls
        apply_calls += 1
        return orig_apply(*args, **kwargs)

    def spy_counts(*args, **kwargs):
        nonlocal count_calls
        count_calls += 1
        return orig_counts(*args, **kwargs)

    monkeypatch.setattr(ingestion, "_apply_receipt_to_call", spy_apply)
    monkeypatch.setattr(ingestion, "update_execution_counts", spy_counts)

    second, created_again = ingest_result_receipt(
        attempt, receipt, replay_usage=False, repair_existing=False
    )
    assert created_again is False
    assert second.id == first.id
    assert apply_calls == 0
    assert count_calls == 0

    repaired, created_repair = ingest_result_receipt(
        attempt, receipt, replay_usage=False, repair_existing=True
    )
    assert created_repair is False
    assert repaired.id == first.id
    assert apply_calls == 1
    assert count_calls == 1
    assert HostedHarnessReceipt.no_workspace_objects.filter(job=job).count() == 1


def test_offline_spool_cursor_resumes_chunked_replay_without_replaying_earlier_entries(
    monkeypatch,
):
    a1 = b"artifact-one"
    a2 = b"artifact-two"
    d1 = hashlib.sha256(a1).hexdigest()
    d2 = hashlib.sha256(a2).hexdigest()
    files = {
        f"outbound-spool/artifacts/01-{d1}.json": json.dumps(
            {
                "digest": d1,
                "kind": "result",
                "size": len(a1),
                "content_type": "application/json",
                "scenario_key": "s1",
            }
        ).encode(),
        f"outbound-spool/artifacts/{d1}.bin": a1,
        f"outbound-spool/artifacts/02-{d2}.json": json.dumps(
            {
                "digest": d2,
                "kind": "result",
                "size": len(a2),
                "content_type": "application/json",
                "scenario_key": "s2",
            }
        ).encode(),
        f"outbound-spool/artifacts/{d2}.bin": a2,
        "outbound-spool/events.spool.jsonl": (
            b'{"sequence":1,"type":"progress"}\n'
            b'{"sequence":2,"type":"terminal","stage":"completed"}\n'
        ),
        "outbound-spool/receipts/01.json": b'{"digest":"r1","scenario_key":"s1"}',
        "outbound-spool/receipts/02.json": b'{"digest":"r2","scenario_key":"s2"}',
        "outbound-spool/manifest.json": b'{"digest":"m1"}',
    }
    gz_bytes = _build_spool_archive(files)

    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=lambda cmd, timeout=None: SimpleNamespace(exit_code=0)
        ),
        fs=SimpleNamespace(
            download_file_stream=lambda path, timeout=None: (
                gz_bytes[i : i + 128] for i in range(0, len(gz_bytes), 128)
            )
        ),
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=lambda *args, **kwargs: sandbox)

    attempt = SimpleNamespace(
        id="attempt-cursor-1",
        provider_ref="sandbox-cursor-1",
        terminal_event_received=False,
        manifest_acked=False,
        sandbox_runtime={},
        job=SimpleNamespace(max_artifact_bytes=16 * 1024 * 1024),
        refresh_from_db=lambda *args, **kwargs: None,
    )

    seen: list[tuple[str, str]] = []
    recovered_for_receipts: dict[str, list[str]] = {}
    heartbeats: list[dict] = []

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_artifact",
        lambda _attempt, **kwargs: seen.append(("artifact", kwargs["digest"])),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_event_batch",
        lambda _attempt, batch: seen.append(("events", str(len(batch)))),
    )

    def _rec(_attempt, receipt, **kwargs):
        assert kwargs.get("repair_existing") is False
        seen.append(("receipt", receipt["digest"]))
        recovered_for_receipts[receipt["digest"]] = list(
            kwargs.get("recovered_artifact_ids") or []
        )

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_result_receipt", _rec
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_manifest",
        lambda _attempt, manifest, **kwargs: seen.append(
            ("manifest", manifest["digest"])
        ),
    )

    c1, m1 = gateway.recover_offline_delivery_chunk(
        attempt, heartbeat=heartbeats.append, max_entries=2
    )
    assert (c1, m1) == (False, True)
    assert seen == [("artifact", d1), ("artifact", d2)]

    c2, m2 = gateway.recover_offline_delivery_chunk(
        attempt, heartbeat=heartbeats.append, max_entries=2
    )
    assert (c2, m2) == (False, True)
    assert seen == [
        ("artifact", d1),
        ("artifact", d2),
        ("events", "2"),
        ("receipt", "r1"),
    ]

    c3, m3 = gateway.recover_offline_delivery_chunk(
        attempt, heartbeat=heartbeats.append, max_entries=2
    )
    assert (c3, m3) == (True, False)
    assert seen == [
        ("artifact", d1),
        ("artifact", d2),
        ("events", "2"),
        ("receipt", "r1"),
        ("receipt", "r2"),
        ("manifest", "m1"),
    ]
    assert recovered_for_receipts == {"r1": [d1], "r2": [d2]}
    assert len(heartbeats) >= 6


def test_offline_spool_replay_honors_stop_event_and_saves_cursor(monkeypatch):
    files = {
        "outbound-spool/receipts/01.json": b'{"digest":"r1","scenario_key":"s1"}',
        "outbound-spool/receipts/02.json": b'{"digest":"r2","scenario_key":"s2"}',
        "outbound-spool/manifest.json": b'{"digest":"m1"}',
    }
    gz_bytes = _build_spool_archive(files)
    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=lambda cmd, timeout=None: SimpleNamespace(exit_code=0)
        ),
        fs=SimpleNamespace(
            download_file_stream=lambda path, timeout=None: (
                gz_bytes[i : i + 128] for i in range(0, len(gz_bytes), 128)
            )
        ),
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=lambda *args, **kwargs: sandbox)
    attempt = SimpleNamespace(
        id="attempt-stop-1",
        provider_ref="sandbox-stop-1",
        terminal_event_received=False,
        manifest_acked=False,
        sandbox_runtime={},
        job=SimpleNamespace(max_artifact_bytes=16 * 1024 * 1024),
        refresh_from_db=lambda *args, **kwargs: None,
    )
    stop_event = threading.Event()
    replayed: list[str] = []

    def _rec(_attempt, receipt, **kwargs):
        replayed.append(receipt["digest"])
        if receipt["digest"] == "r1":
            stop_event.set()

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_result_receipt", _rec
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_manifest",
        lambda _attempt, manifest, **kwargs: replayed.append("manifest"),
    )

    completed, has_more = gateway.recover_offline_delivery_chunk(
        attempt, stop_event=stop_event, max_entries=10
    )
    assert (completed, has_more) == (False, True)
    assert replayed == ["r1"]
    assert attempt.sandbox_runtime["offline_spool_cursor"]["last_receipt"] == (
        "outbound-spool/receipts/01.json"
    )

    stop_event.clear()
    completed2, has_more2 = gateway.recover_offline_delivery_chunk(
        attempt, stop_event=stop_event, max_entries=10
    )
    assert (completed2, has_more2) == (True, False)
    assert replayed == ["r1", "r2", "manifest"]


@pytest.mark.django_db(transaction=True)
def test_poll_defers_offline_recovery_and_activity_emits_heartbeats(
    monkeypatch,
    organization,
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="activity-heartbeat-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    attempt = capability.attempt
    attempt.provider_ref = "sandbox-hb-1"
    attempt.save(update_fields=["provider_ref", "updated_at"])

    files = {
        "outbound-spool/receipts/01.json": b'{"digest":"r1","scenario_key":"s1"}',
        "outbound-spool/receipts/02.json": b'{"digest":"r2","scenario_key":"s2"}',
        "outbound-spool/manifest.json": b'{"digest":"m1"}',
    }
    gz_bytes = _build_spool_archive(files)
    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=lambda cmd, timeout=None: SimpleNamespace(exit_code=0)
        ),
        fs=SimpleNamespace(
            download_file_stream=lambda path, timeout=None: (
                gz_bytes[i : i + 128] for i in range(0, len(gz_bytes), 128)
            )
        ),
    )

    monkeypatch.setattr(
        HostedHarnessGateway,
        "__init__",
        lambda self, *args, **kwargs: setattr(
            self, "client", SimpleNamespace(get=lambda *a, **k: sandbox)
        ),
    )
    monkeypatch.setattr(
        HostedHarnessGateway,
        "inspect",
        lambda self, att: {"running": False, "exit_code": 0, "state": "stopped"},
    )
    deleted: list[str] = []
    monkeypatch.setattr(
        HostedHarnessGateway,
        "_delete_and_record",
        lambda self, att: deleted.append(str(att.id)),
    )

    poll_env = ActivityEnvironment()
    poll_out = asyncio.run(
        poll_env.run(
            poll_hosted_harness_attempt,
            HostedHarnessAttemptInput(
                attempt_id=str(attempt.id), defer_offline_recovery=True
            ),
        )
    )
    assert poll_out.done is False
    assert poll_out.needs_offline_recovery is True
    assert deleted == []

    replayed: list[str] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_result_receipt",
        lambda _att, receipt, **kwargs: replayed.append(receipt["digest"]),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_manifest",
        lambda _att, manifest, **kwargs: replayed.append("manifest"),
    )

    heartbeats: list[dict] = []
    rec_env = ActivityEnvironment()
    rec_env.on_heartbeat = lambda *details: heartbeats.extend(details)
    chunk1 = asyncio.run(
        rec_env.run(
            recover_hosted_harness_offline_delivery,
            HostedHarnessOfflineRecoveryInput(
                attempt_id=str(attempt.id), max_entries=1
            ),
        )
    )
    assert chunk1 == HostedHarnessOfflineRecoveryOutput(completed=False, has_more=True)
    assert replayed == ["r1"]
    assert len(heartbeats) >= 1
    db_attempt = HostedHarnessAttempt.no_workspace_objects.get(id=attempt.id)
    assert db_attempt.sandbox_runtime["offline_spool_cursor"]["last_receipt"] == (
        "outbound-spool/receipts/01.json"
    )

    chunk2 = asyncio.run(
        rec_env.run(
            recover_hosted_harness_offline_delivery,
            HostedHarnessOfflineRecoveryInput(
                attempt_id=str(attempt.id), max_entries=5
            ),
        )
    )
    assert chunk2 == HostedHarnessOfflineRecoveryOutput(completed=True, has_more=False)
    assert replayed == ["r1", "r2", "manifest"]
    db_attempt.refresh_from_db()
    assert db_attempt.sandbox_runtime["offline_spool_cursor"]["completed"] is True


class ChunkedOfflineRecoveryActivities:
    def __init__(self, *, chunks_needed: int = 3) -> None:
        self.chunks_needed = chunks_needed
        self.poll_inputs: list[HostedHarnessAttemptInput] = []
        self.recovery_calls = 0
        self.cancel_calls = 0

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-1")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover_launch(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        return HostedHarnessLaunchOutput(attempt_id="attempt-large-spool")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        self.poll_inputs.append(input)
        if not input.skip_offline_recovery:
            assert input.defer_offline_recovery is True
            return HostedHarnessPollOutput(
                done=False, state="finalizing", needs_offline_recovery=True
            )
        return HostedHarnessPollOutput(done=True, state="completed")

    @activity.defn(name="recover_hosted_harness_offline_delivery")
    async def recover(
        self, input: HostedHarnessOfflineRecoveryInput
    ) -> HostedHarnessOfflineRecoveryOutput:
        assert input.attempt_id == "attempt-large-spool"
        self.recovery_calls += 1
        completed = self.recovery_calls >= self.chunks_needed
        return HostedHarnessOfflineRecoveryOutput(
            completed=completed, has_more=not completed
        )

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def cancel(
        self, _input: HostedHarnessAttemptInput
    ) -> HostedHarnessPollOutput:
        self.cancel_calls += 1
        return HostedHarnessPollOutput(done=True, state="canceled")


@pytest.mark.asyncio
async def test_gateway_workflow_runs_chunked_offline_recovery_before_cleanup(
    temporal_test_server_options,
):
    acts = ChunkedOfflineRecoveryActivities(chunks_needed=3)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[
                acts.acquire,
                acts.recover_launch,
                acts.cancel_waiting,
                acts.launch,
                acts.poll,
                acts.recover,
                acts.cancel,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-large-spool",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-offline-recovery-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.state == "completed"
    assert acts.recovery_calls == 3
    assert len(acts.poll_inputs) == 2
    assert acts.poll_inputs[0].defer_offline_recovery is True
    assert acts.poll_inputs[0].skip_offline_recovery is False
    assert acts.poll_inputs[1].skip_offline_recovery is True


@pytest.mark.asyncio
async def test_gateway_workflow_cancels_cleanly_during_chunked_offline_recovery(
    temporal_test_server_options,
):
    acts = ChunkedOfflineRecoveryActivities(chunks_needed=10)
    first_chunk_seen = asyncio.Event()

    orig_recover = acts.recover

    @activity.defn(name="recover_hosted_harness_offline_delivery")
    async def slow_recover(
        input: HostedHarnessOfflineRecoveryInput,
    ) -> HostedHarnessOfflineRecoveryOutput:
        out = await orig_recover(input)
        first_chunk_seen.set()
        return out

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[
                acts.acquire,
                acts.recover_launch,
                acts.cancel_waiting,
                acts.launch,
                acts.poll,
                slow_recover,
                acts.cancel,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-cancel-spool",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-offline-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await asyncio.wait_for(first_chunk_seen.wait(), timeout=10)
            await handle.signal(HostedHarnessGatewayWorkflow.cancel)
            result = await asyncio.wait_for(handle.result(), timeout=30)

    assert result.state == "canceled"
    assert acts.cancel_calls == 1
    assert acts.recovery_calls < 10


@pytest.mark.django_db(transaction=True)
def test_offline_recovery_activity_heartbeat_snapshot_is_thread_safe(
    monkeypatch,
    organization,
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="activity-hb-thread-safe-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    attempt = capability.attempt
    attempt.provider_ref = "sandbox-hb-stress"
    attempt.save(update_fields=["provider_ref", "updated_at"])

    seen_limits: list[int] = []

    def _stress_chunk(self, _att, *, heartbeat=None, max_entries=None, stop_event=None):
        seen_limits.append(int(max_entries))
        for idx in range(2000):
            if heartbeat is not None:
                heartbeat(
                    {"phase": "receipts", "processed": idx + 1, "entry": f"r-{idx}"}
                )
        return True, False

    monkeypatch.setattr(
        HostedHarnessGateway,
        "__init__",
        lambda self, *args, **kwargs: setattr(self, "client", SimpleNamespace()),
    )
    monkeypatch.setattr(
        HostedHarnessGateway,
        "recover_offline_delivery_chunk",
        _stress_chunk,
    )

    heartbeats: list[dict] = []
    rec_env = ActivityEnvironment()
    rec_env.on_heartbeat = lambda *details: heartbeats.extend(details)
    out = asyncio.run(
        rec_env.run(
            recover_hosted_harness_offline_delivery,
            HostedHarnessOfflineRecoveryInput(
                attempt_id=str(attempt.id), max_entries=0
            ),
        )
    )
    assert out == HostedHarnessOfflineRecoveryOutput(completed=True, has_more=False)
    assert seen_limits == [1]
    assert len(heartbeats) >= 1
    assert all(isinstance(hb, dict) and "phase" in hb for hb in heartbeats)


def _begun_text_scenario(organization, idempotency_key):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=idempotency_key
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    attempt = capability.attempt
    client = APIClient()
    provision = client.post(
        f"{BASE}/{attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Offline replay repair",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "sc-1",
                    "name": "Caller",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    assert provision.status_code == 200
    provisioned = provision.json()["result"]
    begin = client.post(
        f"{BASE}/{attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["sc-1"],
        },
        format="json",
        **_headers(capability),
    )
    assert begin.status_code == 200
    return job, attempt, provisioned["scenarios"][0]


def _signed_receipt(job, attempt, scenario, **overrides):
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": 1,
        "scenario_key": "sc-1",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": None,
        "status": "skipped",
        "sub_goals": [],
        "evaluations": [],
        "artifacts": [],
    }
    receipt.update(overrides)
    receipt["digest"] = canonical_digest(receipt)
    return receipt


def _scenario_call(job):
    from simulate.models import HostedHarnessExecution, HostedHarnessScenario

    execution = (
        HostedHarnessExecution.no_workspace_objects.select_related("call_execution")
        .filter(job=job, execution_key="sc-1")
        .first()
    )
    if execution is not None:
        return execution.call_execution
    return (
        HostedHarnessScenario.no_workspace_objects.select_related("call_execution")
        .get(job=job, scenario_key="sc-1")
        .call_execution
    )


def _count_applies(monkeypatch):
    from simulate.services import hosted_harness_ingestion as ingestion

    calls = []
    orig_apply = ingestion._apply_receipt_to_call

    def spy_apply(*args, **kwargs):
        calls.append(kwargs.get("recovered_artifact_ids"))
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(ingestion, "_apply_receipt_to_call", spy_apply)
    return calls


@pytest.mark.django_db
def test_same_digest_offline_replay_links_recovered_media(monkeypatch, organization):
    from simulate.models import HostedHarnessArtifact

    job, attempt, scenario = _begun_text_scenario(
        organization, "same-digest-recovered-media-key"
    )
    receipt = _signed_receipt(
        job,
        attempt,
        scenario,
        status="completed",
        call={
            "started_at": "2026-12-01T10:00:00+00:00",
            "ended_at": "2026-12-01T10:01:00+00:00",
            "duration_ms": 60000,
            "stop_reason": "completed",
            "recording_artifacts": [],
        },
    )
    # Delivered live: the recording upload was never acknowledged, so the
    # projection has no media link yet.
    _, created = ingest_result_receipt(attempt, receipt, replay_usage=False)
    assert created is True
    call = _scenario_call(job)
    call.refresh_from_db()
    assert "hosted_harness_recovered_artifact_ids" not in call.call_metadata
    assert "recording_customer" not in (
        call.call_metadata.get("hosted_harness_artifacts") or {}
    )

    # The offline spool later recovers the recording for that scenario.
    body = b"recovered-customer-audio"
    digest = hashlib.sha256(body).hexdigest()
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=digest,
        kind="recording_customer",
        size=len(body),
        content_type="audio/wav",
        object_key=f"harness/{job.id}/artifacts/{digest}",
        scenario_key="sc-1",
    )
    applies = _count_applies(monkeypatch)
    recovered = [f"sha256:{digest}"]

    _, created_again = ingest_result_receipt(
        attempt,
        receipt,
        recovered_artifact_ids=recovered,
        replay_usage=False,
        repair_existing=False,
    )
    assert created_again is False
    assert applies == [recovered]
    call.refresh_from_db()
    assert call.call_metadata["hosted_harness_recovered_artifact_ids"] == recovered
    linked = call.call_metadata["hosted_harness_artifacts"]["recording_customer"]
    assert linked["sha256"] == digest

    # Once linked, a further replay of the same spool is a no-op again.
    ingest_result_receipt(
        attempt,
        receipt,
        recovered_artifact_ids=list(recovered),
        replay_usage=False,
        repair_existing=False,
    )
    assert applies == [recovered]


@pytest.mark.django_db
def test_same_digest_offline_replay_repairs_late_voice_modality(
    monkeypatch, organization
):
    from simulate.models import CallExecution

    job, attempt, scenario = _begun_text_scenario(
        organization, "same-digest-late-voice-key"
    )
    receipt = _signed_receipt(job, attempt, scenario)
    _, created = ingest_result_receipt(attempt, receipt, replay_usage=False)
    assert created is True
    call = _scenario_call(job)
    call.refresh_from_db()
    assert call.simulation_call_type == CallExecution.SimulationCallType.TEXT

    applies = _count_applies(monkeypatch)
    # Nothing changed yet: replay stays a no-op.
    ingest_result_receipt(attempt, receipt, replay_usage=False, repair_existing=False)
    assert applies == []

    # A late contract authoring output resolves the scenario as voice.
    job.refresh_from_db()
    job.stage_outputs = list(job.stage_outputs or []) + [
        {"kind": "contract", "data": {"modality": "voice"}}
    ]
    job.save(update_fields=["stage_outputs"])

    ingest_result_receipt(attempt, receipt, replay_usage=False, repair_existing=False)
    assert len(applies) == 1
    call.refresh_from_db()
    assert call.simulation_call_type == CallExecution.SimulationCallType.VOICE


def _stub_offline_recovery_attempt(monkeypatch, chunk_fn) -> None:
    attempt = SimpleNamespace(id="attempt-race")
    manager = SimpleNamespace(
        select_related=lambda *_args, **_kwargs: SimpleNamespace(
            get=lambda **_kw: attempt
        )
    )
    monkeypatch.setattr(HostedHarnessAttempt, "no_workspace_objects", manager)
    monkeypatch.setattr(
        HostedHarnessGateway,
        "__init__",
        lambda self, *_args, **_kwargs: setattr(self, "client", SimpleNamespace()),
    )
    monkeypatch.setattr(
        HostedHarnessGateway,
        "recover_offline_delivery_chunk",
        chunk_fn,
    )


async def _run_with_deadline(coro: Any, timeout: float = 0.5) -> Any:
    outcome: asyncio.CancelledError | ApplicationError | None = None
    result: Any = None
    async with asyncio.timeout(timeout) as deadline:
        try:
            result = await coro
        except (asyncio.CancelledError, ApplicationError) as exc:
            outcome = exc
    if deadline.expired():
        raise TimeoutError("offline recovery activity did not finish in time")
    if outcome is not None:
        raise outcome
    return result


class _Py311WaitForAsyncioProxy:
    def __init__(self) -> None:
        self.wait_for_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def wait_for(self, fut: Any, timeout: float | None) -> Any:
        self.wait_for_calls += 1
        loop = asyncio.get_running_loop()
        if timeout is None:
            return await fut
        if timeout <= 0:
            task = asyncio.ensure_future(fut)
            if task.done():
                return task.result()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            try:
                return task.result()
            except asyncio.CancelledError as exc:
                raise TimeoutError from exc

        waiter = loop.create_future()

        def _release_waiter(*_args: Any) -> None:
            if not waiter.done():
                waiter.set_result(None)

        timeout_handle = loop.call_later(timeout, _release_waiter)
        task = asyncio.ensure_future(fut)
        task.add_done_callback(_release_waiter)
        try:
            try:
                await waiter
            except asyncio.CancelledError:
                if task.done():
                    return task.result()
                task.remove_done_callback(_release_waiter)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise
            if task.done():
                return task.result()
            task.remove_done_callback(_release_waiter)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            try:
                return task.result()
            except asyncio.CancelledError as exc:
                raise TimeoutError from exc
        finally:
            timeout_handle.cancel()


@pytest.mark.parametrize("yields_after_progress", [0, 1, 2, 3])
def test_offline_recovery_heartbeater_exits_on_same_tick_wakeup_and_cancel(
    monkeypatch,
    yields_after_progress,
):
    captured: dict[str, Any] = {}

    def _fake_chunk(self, _att, *, heartbeat=None, max_entries=None, stop_event=None):
        captured["stop_event"] = stop_event
        if heartbeat is not None:
            heartbeat({"phase": "manifest", "processed": 1})
        return True, False

    async def _fake_run_db(fn, *args, **kwargs):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        result = fn(*args, **kwargs)
        for _ in range(yields_after_progress):
            await asyncio.sleep(0)
        return result

    _stub_offline_recovery_attempt(monkeypatch, _fake_chunk)
    monkeypatch.setattr(hosted_harness_gateway, "_run_db", _fake_run_db)

    heartbeats: list[dict[str, Any]] = []
    rec_env = ActivityEnvironment()
    rec_env.on_heartbeat = lambda *details: heartbeats.extend(details)

    async def _exercise():
        return await _run_with_deadline(
            rec_env.run(
                recover_hosted_harness_offline_delivery,
                HostedHarnessOfflineRecoveryInput(attempt_id="attempt-race"),
            )
        )

    out = asyncio.run(_exercise())

    assert out == HostedHarnessOfflineRecoveryOutput(completed=True, has_more=False)
    assert len(heartbeats) >= 1
    assert captured["stop_event"].is_set() is True


@pytest.mark.parametrize("outcome", ["cancelled", "non_retryable_error"])
def test_offline_recovery_heartbeater_exits_on_cancel_and_error_after_progress(
    monkeypatch,
    outcome,
):
    captured: dict[str, Any] = {}

    def _fake_chunk(self, _att, *, heartbeat=None, max_entries=None, stop_event=None):
        captured["heartbeat"] = heartbeat
        captured["stop_event"] = stop_event
        if heartbeat is not None:
            heartbeat({"phase": "download", "received": 1024})
        if outcome == "non_retryable_error":
            raise HostedHarnessError(
                "offline_delivery_too_large",
                "too large",
                status_code=413,
                retryable=False,
            )
        return True, False

    async def _fake_run_db(fn, *args, **kwargs):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        try:
            result = fn(*args, **kwargs)
        except HostedHarnessError:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            raise
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return result

    _stub_offline_recovery_attempt(monkeypatch, _fake_chunk)
    monkeypatch.setattr(hosted_harness_gateway, "_run_db", _fake_run_db)

    heartbeats: list[dict[str, Any]] = []
    rec_env = ActivityEnvironment()
    rec_env.on_heartbeat = lambda *details: heartbeats.extend(details)

    async def _exercise():
        return await _run_with_deadline(
            rec_env.run(
                recover_hosted_harness_offline_delivery,
                HostedHarnessOfflineRecoveryInput(attempt_id="attempt-race"),
            )
        )

    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(_exercise())
    else:
        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(_exercise())
        assert exc_info.value.non_retryable is True
        assert exc_info.value.type == "offline_delivery_too_large"

    assert len(heartbeats) >= 1
    assert captured["stop_event"].is_set() is True
    captured["heartbeat"]({"phase": "late"})
    captured["stop_event"].clear()
    captured["heartbeat"]({"phase": "late_closed_loop"})


def test_offline_recovery_does_not_rely_on_py311_cancel_swallowing_wait_for(
    monkeypatch,
):
    proxy = _Py311WaitForAsyncioProxy()
    captured: dict[str, Any] = {}

    def _fake_chunk(self, _att, *, heartbeat=None, max_entries=None, stop_event=None):
        captured["stop_event"] = stop_event
        if heartbeat is not None:
            heartbeat({"phase": "manifest", "processed": 1})
        return True, False

    async def _fake_run_db(fn, *args, **kwargs):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        result = fn(*args, **kwargs)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return result

    _stub_offline_recovery_attempt(monkeypatch, _fake_chunk)
    monkeypatch.setattr(hosted_harness_gateway, "_run_db", _fake_run_db)
    monkeypatch.setattr(hosted_harness_gateway, "asyncio", proxy)

    heartbeats: list[dict[str, Any]] = []
    rec_env = ActivityEnvironment()
    rec_env.on_heartbeat = lambda *details: heartbeats.extend(details)

    async def _exercise():
        return await _run_with_deadline(
            rec_env.run(
                recover_hosted_harness_offline_delivery,
                HostedHarnessOfflineRecoveryInput(attempt_id="attempt-race"),
            )
        )

    out = asyncio.run(_exercise())

    assert out == HostedHarnessOfflineRecoveryOutput(completed=True, has_more=False)
    assert len(heartbeats) >= 1
    assert captured["stop_event"].is_set() is True
    assert proxy.wait_for_calls == 0


def test_offline_recovery_heartbeater_periodic_timeout_and_same_tick_expiry_cancel(
    monkeypatch,
):
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_OFFLINE_RECOVERY_HEARTBEAT_INTERVAL_SECONDS",
        0.0,
    )

    def _silent_chunk(self, _att, *, heartbeat=None, max_entries=None, stop_event=None):
        return True, False

    periodic_heartbeats: list[dict[str, Any]] = []

    async def _periodic_run_db(fn, *args, **kwargs):
        result = fn(*args, **kwargs)
        for _ in range(20):
            if len(periodic_heartbeats) >= 3:
                break
            await asyncio.sleep(0)
        return result

    _stub_offline_recovery_attempt(monkeypatch, _silent_chunk)
    monkeypatch.setattr(hosted_harness_gateway, "_run_db", _periodic_run_db)

    periodic_env = ActivityEnvironment()
    periodic_env.on_heartbeat = lambda *details: periodic_heartbeats.extend(details)

    async def _exercise_periodic():
        return await _run_with_deadline(
            periodic_env.run(
                recover_hosted_harness_offline_delivery,
                HostedHarnessOfflineRecoveryInput(attempt_id="attempt-race"),
            )
        )

    out = asyncio.run(_exercise_periodic())
    assert out == HostedHarnessOfflineRecoveryOutput(completed=True, has_more=False)
    assert len(periodic_heartbeats) >= 3

    def _run_expiry_race(yields: int) -> None:
        captured: dict[str, Any] = {}

        def _chunk(self, _att, *, heartbeat=None, max_entries=None, stop_event=None):
            captured["stop_event"] = stop_event
            return True, False

        async def _expiry_race_run_db(fn, *args, **kwargs):
            result = fn(*args, **kwargs)
            for _ in range(yields):
                await asyncio.sleep(0)
            return result

        _stub_offline_recovery_attempt(monkeypatch, _chunk)
        monkeypatch.setattr(hosted_harness_gateway, "_run_db", _expiry_race_run_db)

        race_heartbeats: list[dict[str, Any]] = []
        race_env = ActivityEnvironment()
        race_env.on_heartbeat = lambda *details: race_heartbeats.extend(details)

        async def _exercise_race():
            return await _run_with_deadline(
                race_env.run(
                    recover_hosted_harness_offline_delivery,
                    HostedHarnessOfflineRecoveryInput(attempt_id="attempt-race"),
                )
            )

        race_out = asyncio.run(_exercise_race())
        assert race_out == HostedHarnessOfflineRecoveryOutput(
            completed=True, has_more=False
        )
        assert len(race_heartbeats) >= 1
        assert captured["stop_event"].is_set() is True

    for yields in (1, 2):
        _run_expiry_race(yields)
