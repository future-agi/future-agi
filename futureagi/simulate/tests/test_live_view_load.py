"""Load, scale, reconnect, and query-budget tests for Simulation Live View (LV-Q4)."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from channels.layers import channel_layers, get_channel_layer
from channels.routing import URLRouter
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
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
    live_run_group_name,
    publish_live_run_events,
)
from sockets.routing import websocket_urlpatterns
from tfc.constants.levels import Level
from tfc.middleware.jwt_auth import JWTAuthMiddleware
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

INGEST_P95_BUDGET_MS = 200.0
SNAPSHOT_P95_BUDGET_MS = 300.0
# Generous wall-clock ceiling for the shared-runner CI smoke test; strict
# 200ms / 300ms SLO budgets are enforced in the dedicated LIVE_VIEW_LOAD=1 run.
CI_SCALE_LATENCY_GUARD_MS = 2000.0

FULL_SCALE_SCENARIO_COUNT = 100
FULL_SCALE_TRIALS_PER_SCENARIO = 5
FULL_SCALE_TURN_ROUNDS = 3
FULL_SCALE_BATCH_SIZE = 100
FULL_SCALE_WS_SUBSCRIBERS = 200
FULL_SCALE_RECONNECTING_SUBSCRIBERS = 20
FULL_SCALE_SNAPSHOT_SAMPLES = 20
FULL_SCALE_FANOUT_TIMEOUT_SECONDS = 30.0

CI_SCALE_SCENARIO_COUNT = 4
CI_SCALE_TRIALS_PER_SCENARIO = 5
CI_SCALE_TURN_ROUNDS = 3
CI_SCALE_BATCH_SIZE = 10
CI_SCALE_WS_SUBSCRIBERS = 10
CI_SCALE_RECONNECTING_SUBSCRIBERS = 4
CI_SCALE_SNAPSHOT_SAMPLES = 5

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


@dataclass(frozen=True)
class LoadRunMetrics:
    trial_count: int
    subscriber_count: int
    steady_subscriber_count: int
    reconnecting_subscriber_count: int
    total_live_events: int
    ingest_latencies_ms: tuple[float, ...]
    snapshot_cold_latencies_ms: tuple[float, ...]
    snapshot_warm_latencies_ms: tuple[float, ...]
    steady_subscribers_complete: int
    reconnected_subscribers_complete: int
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


@dataclass
class _SubscriberState:
    communicator: WebsocketCommunicator
    drain_task: asyncio.Task[None] | None = None
    ws_seqs: list[int] = field(default_factory=list)
    pre_drop_seqs: list[int] = field(default_factory=list)
    rest_catchup_seqs: set[int] = field(default_factory=set)
    out_of_order_count: int = 0
    last_ws_seq: int = 0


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
    return {
        "scenario_key": scenario_key,
        "turn": turn_number,
        "role": resolved_role.value,
        "participant": resolved_role.value,
        "start_ms": turn_number * 2000,
        "end_ms": turn_number * 2000 + 850,
        "text": f"Turn {turn_number} utterance for {scenario_key}",
        "truncated": False,
        "interrupted": False,
        "tool_calls": [],
        "handoff": handoff,
    }


def _attempt_headers(capability: AttemptCapability) -> dict[str, Any]:
    return {
        "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
        "HTTP_X_HARNESS_FENCE": capability.fence,
    }


def _ingest_events_url(attempt_id: uuid.UUID) -> str:
    return f"/simulate/api/harness/attempts/{attempt_id}/events/"


def _live_snapshot_url(execution_id: uuid.UUID) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/live/"


def _live_events_url(execution_id: uuid.UUID) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/live/events/"


def _live_ws_path(execution_id: uuid.UUID, access_token: str) -> str:
    return f"/ws/simulate/runs/{execution_id}/?token={access_token}"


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
            state.ws_seqs.append(seq)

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
) -> list[int]:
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


async def run_live_view_load_scenario(
    *,
    scenario_count: int,
    trials_per_scenario: int,
    turn_rounds: int,
    batch_size: int,
    subscriber_count: int,
    reconnecting_subscriber_count: int,
    snapshot_samples: int,
    fanout_timeout_seconds: float = FULL_SCALE_FANOUT_TIMEOUT_SECONDS,
) -> LoadRunMetrics:
    """Execute end-to-end live-view ingestion, snapshot, and 200-WS reconnect benchmark."""
    if not 0 < reconnecting_subscriber_count < subscriber_count:
        raise ValueError(
            "reconnecting_subscriber_count must be between 1 and subscriber_count - 1."
        )
    if turn_rounds < 3:
        raise ValueError(
            "turn_rounds must be at least 3 to exercise mid-stream reconnect."
        )

    redis_prefix = f"lv-q4-{uuid.uuid4().hex[:8]}"
    channel_layer_config, cache_config = _build_redis_layer_and_cache(redis_prefix)

    with override_settings(
        CHANNEL_LAYERS=channel_layer_config,
        CACHES=cache_config,
        SIMULATE_LIVE_VIEW_ENABLED=True,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        SOCKET_MEMBERSHIP_REVALIDATE_SECONDS=300,
    ):
        channel_layers._backends = {}
        seeded = await sync_to_async(seed_hosted_load_run)(
            scenario_count=scenario_count,
            trials_per_scenario=trials_per_scenario,
        )
        trial_count = len(seeded.scenario_keys)
        steady_count = subscriber_count - reconnecting_subscriber_count
        ws_path = _live_ws_path(seeded.execution.id, seeded.access_token)
        ingest_url = _ingest_events_url(seeded.capability.attempt.id)
        ingest_headers = _attempt_headers(seeded.capability)
        snapshot_url = _live_snapshot_url(seeded.execution.id)

        subscribers: list[_SubscriberState] = []
        try:
            communicators = [
                WebsocketCommunicator(WS_APPLICATION, ws_path)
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

            ingest_client = APIClient()
            snapshot_client = APIClient()
            snapshot_client.force_authenticate(user=seeded.user)

            def post_batch(events_batch: list[dict[str, Any]]) -> float:
                started = time.perf_counter()
                response = ingest_client.post(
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

            def get_snapshot() -> tuple[float, dict[str, Any]]:
                started = time.perf_counter()
                response = snapshot_client.get(
                    snapshot_url,
                    HTTP_X_WORKSPACE_ID=str(seeded.workspace.id),
                )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                assert response.status_code == 200, response.content[:300]
                return elapsed_ms, response.json()

            # Warm lazy DRF view imports and initial heartbeat so timing measures steady state.
            sequence = 1
            warmup_heartbeat = build_signed_event(
                seeded.capability.attempt,
                sequence=sequence,
                event_type=AlkV14EventType.HEARTBEAT.value,
                payload={"active": [], "queued": trial_count},
            )
            await sync_to_async(post_batch)([warmup_heartbeat])
            await sync_to_async(get_snapshot)()

            ingest_latencies_ms: list[float] = []

            async def emit_events_in_batches(
                events: list[dict[str, Any]],
                active_subscribers: Sequence[_SubscriberState],
            ) -> None:
                for offset in range(0, len(events), batch_size):
                    batch = events[offset : offset + batch_size]
                    elapsed_ms = await sync_to_async(post_batch)(batch)
                    ingest_latencies_ms.append(elapsed_ms)
                    # Let the in-process ASGI fanout tasks drain this batch before
                    # timing the next HTTP POST so test-client draining on the same
                    # event loop does not stall the next batch's Redis publish.
                    batch_end_seq = batch[-1]["sequence"]
                    drain_deadline = time.perf_counter() + fanout_timeout_seconds
                    while time.perf_counter() < drain_deadline and any(
                        subscriber.last_ws_seq < batch_end_seq
                        for subscriber in active_subscribers
                    ):
                        await asyncio.sleep(0.005)

            # Phase 1: scenario_started for all concurrent trials + heartbeat.
            started_events: list[dict[str, Any]] = []
            for scenario_key in seeded.scenario_keys:
                sequence += 1
                started_events.append(
                    build_signed_event(
                        seeded.capability.attempt,
                        sequence=sequence,
                        event_type=LiveViewEventType.SCENARIO_STARTED.value,
                        payload={"scenario_key": scenario_key},
                    )
                )
            sequence += 1
            started_events.append(
                build_signed_event(
                    seeded.capability.attempt,
                    sequence=sequence,
                    event_type=AlkV14EventType.HEARTBEAT.value,
                    payload={"active": list(seeded.scenario_keys), "queued": 0},
                )
            )
            await emit_events_in_batches(started_events, subscribers)

            # Phase 2: turn rounds + heartbeats with forced mid-stream WS reconnect & gap resync.
            for round_index in range(1, turn_rounds + 1):
                if round_index == 2:
                    # Wait until reconnecting subscribers have observed Phase 1 + Round 1 frames,
                    # then forcibly disconnect them so they genuinely miss Round 2 over WS.
                    pre_drop_target = sequence
                    deadline = time.perf_counter() + fanout_timeout_seconds
                    while time.perf_counter() < deadline and any(
                        sub.last_ws_seq < pre_drop_target
                        for sub in reconnecting_subscribers
                    ):
                        await asyncio.sleep(0.05)

                    await _disconnect_subscribers(reconnecting_subscribers)
                    for subscriber in reconnecting_subscribers:
                        subscriber.pre_drop_seqs = list(subscriber.ws_seqs)
                        subscriber.ws_seqs = []
                        subscriber.last_ws_seq = 0

                round_events: list[dict[str, Any]] = []
                for scenario_key in seeded.scenario_keys:
                    sequence += 1
                    round_events.append(
                        build_signed_event(
                            seeded.capability.attempt,
                            sequence=sequence,
                            event_type=AlkV14EventType.SCENARIO_TURN.value,
                            payload=build_turn_payload(
                                scenario_key=scenario_key,
                                turn_number=round_index,
                            ),
                        )
                    )
                sequence += 1
                round_events.append(
                    build_signed_event(
                        seeded.capability.attempt,
                        sequence=sequence,
                        event_type=AlkV14EventType.HEARTBEAT.value,
                        payload={"active": list(seeded.scenario_keys), "queued": 0},
                    )
                )
                active_for_round = (
                    steady_subscribers if round_index == 2 else subscribers
                )
                await emit_events_in_batches(round_events, active_for_round)

                if round_index == 2:
                    # Reconnect WebSockets BEFORE REST catch-up so new live frames are buffered.
                    reconnected_comms = [
                        WebsocketCommunicator(WS_APPLICATION, ws_path)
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
                        subscriber.communicator = communicator
                        subscriber.drain_task = _drain_subscriber_loop(
                            subscriber, parsed_frame_cache
                        )

                    # Catch up missed events via cursor-paginated REST /live/events/?after=<last_seq>.
                    unique_after_cursors = {
                        (
                            subscriber.pre_drop_seqs[-1]
                            if subscriber.pre_drop_seqs
                            else 0
                        )
                        for subscriber in reconnecting_subscribers
                    }
                    catchup_by_cursor: dict[int, list[int]] = {}
                    for after_seq in unique_after_cursors:
                        catchup_by_cursor[after_seq] = await sync_to_async(
                            _fetch_all_events_after
                        )(
                            user=seeded.user,
                            workspace=seeded.workspace,
                            execution_id=seeded.execution.id,
                            after_seq=after_seq,
                        )
                    for subscriber in reconnecting_subscribers:
                        after_seq = (
                            subscriber.pre_drop_seqs[-1]
                            if subscriber.pre_drop_seqs
                            else 0
                        )
                        subscriber.rest_catchup_seqs.update(
                            catchup_by_cursor[after_seq]
                        )

            total_live_events = sequence

            # Wait for all 200 live WS subscribers (steady + reconnected) to receive final event.
            deadline = time.perf_counter() + fanout_timeout_seconds
            while time.perf_counter() < deadline and any(
                subscriber.last_ws_seq < total_live_events for subscriber in subscribers
            ):
                await asyncio.sleep(0.05)

            # Sample cold and warm snapshot latencies at peak trial + event volume.
            snapshot_cold_latencies_ms: list[float] = []
            snapshot_warm_latencies_ms: list[float] = []
            latest_snapshot: dict[str, Any] | None = None
            for _ in range(snapshot_samples):
                await sync_to_async(invalidate_live_run_snapshot)(seeded.execution.id)
                cold_ms, cold_snapshot = await sync_to_async(get_snapshot)()
                warm_ms, _ = await sync_to_async(get_snapshot)()
                snapshot_cold_latencies_ms.append(cold_ms)
                snapshot_warm_latencies_ms.append(warm_ms)
                latest_snapshot = cold_snapshot

            assert latest_snapshot is not None
            serializer = LiveRunSnapshotSerializer(data=latest_snapshot)
            assert serializer.is_valid(), serializer.errors
            assert latest_snapshot["cursor"] == str(total_live_events)
            assert latest_snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
            assert latest_snapshot["run"]["counts"]["total"] == trial_count
            assert latest_snapshot["run"]["counts"]["running"] == trial_count
            assert len(latest_snapshot["trials"]) == trial_count
            assert all(
                trial["turn_count"] == turn_rounds
                for trial in latest_snapshot["trials"]
            )

            expected_sequence = list(range(1, total_live_events + 1))
            steady_complete = 0
            reconnected_complete = 0
            lost_events_count = 0
            out_of_order_count = 0
            missed_counts: list[int] = []

            for subscriber in steady_subscribers:
                out_of_order_count += subscriber.out_of_order_count
                missing = len(set(expected_sequence) - set(subscriber.ws_seqs))
                lost_events_count += missing
                if subscriber.ws_seqs == expected_sequence:
                    steady_complete += 1

            for subscriber in reconnecting_subscribers:
                out_of_order_count += subscriber.out_of_order_count
                pre_drop_set = set(subscriber.pre_drop_seqs)
                missed_recovered = len(subscriber.rest_catchup_seqs - pre_drop_set)
                missed_counts.append(missed_recovered)
                merged_seqs = sorted(
                    pre_drop_set
                    | subscriber.rest_catchup_seqs
                    | set(subscriber.ws_seqs)
                )
                missing = len(set(expected_sequence) - set(merged_seqs))
                lost_events_count += missing
                if (
                    merged_seqs == expected_sequence
                    and subscriber.out_of_order_count == 0
                ):
                    reconnected_complete += 1

            return LoadRunMetrics(
                trial_count=trial_count,
                subscriber_count=subscriber_count,
                steady_subscriber_count=steady_count,
                reconnecting_subscriber_count=reconnecting_subscriber_count,
                total_live_events=total_live_events,
                ingest_latencies_ms=tuple(ingest_latencies_ms),
                snapshot_cold_latencies_ms=tuple(snapshot_cold_latencies_ms),
                snapshot_warm_latencies_ms=tuple(snapshot_warm_latencies_ms),
                steady_subscribers_complete=steady_complete,
                reconnected_subscribers_complete=reconnected_complete,
                min_missed_during_disconnect=min(missed_counts),
                lost_events_count=lost_events_count,
                out_of_order_count=out_of_order_count,
            )
        finally:
            await _disconnect_subscribers(subscribers)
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
                            LiveTurnRole.WORKER if index == 0 else LiveTurnRole.CALLER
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
        assert all(trial["turn_count"] == 1 for trial in cold_snapshot["trials"])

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


@pytest.mark.django_db(transaction=True)
def test_ws_batch_channel_message_preserves_t17_redaction_and_rolling_compat(
    settings,
) -> None:
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    channel_layers._backends = {}

    seeded = seed_hosted_load_run(scenario_count=2, trials_per_scenario=1)
    ws_path = _live_ws_path(seeded.execution.id, seeded.access_token)
    secret_url = "wss://monitor.vapi.example/calls/raw-batch?sig=TOP_SECRET_999"

    async def run() -> None:
        communicator = WebsocketCommunicator(WS_APPLICATION, ws_path)
        connected, detail = await communicator.connect(timeout=10)
        assert connected, detail
        try:
            # Single event publishes legacy live_run.event for rolling-deploy compatibility.
            single_published = await sync_to_async(publish_live_run_events)(
                seeded.execution.id,
                [
                    (
                        1,
                        {
                            "seq": 1,
                            "type": LiveViewEventType.SCENARIO_STARTED.value,
                            "at": "2026-12-04T12:00:00Z",
                            "scenario_key": seeded.scenario_keys[0],
                            "payload": {"scenario_key": seeded.scenario_keys[0]},
                        },
                    )
                ],
            )
            assert single_published is True
            frame_1 = await communicator.receive_json_from(timeout=5)
            assert frame_1["type"] == LiveWsFrameType.EVENT.value
            assert frame_1["seq"] == 1

            # Multi-event publish uses live_run.event_batch and unpacks to individual wire frames.
            batch_published = await sync_to_async(publish_live_run_events)(
                seeded.execution.id,
                [
                    (
                        2,
                        {
                            "seq": 2,
                            "type": LiveViewEventType.SCENARIO_TURN.value,
                            "at": "2026-12-04T12:00:02Z",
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
                            "at": "2026-12-04T12:00:03Z",
                            "scenario_key": seeded.scenario_keys[0],
                            "payload": {
                                "scenario_key": seeded.scenario_keys[0],
                                "provider": CallMonitorProvider.VAPI.value,
                                "listen_url": secret_url,
                                "expires_at": "2026-12-04T12:15:00Z",
                            },
                        },
                    ),
                ],
            )
            assert batch_published is True
            frame_2 = await communicator.receive_json_from(timeout=5)
            frame_3 = await communicator.receive_json_from(timeout=5)
            assert [frame_2["seq"], frame_3["seq"]] == [2, 3]
            assert secret_url not in json.dumps(frame_3)
            assert "listen_url" not in json.dumps(frame_3).lower()
            assert frame_3["event"]["payload"]["redacted"] is True

            # Defense-in-depth: raw group_send of live_run.event_batch with listen_url is redacted.
            layer = get_channel_layer()
            assert layer is not None
            await layer.group_send(
                live_run_group_name(seeded.execution.id),
                {
                    "type": LiveRunChannelMessageType.EVENT_BATCH.value,
                    "frames": [
                        {
                            "type": LiveWsFrameType.EVENT.value,
                            "seq": 4,
                            "event": {
                                "seq": 4,
                                "type": LiveViewEventType.CALL_MONITOR.value,
                                "at": "2026-12-04T12:00:04Z",
                                "scenario_key": seeded.scenario_keys[0],
                                "payload": {
                                    "scenario_key": seeded.scenario_keys[0],
                                    "provider": CallMonitorProvider.VAPI.value,
                                    "listen_url": secret_url,
                                    "expires_at": "2026-12-04T12:15:00Z",
                                },
                            },
                        }
                    ],
                },
            )
            frame_4 = await communicator.receive_json_from(timeout=5)
            assert frame_4["seq"] == 4
            assert secret_url not in json.dumps(frame_4)
            assert "listen_url" not in json.dumps(frame_4).lower()
            assert frame_4["event"]["payload"]["redacted"] is True
        finally:
            await communicator.disconnect()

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
            snapshot_samples=CI_SCALE_SNAPSHOT_SAMPLES,
            fanout_timeout_seconds=15.0,
        )
    )
    assert metrics.trial_count == CI_SCALE_SCENARIO_COUNT * CI_SCALE_TRIALS_PER_SCENARIO
    assert metrics.steady_subscribers_complete == metrics.steady_subscriber_count
    assert (
        metrics.reconnected_subscribers_complete
        == metrics.reconnecting_subscriber_count
    )
    assert metrics.min_missed_during_disconnect > 0
    assert metrics.lost_events_count == 0
    assert metrics.out_of_order_count == 0
    assert 0.0 < metrics.ingest_p95_ms < CI_SCALE_LATENCY_GUARD_MS
    assert 0.0 < metrics.snapshot_cold_p95_ms < CI_SCALE_LATENCY_GUARD_MS
    assert 0.0 < metrics.snapshot_warm_p95_ms < CI_SCALE_LATENCY_GUARD_MS


@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("LIVE_VIEW_LOAD") != "1",
    reason="Set LIVE_VIEW_LOAD=1 to run the full 500-trial x 200-WS load benchmark.",
)
@pytest.mark.django_db(transaction=True)
def test_full_scale_500_trials_200_ws_subscribers_load_and_reconnect() -> None:
    metrics = asyncio.run(
        run_live_view_load_scenario(
            scenario_count=FULL_SCALE_SCENARIO_COUNT,
            trials_per_scenario=FULL_SCALE_TRIALS_PER_SCENARIO,
            turn_rounds=FULL_SCALE_TURN_ROUNDS,
            batch_size=FULL_SCALE_BATCH_SIZE,
            subscriber_count=FULL_SCALE_WS_SUBSCRIBERS,
            reconnecting_subscriber_count=FULL_SCALE_RECONNECTING_SUBSCRIBERS,
            snapshot_samples=FULL_SCALE_SNAPSHOT_SAMPLES,
            fanout_timeout_seconds=FULL_SCALE_FANOUT_TIMEOUT_SECONDS,
        )
    )
    print(
        "\n=== LV-Q4 Full-Scale Load Benchmark Results ===\n"
        f"Trials: {metrics.trial_count} | WS subscribers: {metrics.subscriber_count} "
        f"({metrics.steady_subscriber_count} steady + "
        f"{metrics.reconnecting_subscriber_count} forced reconnect)\n"
        f"Total live events: {metrics.total_live_events} "
        f"(batches={len(metrics.ingest_latencies_ms)}, batch_size<={FULL_SCALE_BATCH_SIZE})\n"
        f"Ingest latency:        p50={metrics.ingest_p50_ms:.1f}ms | "
        f"p95={metrics.ingest_p95_ms:.1f}ms | max={metrics.ingest_max_ms:.1f}ms "
        f"(budget < {INGEST_P95_BUDGET_MS:.0f}ms)\n"
        f"Snapshot COLD latency: p50={metrics.snapshot_cold_p50_ms:.1f}ms | "
        f"p95={metrics.snapshot_cold_p95_ms:.1f}ms "
        f"(budget < {SNAPSHOT_P95_BUDGET_MS:.0f}ms)\n"
        f"Snapshot WARM latency: p50={metrics.snapshot_warm_p50_ms:.1f}ms | "
        f"p95={metrics.snapshot_warm_p95_ms:.1f}ms "
        f"(budget < {SNAPSHOT_P95_BUDGET_MS:.0f}ms)\n"
        f"WS fanout complete:    steady={metrics.steady_subscribers_complete}/"
        f"{metrics.steady_subscriber_count} | "
        f"reconnected={metrics.reconnected_subscribers_complete}/"
        f"{metrics.reconnecting_subscriber_count} "
        f"(min_missed_recovered={metrics.min_missed_during_disconnect})\n"
        f"Event integrity:       lost_events={metrics.lost_events_count} | "
        f"out_of_order={metrics.out_of_order_count}\n"
    )

    assert metrics.trial_count == 500
    assert metrics.subscriber_count == 200
    assert (
        metrics.steady_subscribers_complete
        == FULL_SCALE_WS_SUBSCRIBERS - FULL_SCALE_RECONNECTING_SUBSCRIBERS
    )
    assert (
        metrics.reconnected_subscribers_complete == FULL_SCALE_RECONNECTING_SUBSCRIBERS
    )
    assert metrics.min_missed_during_disconnect > 0
    assert metrics.lost_events_count == 0
    assert metrics.out_of_order_count == 0
    assert metrics.ingest_p95_ms < INGEST_P95_BUDGET_MS
    assert metrics.snapshot_cold_p95_ms < SNAPSHOT_P95_BUDGET_MS
    assert metrics.snapshot_warm_p95_ms < SNAPSHOT_P95_BUDGET_MS
