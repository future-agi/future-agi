"""Load, scale, reconnect, and query-budget tests for Simulation Live View (LV-Q4)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import aiohttp
import pytest
from asgiref.sync import sync_to_async
from channels.layers import channel_layers, get_channel_layer
from channels.routing import URLRouter
from django.core.cache import cache
from django.db import connection, connections
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import re_path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from simulate.constants.live_view import (
    AlkV14EventType,
    CallMonitorProvider,
    LiveRunStatus,
    LiveTurnRole,
    LiveViewEventType,
    LiveWsFrameType,
)
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
)
from simulate.models import TestExecution as SimulationTestExecution
from simulate.selectors.live_run import invalidate_live_run_snapshot
from simulate.serializers.live_view import LiveRunSnapshotSerializer
from simulate.services.hosted_harness import (
    AttemptCapability,
    canonical_digest,
    create_hosted_job,
    register_attempt,
)
from simulate.services.live_run_realtime import (
    LiveRunChannelMessageType,
    publish_live_run_events,
)
from sockets.consumers.live_run import LiveRunConsumer
from sockets.routing import websocket_urlpatterns
from tfc.constants.levels import Level
from tfc.middleware.jwt_auth import JWTAuthMiddleware
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

INGEST_P95_BUDGET_MS = 200.0
SNAPSHOT_P95_BUDGET_MS = 300.0
WARM_CACHE_BURST_P95_BUDGET_MS = 100.0

FULL_SCALE_SCENARIO_COUNT = 100
FULL_SCALE_TRIALS_PER_SCENARIO = 5
FULL_SCALE_TURN_ROUNDS = 6
FULL_SCALE_BATCH_SIZE = 36
FULL_SCALE_CALL_MONITOR_COUNT = 50
FULL_SCALE_RECEIPT_COUNT = 3
FULL_SCALE_GRADING_ONLY_COUNT = 97
FULL_SCALE_WS_SUBSCRIBERS = 200
FULL_SCALE_RECONNECTING_SUBSCRIBERS = 20
FULL_SCALE_TARGET_EVENTS_PER_SECOND = 260.0
FULL_SCALE_MIN_THROUGHPUT_EPS = 250.0  # 500 concurrent trials x 1 turn / 2 s
FULL_SCALE_MAX_STEADY_BACKLOG = 1000
FULL_SCALE_MIN_INGEST_BATCHES = 100
FULL_SCALE_MIN_CONCURRENT_SNAPSHOTS = 60
FULL_SCALE_MIN_CONCURRENT_SNAPSHOTS_PER_CLASS = 15
FULL_SCALE_WARM_CACHE_BURST_SAMPLES = 40
FULL_SCALE_MIN_TOTAL_SNAPSHOTS = 100
FULL_SCALE_MIN_CONCURRENT_TRIAL_EVIDENCE = 20
FULL_SCALE_HTTP_WORKERS = 4
FULL_SCALE_WS_WORKERS = 2
FULL_SCALE_FANOUT_TIMEOUT_SECONDS = 30.0

CI_SCALE_SCENARIO_COUNT = 4
CI_SCALE_TRIALS_PER_SCENARIO = 5
CI_SCALE_TURN_ROUNDS = 4
CI_SCALE_BATCH_SIZE = 10
CI_SCALE_CALL_MONITOR_COUNT = 4
CI_SCALE_RECEIPT_COUNT = 4
CI_SCALE_GRADING_ONLY_COUNT = 6
CI_SCALE_WS_SUBSCRIBERS = 10
CI_SCALE_RECONNECTING_SUBSCRIBERS = 4
CI_SCALE_MIN_CONCURRENT_SNAPSHOTS = 3
CI_SCALE_WARM_CACHE_BURST_SAMPLES = 5
CI_SCALE_MIN_CONCURRENT_TRIAL_EVIDENCE = 3
CI_SCALE_TARGET_EVENTS_PER_SECOND = 40.0
CI_SCALE_MAX_STEADY_BACKLOG = 60

EVENTS_PAGE_LIMIT = 500
INGEST_BATCH_MAX_QUERIES = 18
SYNTHETIC_PASSWORD = "Synthetic-lv-q4-load-password"
WS_APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


def percentile_ms(samples_ms: Sequence[float], quantile: float) -> float:
    """Compute linear-interpolated percentile (R-7) in milliseconds."""
    if not samples_ms:
        raise ValueError("samples_ms must not be empty.")
    if not 0.0 <= quantile <= 1.0:
        raise ValueError("quantile must be between 0.0 and 1.0 inclusive.")
    ordered = sorted(samples_ms)
    rank = (len(ordered) - 1) * quantile
    lower_index = int(rank)
    upper_index = min(lower_index + 1, len(ordered) - 1)
    fraction = rank - lower_index
    return (
        ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * fraction
    )


@dataclass(frozen=True)
class SeededLoadRun:
    organization: Organization
    workspace: Workspace
    user: User
    access_token: str
    job: HostedHarnessJob
    execution: SimulationTestExecution
    capability: AttemptCapability
    scenario_keys: tuple[str, ...]
    scenario_ids: tuple[uuid.UUID, ...]
    call_execution_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True)
class LoadRunMetrics:
    trial_count: int
    subscriber_count: int
    steady_subscriber_count: int
    reconnecting_subscriber_count: int
    total_live_events: int
    achieved_events_per_second: float
    concurrent_cold_snapshot_samples: int
    concurrent_warm_snapshot_samples: int
    concurrent_trial_evidence_samples: int
    receipts_ingested: int
    call_monitor_events_ingested: int
    scenario_grading_events_ingested: int
    max_steady_subscriber_backlog: int
    ingest_latencies_ms: tuple[float, ...]
    snapshot_cold_latencies_ms: tuple[float, ...]
    snapshot_warm_latencies_ms: tuple[float, ...]
    warm_cache_burst_latencies_ms: tuple[float, ...]
    trial_evidence_latencies_ms: tuple[float, ...]
    receipt_latencies_ms: tuple[float, ...]
    steady_subscribers_complete: int
    reconnected_subscribers_complete: int
    raw_rest_catchup_valid_count: int
    reconnect_overlapped_ingestion: bool
    min_missed_during_disconnect: int
    lost_events_count: int
    out_of_order_count: int

    @property
    def ingest_p50_ms(self) -> float:
        return percentile_ms(self.ingest_latencies_ms, 0.50)

    @property
    def ingest_p95_ms(self) -> float:
        return percentile_ms(self.ingest_latencies_ms, 0.95)

    @property
    def ingest_max_ms(self) -> float:
        return max(self.ingest_latencies_ms)

    @property
    def snapshot_cold_p50_ms(self) -> float:
        return percentile_ms(self.snapshot_cold_latencies_ms, 0.50)

    @property
    def snapshot_cold_p95_ms(self) -> float:
        return percentile_ms(self.snapshot_cold_latencies_ms, 0.95)

    @property
    def snapshot_warm_p50_ms(self) -> float:
        return percentile_ms(self.snapshot_warm_latencies_ms, 0.50)

    @property
    def snapshot_warm_p95_ms(self) -> float:
        return percentile_ms(self.snapshot_warm_latencies_ms, 0.95)

    @property
    def concurrent_total_snapshot_samples(self) -> int:
        return (
            self.concurrent_cold_snapshot_samples
            + self.concurrent_warm_snapshot_samples
        )

    @property
    def warm_cache_burst_samples(self) -> int:
        return len(self.warm_cache_burst_latencies_ms)

    @property
    def warm_cache_burst_p50_ms(self) -> float:
        return percentile_ms(self.warm_cache_burst_latencies_ms, 0.50)

    @property
    def warm_cache_burst_p95_ms(self) -> float:
        return percentile_ms(self.warm_cache_burst_latencies_ms, 0.95)

    @property
    def total_snapshot_samples(self) -> int:
        return self.concurrent_total_snapshot_samples + self.warm_cache_burst_samples

    @property
    def trial_evidence_p95_ms(self) -> float:
        return percentile_ms(self.trial_evidence_latencies_ms, 0.95)

    @property
    def receipt_p95_ms(self) -> float:
        return percentile_ms(self.receipt_latencies_ms, 0.95)


@dataclass
class _SubscriberState:
    communicator: WebsocketCommunicator
    drain_task: asyncio.Task[None] | None = None
    applied_seqs: list[int] = field(default_factory=list)
    last_applied_seq: int = 0
    last_ws_seq: int = 0
    out_of_order_count: int = 0
    buffering_ws_for_catchup: bool = False
    pending_ws_buffer: list[int] = field(default_factory=list)
    disconnect_at_seq: int = 0
    raw_rest_catchup_seqs: list[int] = field(default_factory=list)
    raw_rest_strictly_increasing: bool = False
    reconnect_started_ingest_seq: int = 0
    reconnect_finished_ingest_seq: int = 0
    overlapping_ws_buffered_count: int = 0


def _build_job_payload(*, trial_count: int) -> dict[str, Any]:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": trial_count,
        "seed": 42,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 4,
            "memory_mb": 8192,
            "parallelism": 10,
            "concurrency_weight": 1,
            "max_duration_seconds": 3600,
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


def seed_hosted_load_run(
    *,
    scenario_count: int,
    trials_per_scenario: int,
) -> SeededLoadRun:
    """Create a tenant, hosted job, attempt, and bulk-seeded trials for load tests."""
    suffix = uuid.uuid4().hex[:10]
    total_trials = scenario_count * trials_per_scenario
    organization = Organization.objects.create(name=f"Synthetic Load Tenant {suffix}")
    set_workspace_context(organization=organization)
    try:
        user = User.objects.create_user(
            email=f"load-owner-{suffix}@example.invalid",
            password=SYNTHETIC_PASSWORD,
            name="Synthetic Load Owner",
            organization=organization,
            organization_role="Owner",
        )
        workspace = Workspace.no_workspace_objects.create(
            name="Default Workspace",
            organization=organization,
            created_by=user,
            is_active=True,
            is_default=True,
        )
        membership = OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=organization,
            role="Owner",
            level=Level.OWNER,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            organization_membership=membership,
            role="Workspace Admin",
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )
        set_workspace_context(organization=organization, workspace=workspace)

        job, _ = create_hosted_job(
            organization,
            _build_job_payload(trial_count=total_trials),
            idempotency_key=f"live-load-{suffix}",
            workspace=workspace,
        )
        capability = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref=f"sandbox-load-{suffix}",
        )
        run_test = RunTest.no_workspace_objects.create(
            name=f"Live Load Run {suffix}",
            organization=organization,
            workspace=workspace,
        )
        execution = SimulationTestExecution.no_workspace_objects.create(
            run_test=run_test,
            status=SimulationTestExecution.ExecutionStatus.RUNNING,
            started_at=timezone.now(),
            total_scenarios=scenario_count,
            total_calls=total_trials,
        )
        job.run_test = run_test
        job.test_execution = execution
        job.state = HostedHarnessJob.State.RUNNING
        job.save(update_fields=["run_test", "test_execution", "state", "updated_at"])

        scenarios = Scenarios.no_workspace_objects.bulk_create(
            [
                Scenarios(
                    organization=organization,
                    workspace=workspace,
                    name=f"Load Scenario {scenario_index:03d}",
                    description=f"Synthetic load scenario {scenario_index:03d}",
                    source="synthetic",
                )
                for scenario_index in range(scenario_count)
            ]
        )
        harness_scenarios = HostedHarnessScenario.no_workspace_objects.bulk_create(
            [
                HostedHarnessScenario(
                    job=job,
                    scenario_key=f"scenario-{scenario_index:03d}",
                    number=scenario_index + 1,
                    scenario=scenarios[scenario_index],
                )
                for scenario_index in range(scenario_count)
            ]
        )

        call_rows: list[CallExecution] = []
        execution_specs: list[tuple[int, int, str]] = []
        for scenario_index in range(scenario_count):
            for trial_index in range(1, trials_per_scenario + 1):
                execution_key = f"scenario-{scenario_index:03d}__t{trial_index}"
                execution_specs.append((scenario_index, trial_index, execution_key))
                call_rows.append(
                    CallExecution(
                        test_execution=execution,
                        scenario=scenarios[scenario_index],
                        status=CallExecution.CallStatus.PENDING,
                        call_metadata={
                            "harness_scenario_key": execution_key,
                            "harness_trial_index": trial_index,
                        },
                    )
                )
        created_calls = CallExecution.no_workspace_objects.bulk_create(call_rows)
        HostedHarnessExecution.no_workspace_objects.bulk_create(
            [
                HostedHarnessExecution(
                    job=job,
                    source_scenario=harness_scenarios[scenario_index],
                    execution_key=execution_key,
                    trial_index=trial_index,
                    call_execution=created_calls[row_index],
                )
                for row_index, (
                    scenario_index,
                    trial_index,
                    execution_key,
                ) in enumerate(execution_specs)
            ]
        )
        access_token = str(issue_tokens(user)["access"])
        return SeededLoadRun(
            organization=organization,
            workspace=workspace,
            user=user,
            access_token=access_token,
            job=job,
            execution=execution,
            capability=capability,
            scenario_keys=tuple(key for _, _, key in execution_specs),
            scenario_ids=tuple(
                scenarios[scenario_index].id for scenario_index, _, _ in execution_specs
            ),
            call_execution_ids=tuple(call.id for call in created_calls),
        )
    finally:
        clear_workspace_context()


def build_signed_event(
    attempt: HostedHarnessAttempt,
    *,
    sequence: int,
    event_type: str,
    payload: dict[str, Any],
    stage: str = "running",
    event_id: str | None = None,
    emitted_at: datetime | None = None,
) -> dict[str, Any]:
    timestamp = (
        (emitted_at or datetime.now(UTC))
        .astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z")
    )
    return {
        "event_id": event_id or f"evt_{attempt.id.hex[:8]}_{sequence:06d}",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": timestamp,
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def build_turn_payload(
    *,
    scenario_key: str,
    turn_number: int,
    role: LiveTurnRole | None = None,
    handoff: dict[str, str] | None = None,
) -> dict[str, Any]:
    resolved_role = role or (
        LiveTurnRole.CALLER if turn_number % 2 == 1 else LiveTurnRole.AGENT
    )
    if resolved_role == LiveTurnRole.CALLER:
        utterance = (
            f"Hi, I am calling about order ORD-{turn_number:04d} for {scenario_key}. "
            "The replacement unit arrived with a cracked housing and I was also billed twice "
            "on my monthly statement. Could you confirm the refund status and email a receipt?"
        )
        tool_calls: list[dict[str, Any]] = []
    else:
        utterance = (
            f"Thanks for confirming those details for {scenario_key} on turn {turn_number}. "
            "I reviewed your account ledger, verified the duplicate charge, and queued a "
            "replacement shipment with expedited delivery plus a refund confirmation email."
        )
        tool_calls = (
            [
                {
                    "id": f"tc-{scenario_key}-t{turn_number}",
                    "name": "lookup_order_and_billing",
                    "status": "ok",
                    "latency_ms": 115,
                    "args_preview": json.dumps(
                        {"order_id": f"ORD-{turn_number:04d}", "scenario": scenario_key}
                    ),
                    "result_preview": json.dumps(
                        {
                            "duplicate_charge": True,
                            "refund_eligible": True,
                            "shipment": "SHP-4092",
                        }
                    ),
                }
            ]
            if turn_number % 4 == 0
            else []
        )
    return {
        "scenario_key": scenario_key,
        "turn": turn_number,
        "role": resolved_role.value,
        "participant": resolved_role.value,
        "start_ms": turn_number * 2000,
        "end_ms": turn_number * 2000 + 1450,
        "text": utterance,
        "truncated": False,
        "interrupted": False,
        "tool_calls": tool_calls,
        "handoff": handoff,
    }


def build_call_monitor_payload(
    *,
    scenario_key: str,
    trial_index: int,
    expires_at: datetime,
) -> dict[str, Any]:
    return {
        "scenario_key": scenario_key,
        "provider": CallMonitorProvider.VAPI.value,
        "listen_url": (
            f"wss://monitor.vapi.ai/calls/{scenario_key}/listen?sig=load-secret-{trial_index:04d}"
        ),
        "expires_at": expires_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }


def build_signed_result_receipt(
    attempt: HostedHarnessAttempt,
    *,
    scenario_key: str,
    scenario_id: uuid.UUID,
    world_index: int,
    passed: bool,
    turns_count: int,
) -> dict[str, Any]:
    ended_at = datetime.now(UTC)
    started_at = ended_at - timedelta(seconds=18)
    status_value = "passed" if passed else "failed"
    body: dict[str, Any] = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": scenario_key,
        "scenario_id": str(scenario_id),
        "scenario_attempt": 1,
        "world_index": world_index % 8,
        "status": status_value,
        "sub_goals": [
            {
                "name": "verify_duplicate_charge_refund",
                "held": passed,
                "judged": True,
                "verdict": "pass" if passed else "fail",
                "reason": (
                    "Verified duplicate charge and confirmed refund window clearly."
                    if passed
                    else "Agent omitted expedited replacement confirmation details."
                ),
                "evidence": ["transcript", "tool_calls"],
            }
        ],
        "evaluations": [
            {
                "name": "policy_adherence",
                "kind": "checkpoint",
                "passed": passed,
                "reason": "Checked billing policy and replacement eligibility.",
            }
        ],
        "call": {
            "started_at": started_at.isoformat().replace("+00:00", "Z"),
            "ended_at": ended_at.isoformat().replace("+00:00", "Z"),
            "duration_ms": 18_000,
            "turns": turns_count,
            "recording_artifacts": [],
            "stop_reason": "script_completed",
            "script_completed": True,
            "target_metrics": {
                "provider": "vapi",
                "provider_call_id": f"vapi-load-{scenario_key}",
                "provider_end_reason": "assistant-ended-call",
                "cost_cents": 6,
            },
        },
        "failure": None,
    }
    body["digest"] = canonical_digest(body)
    return body


@dataclass(frozen=True)
class _LoadStreamPlan:
    warmup_heartbeat: dict[str, Any]
    scheduled_batches: list[list[dict[str, Any]]]
    scheduled_receipts: list[tuple[int, dict[str, Any]]]
    phase_one_end_seq: int
    reconnect_trigger_seq: int
    receipt_trigger_seq: int
    total_live_events: int
    call_monitor_count: int
    scenario_grading_count: int
    expected_done_count: int
    expected_passed_count: int
    expected_failed_count: int
    expected_grading_count: int
    expected_running_count: int


def _build_realistic_load_stream(
    seeded: SeededLoadRun,
    *,
    turn_rounds: int,
    batch_size: int,
    call_monitor_count: int,
    receipt_count: int,
    grading_only_count: int,
) -> _LoadStreamPlan:
    trial_count = len(seeded.scenario_keys)
    if receipt_count + grading_only_count >= trial_count:
        raise ValueError(
            "receipt_count + grading_only_count must stay below trial_count so the run remains live."
        )
    expires_at = datetime.now(UTC) + timedelta(minutes=10)
    sequence = 1
    warmup_heartbeat = build_signed_event(
        seeded.capability.attempt,
        sequence=sequence,
        event_type=AlkV14EventType.HEARTBEAT.value,
        payload={"active": [], "queued": trial_count},
    )

    cohort_a_keys = seeded.scenario_keys[:receipt_count]
    cohort_a_set = set(cohort_a_keys)
    cohort_b_keys = seeded.scenario_keys[receipt_count:]
    cohort_b_grading_keys = set(cohort_b_keys[:grading_only_count])

    # Partition trials into rolling concurrency waves so startups (scenario_started +
    # call_monitor), mid-call turns, and scenario_grading interleave realistically
    # across the stream rather than bursting all 500 startups into pure opening batches.
    # Cohort A occupies the opening wave(s) so its trials reach scenario_grading
    # mid-run and stream POST /results/ receipts concurrently with active ingestion.
    wave_size = max(1, min(25, max(receipt_count, trial_count // 20)))
    monitored_start = min(wave_size, max(0, trial_count - call_monitor_count))
    monitored_indices = set(
        range(monitored_start, min(trial_count, monitored_start + call_monitor_count))
    )
    waves: list[list[tuple[int, str]]] = []
    indexed_keys = list(enumerate(seeded.scenario_keys))
    for offset in range(0, trial_count, wave_size):
        waves.append(indexed_keys[offset : offset + wave_size])
    wave_count = len(waves)

    # First wave index containing the last Cohort A trial.
    last_cohort_a_wave = (
        max(
            wave_idx
            for wave_idx, entries in enumerate(waves)
            if any(key in cohort_a_set for _, key in entries)
        )
        if cohort_a_set
        else 0
    )

    raw_items: list[tuple[str, dict[str, Any]]] = []
    receipt_trigger_index: int | None = None
    active_keys: list[str] = []
    queued_remaining = trial_count

    total_ticks = wave_count + turn_rounds + 1
    for tick in range(total_ticks):
        startup_pairs: list[tuple[int, str]] = waves[tick] if tick < wave_count else []
        if startup_pairs:
            queued_remaining -= len(startup_pairs)
            active_keys.extend(key for _, key in startup_pairs)

        turn_items: list[tuple[str, dict[str, Any]]] = []
        grading_items: list[tuple[str, dict[str, Any]]] = []

        for wave_idx in range(min(tick, wave_count)):
            turn_num = tick - wave_idx
            if 1 <= turn_num <= turn_rounds:
                for _, scenario_key in waves[wave_idx]:
                    if scenario_key in cohort_a_set and turn_num == turn_rounds:
                        continue
                    turn_items.append(
                        (
                            AlkV14EventType.SCENARIO_TURN.value,
                            build_turn_payload(
                                scenario_key=scenario_key,
                                turn_number=turn_num,
                            ),
                        )
                    )
            if turn_num == turn_rounds:
                for _, scenario_key in waves[wave_idx]:
                    if scenario_key in cohort_a_set:
                        grading_items.append(
                            (
                                AlkV14EventType.SCENARIO_GRADING.value,
                                {"scenario_key": scenario_key},
                            )
                        )
            elif turn_num == turn_rounds + 1:
                for _, scenario_key in waves[wave_idx]:
                    if scenario_key in cohort_b_grading_keys:
                        grading_items.append(
                            (
                                AlkV14EventType.SCENARIO_GRADING.value,
                                {"scenario_key": scenario_key},
                            )
                        )

        # Spread this tick's startup pairs evenly among this tick's turn/grading events
        # so every batch reflects a realistic mixed workload instead of call_monitor bursts.
        other_items = [*turn_items, *grading_items]
        if startup_pairs and other_items:
            stride = max(1, len(other_items) // len(startup_pairs))
            startup_cursor = 0
            for other_idx, item in enumerate(other_items):
                if startup_cursor < len(startup_pairs) and other_idx % stride == 0:
                    trial_idx, scenario_key = startup_pairs[startup_cursor]
                    startup_cursor += 1
                    raw_items.append(
                        (
                            LiveViewEventType.SCENARIO_STARTED.value,
                            {"scenario_key": scenario_key},
                        )
                    )
                    if trial_idx in monitored_indices:
                        raw_items.append(
                            (
                                AlkV14EventType.CALL_MONITOR.value,
                                build_call_monitor_payload(
                                    scenario_key=scenario_key,
                                    trial_index=trial_idx,
                                    expires_at=expires_at,
                                ),
                            )
                        )
                raw_items.append(item)
            while startup_cursor < len(startup_pairs):
                trial_idx, scenario_key = startup_pairs[startup_cursor]
                startup_cursor += 1
                raw_items.append(
                    (
                        LiveViewEventType.SCENARIO_STARTED.value,
                        {"scenario_key": scenario_key},
                    )
                )
                if trial_idx in monitored_indices:
                    raw_items.append(
                        (
                            AlkV14EventType.CALL_MONITOR.value,
                            build_call_monitor_payload(
                                scenario_key=scenario_key,
                                trial_index=trial_idx,
                                expires_at=expires_at,
                            ),
                        )
                    )
        else:
            for trial_idx, scenario_key in startup_pairs:
                raw_items.append(
                    (
                        LiveViewEventType.SCENARIO_STARTED.value,
                        {"scenario_key": scenario_key},
                    )
                )
                if trial_idx in monitored_indices:
                    raw_items.append(
                        (
                            AlkV14EventType.CALL_MONITOR.value,
                            build_call_monitor_payload(
                                scenario_key=scenario_key,
                                trial_index=trial_idx,
                                expires_at=expires_at,
                            ),
                        )
                    )
            raw_items.extend(other_items)

        if startup_pairs or other_items:
            raw_items.append(
                (
                    AlkV14EventType.HEARTBEAT.value,
                    {
                        "active": active_keys[:64],
                        "queued": max(0, queued_remaining),
                    },
                )
            )
        if tick == last_cohort_a_wave + turn_rounds and receipt_trigger_index is None:
            receipt_trigger_index = len(raw_items)

    stream_events: list[dict[str, Any]] = []
    grading_seq_by_key: dict[str, int] = {}
    for event_type, payload in raw_items:
        sequence += 1
        if event_type == AlkV14EventType.SCENARIO_GRADING.value:
            grading_seq_by_key[str(payload["scenario_key"])] = sequence
        stream_events.append(
            build_signed_event(
                seeded.capability.attempt,
                sequence=sequence,
                event_type=event_type,
                payload=payload,
            )
        )

    total_live_events = sequence
    phase_one_end_seq = 1 + max(batch_size, int(len(stream_events) * 0.22))
    reconnect_trigger_seq = 1 + max(
        phase_one_end_seq - 1 + batch_size,
        int(len(stream_events) * 0.34),
    )
    receipt_trigger_seq = (
        1 + receipt_trigger_index
        if receipt_trigger_index is not None
        else 1 + int(len(stream_events) * 0.45)
    )
    scheduled_batches = [
        stream_events[offset : offset + batch_size]
        for offset in range(0, len(stream_events), batch_size)
    ]

    scheduled_receipts: list[tuple[int, dict[str, Any]]] = []
    expected_passed_count = 0
    expected_failed_count = 0
    for idx, scenario_key in enumerate(cohort_a_keys):
        passed = idx % 5 != 0
        if passed:
            expected_passed_count += 1
        else:
            expected_failed_count += 1
        scheduled_receipts.append(
            (
                grading_seq_by_key[scenario_key],
                build_signed_result_receipt(
                    seeded.capability.attempt,
                    scenario_key=scenario_key,
                    scenario_id=seeded.scenario_ids[idx],
                    world_index=idx,
                    passed=passed,
                    turns_count=turn_rounds - 1,
                ),
            )
        )
    scheduled_receipts.sort(key=lambda item: item[0])

    return _LoadStreamPlan(
        warmup_heartbeat=warmup_heartbeat,
        scheduled_batches=scheduled_batches,
        scheduled_receipts=scheduled_receipts,
        phase_one_end_seq=phase_one_end_seq,
        reconnect_trigger_seq=reconnect_trigger_seq,
        receipt_trigger_seq=receipt_trigger_seq,
        total_live_events=total_live_events,
        call_monitor_count=len(monitored_indices),
        scenario_grading_count=len(cohort_a_keys) + len(cohort_b_grading_keys),
        expected_done_count=len(cohort_a_keys),
        expected_passed_count=expected_passed_count,
        expected_failed_count=expected_failed_count,
        expected_grading_count=len(cohort_b_grading_keys),
        expected_running_count=len(cohort_b_keys) - len(cohort_b_grading_keys),
    )


def _attempt_headers(capability: AttemptCapability) -> dict[str, Any]:
    return {
        "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
        "HTTP_X_HARNESS_FENCE": capability.fence,
    }


def _ingest_events_url(attempt_id: uuid.UUID) -> str:
    return f"/simulate/api/harness/attempts/{attempt_id}/events/"


def _ingest_results_url(attempt_id: uuid.UUID) -> str:
    return f"/simulate/api/harness/attempts/{attempt_id}/results/"


def _live_snapshot_url(execution_id: uuid.UUID) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/live/"


def _live_trial_evidence_url(
    execution_id: uuid.UUID, call_execution_id: uuid.UUID
) -> str:
    return (
        f"/simulate/v3/test-executions/{execution_id}/live/trials/{call_execution_id}/"
    )


def _live_events_url(execution_id: uuid.UUID) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/live/events/"


def _live_ws_path(execution_id: uuid.UUID) -> str:
    return f"/ws/simulate/runs/{execution_id}/"


def _live_ws_subprotocols(access_token: str) -> list[str]:
    return ["fi.auth.v1", f"bearer.{quote(access_token, safe='')}"]


def _build_redis_layer_and_cache(
    prefix: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:16379/0")
    channel_layer_config = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                "hosts": [redis_url],
                "prefix": prefix,
                "expiry": 300,
                "capacity": 1500,
            },
        }
    }
    cache_config = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": redis_url,
            "KEY_PREFIX": prefix,
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
        }
    }
    return channel_layer_config, cache_config


def _drain_subscriber_loop(
    state: _SubscriberState,
    parsed_frame_cache: dict[int, tuple[str, str | None, int | None]],
) -> asyncio.Task[None]:
    async def _runner() -> None:
        # Read from output_queue directly so idle periods never invoke
        # ApplicationCommunicator.receive_output timeout cancellation.
        while True:
            raw_message = await state.communicator.output_queue.get()
            if raw_message.get("type") != "websocket.send":
                if raw_message.get("type") == "websocket.close":
                    return
                continue
            text_payload = raw_message.get("text")
            if not isinstance(text_payload, str):
                continue
            payload_id = id(text_payload)
            cached = parsed_frame_cache.get(payload_id)
            if cached is not None and cached[0] is text_payload:
                frame_type, seq = cached[1], cached[2]
            else:
                frame = json.loads(text_payload)
                frame_type = frame.get("type")
                seq = frame.get("seq")
                if len(parsed_frame_cache) > 512:
                    parsed_frame_cache.clear()
                parsed_frame_cache[payload_id] = (text_payload, frame_type, seq)
            if frame_type != LiveWsFrameType.EVENT.value or not isinstance(seq, int):
                continue
            if seq <= state.last_ws_seq:
                state.out_of_order_count += 1
            state.last_ws_seq = seq
            if state.buffering_ws_for_catchup:
                state.pending_ws_buffer.append(seq)
            elif seq > state.last_applied_seq:
                state.applied_seqs.append(seq)
                state.last_applied_seq = seq

    return asyncio.create_task(_runner())


async def _stop_drain_tasks(states: Sequence[_SubscriberState]) -> None:
    tasks = [state.drain_task for state in states if state.drain_task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    for state in states:
        state.drain_task = None


async def _disconnect_subscribers(states: Sequence[_SubscriberState]) -> None:
    await _stop_drain_tasks(states)
    if states:
        await asyncio.gather(
            *(state.communicator.disconnect() for state in states),
            return_exceptions=True,
        )


def _fetch_all_events_after(
    *,
    user: User,
    workspace: Workspace,
    execution_id: uuid.UUID,
    after_seq: int,
    close_connections: bool = False,
) -> list[int]:
    try:
        client = APIClient()
        client.force_authenticate(user=user)
        url = _live_events_url(execution_id)
        cursor = str(after_seq) if after_seq > 0 else ""
        collected_seqs: list[int] = []
        while True:
            params: dict[str, Any] = {"limit": EVENTS_PAGE_LIMIT}
            if cursor:
                params["after"] = cursor
            response = client.get(
                url,
                params,
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )
            assert response.status_code == 200, response.content[:300]
            body = response.json()
            page_events = body["events"]
            collected_seqs.extend(item["seq"] for item in page_events)
            if not body["has_more"]:
                break
            assert body["cursor"] != cursor, "cursor must advance when has_more is True"
            cursor = body["cursor"]
        return collected_seqs
    finally:
        if close_connections:
            connections.close_all()


def _is_strictly_increasing(sequences: Sequence[int]) -> bool:
    return all(
        left < right for left, right in zip(sequences, sequences[1:], strict=False)
    )


async def run_live_view_load_scenario(
    *,
    scenario_count: int,
    trials_per_scenario: int,
    turn_rounds: int,
    batch_size: int,
    subscriber_count: int,
    reconnecting_subscriber_count: int,
    target_events_per_second: float,
    call_monitor_count: int = CI_SCALE_CALL_MONITOR_COUNT,
    receipt_count: int = CI_SCALE_RECEIPT_COUNT,
    grading_only_count: int = CI_SCALE_GRADING_ONLY_COUNT,
    warm_cache_burst_count: int = CI_SCALE_WARM_CACHE_BURST_SAMPLES,
    fanout_timeout_seconds: float = FULL_SCALE_FANOUT_TIMEOUT_SECONDS,
) -> LoadRunMetrics:
    """Execute concurrent sustained-rate ingestion, snapshot, and 200-WS reconnect load."""
    if not 0 < reconnecting_subscriber_count < subscriber_count:
        raise ValueError(
            "reconnecting_subscriber_count must be between 1 and subscriber_count - 1."
        )
    if turn_rounds < 3:
        raise ValueError(
            "turn_rounds must be at least 3 to exercise mid-stream reconnect."
        )
    if target_events_per_second <= 0.0:
        raise ValueError("target_events_per_second must be positive.")

    redis_prefix = f"lv-q4-{uuid.uuid4().hex[:8]}"
    channel_layer_config, cache_config = _build_redis_layer_and_cache(redis_prefix)

    with (
        override_settings(
            CHANNEL_LAYERS=channel_layer_config,
            CACHES=cache_config,
            SIMULATE_LIVE_VIEW_ENABLED=True,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
            LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED=True,
            SOCKET_MEMBERSHIP_REVALIDATE_SECONDS=300,
        ),
        patch(
            "tfc.temporal.drop_in.runner.start_activity",
            return_value="load-test-activity-stub",
        ),
    ):
        channel_layers._backends = {}
        seeded = await sync_to_async(seed_hosted_load_run)(
            scenario_count=scenario_count,
            trials_per_scenario=trials_per_scenario,
        )
        trial_count = len(seeded.scenario_keys)
        steady_count = subscriber_count - reconnecting_subscriber_count
        ws_path = _live_ws_path(seeded.execution.id)
        ws_subprotocols = _live_ws_subprotocols(seeded.access_token)
        ingest_url = _ingest_events_url(seeded.capability.attempt.id)
        results_url = _ingest_results_url(seeded.capability.attempt.id)
        ingest_headers = _attempt_headers(seeded.capability)
        snapshot_url = _live_snapshot_url(seeded.execution.id)

        stream_plan = _build_realistic_load_stream(
            seeded,
            turn_rounds=turn_rounds,
            batch_size=batch_size,
            call_monitor_count=call_monitor_count,
            receipt_count=receipt_count,
            grading_only_count=grading_only_count,
        )
        warmup_heartbeat = stream_plan.warmup_heartbeat
        scheduled_batches = stream_plan.scheduled_batches
        phase_one_end_seq = stream_plan.phase_one_end_seq
        reconnect_trigger_seq = stream_plan.reconnect_trigger_seq
        total_live_events = stream_plan.total_live_events
        timed_event_count = total_live_events - 1

        subscribers: list[_SubscriberState] = []
        producer_executor = ThreadPoolExecutor(max_workers=1)
        snapshot_executor = ThreadPoolExecutor(max_workers=1)
        evidence_executor = ThreadPoolExecutor(max_workers=1)
        receipt_executor = ThreadPoolExecutor(max_workers=1)
        rest_executor = ThreadPoolExecutor(max_workers=4)
        loop = asyncio.get_running_loop()
        try:
            communicators = [
                WebsocketCommunicator(
                    WS_APPLICATION, ws_path, subprotocols=ws_subprotocols
                )
                for _ in range(subscriber_count)
            ]
            connect_results = await asyncio.gather(
                *(communicator.connect(timeout=30) for communicator in communicators)
            )
            assert all(connected for connected, _ in connect_results), (
                f"Failed to connect all {subscriber_count} WS subscribers"
            )
            parsed_frame_cache: dict[int, tuple[str, str | None, int | None]] = {}
            subscribers = [
                _SubscriberState(communicator=communicator)
                for communicator in communicators
            ]
            for subscriber in subscribers:
                subscriber.drain_task = _drain_subscriber_loop(
                    subscriber, parsed_frame_cache
                )

            steady_subscribers = subscribers[:steady_count]
            reconnecting_subscribers = subscribers[steady_count:]

            producer_client = APIClient()
            receipt_client = APIClient()
            snapshot_client = APIClient()
            snapshot_client.force_authenticate(user=seeded.user)
            evidence_client = APIClient()

            def post_batch(events_batch: list[dict[str, Any]]) -> float:
                started = time.perf_counter()
                response = producer_client.post(
                    ingest_url,
                    {
                        "schema_version": "futureagi.harness-event.v1",
                        "events": events_batch,
                    },
                    format="json",
                    **ingest_headers,
                )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                assert response.status_code == 200, response.content[:300]
                body = response.json()
                assert body["rejected"] == [], body["rejected"][:3]
                return elapsed_ms

            def post_receipt(receipt_body: dict[str, Any]) -> float:
                started = time.perf_counter()
                response = receipt_client.post(
                    results_url,
                    receipt_body,
                    format="json",
                    **ingest_headers,
                )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                assert response.status_code == 200, response.content[:300]
                body = response.json()
                assert body["accepted"] is True, body
                return elapsed_ms

            def get_snapshot(
                invalidate_first: bool,
            ) -> tuple[float, float, float, dict[str, Any]]:
                if invalidate_first:
                    invalidate_live_run_snapshot(seeded.execution.id)
                started = time.perf_counter()
                response = snapshot_client.get(
                    snapshot_url,
                    HTTP_X_WORKSPACE_ID=str(seeded.workspace.id),
                )
                ended = time.perf_counter()
                elapsed_ms = (ended - started) * 1000.0
                assert response.status_code == 200, response.content[:300]
                return started, ended, elapsed_ms, response.json()

            def get_trial_evidence(
                call_execution_id: uuid.UUID,
            ) -> tuple[float, float, float]:
                started = time.perf_counter()
                response = evidence_client.get(
                    _live_trial_evidence_url(seeded.execution.id, call_execution_id),
                    HTTP_AUTHORIZATION=f"Bearer {seeded.access_token}",
                    HTTP_X_WORKSPACE_ID=str(seeded.workspace.id),
                )
                ended = time.perf_counter()
                elapsed_ms = (ended - started) * 1000.0
                assert response.status_code == 200, response.content[:300]
                assert "no-store" in response.get("Cache-Control", "").lower()
                body = response.json()
                assert "turns" in body and "listen" in body
                return started, ended, elapsed_ms

            # Warm lazy DRF view imports, trial evidence, and initial heartbeat before starting the clock.
            import simulate.services.harness_usage  # noqa: F401
            import simulate.services.hosted_harness_ingestion  # noqa: F401
            import simulate.tasks.alk_sim  # noqa: F401
            import simulate.views.hosted_harness  # noqa: F401

            await loop.run_in_executor(
                producer_executor, post_batch, [warmup_heartbeat]
            )
            await loop.run_in_executor(snapshot_executor, get_snapshot, True)
            await loop.run_in_executor(
                evidence_executor, get_trial_evidence, seeded.call_execution_ids[0]
            )
            warmup_deadline = time.perf_counter() + fanout_timeout_seconds
            while time.perf_counter() < warmup_deadline and any(
                subscriber.last_applied_seq < 1 for subscriber in subscribers
            ):
                await asyncio.sleep(0.01)

            ingest_latencies_ms: list[float] = []
            receipt_latencies_ms: list[float] = []
            raw_cold_samples: list[tuple[float, float, float]] = []
            raw_warm_samples: list[tuple[float, float, float]] = []
            raw_evidence_samples: list[tuple[float, float, float]] = []
            max_steady_subscriber_backlog = 0
            ingested_seq = 1
            ingest_started_at = 0.0
            ingest_ended_at = 0.0
            stream_elapsed_seconds = 0.0

            first_batch_ingested = asyncio.Event()
            disconnect_trigger = asyncio.Event()
            reconnect_trigger = asyncio.Event()
            ingestion_finished = asyncio.Event()
            receipt_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            producer_ended_at = 0.0
            receipts_ended_at = 0.0
            producer_done = asyncio.Event()
            receipts_done = asyncio.Event()
            batch_window_open = asyncio.Event()

            def _maybe_finish_ingestion() -> None:
                nonlocal ingest_ended_at, stream_elapsed_seconds
                if producer_done.is_set() and receipts_done.is_set():
                    ingest_ended_at = max(producer_ended_at, receipts_ended_at)
                    stream_elapsed_seconds = max(
                        ingest_ended_at - ingest_started_at, 1e-6
                    )
                    ingestion_finished.set()

            async def producer_task() -> None:
                nonlocal ingested_seq, ingest_started_at, producer_ended_at
                ingest_started_at = time.perf_counter()
                events_scheduled = 0
                receipt_cursor = 0
                try:
                    for batch in scheduled_batches:
                        scheduled_at = ingest_started_at + (
                            events_scheduled / target_events_per_second
                        )
                        delay = scheduled_at - time.perf_counter()
                        if delay > 0.0:
                            await asyncio.sleep(delay)
                        batch_window_open.clear()
                        elapsed_ms = await loop.run_in_executor(
                            producer_executor, post_batch, batch
                        )
                        ingest_latencies_ms.append(elapsed_ms)
                        events_scheduled += len(batch)
                        ingested_seq = batch[-1]["sequence"]
                        first_batch_ingested.set()
                        if ingested_seq >= phase_one_end_seq:
                            disconnect_trigger.set()
                        if ingested_seq >= reconnect_trigger_seq:
                            reconnect_trigger.set()
                        while (
                            receipt_cursor < len(stream_plan.scheduled_receipts)
                            and ingested_seq
                            >= stream_plan.scheduled_receipts[receipt_cursor][0]
                        ):
                            _, receipt_body = stream_plan.scheduled_receipts[
                                receipt_cursor
                            ]
                            receipt_cursor += 1
                            receipt_queue.put_nowait(receipt_body)
                        batch_window_open.set()
                    while receipt_cursor < len(stream_plan.scheduled_receipts):
                        _, receipt_body = stream_plan.scheduled_receipts[receipt_cursor]
                        receipt_cursor += 1
                        receipt_queue.put_nowait(receipt_body)
                finally:
                    receipt_queue.put_nowait(None)
                    producer_ended_at = time.perf_counter()
                    first_batch_ingested.set()
                    disconnect_trigger.set()
                    reconnect_trigger.set()
                    batch_window_open.set()
                    producer_done.set()
                    _maybe_finish_ingestion()

            async def receipt_producer_task() -> None:
                nonlocal receipts_ended_at
                try:
                    while True:
                        receipt_body = await receipt_queue.get()
                        if receipt_body is None:
                            break
                        if not producer_done.is_set():
                            await batch_window_open.wait()
                            batch_window_open.clear()
                        rec_ms = await loop.run_in_executor(
                            receipt_executor, post_receipt, receipt_body
                        )
                        receipt_latencies_ms.append(rec_ms)
                finally:
                    receipts_ended_at = time.perf_counter()
                    receipts_done.set()
                    _maybe_finish_ingestion()

            async def snapshot_sampler_task() -> None:
                await first_batch_ingested.wait()
                while not ingestion_finished.is_set():
                    cold_start, cold_end, cold_ms, _ = await loop.run_in_executor(
                        snapshot_executor, get_snapshot, True
                    )
                    raw_cold_samples.append((cold_start, cold_end, cold_ms))
                    if ingestion_finished.is_set():
                        break
                    warm_start, warm_end, warm_ms, _ = await loop.run_in_executor(
                        snapshot_executor, get_snapshot, False
                    )
                    raw_warm_samples.append((warm_start, warm_end, warm_ms))
                    if not ingestion_finished.is_set():
                        await asyncio.sleep(0.15)

            async def trial_evidence_sampler_task() -> None:
                await first_batch_ingested.wait()
                probe_index = 0
                while not ingestion_finished.is_set():
                    call_id = seeded.call_execution_ids[
                        probe_index % len(seeded.call_execution_ids)
                    ]
                    probe_index += 1
                    ev_start, ev_end, ev_ms = await loop.run_in_executor(
                        evidence_executor, get_trial_evidence, call_id
                    )
                    raw_evidence_samples.append((ev_start, ev_end, ev_ms))
                    if not ingestion_finished.is_set():
                        await asyncio.sleep(0.30)

            async def reconnect_task() -> None:
                await disconnect_trigger.wait()
                # Disconnect mid-stream WITHOUT pausing the producer.
                await _disconnect_subscribers(reconnecting_subscribers)
                for subscriber in reconnecting_subscribers:
                    subscriber.disconnect_at_seq = subscriber.last_applied_seq
                    subscriber.last_ws_seq = 0
                    subscriber.pending_ws_buffer = []
                    subscriber.buffering_ws_for_catchup = True

                await reconnect_trigger.wait()
                started_ingest_seq = ingested_seq

                # Reconnect WebSockets first while buffering incoming live frames so
                # zero events can fall through the REST-to-WS handoff window.
                reconnected_comms = [
                    WebsocketCommunicator(
                        WS_APPLICATION, ws_path, subprotocols=ws_subprotocols
                    )
                    for _ in reconnecting_subscribers
                ]
                reconnect_results = await asyncio.gather(
                    *(
                        communicator.connect(timeout=30)
                        for communicator in reconnected_comms
                    )
                )
                assert all(connected for connected, _ in reconnect_results), (
                    "Failed to reconnect all dropped WS subscribers"
                )
                for subscriber, communicator in zip(
                    reconnecting_subscribers, reconnected_comms, strict=True
                ):
                    subscriber.reconnect_started_ingest_seq = started_ingest_seq
                    subscriber.communicator = communicator
                    subscriber.drain_task = _drain_subscriber_loop(
                        subscriber, parsed_frame_cache
                    )

                # Fetch paginated REST catch-up concurrently while ingestion keeps running.
                unique_after_cursors = sorted(
                    {sub.disconnect_at_seq for sub in reconnecting_subscribers}
                )

                def _fetch_cursor(cursor_seq: int) -> list[int]:
                    return _fetch_all_events_after(
                        user=seeded.user,
                        workspace=seeded.workspace,
                        execution_id=seeded.execution.id,
                        after_seq=cursor_seq,
                        close_connections=True,
                    )

                rest_results = await asyncio.gather(
                    *(
                        loop.run_in_executor(rest_executor, _fetch_cursor, after_seq)
                        for after_seq in unique_after_cursors
                    )
                )
                catchup_by_cursor = dict(
                    zip(unique_after_cursors, rest_results, strict=True)
                )

                # Wait briefly if needed so at least one live WS frame overlaps catch-up
                # before atomically applying REST + flushing buffered live WS frames.
                overlap_deadline = time.perf_counter() + 2.0
                while (
                    not ingestion_finished.is_set()
                    and time.perf_counter() < overlap_deadline
                    and not any(
                        sub.pending_ws_buffer for sub in reconnecting_subscribers
                    )
                ):
                    await asyncio.sleep(0.02)

                finished_ingest_seq = ingested_seq
                for subscriber in reconnecting_subscribers:
                    raw_rest_seqs = list(
                        catchup_by_cursor[subscriber.disconnect_at_seq]
                    )
                    subscriber.raw_rest_catchup_seqs = raw_rest_seqs
                    subscriber.raw_rest_strictly_increasing = (
                        bool(raw_rest_seqs)
                        and _is_strictly_increasing(raw_rest_seqs)
                        and raw_rest_seqs[0] == subscriber.disconnect_at_seq + 1
                    )
                    for seq in raw_rest_seqs:
                        if seq > subscriber.last_applied_seq:
                            subscriber.applied_seqs.append(seq)
                            subscriber.last_applied_seq = seq
                    subscriber.overlapping_ws_buffered_count = len(
                        subscriber.pending_ws_buffer
                    )
                    for seq in subscriber.pending_ws_buffer:
                        if seq > subscriber.last_applied_seq:
                            subscriber.applied_seqs.append(seq)
                            subscriber.last_applied_seq = seq
                    subscriber.pending_ws_buffer.clear()
                    subscriber.buffering_ws_for_catchup = False
                    subscriber.reconnect_finished_ingest_seq = finished_ingest_seq

            async def backlog_monitor_task() -> None:
                nonlocal max_steady_subscriber_backlog
                while not ingestion_finished.is_set():
                    min_steady_seq = min(
                        subscriber.last_applied_seq for subscriber in steady_subscribers
                    )
                    backlog = max(0, ingested_seq - min_steady_seq)
                    if backlog > max_steady_subscriber_backlog:
                        max_steady_subscriber_backlog = backlog
                    await asyncio.sleep(0.05)

            await asyncio.gather(
                producer_task(),
                receipt_producer_task(),
                snapshot_sampler_task(),
                trial_evidence_sampler_task(),
                reconnect_task(),
                backlog_monitor_task(),
            )

            # Wait for all live WS subscribers (steady + reconnected) to receive final event.
            deadline = time.perf_counter() + fanout_timeout_seconds
            while time.perf_counter() < deadline and any(
                subscriber.last_applied_seq < total_live_events
                for subscriber in subscribers
            ):
                await asyncio.sleep(0.05)

            _, _, _, latest_snapshot = await loop.run_in_executor(
                snapshot_executor, get_snapshot, True
            )
            serializer = LiveRunSnapshotSerializer(data=latest_snapshot)
            assert serializer.is_valid(), serializer.errors
            assert latest_snapshot["cursor"] == str(total_live_events)
            assert latest_snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
            assert latest_snapshot["run"]["counts"]["total"] == trial_count
            assert (
                latest_snapshot["run"]["counts"]["done"]
                == stream_plan.expected_done_count
            )
            assert (
                latest_snapshot["run"]["counts"]["passed"]
                == stream_plan.expected_passed_count
            )
            assert (
                latest_snapshot["run"]["counts"]["failed"]
                == stream_plan.expected_failed_count
            )
            assert (
                latest_snapshot["run"]["counts"]["grading"]
                == stream_plan.expected_grading_count
            )
            assert (
                latest_snapshot["run"]["counts"]["running"]
                == stream_plan.expected_running_count
            )
            assert len(latest_snapshot["trials"]) == trial_count
            expected_min_agent_turns = (turn_rounds - 1) // 2
            assert all(
                trial["turn_count"] >= expected_min_agent_turns
                for trial in latest_snapshot["trials"]
            )

            expected_sequence = list(range(1, total_live_events + 1))
            steady_complete = 0
            reconnected_complete = 0
            raw_rest_valid_count = 0
            lost_events_count = 0
            out_of_order_count = 0
            missed_counts: list[int] = []

            for subscriber in steady_subscribers:
                out_of_order_count += subscriber.out_of_order_count
                missing = len(set(expected_sequence) - set(subscriber.applied_seqs))
                lost_events_count += missing
                if (
                    subscriber.applied_seqs == expected_sequence
                    and subscriber.out_of_order_count == 0
                ):
                    steady_complete += 1

            for subscriber in reconnecting_subscribers:
                out_of_order_count += subscriber.out_of_order_count
                if subscriber.raw_rest_strictly_increasing:
                    raw_rest_valid_count += 1
                missed_counts.append(len(subscriber.raw_rest_catchup_seqs))
                missing = len(set(expected_sequence) - set(subscriber.applied_seqs))
                lost_events_count += missing
                if (
                    subscriber.applied_seqs == expected_sequence
                    and subscriber.raw_rest_strictly_increasing
                    and subscriber.out_of_order_count == 0
                ):
                    reconnected_complete += 1

            reconnect_overlapped = all(
                sub.reconnect_started_ingest_seq < total_live_events
                and (
                    sub.reconnect_finished_ingest_seq > sub.reconnect_started_ingest_seq
                    or sub.overlapping_ws_buffered_count > 0
                )
                for sub in reconnecting_subscribers
            )

            concurrent_cold_latencies_ms = tuple(
                elapsed_ms
                for req_start, req_end, elapsed_ms in raw_cold_samples
                if ingest_started_at <= req_start and req_end <= ingest_ended_at
            )
            concurrent_warm_latencies_ms = tuple(
                elapsed_ms
                for req_start, req_end, elapsed_ms in raw_warm_samples
                if ingest_started_at <= req_start and req_end <= ingest_ended_at
            )
            concurrent_evidence_latencies_ms = tuple(
                elapsed_ms
                for req_start, req_end, elapsed_ms in raw_evidence_samples
                if ingest_started_at <= req_start and req_end <= ingest_ended_at
            )

            # Verify non-mutating heartbeat updates Redis liveness overlay (cursor)
            # without invalidating the cached snapshot projection populated above.
            liveness_heartbeat_seq = total_live_events + 1
            liveness_heartbeat = build_signed_event(
                seeded.capability.attempt,
                sequence=liveness_heartbeat_seq,
                event_type=AlkV14EventType.HEARTBEAT.value,
                payload={"active": list(seeded.scenario_keys[:10]), "queued": 0},
            )
            await loop.run_in_executor(
                producer_executor, post_batch, [liveness_heartbeat]
            )
            warm_cache_burst_latencies_ms: list[float] = []
            for _ in range(warm_cache_burst_count):
                _, _, burst_ms, burst_snapshot = await loop.run_in_executor(
                    snapshot_executor, get_snapshot, False
                )
                assert burst_snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
                assert burst_snapshot["cursor"] == str(liveness_heartbeat_seq)
                assert len(burst_snapshot["trials"]) == trial_count
                warm_cache_burst_latencies_ms.append(burst_ms)

            return LoadRunMetrics(
                trial_count=trial_count,
                subscriber_count=subscriber_count,
                steady_subscriber_count=steady_count,
                reconnecting_subscriber_count=reconnecting_subscriber_count,
                total_live_events=total_live_events,
                achieved_events_per_second=timed_event_count / stream_elapsed_seconds,
                concurrent_cold_snapshot_samples=len(concurrent_cold_latencies_ms),
                concurrent_warm_snapshot_samples=len(concurrent_warm_latencies_ms),
                concurrent_trial_evidence_samples=len(concurrent_evidence_latencies_ms),
                receipts_ingested=len(receipt_latencies_ms),
                call_monitor_events_ingested=stream_plan.call_monitor_count,
                scenario_grading_events_ingested=stream_plan.scenario_grading_count,
                max_steady_subscriber_backlog=max_steady_subscriber_backlog,
                ingest_latencies_ms=tuple(ingest_latencies_ms),
                snapshot_cold_latencies_ms=concurrent_cold_latencies_ms,
                snapshot_warm_latencies_ms=concurrent_warm_latencies_ms,
                warm_cache_burst_latencies_ms=tuple(warm_cache_burst_latencies_ms),
                trial_evidence_latencies_ms=concurrent_evidence_latencies_ms,
                receipt_latencies_ms=tuple(receipt_latencies_ms),
                steady_subscribers_complete=steady_complete,
                reconnected_subscribers_complete=reconnected_complete,
                raw_rest_catchup_valid_count=raw_rest_valid_count,
                reconnect_overlapped_ingestion=reconnect_overlapped,
                min_missed_during_disconnect=min(missed_counts),
                lost_events_count=lost_events_count,
                out_of_order_count=out_of_order_count,
            )
        finally:
            await _disconnect_subscribers(subscribers)
            await loop.run_in_executor(producer_executor, connections.close_all)
            await loop.run_in_executor(snapshot_executor, connections.close_all)
            await loop.run_in_executor(evidence_executor, connections.close_all)
            await loop.run_in_executor(receipt_executor, connections.close_all)
            producer_executor.shutdown(wait=True)
            snapshot_executor.shutdown(wait=True)
            evidence_executor.shutdown(wait=True)
            receipt_executor.shutdown(wait=True)
            rest_executor.shutdown(wait=True)
            layer = get_channel_layer()
            if layer is not None:
                await layer.flush()
            delete_pattern = getattr(cache, "delete_pattern", None)
            if callable(delete_pattern):
                await sync_to_async(delete_pattern)("*")
            channel_layers._backends = {}


def _allocate_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class _WsFleetProcess:
    proc: asyncio.subprocess.Process
    steady_count: int
    reconnecting_count: int

    async def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()
        raw_line = await self.proc.stdout.readline()
        if not raw_line:
            stderr_bytes = (
                await self.proc.stderr.read() if self.proc.stderr is not None else b""
            )
            raise RuntimeError(
                "WS fleet worker exited unexpectedly: "
                f"{stderr_bytes.decode('utf-8', errors='replace')[-1000:]}"
            )
        reply: dict[str, Any] = json.loads(raw_line.decode("utf-8"))
        if not reply.get("ok"):
            raise RuntimeError(f"WS fleet worker error: {reply}")
        return reply

    async def shutdown(self) -> None:
        if self.proc.stdin is not None and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
        if self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=10.0)
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()


async def _spawn_ws_fleet_process(
    *,
    client_script: Path,
    steady_count: int,
    reconnecting_count: int,
) -> _WsFleetProcess:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(client_script),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    return _WsFleetProcess(
        proc=proc,
        steady_count=steady_count,
        reconnecting_count=reconnecting_count,
    )


async def run_live_view_load_scenario_multiworker(
    *,
    scenario_count: int,
    trials_per_scenario: int,
    turn_rounds: int,
    batch_size: int,
    subscriber_count: int,
    reconnecting_subscriber_count: int,
    target_events_per_second: float,
    call_monitor_count: int = FULL_SCALE_CALL_MONITOR_COUNT,
    receipt_count: int = FULL_SCALE_RECEIPT_COUNT,
    grading_only_count: int = FULL_SCALE_GRADING_ONLY_COUNT,
    warm_cache_burst_count: int = FULL_SCALE_WARM_CACHE_BURST_SAMPLES,
    http_workers: int = FULL_SCALE_HTTP_WORKERS,
    ws_workers: int = FULL_SCALE_WS_WORKERS,
    fanout_timeout_seconds: float = FULL_SCALE_FANOUT_TIMEOUT_SECONDS,
) -> LoadRunMetrics:
    """Run full-scale concurrent load against real Granian ASGI HTTP and WS pools.

    Mirrors production path-based L7 routing: ``http_workers`` single-worker
    Granian ASGI pods behind least-outstanding-requests selection serve HTTP
    ingestion, snapshot reads, and REST catch-up, while ``ws_workers`` Granian
    ASGI workers serve all real TCP WebSocket subscribers across the shared
    Redis channel layer, Redis cache, and PostgreSQL database.
    """
    if not 0 < reconnecting_subscriber_count < subscriber_count:
        raise ValueError(
            "reconnecting_subscriber_count must be between 1 and subscriber_count - 1."
        )
    if turn_rounds < 3:
        raise ValueError(
            "turn_rounds must be at least 3 to exercise mid-stream reconnect."
        )
    if target_events_per_second <= 0.0:
        raise ValueError("target_events_per_second must be positive.")
    if http_workers < 1 or ws_workers < 1:
        raise ValueError("http_workers and ws_workers must be positive.")

    redis_prefix = f"lv-q4-{uuid.uuid4().hex[:8]}"
    channel_layer_config, cache_config = _build_redis_layer_and_cache(redis_prefix)
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:16379/0")
    pg_db_name = str(connection.settings_dict["NAME"])
    http_ports = [_allocate_free_port() for _ in range(http_workers)]
    ws_port = _allocate_free_port()
    base_ws_url = f"ws://127.0.0.1:{ws_port}"
    backend_dir = Path(__file__).resolve().parents[2]
    ws_client_script = Path(__file__).resolve().with_name("live_view_load_ws_client.py")
    granian_bin = Path(sys.executable).parent / "granian"

    with override_settings(
        CHANNEL_LAYERS=channel_layer_config,
        CACHES=cache_config,
        SIMULATE_LIVE_VIEW_ENABLED=True,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED=True,
        SOCKET_MEMBERSHIP_REVALIDATE_SECONDS=300,
    ):
        channel_layers._backends = {}
        seeded = await sync_to_async(seed_hosted_load_run)(
            scenario_count=scenario_count,
            trials_per_scenario=trials_per_scenario,
        )
        # Issue separate viewer session tokens for concurrent browser sessions
        # (reconnecting fleet, snapshot readers, and trial evidence poller) so
        # concurrent requests do not serialize on one AuthToken row update.
        (
            reconnecting_access_token,
            warm_viewer_a_token,
            warm_viewer_b_token,
            evidence_viewer_token,
        ) = await sync_to_async(
            lambda: tuple(str(issue_tokens(seeded.user)["access"]) for _ in range(4))
        )()
        # Release pytest main-thread DB connection before spawning ASGI workers.
        await sync_to_async(connections.close_all)()

        trial_count = len(seeded.scenario_keys)
        steady_count = subscriber_count - reconnecting_subscriber_count
        ingest_path = _ingest_events_url(seeded.capability.attempt.id)
        results_path = _ingest_results_url(seeded.capability.attempt.id)
        snapshot_path = _live_snapshot_url(seeded.execution.id)
        events_path = _live_events_url(seeded.execution.id)
        ws_url = f"{base_ws_url}{_live_ws_path(seeded.execution.id)}"
        ws_protocols = _live_ws_subprotocols(seeded.access_token)
        reconnecting_ws_url = ws_url
        reconnecting_ws_protocols = _live_ws_subprotocols(reconnecting_access_token)
        reconnect_pod_index = len(http_ports) - 1
        reconnect_events_url = (
            f"http://127.0.0.1:{http_ports[reconnect_pod_index]}{events_path}"
        )
        ingest_http_headers = {
            "Authorization": f"Bearer {seeded.capability.token}",
            "X-Harness-Fence": seeded.capability.fence,
        }
        user_http_headers = {
            "Authorization": f"Bearer {seeded.access_token}",
            "X-Workspace-Id": str(seeded.workspace.id),
        }
        reconnecting_http_headers = {
            "Authorization": f"Bearer {reconnecting_access_token}",
            "X-Workspace-Id": str(seeded.workspace.id),
        }
        warm_viewer_a_headers = {
            "Authorization": f"Bearer {warm_viewer_a_token}",
            "X-Workspace-Id": str(seeded.workspace.id),
        }
        warm_viewer_b_headers = {
            "Authorization": f"Bearer {warm_viewer_b_token}",
            "X-Workspace-Id": str(seeded.workspace.id),
        }
        evidence_viewer_headers = {
            "Authorization": f"Bearer {evidence_viewer_token}",
            "X-Workspace-Id": str(seeded.workspace.id),
        }

        stream_plan = _build_realistic_load_stream(
            seeded,
            turn_rounds=turn_rounds,
            batch_size=batch_size,
            call_monitor_count=call_monitor_count,
            receipt_count=receipt_count,
            grading_only_count=grading_only_count,
        )
        warmup_heartbeat = stream_plan.warmup_heartbeat
        scheduled_batches = stream_plan.scheduled_batches
        phase_one_end_seq = stream_plan.phase_one_end_seq
        reconnect_trigger_seq = stream_plan.reconnect_trigger_seq
        total_live_events = stream_plan.total_live_events
        timed_event_count = total_live_events - 1

        shim_dir = tempfile.TemporaryDirectory(prefix="lv-q4-settings-")
        shim_settings_file = Path(shim_dir.name) / "lv_q4_load_settings.py"
        shim_settings_file.write_text(
            "from simulate.tests.live_view_load_settings import *\n"
            "from tfc.temporal.drop_in import runner as _temporal_drop_in_runner\n"
            "_temporal_drop_in_runner.start_activity = "
            "lambda *args, **kwargs: 'load-test-activity-stub'\n",
            encoding="utf-8",
        )
        shim_asgi_file = Path(shim_dir.name) / "lv_q4_load_asgi.py"
        shim_asgi_file.write_text(
            "from tfc.asgi import application\n"
            "import simulate.services.harness_usage  # noqa: F401\n"
            "import simulate.services.hosted_harness_ingestion  # noqa: F401\n"
            "import simulate.tasks.alk_sim  # noqa: F401\n",
            encoding="utf-8",
        )
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        combined_pythonpath = (
            f"{shim_dir.name}{os.pathsep}{backend_dir}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else f"{shim_dir.name}{os.pathsep}{backend_dir}"
        )
        server_env = {
            **os.environ,
            "PYTHONPATH": combined_pythonpath,
            "DJANGO_SETTINGS_MODULE": "lv_q4_load_settings",
            "LIVE_VIEW_LOAD_PG_DB": pg_db_name,
            "LIVE_VIEW_LOAD_REDIS_PREFIX": redis_prefix,
            "REDIS_URL": redis_url,
            "LITELLM_MODE": "PRODUCTION",
            "OTEL_SDK_DISABLED": "true",
        }

        server_procs: list[subprocess.Popen[bytes]] = []
        server_logs: list[Any] = []

        def _spawn_granian(port_number: int, workers: int) -> None:
            log_file = tempfile.TemporaryFile()
            server_logs.append(log_file)
            server_procs.append(
                subprocess.Popen(
                    [
                        str(granian_bin),
                        "--interface",
                        "asgi",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port_number),
                        "--http",
                        "1",
                        "--workers",
                        str(workers),
                        "--loop",
                        "uvloop",
                        "--runtime-mode",
                        "st",
                        "--runtime-threads",
                        "1",
                        "--backlog",
                        "2048",
                        "--log-level",
                        "warning",
                        "lv_q4_load_asgi:application",
                    ],
                    cwd=str(backend_dir),
                    env=server_env,
                    stdout=log_file,
                    stderr=log_file,
                )
            )

        for http_port in http_ports:
            _spawn_granian(http_port, 1)
        _spawn_granian(ws_port, ws_workers)

        steady_fleet_procs: list[_WsFleetProcess] = []
        reconnect_fleet_proc: _WsFleetProcess | None = None
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=0)
        timeout = aiohttp.ClientTimeout(total=60)
        inflight_by_pod = [0] * len(http_ports)
        rr_cursor = 0

        def _acquire_http_pod() -> tuple[int, int]:
            nonlocal rr_cursor
            pod_index = min(
                range(len(http_ports)),
                key=lambda index: (
                    inflight_by_pod[index],
                    (index - rr_cursor) % len(http_ports),
                ),
            )
            rr_cursor = (pod_index + 1) % len(http_ports)
            inflight_by_pod[pod_index] += 1
            return pod_index, http_ports[pod_index]

        try:
            async with aiohttp.ClientSession(
                connector=connector, timeout=timeout
            ) as session:
                # Wait until every Granian HTTP pod and the WS pool accept traffic.
                for check_port in (*http_ports, ws_port):
                    check_url = f"http://127.0.0.1:{check_port}{snapshot_path}"
                    ready_deadline = time.perf_counter() + 60.0
                    server_ready = False
                    while time.perf_counter() < ready_deadline:
                        if any(proc.poll() is not None for proc in server_procs):
                            raise RuntimeError(
                                "Granian ASGI server exited during startup"
                            )
                        try:
                            async with session.get(
                                check_url, headers=user_http_headers
                            ) as resp:
                                if resp.status == 200:
                                    await resp.read()
                                    server_ready = True
                                    break
                        except aiohttp.ClientError:
                            pass
                        await asyncio.sleep(0.25)
                    if not server_ready:
                        raise RuntimeError(
                            f"Granian ASGI worker on port {check_port} did not become ready within 60s"
                        )

                steady_shards = 2 if steady_count >= 60 else 1
                base_per_shard, remainder = divmod(steady_count, steady_shards)
                steady_sizes = [
                    base_per_shard + (1 if idx < remainder else 0)
                    for idx in range(steady_shards)
                ]
                steady_fleet_procs = list(
                    await asyncio.gather(
                        *(
                            _spawn_ws_fleet_process(
                                client_script=ws_client_script,
                                steady_count=size,
                                reconnecting_count=0,
                            )
                            for size in steady_sizes
                        )
                    )
                )
                reconnect_fleet_proc = await _spawn_ws_fleet_process(
                    client_script=ws_client_script,
                    steady_count=0,
                    reconnecting_count=reconnecting_subscriber_count,
                )
                all_fleets = [*steady_fleet_procs, reconnect_fleet_proc]

                await asyncio.gather(
                    *(
                        fleet.call(
                            {
                                "cmd": "connect",
                                "ws_url": ws_url,
                                "ws_protocols": ws_protocols,
                                "events_url": reconnect_events_url,
                                "headers": user_http_headers,
                                "steady_count": fleet.steady_count,
                                "reconnecting_count": 0,
                                "events_page_limit": EVENTS_PAGE_LIMIT,
                            }
                        )
                        for fleet in steady_fleet_procs
                    ),
                    reconnect_fleet_proc.call(
                        {
                            "cmd": "connect",
                            "ws_url": reconnecting_ws_url,
                            "ws_protocols": reconnecting_ws_protocols,
                            "events_url": reconnect_events_url,
                            "headers": reconnecting_http_headers,
                            "steady_count": 0,
                            "reconnecting_count": reconnect_fleet_proc.reconnecting_count,
                            "events_page_limit": EVENTS_PAGE_LIMIT,
                        }
                    ),
                )

                async def post_batch(events_batch: list[dict[str, Any]]) -> float:
                    pod_index, pod_port = _acquire_http_pod()
                    try:
                        started = time.perf_counter()
                        async with session.post(
                            f"http://127.0.0.1:{pod_port}{ingest_path}",
                            json={
                                "schema_version": "futureagi.harness-event.v1",
                                "events": events_batch,
                            },
                            headers=ingest_http_headers,
                        ) as response:
                            body = await response.json()
                            elapsed_ms = (time.perf_counter() - started) * 1000.0
                            assert response.status == 200, body
                            assert body["rejected"] == [], body["rejected"][:3]
                            return elapsed_ms
                    finally:
                        inflight_by_pod[pod_index] -= 1

                async def post_receipt(receipt_body: dict[str, Any]) -> float:
                    pod_index, pod_port = _acquire_http_pod()
                    try:
                        started = time.perf_counter()
                        async with session.post(
                            f"http://127.0.0.1:{pod_port}{results_path}",
                            json=receipt_body,
                            headers=ingest_http_headers,
                        ) as response:
                            body = await response.json()
                            elapsed_ms = (time.perf_counter() - started) * 1000.0
                            assert response.status == 200, body
                            assert body["accepted"] is True, body
                            return elapsed_ms
                    finally:
                        inflight_by_pod[pod_index] -= 1

                async def get_snapshot(
                    invalidate_first: bool,
                    headers: dict[str, str] | None = None,
                ) -> tuple[float, float, float, dict[str, Any]]:
                    if invalidate_first:
                        await sync_to_async(invalidate_live_run_snapshot)(
                            seeded.execution.id
                        )
                    pod_index, pod_port = _acquire_http_pod()
                    try:
                        started = time.perf_counter()
                        async with session.get(
                            f"http://127.0.0.1:{pod_port}{snapshot_path}",
                            headers=headers or user_http_headers,
                        ) as response:
                            body = await response.json()
                            ended = time.perf_counter()
                            elapsed_ms = (ended - started) * 1000.0
                            assert response.status == 200, body
                            return started, ended, elapsed_ms, body
                    finally:
                        inflight_by_pod[pod_index] -= 1

                async def get_trial_evidence(
                    call_execution_id: uuid.UUID,
                ) -> tuple[float, float, float]:
                    evidence_path = _live_trial_evidence_url(
                        seeded.execution.id, call_execution_id
                    )
                    pod_index, pod_port = _acquire_http_pod()
                    try:
                        started = time.perf_counter()
                        async with session.get(
                            f"http://127.0.0.1:{pod_port}{evidence_path}",
                            headers=evidence_viewer_headers,
                        ) as response:
                            body = await response.json()
                            ended = time.perf_counter()
                            elapsed_ms = (ended - started) * 1000.0
                            assert response.status == 200, body
                            assert (
                                "no-store"
                                in response.headers.get("Cache-Control", "").lower()
                            )
                            assert "turns" in body and "listen" in body
                            return started, ended, elapsed_ms
                    finally:
                        inflight_by_pod[pod_index] -= 1

                # Warm every HTTP pod's DB pool, serializer, and snapshot selector
                # via idempotent warmup heartbeat before starting the arrival clock.
                for pod_port in http_ports:
                    async with session.post(
                        f"http://127.0.0.1:{pod_port}{ingest_path}",
                        json={
                            "schema_version": "futureagi.harness-event.v1",
                            "events": [warmup_heartbeat],
                        },
                        headers=ingest_http_headers,
                    ) as resp:
                        assert resp.status == 200
                    await sync_to_async(invalidate_live_run_snapshot)(
                        seeded.execution.id
                    )
                    async with session.get(
                        f"http://127.0.0.1:{pod_port}{snapshot_path}",
                        headers=user_http_headers,
                    ) as resp:
                        assert resp.status == 200
                        await resp.read()
                    warmup_evidence_path = _live_trial_evidence_url(
                        seeded.execution.id, seeded.call_execution_ids[0]
                    )
                    async with session.get(
                        f"http://127.0.0.1:{pod_port}{warmup_evidence_path}",
                        headers=user_http_headers,
                    ) as resp:
                        assert resp.status == 200
                        await resp.read()
                await asyncio.gather(
                    *(
                        fleet.call(
                            {
                                "cmd": "wait_warmup",
                                "min_seq": 1,
                                "timeout": fanout_timeout_seconds,
                            }
                        )
                        for fleet in all_fleets
                    )
                )

                ingest_latencies_ms: list[float] = []
                receipt_latencies_ms: list[float] = []
                raw_cold_samples: list[tuple[float, float, float]] = []
                raw_warm_samples: list[tuple[float, float, float]] = []
                raw_evidence_samples: list[tuple[float, float, float]] = []
                max_steady_subscriber_backlog = 0
                ingested_seq = 1
                ingest_started_at = 0.0
                ingest_ended_at = 0.0
                stream_elapsed_seconds = 0.0
                producer_ended_at = 0.0
                receipts_ended_at = 0.0
                reconnect_started_ingest_seq = 0
                reconnect_finished_ingest_seq = 0
                reconnect_overlapping_ws_frames = 0

                first_batch_ingested = asyncio.Event()
                disconnect_trigger = asyncio.Event()
                reconnect_trigger = asyncio.Event()
                ingestion_finished = asyncio.Event()
                producer_done = asyncio.Event()
                receipts_done = asyncio.Event()
                batch_window_open = asyncio.Event()
                receipt_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

                def _maybe_finish_ingestion() -> None:
                    nonlocal ingest_ended_at, stream_elapsed_seconds
                    if producer_done.is_set() and receipts_done.is_set():
                        ingest_ended_at = max(producer_ended_at, receipts_ended_at)
                        stream_elapsed_seconds = max(
                            ingest_ended_at - ingest_started_at, 1e-6
                        )
                        ingestion_finished.set()

                async def producer_task() -> None:
                    nonlocal ingested_seq, ingest_started_at, producer_ended_at
                    ingest_started_at = time.perf_counter()
                    events_scheduled = 0
                    receipt_cursor = 0
                    try:
                        for batch in scheduled_batches:
                            scheduled_at = ingest_started_at + (
                                events_scheduled / target_events_per_second
                            )
                            delay = scheduled_at - time.perf_counter()
                            if delay > 0.0:
                                await asyncio.sleep(delay)
                            batch_window_open.clear()
                            elapsed_ms = await post_batch(batch)
                            ingest_latencies_ms.append(elapsed_ms)
                            events_scheduled += len(batch)
                            ingested_seq = batch[-1]["sequence"]
                            first_batch_ingested.set()
                            if ingested_seq >= phase_one_end_seq:
                                disconnect_trigger.set()
                            if ingested_seq >= reconnect_trigger_seq:
                                reconnect_trigger.set()
                            while (
                                receipt_cursor < len(stream_plan.scheduled_receipts)
                                and ingested_seq
                                >= stream_plan.scheduled_receipts[receipt_cursor][0]
                            ):
                                _, receipt_body = stream_plan.scheduled_receipts[
                                    receipt_cursor
                                ]
                                receipt_cursor += 1
                                receipt_queue.put_nowait(receipt_body)
                            batch_window_open.set()
                        while receipt_cursor < len(stream_plan.scheduled_receipts):
                            _, receipt_body = stream_plan.scheduled_receipts[
                                receipt_cursor
                            ]
                            receipt_cursor += 1
                            receipt_queue.put_nowait(receipt_body)
                    finally:
                        receipt_queue.put_nowait(None)
                        producer_ended_at = time.perf_counter()
                        first_batch_ingested.set()
                        disconnect_trigger.set()
                        reconnect_trigger.set()
                        batch_window_open.set()
                        producer_done.set()
                        _maybe_finish_ingestion()

                async def receipt_producer_task() -> None:
                    nonlocal receipts_ended_at
                    try:
                        while True:
                            receipt_body = await receipt_queue.get()
                            if receipt_body is None:
                                break
                            if not producer_done.is_set():
                                await batch_window_open.wait()
                                batch_window_open.clear()
                            rec_ms = await post_receipt(receipt_body)
                            receipt_latencies_ms.append(rec_ms)
                            if not producer_done.is_set():
                                await asyncio.sleep(2.6)
                    finally:
                        receipts_ended_at = time.perf_counter()
                        receipts_done.set()
                        _maybe_finish_ingestion()

                async def snapshot_sampler_task() -> None:
                    await first_batch_ingested.wait()
                    while not ingestion_finished.is_set():
                        cold_start, cold_end, cold_ms, _ = await get_snapshot(True)
                        raw_cold_samples.append((cold_start, cold_end, cold_ms))
                        for warm_headers in (
                            warm_viewer_a_headers,
                            warm_viewer_b_headers,
                        ):
                            if ingestion_finished.is_set():
                                break
                            w_start, w_end, w_ms, _ = await get_snapshot(
                                False, warm_headers
                            )
                            raw_warm_samples.append((w_start, w_end, w_ms))

                async def trial_evidence_sampler_task() -> None:
                    await first_batch_ingested.wait()
                    probe_index = 0
                    while not ingestion_finished.is_set():
                        call_id = seeded.call_execution_ids[
                            probe_index % len(seeded.call_execution_ids)
                        ]
                        probe_index += 1
                        ev_start, ev_end, ev_ms = await get_trial_evidence(call_id)
                        raw_evidence_samples.append((ev_start, ev_end, ev_ms))
                        if not ingestion_finished.is_set():
                            await asyncio.sleep(0.42)

                async def reconnect_task() -> None:
                    nonlocal reconnect_started_ingest_seq
                    nonlocal reconnect_finished_ingest_seq
                    nonlocal reconnect_overlapping_ws_frames
                    assert reconnect_fleet_proc is not None
                    await disconnect_trigger.wait()
                    await reconnect_fleet_proc.call({"cmd": "disconnect_reconnecting"})

                    await reconnect_trigger.wait()
                    reconnect_started_ingest_seq = ingested_seq
                    inflight_by_pod[reconnect_pod_index] += 1
                    try:
                        reconnect_reply = await reconnect_fleet_proc.call(
                            {
                                "cmd": "reconnect_and_catchup",
                                "overlap_wait_seconds": 1.5,
                                "reconnect_stagger_seconds": 3.00,
                            }
                        )
                    finally:
                        inflight_by_pod[reconnect_pod_index] -= 1
                    reconnect_finished_ingest_seq = ingested_seq
                    reconnect_overlapping_ws_frames = int(
                        reconnect_reply["overlapping_ws_frames"]
                    )

                async def backlog_monitor_task() -> None:
                    nonlocal max_steady_subscriber_backlog
                    while not ingestion_finished.is_set():
                        statuses = await asyncio.gather(
                            *(
                                fleet.call({"cmd": "status"})
                                for fleet in steady_fleet_procs
                            )
                        )
                        min_steady_seq = min(
                            int(status["min_steady_seq"]) for status in statuses
                        )
                        backlog = max(0, ingested_seq - min_steady_seq)
                        if backlog > max_steady_subscriber_backlog:
                            max_steady_subscriber_backlog = backlog
                        await asyncio.sleep(0.1)

                await asyncio.gather(
                    producer_task(),
                    receipt_producer_task(),
                    snapshot_sampler_task(),
                    trial_evidence_sampler_task(),
                    reconnect_task(),
                    backlog_monitor_task(),
                )

                fleet_summaries = await asyncio.gather(
                    *(
                        fleet.call(
                            {
                                "cmd": "finish",
                                "total_live_events": total_live_events,
                                "timeout": fanout_timeout_seconds,
                            }
                        )
                        for fleet in all_fleets
                    )
                )

                _, _, _, latest_snapshot = await get_snapshot(True)
                serializer = LiveRunSnapshotSerializer(data=latest_snapshot)
                assert serializer.is_valid(), serializer.errors
                assert latest_snapshot["cursor"] == str(total_live_events)
                assert latest_snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
                assert latest_snapshot["run"]["counts"]["total"] == trial_count
                assert (
                    latest_snapshot["run"]["counts"]["done"]
                    == stream_plan.expected_done_count
                )
                assert (
                    latest_snapshot["run"]["counts"]["passed"]
                    == stream_plan.expected_passed_count
                )
                assert (
                    latest_snapshot["run"]["counts"]["failed"]
                    == stream_plan.expected_failed_count
                )
                assert (
                    latest_snapshot["run"]["counts"]["grading"]
                    == stream_plan.expected_grading_count
                )
                assert (
                    latest_snapshot["run"]["counts"]["running"]
                    == stream_plan.expected_running_count
                )
                assert len(latest_snapshot["trials"]) == trial_count
                expected_min_agent_turns = (turn_rounds - 1) // 2
                assert all(
                    trial["turn_count"] >= expected_min_agent_turns
                    for trial in latest_snapshot["trials"]
                )

                # Verify non-mutating heartbeat advances Redis liveness cursor without
                # invalidating the cached 500-trial snapshot projection populated above.
                liveness_heartbeat_seq = total_live_events + 1
                liveness_heartbeat = build_signed_event(
                    seeded.capability.attempt,
                    sequence=liveness_heartbeat_seq,
                    event_type=AlkV14EventType.HEARTBEAT.value,
                    payload={"active": list(seeded.scenario_keys[:10]), "queued": 0},
                )
                await post_batch([liveness_heartbeat])
                warm_burst_headers = (
                    user_http_headers,
                    warm_viewer_a_headers,
                    warm_viewer_b_headers,
                )
                warm_cache_burst_latencies_ms: list[float] = []
                for burst_index in range(warm_cache_burst_count):
                    _, _, burst_ms, burst_snapshot = await get_snapshot(
                        False,
                        warm_burst_headers[burst_index % len(warm_burst_headers)],
                    )
                    assert (
                        burst_snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
                    )
                    assert burst_snapshot["cursor"] == str(liveness_heartbeat_seq)
                    assert len(burst_snapshot["trials"]) == trial_count
                    warm_cache_burst_latencies_ms.append(burst_ms)

            steady_complete = sum(
                int(summary["steady_complete"]) for summary in fleet_summaries
            )
            reconnected_complete = sum(
                int(summary["reconnected_complete"]) for summary in fleet_summaries
            )
            raw_rest_valid_count = sum(
                int(summary["raw_rest_valid_count"]) for summary in fleet_summaries
            )
            lost_events_count = sum(
                int(summary["lost_events_count"]) for summary in fleet_summaries
            )
            out_of_order_count = sum(
                int(summary["out_of_order_count"]) for summary in fleet_summaries
            )
            reconnect_summary = fleet_summaries[-1]
            min_missed_during_disconnect = int(
                reconnect_summary["min_missed_during_disconnect"]
            )
            reconnect_overlapped = (
                reconnect_started_ingest_seq < total_live_events
                and (
                    reconnect_finished_ingest_seq > reconnect_started_ingest_seq
                    or reconnect_overlapping_ws_frames > 0
                )
            )

            concurrent_cold_latencies_ms = tuple(
                elapsed_ms
                for req_start, req_end, elapsed_ms in raw_cold_samples
                if ingest_started_at <= req_start and req_end <= ingest_ended_at
            )
            concurrent_warm_latencies_ms = tuple(
                elapsed_ms
                for req_start, req_end, elapsed_ms in raw_warm_samples
                if ingest_started_at <= req_start and req_end <= ingest_ended_at
            )
            concurrent_evidence_latencies_ms = tuple(
                elapsed_ms
                for req_start, req_end, elapsed_ms in raw_evidence_samples
                if ingest_started_at <= req_start and req_end <= ingest_ended_at
            )

            return LoadRunMetrics(
                trial_count=trial_count,
                subscriber_count=subscriber_count,
                steady_subscriber_count=steady_count,
                reconnecting_subscriber_count=reconnecting_subscriber_count,
                total_live_events=total_live_events,
                achieved_events_per_second=timed_event_count / stream_elapsed_seconds,
                concurrent_cold_snapshot_samples=len(concurrent_cold_latencies_ms),
                concurrent_warm_snapshot_samples=len(concurrent_warm_latencies_ms),
                concurrent_trial_evidence_samples=len(concurrent_evidence_latencies_ms),
                receipts_ingested=len(receipt_latencies_ms),
                call_monitor_events_ingested=stream_plan.call_monitor_count,
                scenario_grading_events_ingested=stream_plan.scenario_grading_count,
                max_steady_subscriber_backlog=max_steady_subscriber_backlog,
                ingest_latencies_ms=tuple(ingest_latencies_ms),
                snapshot_cold_latencies_ms=concurrent_cold_latencies_ms,
                snapshot_warm_latencies_ms=concurrent_warm_latencies_ms,
                warm_cache_burst_latencies_ms=tuple(warm_cache_burst_latencies_ms),
                trial_evidence_latencies_ms=concurrent_evidence_latencies_ms,
                receipt_latencies_ms=tuple(receipt_latencies_ms),
                steady_subscribers_complete=steady_complete,
                reconnected_subscribers_complete=reconnected_complete,
                raw_rest_catchup_valid_count=raw_rest_valid_count,
                reconnect_overlapped_ingestion=reconnect_overlapped,
                min_missed_during_disconnect=min_missed_during_disconnect,
                lost_events_count=lost_events_count,
                out_of_order_count=out_of_order_count,
            )
        finally:
            fleets_to_close = [
                *steady_fleet_procs,
                *([reconnect_fleet_proc] if reconnect_fleet_proc is not None else []),
            ]
            if fleets_to_close:
                await asyncio.gather(
                    *(fleet.shutdown() for fleet in fleets_to_close),
                    return_exceptions=True,
                )
            for server_proc in server_procs:
                if server_proc.poll() is None:
                    server_proc.terminate()
            for server_proc in server_procs:
                if server_proc.poll() is None:
                    try:
                        await asyncio.to_thread(server_proc.wait, 15)
                    except subprocess.TimeoutExpired:
                        server_proc.kill()
                        await asyncio.to_thread(server_proc.wait, 5)
            for server_log in server_logs:
                server_log.close()
            shim_dir.cleanup()
            layer = get_channel_layer()
            if layer is not None:
                await layer.flush()
            delete_pattern = getattr(cache, "delete_pattern", None)
            if callable(delete_pattern):
                await sync_to_async(delete_pattern)("*")
            channel_layers._backends = {}


@pytest.mark.unit
def test_percentile_ms_linear_interpolation_and_validation() -> None:
    assert percentile_ms([42.0], 0.95) == 42.0
    assert percentile_ms([10.0, 20.0, 30.0, 40.0, 50.0], 0.50) == 30.0
    assert percentile_ms([50.0, 10.0, 40.0, 20.0, 30.0], 0.95) == pytest.approx(48.0)
    assert percentile_ms([1.0, 2.0, 3.0, 4.0], 0.0) == 1.0
    assert percentile_ms([1.0, 2.0, 3.0, 4.0], 1.0) == 4.0

    with pytest.raises(ValueError, match="must not be empty"):
        percentile_ms([], 0.95)
    with pytest.raises(ValueError, match="between 0.0 and 1.0"):
        percentile_ms([1.0], 1.01)
    with pytest.raises(ValueError, match="between 0.0 and 1.0"):
        percentile_ms([1.0], -0.1)


@pytest.mark.django_db
def test_snapshot_query_count_invariant_across_trial_counts(settings) -> None:
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    channel_layers._backends = {}

    query_counts: dict[int, tuple[int, int]] = {}
    for scenario_count in (5, 50):
        seeded = seed_hosted_load_run(
            scenario_count=scenario_count,
            trials_per_scenario=1,
        )
        attempt = seeded.capability.attempt
        ingest_client = APIClient()
        headers = _attempt_headers(seeded.capability)
        events: list[dict[str, Any]] = []
        sequence = 0
        for index, scenario_key in enumerate(seeded.scenario_keys):
            sequence += 1
            events.append(
                build_signed_event(
                    attempt,
                    sequence=sequence,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    payload={"scenario_key": scenario_key},
                )
            )
            sequence += 1
            events.append(
                build_signed_event(
                    attempt,
                    sequence=sequence,
                    event_type=AlkV14EventType.SCENARIO_TURN.value,
                    payload=build_turn_payload(
                        scenario_key=scenario_key,
                        turn_number=1,
                        role=(
                            LiveTurnRole.WORKER if index == 0 else LiveTurnRole.AGENT
                        ),
                        handoff=(
                            {"from": "router", "to": "billing"} if index == 0 else None
                        ),
                    ),
                )
            )
        for offset in range(0, len(events), 50):
            response = ingest_client.post(
                _ingest_events_url(attempt.id),
                {
                    "schema_version": "futureagi.harness-event.v1",
                    "events": events[offset : offset + 50],
                },
                format="json",
                **headers,
            )
            assert response.status_code == 200
            assert response.json()["rejected"] == []

        api_client = APIClient()
        api_client.force_authenticate(user=seeded.user)
        snapshot_url = _live_snapshot_url(seeded.execution.id)
        invalidate_live_run_snapshot(seeded.execution.id)

        connection.queries_log.clear()
        with CaptureQueriesContext(connection) as cold_queries:
            cold_response = api_client.get(
                snapshot_url,
                HTTP_X_WORKSPACE_ID=str(seeded.workspace.id),
            )
        assert cold_response.status_code == 200
        cold_snapshot = cold_response.json()
        assert cold_snapshot["run"]["counts"]["total"] == scenario_count
        assert cold_snapshot["run"]["counts"]["running"] == scenario_count
        assert cold_snapshot["run"]["agent"]["multi_agent"] is True
        assert all(
            trial["turn_count"]
            == (0 if trial["scenario_key"] == seeded.scenario_keys[0] else 1)
            for trial in cold_snapshot["trials"]
        )

        connection.queries_log.clear()
        with CaptureQueriesContext(connection) as warm_queries:
            warm_response = api_client.get(
                snapshot_url,
                HTTP_X_WORKSPACE_ID=str(seeded.workspace.id),
            )
        assert warm_response.status_code == 200
        query_counts[scenario_count] = (len(cold_queries), len(warm_queries))

    # Query count must stay strictly invariant across a 10x increase in trial count.
    assert query_counts[5] == query_counts[50]


@pytest.mark.django_db
def test_ingestion_batch_query_count_is_bounded_and_preserves_dedup_and_conflicts(
    settings,
) -> None:
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    channel_layers._backends = {}

    seeded = seed_hosted_load_run(scenario_count=50, trials_per_scenario=1)
    attempt = seeded.capability.attempt
    client = APIClient()
    headers = _attempt_headers(seeded.capability)
    url = _ingest_events_url(attempt.id)

    started_batch = [
        build_signed_event(
            attempt,
            sequence=index + 1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": scenario_key},
        )
        for index, scenario_key in enumerate(seeded.scenario_keys)
    ]
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as started_queries:
        started_response = client.post(
            url,
            {"schema_version": "futureagi.harness-event.v1", "events": started_batch},
            format="json",
            **headers,
        )
    assert started_response.status_code == 200
    assert started_response.json() == {"acked_through_sequence": 50, "rejected": []}
    assert len(started_queries) <= INGEST_BATCH_MAX_QUERIES
    assert (
        CallExecution.objects.filter(
            test_execution=seeded.execution,
            status=CallExecution.CallStatus.ONGOING,
        ).count()
        == 50
    )

    turns_batch = [
        build_signed_event(
            attempt,
            sequence=51 + index,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=build_turn_payload(scenario_key=scenario_key, turn_number=1),
        )
        for index, scenario_key in enumerate(seeded.scenario_keys)
    ]
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as turns_queries:
        turns_response = client.post(
            url,
            {"schema_version": "futureagi.harness-event.v1", "events": turns_batch},
            format="json",
            **headers,
        )
    assert turns_response.status_code == 200
    assert turns_response.json() == {"acked_through_sequence": 100, "rejected": []}
    assert len(turns_queries) <= INGEST_BATCH_MAX_QUERIES

    # Intra-batch duplicate event_id, sequence conflict, unknown future event (T4),
    # and call_monitor redaction must preserve exact per-event semantics in one batch.
    secret_listen_url = "wss://monitor.vapi.example/calls/load-call?sig=SECRET_TOKEN"
    turn_event = build_signed_event(
        attempt,
        sequence=101,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        payload=build_turn_payload(scenario_key=seeded.scenario_keys[0], turn_number=2),
    )
    seq_conflict_event = build_signed_event(
        attempt,
        sequence=101,
        event_id="evt_seq_conflict_101",
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        payload=build_turn_payload(scenario_key=seeded.scenario_keys[1], turn_number=2),
    )
    unknown_future_event = build_signed_event(
        attempt,
        sequence=102,
        event_type="future_telemetry_v9",
        payload={"scenario_key": seeded.scenario_keys[0]},
    )
    monitor_event = build_signed_event(
        attempt,
        sequence=103,
        event_type=AlkV14EventType.CALL_MONITOR.value,
        payload={
            "scenario_key": seeded.scenario_keys[0],
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": secret_listen_url,
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5))
            .isoformat()
            .replace("+00:00", "Z"),
        },
    )
    mixed_response = client.post(
        url,
        {
            "schema_version": "futureagi.harness-event.v1",
            "events": [
                turn_event,
                dict(turn_event),
                seq_conflict_event,
                unknown_future_event,
                monitor_event,
            ],
        },
        format="json",
        **headers,
    )
    assert mixed_response.status_code == 200
    mixed_body = mixed_response.json()
    assert mixed_body["acked_through_sequence"] == 103
    rejection_codes = {
        item["event_id"]: item["code"] for item in mixed_body["rejected"]
    }
    assert rejection_codes == {
        "evt_seq_conflict_101": "event_sequence_conflict",
        unknown_future_event["event_id"]: "event_type_unknown",
    }

    stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
        event_id=monitor_event["event_id"]
    )
    assert stored_monitor.accepted is True
    assert isinstance(stored_monitor.payload, dict)
    assert stored_monitor.payload["redacted"] is True
    assert secret_listen_url not in json.dumps(stored_monitor.payload)

    # Full batch redelivery must stay idempotent and never bump live_event_seq.
    seeded.job.refresh_from_db()
    live_seq_before_replay = seeded.job.live_event_seq
    replay_response = client.post(
        url,
        {"schema_version": "futureagi.harness-event.v1", "events": turns_batch},
        format="json",
        **headers,
    )
    assert replay_response.status_code == 200
    assert replay_response.json()["rejected"] == []
    seeded.job.refresh_from_db()
    assert seeded.job.live_event_seq == live_seq_before_replay


class _LegacySingleEventLiveRunConsumer(LiveRunConsumer):
    """Simulates a pre-upgrade ASGI pod without live_run_event_batch."""

    async def live_run_event_batch(self, event: dict[str, Any]) -> None:
        raise AssertionError(
            "legacy ASGI worker without live_run_event_batch received a batch message"
        )


@pytest.mark.django_db(transaction=True)
def test_ws_batch_channel_message_preserves_t17_redaction_and_rolling_compat(
    settings,
) -> None:
    # Default must remain False for safe rolling deploys and rollbacks.
    assert settings.LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED is False
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    channel_layers._backends = {}

    seeded = seed_hosted_load_run(scenario_count=2, trials_per_scenario=1)
    ws_path = _live_ws_path(seeded.execution.id)
    ws_subprotocols = _live_ws_subprotocols(seeded.access_token)
    secret_url = "wss://monitor.vapi.example/calls/raw-batch?sig=TOP_SECRET_999"
    legacy_ws_app = JWTAuthMiddleware(
        URLRouter(
            [
                re_path(
                    r"^ws/simulate/runs/(?P<test_execution_id>[^/]+)/$",
                    _LegacySingleEventLiveRunConsumer.as_asgi(),
                )
            ]
        )
    )

    sample_multi_events = [
        (
            1,
            {
                "seq": 1,
                "type": LiveViewEventType.SCENARIO_STARTED.value,
                "at": "2026-12-04T12:00:00Z",
                "scenario_key": seeded.scenario_keys[0],
                "payload": {"scenario_key": seeded.scenario_keys[0]},
            },
        ),
        (
            2,
            {
                "seq": 2,
                "type": LiveViewEventType.SCENARIO_TURN.value,
                "at": "2026-12-04T12:00:01Z",
                "scenario_key": seeded.scenario_keys[0],
                "payload": build_turn_payload(
                    scenario_key=seeded.scenario_keys[0], turn_number=1
                ),
            },
        ),
        (
            3,
            {
                "seq": 3,
                "type": LiveViewEventType.CALL_MONITOR.value,
                "at": "2026-12-04T12:00:02Z",
                "scenario_key": seeded.scenario_keys[0],
                "payload": {
                    "scenario_key": seeded.scenario_keys[0],
                    "provider": "vapi",
                    "listen_url": secret_url,
                    "expires_at": "2026-12-04T12:30:00Z",
                },
            },
        ),
    ]

    async def run() -> None:
        layer = get_channel_layer()
        assert layer is not None
        recorded_messages: list[dict[str, Any]] = []
        recorded_message_types: list[str] = []
        original_group_send = layer.group_send

        async def recording_group_send(group: str, message: dict[str, Any]) -> None:
            recorded_messages.append(message)
            recorded_message_types.append(str(message.get("type")))
            await original_group_send(group, message)

        # Case A: LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED=False (rolling-deploy default).
        # Emits only legacy live_run.event messages consumable by old ASGI workers.
        legacy_comm = WebsocketCommunicator(
            legacy_ws_app, ws_path, subprotocols=ws_subprotocols
        )
        connected, detail = await legacy_comm.connect(timeout=10)
        assert connected, detail
        try:
            with patch.object(layer, "group_send", side_effect=recording_group_send):
                published_legacy = await sync_to_async(publish_live_run_events)(
                    seeded.execution.id,
                    sample_multi_events,
                )
            assert published_legacy is True
            assert recorded_message_types == [
                LiveRunChannelMessageType.EVENT.value,
                LiveRunChannelMessageType.EVENT.value,
                LiveRunChannelMessageType.EVENT.value,
            ]
            legacy_frames = [
                await legacy_comm.receive_json_from(timeout=5) for _ in range(3)
            ]
            assert [frame["seq"] for frame in legacy_frames] == [1, 2, 3]
            assert secret_url not in json.dumps(legacy_frames[2])
            assert "listen_url" not in json.dumps(legacy_frames[2]).lower()
            assert legacy_frames[2]["event"]["payload"]["redacted"] is True
        finally:
            await legacy_comm.disconnect()

        # Case B: LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED=True (post-deploy batch mode).
        # Single event stays live_run.event; multi-event emits one live_run.event_batch
        # unpacked to identical per-event wire frames with T17 redaction intact.
        recorded_message_types.clear()
        settings.LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED = True
        modern_comm = WebsocketCommunicator(
            WS_APPLICATION, ws_path, subprotocols=ws_subprotocols
        )
        connected, detail = await modern_comm.connect(timeout=10)
        assert connected, detail
        try:
            with patch.object(layer, "group_send", side_effect=recording_group_send):
                single_published = await sync_to_async(publish_live_run_events)(
                    seeded.execution.id,
                    [sample_multi_events[0]],
                )
                batch_published = await sync_to_async(publish_live_run_events)(
                    seeded.execution.id,
                    sample_multi_events,
                )
            assert single_published is True
            assert batch_published is True
            assert recorded_message_types == [
                LiveRunChannelMessageType.EVENT.value,
                LiveRunChannelMessageType.EVENT_BATCH.value,
            ]
            single_frame = await modern_comm.receive_json_from(timeout=5)
            assert single_frame == legacy_frames[0]
            batch_frames = [
                await modern_comm.receive_json_from(timeout=5) for _ in range(3)
            ]
            assert batch_frames == legacy_frames
            assert secret_url not in json.dumps(batch_frames[2])
            assert "listen_url" not in json.dumps(batch_frames[2]).lower()
            assert batch_frames[2]["event"]["payload"]["redacted"] is True

            # Verify broadcast_id allows Redis-deserialized copies to reuse the
            # worker-local sanitized JSON cache without re-running sanitization.
            batch_message = recorded_messages[-1]
            assert isinstance(batch_message.get("broadcast_id"), str)
            redis_copy = json.loads(json.dumps(batch_message))
            encoded_first = LiveRunConsumer._encoded_frames_for_event(
                redis_copy, is_batch=True
            )
            redis_second_copy = json.loads(json.dumps(batch_message))
            with patch.object(
                LiveRunConsumer,
                "_sanitize_channel_event_frame",
                side_effect=AssertionError("expected broadcast_id cache hit"),
            ):
                encoded_cached = LiveRunConsumer._encoded_frames_for_event(
                    redis_second_copy, is_batch=True
                )
            assert encoded_cached == encoded_first
            assert secret_url not in "".join(encoded_cached)
        finally:
            await modern_comm.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_scaled_live_view_load_and_reconnect_gap_resync() -> None:
    metrics = asyncio.run(
        run_live_view_load_scenario(
            scenario_count=CI_SCALE_SCENARIO_COUNT,
            trials_per_scenario=CI_SCALE_TRIALS_PER_SCENARIO,
            turn_rounds=CI_SCALE_TURN_ROUNDS,
            batch_size=CI_SCALE_BATCH_SIZE,
            subscriber_count=CI_SCALE_WS_SUBSCRIBERS,
            reconnecting_subscriber_count=CI_SCALE_RECONNECTING_SUBSCRIBERS,
            target_events_per_second=CI_SCALE_TARGET_EVENTS_PER_SECOND,
            fanout_timeout_seconds=15.0,
        )
    )
    assert metrics.trial_count == CI_SCALE_SCENARIO_COUNT * CI_SCALE_TRIALS_PER_SCENARIO
    assert metrics.achieved_events_per_second > 0.0
    assert metrics.receipts_ingested == CI_SCALE_RECEIPT_COUNT
    assert metrics.call_monitor_events_ingested == CI_SCALE_CALL_MONITOR_COUNT
    assert (
        metrics.scenario_grading_events_ingested
        == CI_SCALE_RECEIPT_COUNT + CI_SCALE_GRADING_ONLY_COUNT
    )
    assert metrics.concurrent_cold_snapshot_samples >= CI_SCALE_MIN_CONCURRENT_SNAPSHOTS
    assert metrics.concurrent_warm_snapshot_samples >= CI_SCALE_MIN_CONCURRENT_SNAPSHOTS
    assert (
        metrics.concurrent_trial_evidence_samples
        >= CI_SCALE_MIN_CONCURRENT_TRIAL_EVIDENCE
    )
    assert (
        len(metrics.snapshot_cold_latencies_ms)
        == metrics.concurrent_cold_snapshot_samples
    )
    assert (
        len(metrics.snapshot_warm_latencies_ms)
        == metrics.concurrent_warm_snapshot_samples
    )
    assert metrics.max_steady_subscriber_backlog <= CI_SCALE_MAX_STEADY_BACKLOG
    assert metrics.steady_subscribers_complete == metrics.steady_subscriber_count
    assert (
        metrics.reconnected_subscribers_complete
        == metrics.reconnecting_subscriber_count
    )
    assert metrics.raw_rest_catchup_valid_count == metrics.reconnecting_subscriber_count
    assert metrics.reconnect_overlapped_ingestion is True
    assert metrics.min_missed_during_disconnect > 0
    assert metrics.lost_events_count == 0
    assert metrics.out_of_order_count == 0
    assert metrics.warm_cache_burst_samples == CI_SCALE_WARM_CACHE_BURST_SAMPLES
    assert metrics.ingest_p95_ms > 0.0
    assert metrics.snapshot_cold_p95_ms > 0.0
    assert metrics.snapshot_warm_p95_ms > 0.0
    assert metrics.warm_cache_burst_p95_ms > 0.0


@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("LIVE_VIEW_LOAD") != "1",
    reason="Set LIVE_VIEW_LOAD=1 to run the full 500-trial x 200-WS load benchmark.",
)
@pytest.mark.django_db(transaction=True)
def test_full_scale_500_trials_200_ws_subscribers_load_and_reconnect() -> None:
    metrics = asyncio.run(
        run_live_view_load_scenario_multiworker(
            scenario_count=FULL_SCALE_SCENARIO_COUNT,
            trials_per_scenario=FULL_SCALE_TRIALS_PER_SCENARIO,
            turn_rounds=FULL_SCALE_TURN_ROUNDS,
            batch_size=FULL_SCALE_BATCH_SIZE,
            subscriber_count=FULL_SCALE_WS_SUBSCRIBERS,
            reconnecting_subscriber_count=FULL_SCALE_RECONNECTING_SUBSCRIBERS,
            target_events_per_second=FULL_SCALE_TARGET_EVENTS_PER_SECOND,
            http_workers=FULL_SCALE_HTTP_WORKERS,
            ws_workers=FULL_SCALE_WS_WORKERS,
            fanout_timeout_seconds=FULL_SCALE_FANOUT_TIMEOUT_SECONDS,
        )
    )
    print(
        "\n=== LV-Q4 Full-Scale Concurrent Load Benchmark Results ===\n"
        f"Trials: {metrics.trial_count} | WS subscribers: {metrics.subscriber_count} "
        f"({metrics.steady_subscriber_count} steady + "
        f"{metrics.reconnecting_subscriber_count} overlapping forced reconnect)\n"
        f"Total live events: {metrics.total_live_events} "
        f"(batches={len(metrics.ingest_latencies_ms)}, batch_size<={FULL_SCALE_BATCH_SIZE})\n"
        f"Sustained throughput:  {metrics.achieved_events_per_second:.1f} events/s "
        f"(target >= {FULL_SCALE_MIN_THROUGHPUT_EPS:.0f} events/s)\n"
        f"Max steady WS backlog: {metrics.max_steady_subscriber_backlog} events "
        f"(bound <= {FULL_SCALE_MAX_STEADY_BACKLOG})\n"
        f"Ingest latency:        p50={metrics.ingest_p50_ms:.1f}ms | "
        f"p95={metrics.ingest_p95_ms:.1f}ms | max={metrics.ingest_max_ms:.1f}ms "
        f"(budget < {INGEST_P95_BUDGET_MS:.0f}ms)\n"
        f"Snapshot COLD latency (concurrent-only): "
        f"p50={metrics.snapshot_cold_p50_ms:.1f}ms | "
        f"p95={metrics.snapshot_cold_p95_ms:.1f}ms "
        f"(concurrent_samples={metrics.concurrent_cold_snapshot_samples}, "
        f"budget < {SNAPSHOT_P95_BUDGET_MS:.0f}ms)\n"
        f"Snapshot WARM latency (concurrent-only): "
        f"p50={metrics.snapshot_warm_p50_ms:.1f}ms | "
        f"p95={metrics.snapshot_warm_p95_ms:.1f}ms "
        f"(concurrent_samples={metrics.concurrent_warm_snapshot_samples}, "
        f"total_concurrent={metrics.concurrent_total_snapshot_samples}, "
        f"budget < {SNAPSHOT_P95_BUDGET_MS:.0f}ms)\n"
        f"Snapshot WARM-CACHE burst (liveness overlay): "
        f"p50={metrics.warm_cache_burst_p50_ms:.1f}ms | "
        f"p95={metrics.warm_cache_burst_p95_ms:.1f}ms "
        f"(burst_samples={metrics.warm_cache_burst_samples}, "
        f"total_snapshots={metrics.total_snapshot_samples}, "
        f"budget < {WARM_CACHE_BURST_P95_BUDGET_MS:.0f}ms)\n"
        f"Trial evidence poll:   p95={metrics.trial_evidence_p95_ms:.1f}ms "
        f"(concurrent_samples={metrics.concurrent_trial_evidence_samples})\n"
        f"Realistic mix:         call_monitor={metrics.call_monitor_events_ingested} | "
        f"scenario_grading={metrics.scenario_grading_events_ingested} | "
        f"receipts={metrics.receipts_ingested} (p95={metrics.receipt_p95_ms:.1f}ms)\n"
        f"WS fanout complete:    steady={metrics.steady_subscribers_complete}/"
        f"{metrics.steady_subscriber_count} | "
        f"reconnected={metrics.reconnected_subscribers_complete}/"
        f"{metrics.reconnecting_subscriber_count} "
        f"(raw_rest_strictly_increasing={metrics.raw_rest_catchup_valid_count}/"
        f"{metrics.reconnecting_subscriber_count}, "
        f"overlap={metrics.reconnect_overlapped_ingestion}, "
        f"min_missed_recovered={metrics.min_missed_during_disconnect})\n"
        f"Event integrity:       lost_events={metrics.lost_events_count} | "
        f"out_of_order={metrics.out_of_order_count}\n"
    )

    assert metrics.trial_count == 500
    assert metrics.subscriber_count == 200
    assert len(metrics.ingest_latencies_ms) >= FULL_SCALE_MIN_INGEST_BATCHES
    assert metrics.receipts_ingested == FULL_SCALE_RECEIPT_COUNT
    assert metrics.call_monitor_events_ingested == FULL_SCALE_CALL_MONITOR_COUNT
    assert (
        metrics.scenario_grading_events_ingested
        == FULL_SCALE_RECEIPT_COUNT + FULL_SCALE_GRADING_ONLY_COUNT
    )
    assert metrics.achieved_events_per_second >= FULL_SCALE_MIN_THROUGHPUT_EPS
    assert (
        metrics.concurrent_total_snapshot_samples >= FULL_SCALE_MIN_CONCURRENT_SNAPSHOTS
    )
    assert (
        metrics.concurrent_cold_snapshot_samples
        >= FULL_SCALE_MIN_CONCURRENT_SNAPSHOTS_PER_CLASS
    )
    assert (
        metrics.concurrent_warm_snapshot_samples
        >= FULL_SCALE_MIN_CONCURRENT_SNAPSHOTS_PER_CLASS
    )
    assert metrics.warm_cache_burst_samples == FULL_SCALE_WARM_CACHE_BURST_SAMPLES
    assert metrics.total_snapshot_samples >= FULL_SCALE_MIN_TOTAL_SNAPSHOTS
    assert (
        metrics.concurrent_trial_evidence_samples
        >= FULL_SCALE_MIN_CONCURRENT_TRIAL_EVIDENCE
    )
    assert (
        len(metrics.snapshot_cold_latencies_ms)
        == metrics.concurrent_cold_snapshot_samples
    )
    assert (
        len(metrics.snapshot_warm_latencies_ms)
        == metrics.concurrent_warm_snapshot_samples
    )
    assert metrics.max_steady_subscriber_backlog <= FULL_SCALE_MAX_STEADY_BACKLOG
    assert (
        metrics.steady_subscribers_complete
        == FULL_SCALE_WS_SUBSCRIBERS - FULL_SCALE_RECONNECTING_SUBSCRIBERS
    )
    assert (
        metrics.reconnected_subscribers_complete == FULL_SCALE_RECONNECTING_SUBSCRIBERS
    )
    assert metrics.raw_rest_catchup_valid_count == FULL_SCALE_RECONNECTING_SUBSCRIBERS
    assert metrics.reconnect_overlapped_ingestion is True
    assert metrics.min_missed_during_disconnect >= FULL_SCALE_SCENARIO_COUNT
    assert metrics.lost_events_count == 0
    assert metrics.out_of_order_count == 0
    assert metrics.ingest_p95_ms < INGEST_P95_BUDGET_MS
    assert metrics.snapshot_cold_p95_ms < SNAPSHOT_P95_BUDGET_MS
    assert metrics.snapshot_warm_p95_ms < SNAPSHOT_P95_BUDGET_MS
    assert metrics.warm_cache_burst_p95_ms < WARM_CACHE_BURST_P95_BUDGET_MS
