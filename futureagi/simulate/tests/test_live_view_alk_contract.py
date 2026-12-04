"""Contract integration tests between ALK outbound v1.4 and the local platform.

Runs in two modes:
- Default CI mode (without ``ALK_REPO_PATH``): posts exact v1.4 wire envelopes
  and Channel 2 result receipts through the real Django harness endpoints and
  asserts projection into ``GET /live/``, ``GET /live/events/``, and WebSocket
  channel frames.
- Live ALK mode (``ALK_REPO_PATH=/path/to/agent-learning-kit``): imports the
  real ALK hosted entrypoint, scheduler, outbound adapter, spool, and clients
  and drives ``hosted_entrypoint.run_job()`` against the real local Django
  platform endpoints with a fake world.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.cache import cache
from django.db import close_old_connections, connections
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from simulate.constants.live_view import (
    PROVIDER_RATE_LIMITED_CODE,
    PROVIDER_RATE_LIMITED_DOMAIN,
    AlkV14EventType,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveRunStatus,
    LiveToolCallStatus,
    LiveTrialState,
    LiveTrialVerdict,
    LiveTurnRole,
    LiveViewEventType,
    LiveWsFrameType,
)
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessJob,
)
from simulate.models import TestExecution as SimulationTestExecution
from simulate.serializers.live_view import (
    LiveRunEventsResponseSerializer,
    LiveRunSnapshotSerializer,
    LiveWsEventFrameSerializer,
    LiveWsResyncFrameSerializer,
)
from simulate.services.canonical_json import canonical_digest, canonical_json_bytes
from simulate.services.hosted_harness import (
    AttemptCapability,
    begin_scenarios,
    create_hosted_job,
    provision_scenarios,
    record_cleanup,
    register_attempt,
)
from simulate.services.live_listen_cache import (
    get_listen_monitor,
    get_livekit_monitor,
    listen_url_cache_key,
)
from simulate.services.live_run_realtime import live_run_group_name

pytestmark = pytest.mark.django_db

_PLATFORM_BASE_URL = "https://platform.example"
_ATTEMPTS_BASE_PATH = "/simulate/api/harness/attempts"
_EVENT_SCHEMA_VERSION = "futureagi.harness-event.v1"
_RESULT_SCHEMA_VERSION = "futureagi.harness-result.v1"
_EVENT_PAYLOAD_MAX_BYTES = 32 * 1024

_SECRET_VAPI_TOKEN = "SECRET_CONTRACT_VAPI_LISTEN_TOKEN_7c3d9e1a"
_SECRET_VAPI_LISTEN_URL = (
    f"wss://monitor.vapi.example/calls/call-contract-1/listen?sig={_SECRET_VAPI_TOKEN}"
)
_SECRET_TURN_API_KEY = "sk-live-contract-secret-value-4f9b2c8e"
_LIVEKIT_ROOM_NAME = "sim-contract-room-9a8b7c"
_LIVEKIT_ORIGIN_URL = "wss://livekit.contract.example"
_LIVEKIT_TRAILING_SLASH_URL = f"{_LIVEKIT_ORIGIN_URL}/"


def _resolve_alk_src_dir() -> Path | None:
    raw_path = os.environ.get("ALK_REPO_PATH", "").strip()
    if not raw_path:
        return None
    repo_root = Path(raw_path).expanduser().resolve()
    src_dir = repo_root / "src"
    if not (src_dir / "fi" / "alk" / "harness" / "hosted_entrypoint.py").is_file():
        raise AssertionError(
            f"ALK_REPO_PATH={raw_path!r} does not contain src/fi/alk/harness/hosted_entrypoint.py"
        )
    return src_dir


def _import_real_alk_modules() -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    src_dir = _resolve_alk_src_dir()
    if src_dir is None:
        pytest.skip(
            "ALK_REPO_PATH is not set; skipping real ALK live-run contract tests"
        )
    src_str = str(src_dir)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)

    from fi.alk.harness import (
        bundle_v2,
        hosted_entrypoint,
        hosted_scheduler,
        outbound,
        process_runtime,
        tool_trace_stream,
    )
    from fi.alk.harness import job as alk_job

    return (
        outbound,
        hosted_entrypoint,
        hosted_scheduler,
        tool_trace_stream,
        alk_job,
        bundle_v2,
        process_runtime,
    )


class _InMemoryStorageResponse:
    def __init__(self, payload: bytes) -> None:
        self._buffer = io.BytesIO(payload)

    def read(self) -> bytes:
        return self._buffer.read()

    def close(self) -> None:
        self._buffer.close()

    def release_conn(self) -> None:
        return None


class _InMemoryStorageClient:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(
        self,
        *,
        bucket_name: str,
        object_name: str,
        data: Any,
        length: int,
        content_type: str,
    ) -> None:
        del length, content_type
        self.objects[(bucket_name, object_name)] = data.read()

    def get_object(
        self, bucket_name: str, object_name: str
    ) -> _InMemoryStorageResponse:
        return _InMemoryStorageResponse(self.objects[(bucket_name, object_name)])

    def remove_object(self, bucket_name: str, object_name: str) -> None:
        self.objects.pop((bucket_name, object_name), None)


@pytest.fixture(autouse=True)
def _live_view_contract_env(settings: Any) -> Iterator[None]:
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    cache.clear()
    with patch("simulate.tasks.hosted_harness_usage.schedule_usage_seal"):
        yield
    cache.clear()


def _live_snapshot_url(test_execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{test_execution_id}/live/"


def _live_events_url(test_execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{test_execution_id}/live/events/"


def _attempt_events_url(attempt_id: uuid.UUID | str) -> str:
    return f"{_ATTEMPTS_BASE_PATH}/{attempt_id}/events/"


def _attempt_results_url(attempt_id: uuid.UUID | str) -> str:
    return f"{_ATTEMPTS_BASE_PATH}/{attempt_id}/results/"


def _guest_client(capability: AttemptCapability) -> APIClient:
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {capability.token}",
        HTTP_X_HARNESS_FENCE=capability.fence,
    )
    return client


def _platform_job_payload(
    *,
    connector: str,
    scenario_count: int,
    max_duration_seconds: int = 600,
) -> dict[str, Any]:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.contract.example",
            "visibility": "public",
        },
        "agent": {
            "connector": connector,
            "config": {"voice_call_timeout_seconds": 300},
            "secret_refs": {},
        },
        "scenario_count": scenario_count,
        "seed": 42,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": max_duration_seconds,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.contract.example"],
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
            "max_artifact_bytes": 1024 * 1024,
        },
        "metadata": {},
    }


def _create_provisioned_run(
    organization: Any,
    workspace: Any,
    *,
    connector: str,
    scenario_keys: tuple[str, ...],
) -> tuple[
    HostedHarnessJob, AttemptCapability, SimulationTestExecution, dict[str, str]
]:
    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(connector=connector, scenario_count=len(scenario_keys)),
        idempotency_key=f"lv-q5-{connector}-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    provisioned = provision_scenarios(
        capability.attempt,
        {
            "operation": "provision",
            "name": f"Contract suite ({connector})",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": scenario_key,
                    "name": f"Persona {scenario_key}",
                    "role": "customer",
                    "situation": f"Contract scenario {scenario_key}",
                    "outcome": "Resolve cleanly",
                }
                for scenario_key in scenario_keys
            ],
        },
    )
    result_block = provisioned["result"]
    scenario_ids_by_key = {
        entry["scenario_key"]: str(entry["scenario_id"])
        for entry in result_block["scenarios"]
    }
    capability.attempt.job.refresh_from_db()
    begun = begin_scenarios(
        capability.attempt,
        {
            "operation": "begin",
            "run_test_id": result_block["run_test_id"],
            "scenario_keys": list(scenario_keys),
        },
    )
    execution = SimulationTestExecution.no_workspace_objects.get(
        id=begun["result"]["test_execution_id"]
    )
    job.refresh_from_db()
    return job, capability, execution, scenario_ids_by_key


def _format_rfc3339_millis(timestamp: datetime) -> str:
    utc_value = timestamp.astimezone(UTC)
    return (
        utc_value.strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{utc_value.microsecond // 1000:03d}Z"
    )


def _build_wire_event(
    *,
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    sequence: int,
    stage: str,
    event_type: str,
    payload: dict[str, Any],
    emitted_at: datetime,
) -> dict[str, Any]:
    return {
        "event_id": f"evt_{attempt.attempt_number}_{sequence}_{uuid.uuid4().hex[:8]}",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": _format_rfc3339_millis(emitted_at),
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _build_wire_receipt(
    *,
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    scenario_key: str,
    scenario_id: str,
    status_value: str,
    turns: int | None,
    started_at: datetime,
    ended_at: datetime,
    failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    call_block = (
        {
            "started_at": _format_rfc3339_millis(started_at),
            "ended_at": _format_rfc3339_millis(ended_at),
            "duration_ms": max(1, int((ended_at - started_at).total_seconds() * 1000)),
            "turns": turns,
            "transcript_artifact": None,
            "recording_artifacts": [],
        }
        if turns is not None
        else None
    )
    sub_goals = (
        [
            {
                "name": "verify_resolution",
                "held": status_value == "passed",
                "reason": "verified",
                "judged": True,
            }
        ]
        if status_value in {"passed", "failed"}
        else [
            {
                "name": "verify_resolution",
                "held": None,
                "reason": "interrupted before grading",
                "judged": False,
            }
        ]
    )
    body: dict[str, Any] = {
        "schema_version": _RESULT_SCHEMA_VERSION,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": scenario_key,
        "scenario_id": scenario_id,
        "scenario_attempt": 1,
        "world_index": 0,
        "status": status_value,
        "sub_goals": sub_goals,
        "evaluations": [],
        "call": call_block,
        "failure": failure,
    }
    body["digest"] = canonical_digest(body)
    return body


def _fetch_live_snapshot(
    auth_client: Any, test_execution_id: uuid.UUID | str
) -> dict[str, Any]:
    response = auth_client.get(_live_snapshot_url(test_execution_id))
    assert response.status_code == status.HTTP_200_OK, response.content
    snapshot: dict[str, Any] = response.json()
    _assert_snapshot_contract_and_invariants(snapshot)
    return snapshot


def _fetch_all_live_events(
    auth_client: Any,
    test_execution_id: uuid.UUID | str,
    *,
    scenario_key: str | None = None,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    cursor = ""
    while True:
        params: dict[str, Any] = {"limit": 100}
        if cursor:
            params["after"] = cursor
        if scenario_key is not None:
            params["scenario_key"] = scenario_key
        response = auth_client.get(_live_events_url(test_execution_id), params)
        assert response.status_code == status.HTTP_200_OK, response.content
        page = response.json()
        serializer = LiveRunEventsResponseSerializer(data=page)
        assert serializer.is_valid(), serializer.errors
        collected.extend(page["events"])
        if not page["has_more"]:
            break
        cursor = page["cursor"]
    seqs = [event["seq"] for event in collected]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))
    return collected


def _assert_snapshot_contract_and_invariants(snapshot: dict[str, Any]) -> None:
    serializer = LiveRunSnapshotSerializer(data=snapshot)
    assert serializer.is_valid(), serializer.errors

    counts = snapshot["run"]["counts"]
    trials = snapshot["trials"]
    assert counts["done"] == counts["passed"] + counts["failed"] + counts["not_scored"]
    assert counts["total"] == (
        counts["queued"]
        + counts["running"]
        + counts["grading"]
        + counts["done"]
        + counts["interrupted"]
        + counts["not_started"]
    )
    assert counts["total"] == len(trials)
    for trial in trials:
        if trial["state"] == LiveTrialState.DONE.value:
            assert trial["verdict"] in {
                LiveTrialVerdict.PASSED.value,
                LiveTrialVerdict.FAILED.value,
                LiveTrialVerdict.UNMEASURED.value,
            }
        else:
            assert trial["verdict"] is None


def _assert_no_secrets_present(
    payload: Any, secrets_to_forbid: tuple[str, ...]
) -> None:
    serialized = json.dumps(payload, sort_keys=True)
    for secret in secrets_to_forbid:
        assert secret not in serialized, f"forbidden secret leaked: {secret!r}"


def _subscribe_live_channel(test_execution_id: uuid.UUID | str) -> str:
    channel_layer = get_channel_layer()
    assert channel_layer is not None
    channel_name: str = async_to_sync(channel_layer.new_channel)()
    async_to_sync(channel_layer.group_add)(
        live_run_group_name(test_execution_id), channel_name
    )
    return channel_name


async def _asubscribe_live_channel(test_execution_id: uuid.UUID | str) -> str:
    channel_layer = get_channel_layer()
    assert channel_layer is not None
    channel_name: str = await channel_layer.new_channel()
    await channel_layer.group_add(live_run_group_name(test_execution_id), channel_name)
    return channel_name


async def _run_sync_db(fn: Callable[[], Any]) -> Any:
    def _wrapped() -> Any:
        close_old_connections()
        try:
            return fn()
        finally:
            connections.close_all()

    return await asyncio.to_thread(_wrapped)


def _drain_live_channel_frames(channel_name: str) -> list[dict[str, Any]]:
    channel_layer = get_channel_layer()
    assert channel_layer is not None

    async def _drain() -> list[dict[str, Any]]:
        frames: list[dict[str, Any]] = []
        while True:
            try:
                message = await asyncio.wait_for(
                    channel_layer.receive(channel_name), timeout=0.02
                )
            except TimeoutError:
                break
            batch_frames = (
                list(message["frames"])
                if "frames" in message and isinstance(message["frames"], list)
                else [message["frame"]]
            )
            for frame in batch_frames:
                if frame.get("type") == LiveWsFrameType.EVENT.value:
                    event_serializer = LiveWsEventFrameSerializer(data=frame)
                    assert event_serializer.is_valid(), event_serializer.errors
                elif frame.get("type") == LiveWsFrameType.RESYNC.value:
                    resync_serializer = LiveWsResyncFrameSerializer(data=frame)
                    assert resync_serializer.is_valid(), resync_serializer.errors
                frames.append(frame)
        return frames

    return async_to_sync(_drain)()


# =============================================================================
# Part A: Self-contained CI Contract Tests (no ALK checkout required)
# =============================================================================


def test_ci_contract_all_v14_events_projected_and_counts_invariants(
    organization: Any,
    workspace: Any,
    auth_client: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    scenario_keys = ("refund-handoff__t1", "rate-limit-trial__t1")
    job, capability, execution, scenario_ids = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        scenario_keys=scenario_keys,
    )
    guest_client = _guest_client(capability)
    ws_channel = _subscribe_live_channel(execution.id)
    now = timezone.now()
    sequence = 0

    def post_events(
        items: list[tuple[str, str, dict[str, Any], datetime]],
    ) -> dict[str, Any]:
        nonlocal sequence
        wire_events = []
        for stage, event_type, payload, emitted_at in items:
            sequence += 1
            wire_events.append(
                _build_wire_event(
                    job=job,
                    attempt=capability.attempt,
                    sequence=sequence,
                    stage=stage,
                    event_type=event_type,
                    payload=payload,
                    emitted_at=emitted_at,
                )
            )
        with django_capture_on_commit_callbacks(execute=True):
            response = guest_client.post(
                _attempt_events_url(capability.attempt.id),
                data=json.dumps(
                    {"schema_version": _EVENT_SCHEMA_VERSION, "events": wire_events}
                ).encode("utf-8"),
                content_type="application/json",
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        body: dict[str, Any] = response.json()
        assert body["rejected"] == [], body["rejected"]
        assert body["acked_through_sequence"] == sequence
        return body

    HostedHarnessAttempt.no_workspace_objects.filter(id=capability.attempt.id).update(
        heartbeat_at=now + timedelta(seconds=15)
    )
    initial_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert initial_snapshot["run"]["last_event_at"] is None
    assert initial_snapshot["run"]["counts"]["queued"] == 2

    monitor_expires_at = _format_rfc3339_millis(now + timedelta(minutes=10))
    post_events(
        [
            (
                "running",
                LiveViewEventType.STAGE_CHANGED.value,
                {"from": "provisioning", "to": "running"},
                now,
            ),
            (
                "running",
                AlkV14EventType.HEARTBEAT.value,
                {"active": [scenario_keys[0]], "queued": 1},
                now + timedelta(seconds=1),
            ),
            (
                "running",
                LiveViewEventType.SCENARIO_STARTED.value,
                {
                    "scenario_key": scenario_keys[0],
                    "world_index": 0,
                    "scenario_attempt": 1,
                },
                now + timedelta(seconds=2),
            ),
            (
                "running",
                LiveViewEventType.CALL_CONNECTED.value,
                {
                    "scenario_key": scenario_keys[0],
                    "provider_call_id": "vapi-call-ci-1",
                },
                now + timedelta(seconds=3),
            ),
            (
                "running",
                AlkV14EventType.CALL_MONITOR.value,
                {
                    "scenario_key": scenario_keys[0],
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_VAPI_LISTEN_URL,
                    "expires_at": monitor_expires_at,
                },
                now + timedelta(seconds=4),
            ),
        ]
    )

    active_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    first_guest_event_at = active_snapshot["run"]["last_event_at"]
    assert first_guest_event_at is not None
    HostedHarnessAttempt.no_workspace_objects.filter(id=capability.attempt.id).update(
        heartbeat_at=now + timedelta(minutes=2)
    )
    poll_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert poll_snapshot["run"]["last_event_at"] == first_guest_event_at

    stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt,
        event_type=AlkV14EventType.CALL_MONITOR.value,
    )
    assert stored_monitor.payload == {
        "scenario_key": scenario_keys[0],
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": monitor_expires_at,
        "redacted": True,
    }
    cached_vapi = get_listen_monitor(
        execution_id=execution.id, scenario_key=scenario_keys[0]
    )
    assert cached_vapi is not None
    assert cached_vapi["listen_url"] == _SECRET_VAPI_LISTEN_URL
    assert active_snapshot["run"]["listen_live"] == {"available": True, "reason": None}
    _assert_no_secrets_present(
        active_snapshot, (_SECRET_VAPI_LISTEN_URL, _SECRET_VAPI_TOKEN)
    )

    bounded_text = "x" * 3988 + "…[truncated]"
    boundary_turn_payload: dict[str, Any] = {
        "scenario_key": scenario_keys[0],
        "turn": 3,
        "role": LiveTurnRole.SYSTEM.value,
        "participant": "truncation-boundary",
        "start_ms": 2200,
        "end_ms": 2400,
        "text": bounded_text,
        "truncated": True,
        "interrupted": False,
        "tool_calls": [
            {
                "id": f"mcp-call-{index}",
                "name": "mcp.world_records.query",
                "status": LiveToolCallStatus.OK.value,
                "latency_ms": 15,
                "args_preview": "a" * 480,
                "result_preview": "r" * 480,
            }
            for index in range(12)
        ],
        "handoff": None,
    }
    assert len(canonical_json_bytes(boundary_turn_payload)) <= _EVENT_PAYLOAD_MAX_BYTES

    post_events(
        [
            (
                "running",
                AlkV14EventType.SCENARIO_TURN.value,
                {
                    "scenario_key": scenario_keys[0],
                    "turn": 0,
                    "role": LiveTurnRole.CALLER.value,
                    "participant": "caller",
                    "start_ms": 0,
                    "end_ms": 400,
                    "text": "I was charged twice on invoice 441.",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [],
                    "handoff": None,
                },
                now + timedelta(seconds=5),
            ),
            (
                "running",
                AlkV14EventType.SCENARIO_TURN.value,
                {
                    "scenario_key": scenario_keys[0],
                    "turn": 1,
                    "role": LiveTurnRole.AGENT.value,
                    "participant": "triage-agent",
                    "start_ms": 450,
                    "end_ms": 1100,
                    "text": "Checking invoice 441 and transferring to billing.",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [
                        {
                            "id": "tc-1",
                            "name": "lookup_invoice",
                            "status": LiveToolCallStatus.PENDING.value,
                            "latency_ms": None,
                            "args_preview": '{"invoice_id":"441"}',
                            "result_preview": "",
                        },
                        {
                            "id": "tc-1-done",
                            "name": "lookup_invoice",
                            "status": LiveToolCallStatus.OK.value,
                            "latency_ms": 42,
                            "args_preview": '{"invoice_id":"441"}',
                            "result_preview": '{"duplicate":true}',
                        },
                        {
                            "id": "tc-2-err",
                            "name": "verify_promo_code",
                            "status": LiveToolCallStatus.ERROR.value,
                            "latency_ms": 19,
                            "args_preview": '{"code":"EXPIRED"}',
                            "result_preview": '{"error":"expired"}',
                        },
                    ],
                    "handoff": {"from": "triage-agent", "to": "billing-worker"},
                },
                now + timedelta(seconds=6),
            ),
            (
                "running",
                AlkV14EventType.SCENARIO_TURN.value,
                {
                    "scenario_key": scenario_keys[0],
                    "turn": 2,
                    "role": LiveTurnRole.WORKER.value,
                    "participant": "billing-worker",
                    "start_ms": 1200,
                    "end_ms": 1900,
                    "text": "Refund issued for duplicate invoice 441.",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [
                        {
                            "id": "mcp-refund-1",
                            "name": "mcp.billing.issue_refund",
                            "status": LiveToolCallStatus.OK.value,
                            "latency_ms": 68,
                            "args_preview": '{"invoice_id":"441"}',
                            "result_preview": '{"refund_id":"rf_99"}',
                        }
                    ],
                    "handoff": None,
                },
                now + timedelta(seconds=7),
            ),
            (
                "running",
                AlkV14EventType.SCENARIO_TURN.value,
                boundary_turn_payload,
                now + timedelta(seconds=8),
            ),
        ]
    )

    turns_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert turns_snapshot["run"]["agent"]["multi_agent"] is True
    trial_one = next(
        trial
        for trial in turns_snapshot["trials"]
        if trial["scenario_key"] == scenario_keys[0]
    )
    assert trial_one["state"] == LiveTrialState.RUNNING.value
    assert trial_one["turn_count"] == 4

    post_events(
        [
            (
                "running",
                AlkV14EventType.PROVIDER_PAUSED.value,
                {
                    "provider": "vapi",
                    "status_code": 429,
                    "retry_after_s": 20,
                    "queued": 1,
                },
                now + timedelta(seconds=9),
            )
        ]
    )
    paused_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert paused_snapshot["run"]["pause"] is not None
    assert paused_snapshot["run"]["pause"]["provider"] == "vapi"
    assert paused_snapshot["run"]["pause"]["status_code"] == 429
    assert paused_snapshot["run"]["pause"]["retry_after_s"] == 20
    assert paused_snapshot["run"]["counts"]["failed"] == 0
    assert paused_snapshot["run"]["counts"]["queued"] == 1

    post_events(
        [
            (
                "running",
                AlkV14EventType.PROVIDER_RESUMED.value,
                {"provider": "vapi"},
                now + timedelta(seconds=10),
            )
        ]
    )
    resumed_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert resumed_snapshot["run"]["pause"] is None

    post_events(
        [
            (
                "running",
                AlkV14EventType.SCENARIO_GRADING.value,
                {"scenario_key": scenario_keys[0]},
                now + timedelta(seconds=11),
            )
        ]
    )
    grading_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    grading_trial = next(
        trial
        for trial in grading_snapshot["trials"]
        if trial["scenario_key"] == scenario_keys[0]
    )
    assert grading_trial["state"] == LiveTrialState.GRADING.value
    assert grading_snapshot["run"]["counts"]["grading"] == 1
    assert (
        get_listen_monitor(execution_id=execution.id, scenario_key=scenario_keys[0])
        is None
    )

    receipt_one = _build_wire_receipt(
        job=job,
        attempt=capability.attempt,
        scenario_key=scenario_keys[0],
        scenario_id=scenario_ids[scenario_keys[0]],
        status_value="passed",
        turns=7,
        started_at=now + timedelta(seconds=2),
        ended_at=now + timedelta(seconds=12),
    )
    with django_capture_on_commit_callbacks(execute=True):
        receipt_one_response = guest_client.post(
            _attempt_results_url(capability.attempt.id),
            data=json.dumps(receipt_one).encode("utf-8"),
            content_type="application/json",
        )
    assert receipt_one_response.status_code == status.HTTP_200_OK, (
        receipt_one_response.content
    )
    assert receipt_one_response.json() == {"accepted": True, "duplicate": False}

    receipt_two = _build_wire_receipt(
        job=job,
        attempt=capability.attempt,
        scenario_key=scenario_keys[1],
        scenario_id=scenario_ids[scenario_keys[1]],
        status_value="errored",
        turns=None,
        started_at=now + timedelta(seconds=13),
        ended_at=now + timedelta(seconds=14),
        failure={
            "domain": PROVIDER_RATE_LIMITED_DOMAIN,
            "stage": "running",
            "code": PROVIDER_RATE_LIMITED_CODE,
            "message": "Vapi returned HTTP 429 after retry budget exhausted",
        },
    )
    with django_capture_on_commit_callbacks(execute=True):
        receipt_two_response = guest_client.post(
            _attempt_results_url(capability.attempt.id),
            data=json.dumps(receipt_two).encode("utf-8"),
            content_type="application/json",
        )
    assert receipt_two_response.status_code == status.HTTP_200_OK, (
        receipt_two_response.content
    )

    post_events(
        [
            (
                "completed",
                LiveViewEventType.TERMINAL.value,
                {
                    "stage": "completed",
                    "reason": None,
                    "failure": None,
                    "scenario_counts": {
                        "passed": 1,
                        "failed": 0,
                        "errored": 1,
                        "skipped": 0,
                    },
                },
                now + timedelta(seconds=15),
            )
        ]
    )
    record_cleanup(
        capability.attempt.id,
        provider_ref="contract-sandbox-ci",
        verified_absent=True,
    )

    final_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert final_snapshot["run"]["status"] == LiveRunStatus.COMPLETED.value
    final_trials = {trial["scenario_key"]: trial for trial in final_snapshot["trials"]}
    assert final_trials[scenario_keys[0]]["state"] == LiveTrialState.DONE.value
    assert final_trials[scenario_keys[0]]["verdict"] == LiveTrialVerdict.PASSED.value
    assert final_trials[scenario_keys[0]]["turn_count"] == 7
    assert final_trials[scenario_keys[1]]["state"] == LiveTrialState.INTERRUPTED.value
    assert final_trials[scenario_keys[1]]["verdict"] is None
    assert final_snapshot["run"]["counts"] == {
        "total": 2,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 1,
        "not_started": 0,
    }
    assert cache.get(listen_url_cache_key(execution.id, scenario_keys[0])) is None

    live_events = _fetch_all_live_events(auth_client, execution.id)
    projected_types = {event["type"] for event in live_events}
    expected_v14_types = set(AlkV14EventType.values)
    assert expected_v14_types <= projected_types
    assert {
        LiveViewEventType.STAGE_CHANGED.value,
        LiveViewEventType.SCENARIO_STARTED.value,
        LiveViewEventType.CALL_CONNECTED.value,
        LiveViewEventType.TERMINAL.value,
    } <= projected_types
    projected_turns = [
        event["payload"]
        for event in live_events
        if event["type"] == AlkV14EventType.SCENARIO_TURN.value
    ]
    assert len(projected_turns) == 4
    assert projected_turns[1]["handoff"] == {
        "from": "triage-agent",
        "to": "billing-worker",
    }
    assert {call["status"] for call in projected_turns[1]["tool_calls"]} == {
        LiveToolCallStatus.PENDING.value,
        LiveToolCallStatus.OK.value,
        LiveToolCallStatus.ERROR.value,
    }
    assert projected_turns[2]["tool_calls"][0]["name"] == "mcp.billing.issue_refund"
    assert projected_turns[3]["truncated"] is True
    _assert_no_secrets_present(
        live_events, (_SECRET_VAPI_LISTEN_URL, _SECRET_VAPI_TOKEN)
    )

    ws_frames = _drain_live_channel_frames(ws_channel)
    ws_event_frames = [
        frame for frame in ws_frames if frame["type"] == LiveWsFrameType.EVENT.value
    ]
    ws_resync_frames = [
        frame for frame in ws_frames if frame["type"] == LiveWsFrameType.RESYNC.value
    ]
    assert len(ws_resync_frames) == 2
    ws_seqs = [frame["seq"] for frame in ws_event_frames]
    assert ws_seqs == list(range(1, len(ws_event_frames) + 1))
    assert expected_v14_types <= {frame["event"]["type"] for frame in ws_event_frames}
    _assert_no_secrets_present(ws_frames, (_SECRET_VAPI_LISTEN_URL, _SECRET_VAPI_TOKEN))


def test_ci_contract_livekit_call_monitor_redacted_and_projected(
    organization: Any,
    workspace: Any,
    auth_client: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    scenario_key = "livekit-voice-trial__t1"
    job, capability, execution, scenario_ids = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.LIVEKIT.value,
        scenario_keys=(scenario_key,),
    )
    guest_client = _guest_client(capability)
    ws_channel = _subscribe_live_channel(execution.id)
    now = timezone.now()
    monitor_expires_at = _format_rfc3339_millis(now + timedelta(minutes=10))

    wire_events = [
        _build_wire_event(
            job=job,
            attempt=capability.attempt,
            sequence=1,
            stage="running",
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={
                "scenario_key": scenario_key,
                "world_index": 0,
                "scenario_attempt": 1,
            },
            emitted_at=now,
        ),
        _build_wire_event(
            job=job,
            attempt=capability.attempt,
            sequence=2,
            stage="running",
            event_type=LiveViewEventType.CALL_CONNECTED.value,
            payload={
                "scenario_key": scenario_key,
                "provider_call_id": "lk-call-ci-1",
            },
            emitted_at=now + timedelta(seconds=1),
        ),
        _build_wire_event(
            job=job,
            attempt=capability.attempt,
            sequence=3,
            stage="running",
            event_type=AlkV14EventType.CALL_MONITOR.value,
            payload={
                "scenario_key": scenario_key,
                "provider": CallMonitorProvider.LIVEKIT.value,
                "room_name": _LIVEKIT_ROOM_NAME,
                "livekit_url": _LIVEKIT_TRAILING_SLASH_URL,
                "expires_at": monitor_expires_at,
            },
            emitted_at=now + timedelta(seconds=2),
        ),
    ]
    with django_capture_on_commit_callbacks(execute=True):
        response = guest_client.post(
            _attempt_events_url(capability.attempt.id),
            data=json.dumps(
                {"schema_version": _EVENT_SCHEMA_VERSION, "events": wire_events}
            ).encode("utf-8"),
            content_type="application/json",
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json() == {"acked_through_sequence": 3, "rejected": []}

    stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt,
        event_type=AlkV14EventType.CALL_MONITOR.value,
    )
    assert stored_monitor.accepted is True
    assert stored_monitor.payload == {
        "scenario_key": scenario_key,
        "provider": CallMonitorProvider.LIVEKIT.value,
        "expires_at": monitor_expires_at,
        "redacted": True,
    }
    _assert_no_secrets_present(
        stored_monitor.payload, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
    )

    cached_monitor = get_livekit_monitor(
        execution_id=execution.id, scenario_key=scenario_key
    )
    assert cached_monitor is not None
    assert cached_monitor["room_name"] == _LIVEKIT_ROOM_NAME
    assert cached_monitor["livekit_url"] == _LIVEKIT_ORIGIN_URL

    live_snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert live_snapshot["run"]["listen_live"] == {"available": True, "reason": None}
    _assert_no_secrets_present(live_snapshot, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL))

    live_events = _fetch_all_live_events(auth_client, execution.id)
    monitor_events = [
        event
        for event in live_events
        if event["type"] == AlkV14EventType.CALL_MONITOR.value
    ]
    assert len(monitor_events) == 1
    assert monitor_events[0]["payload"] == {
        "scenario_key": scenario_key,
        "provider": CallMonitorProvider.LIVEKIT.value,
        "expires_at": monitor_expires_at,
        "redacted": True,
    }
    _assert_no_secrets_present(
        monitor_events[0], (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
    )

    ws_frames = _drain_live_channel_frames(ws_channel)
    ws_monitor_frames = [
        frame
        for frame in ws_frames
        if frame["type"] == LiveWsFrameType.EVENT.value
        and frame["event"]["type"] == AlkV14EventType.CALL_MONITOR.value
    ]
    assert len(ws_monitor_frames) == 1
    _assert_no_secrets_present(
        ws_monitor_frames, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
    )

    receipt = _build_wire_receipt(
        job=job,
        attempt=capability.attempt,
        scenario_key=scenario_key,
        scenario_id=scenario_ids[scenario_key],
        status_value="passed",
        turns=3,
        started_at=now,
        ended_at=now + timedelta(seconds=10),
    )
    with django_capture_on_commit_callbacks(execute=True):
        receipt_response = guest_client.post(
            _attempt_results_url(capability.attempt.id),
            data=json.dumps(receipt).encode("utf-8"),
            content_type="application/json",
        )
    assert receipt_response.status_code == status.HTTP_200_OK, receipt_response.content
    assert (
        get_livekit_monitor(execution_id=execution.id, scenario_key=scenario_key)
        is None
    )


def test_ci_contract_unknown_future_event_type_rejected_per_event_t4(
    organization: Any,
    workspace: Any,
    auth_client: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    scenario_key = "future-event-compat__t1"
    job, capability, execution, _ = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        scenario_keys=(scenario_key,),
    )
    guest_client = _guest_client(capability)
    ws_channel = _subscribe_live_channel(execution.id)
    now = timezone.now()

    batch = [
        _build_wire_event(
            job=job,
            attempt=capability.attempt,
            sequence=1,
            stage="running",
            event_type=AlkV14EventType.HEARTBEAT.value,
            payload={"active": [scenario_key], "queued": 0},
            emitted_at=now,
        ),
        _build_wire_event(
            job=job,
            attempt=capability.attempt,
            sequence=2,
            stage="running",
            event_type="future_telemetry_v2",
            payload={"scenario_key": scenario_key, "metric": 99},
            emitted_at=now + timedelta(seconds=1),
        ),
        _build_wire_event(
            job=job,
            attempt=capability.attempt,
            sequence=3,
            stage="running",
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload={
                "scenario_key": scenario_key,
                "turn": 0,
                "role": LiveTurnRole.CALLER.value,
                "participant": "caller",
                "start_ms": 0,
                "end_ms": 250,
                "text": "Still running after unknown future event.",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            },
            emitted_at=now + timedelta(seconds=2),
        ),
    ]
    with django_capture_on_commit_callbacks(execute=True):
        response = guest_client.post(
            _attempt_events_url(capability.attempt.id),
            data=json.dumps(
                {"schema_version": _EVENT_SCHEMA_VERSION, "events": batch}
            ).encode("utf-8"),
            content_type="application/json",
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["acked_through_sequence"] == 3
    assert len(body["rejected"]) == 1
    assert body["rejected"][0]["sequence"] == 2
    assert body["rejected"][0]["code"] == "event_type_unknown"

    snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
    assert snapshot["trials"][0]["state"] == LiveTrialState.RUNNING.value
    assert snapshot["trials"][0]["turn_count"] == 1

    live_events = _fetch_all_live_events(auth_client, execution.id)
    assert [event["type"] for event in live_events] == [
        AlkV14EventType.HEARTBEAT.value,
        AlkV14EventType.SCENARIO_TURN.value,
    ]
    ws_frames = _drain_live_channel_frames(ws_channel)
    assert [frame["event"]["type"] for frame in ws_frames] == [
        AlkV14EventType.HEARTBEAT.value,
        AlkV14EventType.SCENARIO_TURN.value,
    ]


# =============================================================================
# Part B: Real ALK feat/live-view Contract Integration Tests (ALK_REPO_PATH)
# =============================================================================


@dataclass
class _RecordedHttpExchange:
    method: str
    path: str
    status_code: int
    response_body: Any


class _DjangoPlatformTransport:
    """Forwards real ALK outbound HTTP requests directly to Django views."""

    def __init__(
        self,
        *,
        outbound_module: Any,
        on_after_events: Callable[[list[dict[str, Any]], dict[str, Any]], None]
        | None = None,
    ) -> None:
        self._outbound = outbound_module
        self._on_after_events = on_after_events
        self._lock = threading.Lock()
        self.exchanges: list[_RecordedHttpExchange] = []
        self.sent_events: list[dict[str, Any]] = []
        self.rejected_events: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        data: bytes | Any | None = None,
        timeout: float = 30.0,
    ) -> Any:
        del timeout
        parsed = urlsplit(url)
        path = parsed.path
        if parsed.query:
            path = f"{path}?{parsed.query}"

        content_type = "application/json"
        wsgi_headers: dict[str, str] = {}
        for header_name, header_value in headers.items():
            if header_name.lower() == "content-type":
                content_type = header_value
            else:
                normalized_key = header_name.upper().replace("-", "_")
                wsgi_headers[f"HTTP_{normalized_key}"] = header_value

        if json_body is not None:
            raw_body = json.dumps(json_body).encode("utf-8")
        elif data is None:
            raw_body = b""
        elif isinstance(data, (bytes, bytearray)):
            raw_body = bytes(data)
        else:
            raw_body = b"".join(chunk for chunk in data)

        is_worker_thread = threading.current_thread() is not threading.main_thread()
        with self._lock:
            if is_worker_thread:
                close_old_connections()
            try:
                client = APIClient()
                client.credentials(**wsgi_headers)
                http_call = getattr(client, method.lower())
                django_response = http_call(
                    path,
                    data=raw_body,
                    content_type=content_type,
                )
                try:
                    parsed_body: Any = django_response.json()
                except ValueError:
                    parsed_body = django_response.content.decode(
                        "utf-8", errors="replace"
                    )
                response_headers = dict(django_response.items())
                self.exchanges.append(
                    _RecordedHttpExchange(
                        method=method.upper(),
                        path=path,
                        status_code=django_response.status_code,
                        response_body=parsed_body,
                    )
                )
                if path.endswith("/events/") and method.upper() == "POST":
                    decoded = json.loads(raw_body.decode("utf-8"))
                    batch_events = list(decoded.get("events", []))
                    self.sent_events.extend(batch_events)
                    if isinstance(parsed_body, dict):
                        self.rejected_events.extend(parsed_body.get("rejected", []))
                        if self._on_after_events is not None:
                            self._on_after_events(batch_events, parsed_body)
                return self._outbound.TransportResponse(
                    status_code=django_response.status_code,
                    body=parsed_body,
                    headers=response_headers,
                )
            finally:
                # Close worker-thread DB connections immediately so pytest-django
                # transaction=True teardown never blocks on idle thread connections.
                if is_worker_thread:
                    connections.close_all()


def _write_fake_alk_bundle(root: Path, bundle_v2_module: Any) -> Any:
    root.mkdir(parents=True, exist_ok=True)
    schema_sql = b"CREATE TABLE accounts (id int);\n"
    seed_sql = b"INSERT INTO accounts VALUES (1);\n"
    file_entries: list[dict[str, Any]] = []
    for relative_path, content in (
        ("db/schema.sql", schema_sql),
        ("db/seed.sql", seed_sql),
    ):
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        file_entries.append(
            {
                "path": relative_path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    inputs_digest = bundle_v2_module.compute_inputs_digest(
        root,
        ["db/schema.sql"],
        ["db/seed.sql"],
        engine=bundle_v2_module.ManagedEngine.POSTGRES,
        version="16",
    )
    manifest_body: dict[str, Any] = {
        "schema_version": bundle_v2_module.BUNDLE_V2_SCHEMA_VERSION,
        "name": "contract-fake-world",
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
        },
        "processes": [
            {
                "name": "postgres",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            },
            {
                "name": "agent",
                "kind": "source",
                "working_directory": ".",
                "build_commands": [["echo", "ok"]],
                "run_command": ["python", "agent.py"],
                "environment": {"DATABASE_URL": "{{DATABASE_URL}}"},
                "secret_purposes": ["target_provider"],
                "user": "svc-agent",
                "depends_on": ["postgres"],
            },
        ],
        "capabilities": {
            "database": {
                "protocol": "postgres",
                "service": "postgres",
                "configuration_name": "DATABASE_URL",
            }
        },
        "readiness": [],
        "files": file_entries,
        "seed": {
            "stores": [
                {
                    "capability": "database",
                    "migrations": ["db/schema.sql"],
                    "seed_files": ["db/seed.sql"],
                    "baseline": {
                        "strategy": "template_database",
                        "inputs_digest": inputs_digest,
                    },
                    "sentinel": {
                        "query": "SELECT count(*) FROM accounts",
                        "expected": "1",
                    },
                }
            ]
        },
        "provenance": {
            "source_kind": "repository",
            "repository": "future-agi/contract-world",
            "source_digest": "c" * 64,
        },
        "metadata": {},
        "digest": "sha256:" + "0" * 64,
    }
    normalized = bundle_v2_module.EnvironmentBundleV2.model_validate(manifest_body)
    manifest_body["digest"] = bundle_v2_module.seal_bundle_v2(normalized)
    (root / "manifest.json").write_text(
        json.dumps(manifest_body, indent=2), encoding="utf-8"
    )
    return bundle_v2_module.EnvironmentBundleV2.model_validate(manifest_body)


class _ContractBundleSource:
    def __init__(self, bundle_v2_module: Any) -> None:
        self._bundle_v2 = bundle_v2_module

    def load(self, job: Any, *, source: Path, work_directory: Path) -> tuple[Any, Path]:
        del job, source
        bundle_dir = work_directory / "bundle"
        manifest = _write_fake_alk_bundle(bundle_dir, self._bundle_v2)
        return manifest, bundle_dir


class _ContractProvisioner:
    name = "fake-world-provisioner"

    def __init__(self, process_runtime_module: Any) -> None:
        self._runtime = process_runtime_module.EnvironmentRuntime(
            runtime_id="contract:w0",
            world_index=0,
            bundle_digest="contract-digest",
            state=process_runtime_module.RuntimeState.READY,
            endpoints={},
        )
        self._ready_state = process_runtime_module.RuntimeState.READY

    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[Any]:
        del bundle, source, bundle_dir, work_directory, contract, instances
        return [self._runtime]

    async def reset(self, runtime: Any, *, work_directory: Path) -> None:
        del work_directory
        runtime.state = self._ready_state

    async def healthy(self, runtime: Any, *, work_directory: Path) -> bool:
        del runtime, work_directory
        return True

    async def close(self, *, work_directory: Path) -> None:
        del work_directory


class _ContractWorld:
    def __init__(self, world_index: int, rng: Any) -> None:
        self.world_index = world_index
        self.rng = rng

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        del table
        return {}

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        del sql, params
        return []

    def read_only(self) -> _ContractWorld:
        return self


class _ContractWorldFactory:
    async def create(self, runtime: Any, *, rng: Any) -> _ContractWorld:
        return _ContractWorld(runtime.world_index, rng)


@dataclass
class _ContractSubGoal:
    name: str
    should_hold: bool = True
    judged: str = ""

    def check(self, world: Any, calls: Any) -> object:
        del world, calls
        return None if self.should_hold else "sub-goal failed"


@dataclass
class _ContractScenario:
    scenario_key: str
    scenario_id: str
    sub_goals: list[_ContractSubGoal]

    def setup(self, world: Any) -> object:
        del world
        return None

    def ready(self, world: Any) -> object:
        del world
        return None


class _ContractScenarioSource:
    """Provisions and begins scenarios against the real Django /scenarios/ endpoint."""

    def __init__(
        self,
        scenario_keys: tuple[str, ...],
        *,
        on_execution_created: Callable[[str], Any] | None = None,
    ) -> None:
        self._scenario_keys = scenario_keys
        self._on_execution_created = on_execution_created

    async def build(
        self,
        job: Any,
        bundle: Any,
        scenarios_client: Any,
        *,
        pool: Any,
        world_factory: Any,
        bundle_dir: Path,
    ) -> list[_ContractScenario]:
        del job, bundle, pool, world_factory, bundle_dir
        provisioned = await asyncio.to_thread(
            scenarios_client.provision,
            {
                "operation": "provision",
                "name": "Real ALK contract suite",
                "modality": "voice",
                "personas": [
                    {
                        "scenario_key": scenario_key,
                        "name": f"Contract persona {scenario_key}",
                        "role": "customer",
                        "situation": f"Exercise live-view contract for {scenario_key}",
                        "outcome": "Complete cleanly",
                    }
                    for scenario_key in self._scenario_keys
                ],
            },
        )
        scenario_ids = {
            entry["scenario_key"]: str(entry["scenario_id"])
            for entry in provisioned["scenarios"]
        }
        begun = await asyncio.to_thread(
            scenarios_client.begin,
            {
                "operation": "begin",
                "run_test_id": provisioned["run_test_id"],
                "scenario_keys": list(self._scenario_keys),
            },
        )
        if self._on_execution_created is not None:
            callback_result = self._on_execution_created(
                str(begun["test_execution_id"])
            )
            if asyncio.iscoroutine(callback_result):
                await callback_result
        return [
            _ContractScenario(
                scenario_key=scenario_key,
                scenario_id=scenario_ids[scenario_key],
                sub_goals=[_ContractSubGoal(name="contract_check", should_hold=True)],
            )
            for scenario_key in self._scenario_keys
        ]


def _write_alk_harness_job(
    *,
    job_path: Path,
    alk_job_module: Any,
    job_id: str,
    connector: str,
    scenario_count: int,
) -> None:
    from fi.simulate.runtime.spec import (
        RuntimeIsolation,
        RuntimeRequirements,
        SecretRef,
    )

    runtime = RuntimeRequirements(
        isolation=RuntimeIsolation.DEDICATED_VM,
        cpu_units=1,
    ).model_copy(update={"parallelism": 1})
    harness_job = alk_job_module.HarnessJob(
        job_id=job_id,
        run_id=f"run-{job_id}",
        execution=alk_job_module.ExecutionMode.HOSTED,
        source=alk_job_module.RepositorySource(
            kind=alk_job_module.SourceKind.GITHUB,
            repository="future-agi/contract-world",
            visibility=alk_job_module.SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=alk_job_module.AgentConnection(
            connector=connector,
            secret_refs={
                "TARGET_API_KEY": SecretRef(
                    manager="platform-vault",
                    key="target-api-key",
                    purpose="target_provider",
                )
            },
        ),
        scenario_count=scenario_count,
        seed=42,
        runtime=runtime,
    )
    job_path.write_text(harness_job.model_dump_json(), encoding="utf-8")


def _assert_secret_absent_from_directory(
    root_dir: Path, secrets_to_forbid: tuple[str, ...]
) -> None:
    for file_path in root_dir.rglob("*"):
        if not file_path.is_file():
            continue
        raw_bytes = file_path.read_bytes()
        for secret in secrets_to_forbid:
            assert secret.encode("utf-8") not in raw_bytes, (
                f"secret {secret!r} leaked onto disk at {file_path}"
            )


def test_real_alk_vocabulary_and_schema_parity(
    organization: Any,
    workspace: Any,
) -> None:
    outbound, _, hosted_scheduler, _, _, _, _ = _import_real_alk_modules()

    assert {
        event_type.value for event_type in outbound.BEST_EFFORT_V14_EVENT_TYPES
    } == set(AlkV14EventType.values)
    assert {provider.value for provider in outbound.CallMonitorProvider} == set(
        CallMonitorProvider.values
    )
    assert {role.value for role in outbound.ScenarioTurnRole} == set(
        LiveTurnRole.values
    )
    assert {
        tool_status.value for tool_status in outbound.ScenarioTurnToolCallStatus
    } == set(LiveToolCallStatus.values)
    assert hosted_scheduler.PROVIDER_RATE_LIMITED == PROVIDER_RATE_LIMITED_CODE
    assert (
        hosted_scheduler._domain_for(hosted_scheduler.PROVIDER_RATE_LIMITED).value
        == PROVIDER_RATE_LIMITED_DOMAIN
    )
    assert outbound.EVENT_PAYLOAD_MAX_BYTES == _EVENT_PAYLOAD_MAX_BYTES

    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(
            connector=LiveAgentConnector.VAPI.value, scenario_count=1
        ),
        idempotency_key=f"lv-q5-cap-parity-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )
    assert parsed_capabilities.job_id == str(job.id)
    assert parsed_capabilities.attempt_id == str(capability.attempt.id)


@pytest.mark.django_db(transaction=True)
def test_real_alk_hosted_entrypoint_vapi_full_lifecycle_against_local_platform(
    organization: Any,
    workspace: Any,
    auth_client: Any,
    tmp_path: Path,
) -> None:
    (
        outbound,
        hosted_entrypoint,
        hosted_scheduler,
        tool_trace_stream,
        alk_job,
        bundle_v2,
        process_runtime,
    ) = _import_real_alk_modules()

    scenario_keys = (
        "alk-vapi-turns-handoff__t1",
        "alk-vapi-pause-resume__t1",
        "alk-vapi-rate-limited__t1",
    )
    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(
            connector=LiveAgentConnector.VAPI.value,
            scenario_count=len(scenario_keys),
        ),
        idempotency_key=f"lv-q5-real-alk-vapi-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )

    work_dir = tmp_path / "work"
    source_dir = work_dir / "source"
    output_dir = work_dir / "artifacts"
    source_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    job_path = tmp_path / "job.json"
    _write_alk_harness_job(
        job_path=job_path,
        alk_job_module=alk_job,
        job_id=str(job.id),
        connector=LiveAgentConnector.VAPI.value,
        scenario_count=len(scenario_keys),
    )

    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"TARGET_API_KEY": _SECRET_TURN_API_KEY}), encoding="utf-8"
    )
    sim_secrets_path = tmp_path / "sim_secrets.json"
    sim_secrets_path.write_text("{}", encoding="utf-8")

    execution_id_holder: list[str] = []
    ws_channel_holder: list[str] = []
    captured_pause_snapshots: list[dict[str, Any]] = []
    captured_resume_snapshots: list[dict[str, Any]] = []
    captured_grading_snapshots: list[dict[str, Any]] = []
    captured_active_snapshots: list[dict[str, Any]] = []
    t3_last_event_check: dict[str, Any] = {}

    async def on_execution_created(execution_id: str) -> None:
        execution_id_holder.append(execution_id)
        ws_channel_holder.append(await _asubscribe_live_channel(execution_id))

    def on_after_events(
        batch_events: list[dict[str, Any]], response_body: dict[str, Any]
    ) -> None:
        assert response_body["rejected"] == [], response_body
        if not execution_id_holder:
            return
        execution_id = execution_id_holder[0]
        event_types = {event["type"] for event in batch_events}
        if AlkV14EventType.PROVIDER_PAUSED.value in event_types:
            captured_pause_snapshots.append(
                _fetch_live_snapshot(auth_client, execution_id)
            )
        if AlkV14EventType.PROVIDER_RESUMED.value in event_types:
            captured_resume_snapshots.append(
                _fetch_live_snapshot(auth_client, execution_id)
            )
        if AlkV14EventType.SCENARIO_GRADING.value in event_types:
            captured_grading_snapshots.append(
                _fetch_live_snapshot(auth_client, execution_id)
            )

    transport = _DjangoPlatformTransport(
        outbound_module=outbound,
        on_after_events=on_after_events,
    )
    storage = _InMemoryStorageClient()
    call_attempts: dict[str, int] = {}

    class _ContractVapiCallRunner:
        def __init__(self, adapter: Any, context: Any) -> None:
            self._adapter = adapter
            self._context = context

        async def run(self, scenario: _ContractScenario, runtime: Any) -> Any:
            del runtime
            attempt_count = call_attempts.get(scenario.scenario_key, 0) + 1
            call_attempts[scenario.scenario_key] = attempt_count
            execution_id = execution_id_holder[0]

            if scenario.scenario_key == scenario_keys[0]:
                expires_at = _format_rfc3339_millis(
                    datetime.now(UTC) + timedelta(minutes=10)
                )
                await self._adapter.call_connected(
                    scenario_key=scenario.scenario_key,
                    provider_call_id="vapi-real-alk-call-1",
                )
                await self._adapter.call_monitor(
                    scenario_key=scenario.scenario_key,
                    provider=outbound.CallMonitorProvider.VAPI,
                    listen_url=_SECRET_VAPI_LISTEN_URL,
                    expires_at=expires_at,
                )
                await self._adapter.heartbeat()

                before_poll = await _run_sync_db(
                    lambda: _fetch_live_snapshot(auth_client, execution_id)
                )
                await _run_sync_db(
                    lambda: HostedHarnessAttempt.no_workspace_objects.filter(
                        id=capability.attempt.id
                    ).update(heartbeat_at=timezone.now() + timedelta(minutes=3))
                )
                after_poll = await _run_sync_db(
                    lambda: _fetch_live_snapshot(auth_client, execution_id)
                )
                t3_last_event_check["before_poll"] = before_poll["run"]["last_event_at"]
                t3_last_event_check["after_poll"] = after_poll["run"]["last_event_at"]
                t3_last_event_check["cached_monitor_mid_call"] = await _run_sync_db(
                    lambda: get_listen_monitor(
                        execution_id=execution_id,
                        scenario_key=scenario.scenario_key,
                    )
                )
                _assert_secret_absent_from_directory(
                    work_dir, (_SECRET_VAPI_LISTEN_URL, _SECRET_VAPI_TOKEN)
                )

                await self._adapter.scenario_turn(
                    {
                        "scenario_key": scenario.scenario_key,
                        "turn": 0,
                        "role": outbound.ScenarioTurnRole.CALLER.value,
                        "participant": "caller",
                        "start_ms": 0,
                        "end_ms": 300,
                        "text": "Please refund duplicate charge #778.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    }
                )
                await self._adapter.scenario_turn(
                    {
                        "scenario_key": scenario.scenario_key,
                        "turn": 1,
                        "role": outbound.ScenarioTurnRole.AGENT.value,
                        "participant": "triage-agent",
                        "start_ms": 350,
                        "end_ms": 900,
                        "text": "Looking up charge #778 and routing to billing.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [
                            {
                                "id": "call-pending-1",
                                "name": "lookup_charge",
                                "status": outbound.ScenarioTurnToolCallStatus.PENDING.value,
                                "latency_ms": None,
                                "args_preview": '{"charge_id":"778"}',
                                "result_preview": "",
                            },
                            {
                                "id": "call-ok-1",
                                "name": "lookup_charge",
                                "status": outbound.ScenarioTurnToolCallStatus.OK.value,
                                "latency_ms": 37,
                                "args_preview": '{"charge_id":"778"}',
                                "result_preview": '{"duplicate":true}',
                            },
                            {
                                "id": "call-err-1",
                                "name": "verify_promo_code",
                                "status": outbound.ScenarioTurnToolCallStatus.ERROR.value,
                                "latency_ms": 18,
                                "args_preview": '{"code":"EXPIRED"}',
                                "result_preview": '{"error":"expired"}',
                            },
                        ],
                        "handoff": {
                            "from": "triage-agent",
                            "to": "billing-worker",
                        },
                    }
                )
                trace_event = tool_trace_stream.LiveTraceEvent(
                    call_id="mcp-trace-1",
                    name="mcp.billing.issue_refund",
                    status=outbound.ScenarioTurnToolCallStatus.OK,
                    latency_ms=54,
                    arguments={"charge_id": "778"},
                    result={"refund_id": "rf-778"},
                    participant="billing-worker",
                    role=outbound.ScenarioTurnRole.WORKER,
                    handoff_from="triage-agent",
                    handoff_to="billing-worker",
                    at=1.1,
                    ended_at=1.154,
                    source=tool_trace_stream.TraceSource.DB,
                    explicit_id=True,
                )
                mcp_turn_payload = tool_trace_stream.build_trace_turn_payload(
                    scenario_key=scenario.scenario_key,
                    turn=2,
                    role=outbound.ScenarioTurnRole.WORKER,
                    participant="billing-worker",
                    start_ms=1100,
                    end_ms=1300,
                    events=[trace_event],
                    handoff={"from": "triage-agent", "to": "billing-worker"},
                    secret_values=(_SECRET_TURN_API_KEY,),
                )
                await self._adapter.scenario_turn(mcp_turn_payload)

                oversized_tools = [
                    {
                        "id": f"bulk-tool-{index}",
                        "name": "mcp.audit.dump",
                        "status": outbound.ScenarioTurnToolCallStatus.OK.value,
                        "latency_ms": 10,
                        "args_preview": f"token={_SECRET_TURN_API_KEY} " + ("a" * 600),
                        "result_preview": "r" * 600,
                    }
                    for index in range(60)
                ]
                await self._adapter.scenario_turn(
                    {
                        "scenario_key": scenario.scenario_key,
                        "turn": 3,
                        "role": outbound.ScenarioTurnRole.AGENT.value,
                        "participant": "billing-worker",
                        "start_ms": 1400,
                        "end_ms": 1900,
                        "text": f"secret={_SECRET_TURN_API_KEY} " + ("z" * 12000),
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": oversized_tools,
                        "handoff": None,
                    }
                )
                await self._adapter.aflush_events()
                captured_active_snapshots.append(
                    await _run_sync_db(
                        lambda: _fetch_live_snapshot(auth_client, execution_id)
                    )
                )

                transcript_bytes = json.dumps(
                    [
                        {"speaker_role": "user", "content": "Refund charge #778"},
                        {"speaker_role": "assistant", "content": "Refund issued."},
                    ]
                ).encode("utf-8")
                transcript_artifact = await self._adapter.upload_artifact(
                    transcript_bytes,
                    kind=outbound.ArtifactKind.TRANSCRIPT,
                    scenario_key=scenario.scenario_key,
                )
                call_now = outbound.format_rfc3339_millis(datetime.now(UTC))
                return hosted_scheduler.CallOutcome(
                    calls=(
                        hosted_scheduler.Call(
                            name="mcp.billing.issue_refund",
                            arguments={"charge_id": "778"},
                            result={"refund_id": "rf-778"},
                            ok=True,
                            error="",
                            refused=False,
                            at=1.1,
                        ),
                    ),
                    turns=9,
                    started_at=call_now,
                    ended_at=call_now,
                    duration_ms=1900,
                    transcript_artifact=transcript_artifact,
                    recording_artifacts=(),
                )

            if scenario.scenario_key == scenario_keys[1]:
                if attempt_count == 1:
                    raise hosted_scheduler.ProviderRateLimitedError(
                        "Vapi 429 transient rate limit",
                        provider="vapi",
                        status_code=429,
                        retry_after_s=1,
                    )
                await self._adapter.call_connected(
                    scenario_key=scenario.scenario_key,
                    provider_call_id="vapi-real-alk-call-2",
                )
                call_now = outbound.format_rfc3339_millis(datetime.now(UTC))
                return hosted_scheduler.CallOutcome(
                    calls=(
                        hosted_scheduler.Call(
                            name="lookup_account",
                            arguments={},
                            result="ok",
                            ok=True,
                            error="",
                            refused=False,
                            at=0.2,
                        ),
                    ),
                    turns=2,
                    started_at=call_now,
                    ended_at=call_now,
                    duration_ms=500,
                    transcript_artifact=None,
                    recording_artifacts=(),
                )

            raise hosted_scheduler.ProviderRateLimitedError(
                "Vapi 429 sustained rate limit",
                provider="vapi",
                status_code=429,
                retry_after_s=0,
            )

    deps = hosted_entrypoint.HostedEntrypointDeps(
        load_capabilities=lambda: parsed_capabilities,
        bundle_source=_ContractBundleSource(bundle_v2),
        scenario_source=_ContractScenarioSource(
            scenario_keys, on_execution_created=on_execution_created
        ),
        build_transport=lambda: transport,
        build_provider=lambda _caps, _transport: _ContractProvisioner(process_runtime),
        build_world_factory=lambda _source, _bundle: _ContractWorldFactory(),
        build_call_runner=lambda adapter, context: _ContractVapiCallRunner(
            adapter, context
        ),
        secrets_path=secrets_path,
        simulator_secrets_path=sim_secrets_path,
        cancel_path=tmp_path / "cancel.signal",
        heartbeat_interval_seconds=5.0,
        flush_interval_seconds=0.1,
        install_sigterm_handler=lambda _cancel: lambda: None,
    )

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        exit_code = asyncio.run(
            hosted_entrypoint.run_job(job_path, source_dir, output_dir, deps=deps)
        )

    assert exit_code == hosted_entrypoint.EXIT_OK
    terminal_events = [
        event
        for event in transport.sent_events
        if event["type"] == LiveViewEventType.TERMINAL.value
    ]
    assert len(terminal_events) == 1, transport.sent_events
    assert terminal_events[0]["payload"]["stage"] == "completed", terminal_events[0]
    assert transport.rejected_events == []
    assert all(
        exchange.status_code in {status.HTTP_200_OK, status.HTTP_201_CREATED}
        for exchange in transport.exchanges
    ), [
        (exchange.method, exchange.path, exchange.status_code, exchange.response_body)
        for exchange in transport.exchanges
        if exchange.status_code not in {status.HTTP_200_OK, status.HTTP_201_CREATED}
    ]

    record_cleanup(
        capability.attempt.id,
        provider_ref="contract-sandbox-alk-vapi",
        verified_absent=True,
    )
    execution_id = execution_id_holder[0]
    sent_types = {event["type"] for event in transport.sent_events}
    assert set(AlkV14EventType.values) <= sent_types
    assert {
        LiveViewEventType.STAGE_CHANGED.value,
        LiveViewEventType.SCENARIO_STARTED.value,
        LiveViewEventType.CALL_CONNECTED.value,
        LiveViewEventType.TERMINAL.value,
    } <= sent_types

    assert t3_last_event_check["before_poll"] is not None
    assert t3_last_event_check["after_poll"] == t3_last_event_check["before_poll"]
    assert t3_last_event_check["cached_monitor_mid_call"] is not None
    assert (
        t3_last_event_check["cached_monitor_mid_call"]["listen_url"]
        == _SECRET_VAPI_LISTEN_URL
    )

    truncated_turns = [
        event
        for event in transport.sent_events
        if event["type"] == AlkV14EventType.SCENARIO_TURN.value
        and event["payload"]["turn"] == 3
    ]
    assert len(truncated_turns) == 1
    assert truncated_turns[0]["payload"]["truncated"] is True
    assert (
        len(canonical_json_bytes(truncated_turns[0]["payload"]))
        <= _EVENT_PAYLOAD_MAX_BYTES
    )
    _assert_no_secrets_present(truncated_turns[0]["payload"], (_SECRET_TURN_API_KEY,))

    assert len(captured_active_snapshots) == 1
    active_snapshot = captured_active_snapshots[0]
    assert active_snapshot["run"]["agent"]["multi_agent"] is True
    assert active_snapshot["run"]["listen_live"] == {
        "available": True,
        "reason": None,
    }
    active_trial_one = next(
        trial
        for trial in active_snapshot["trials"]
        if trial["scenario_key"] == scenario_keys[0]
    )
    assert active_trial_one["turn_count"] == 4

    assert len(captured_pause_snapshots) >= 1
    pause_banner = captured_pause_snapshots[0]["run"]["pause"]
    assert pause_banner is not None
    assert pause_banner["provider"] == "vapi"
    assert pause_banner["status_code"] == 429
    assert pause_banner["retry_after_s"] == 1
    assert captured_pause_snapshots[0]["run"]["counts"]["failed"] == 0
    assert len(captured_resume_snapshots) >= 1
    assert captured_resume_snapshots[-1]["run"]["pause"] is None
    assert len(captured_grading_snapshots) >= 1

    final_snapshot = _fetch_live_snapshot(auth_client, execution_id)
    assert final_snapshot["run"]["status"] == LiveRunStatus.COMPLETED.value
    final_trials = {trial["scenario_key"]: trial for trial in final_snapshot["trials"]}
    assert final_trials[scenario_keys[0]]["state"] == LiveTrialState.DONE.value
    assert final_trials[scenario_keys[0]]["verdict"] == LiveTrialVerdict.PASSED.value
    assert final_trials[scenario_keys[0]]["turn_count"] == 9
    assert final_trials[scenario_keys[1]]["state"] == LiveTrialState.DONE.value
    assert final_trials[scenario_keys[1]]["verdict"] == LiveTrialVerdict.PASSED.value
    assert final_trials[scenario_keys[2]]["state"] == LiveTrialState.INTERRUPTED.value
    assert final_trials[scenario_keys[2]]["verdict"] is None
    assert final_snapshot["run"]["counts"] == {
        "total": 3,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 2,
        "passed": 2,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 1,
        "not_started": 0,
    }
    assert (
        get_listen_monitor(execution_id=execution_id, scenario_key=scenario_keys[0])
        is None
    )

    forbidden_secrets = (
        _SECRET_VAPI_LISTEN_URL,
        _SECRET_VAPI_TOKEN,
        _SECRET_TURN_API_KEY,
    )
    _assert_secret_absent_from_directory(work_dir, forbidden_secrets)
    db_events = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=capability.attempt
        ).values("event_type", "payload", "accepted")
    )
    assert all(row["accepted"] for row in db_events)
    _assert_no_secrets_present(db_events, forbidden_secrets)

    live_events = _fetch_all_live_events(auth_client, execution_id)
    assert set(AlkV14EventType.values) <= {event["type"] for event in live_events}
    projected_turns = [
        event["payload"]
        for event in live_events
        if event["type"] == AlkV14EventType.SCENARIO_TURN.value
    ]
    assert len(projected_turns) == 4
    assert projected_turns[1]["handoff"] == {
        "from": "triage-agent",
        "to": "billing-worker",
    }
    assert {call["status"] for call in projected_turns[1]["tool_calls"]} == {
        LiveToolCallStatus.PENDING.value,
        LiveToolCallStatus.OK.value,
        LiveToolCallStatus.ERROR.value,
    }
    assert projected_turns[2]["tool_calls"][0]["name"] == "mcp.billing.issue_refund"
    assert projected_turns[3]["truncated"] is True
    _assert_no_secrets_present(live_events, forbidden_secrets)
    _assert_no_secrets_present(final_snapshot, forbidden_secrets)

    ws_frames = _drain_live_channel_frames(ws_channel_holder[0])
    assert any(frame["type"] == LiveWsFrameType.RESYNC.value for frame in ws_frames)
    ws_event_types = {
        frame["event"]["type"]
        for frame in ws_frames
        if frame["type"] == LiveWsFrameType.EVENT.value
    }
    assert set(AlkV14EventType.values) <= ws_event_types
    _assert_no_secrets_present(ws_frames, forbidden_secrets)


@pytest.mark.django_db(transaction=True)
def test_real_alk_hosted_entrypoint_livekit_call_monitor_against_local_platform(
    organization: Any,
    workspace: Any,
    auth_client: Any,
    tmp_path: Path,
) -> None:
    (
        outbound,
        hosted_entrypoint,
        hosted_scheduler,
        _,
        alk_job,
        bundle_v2,
        process_runtime,
    ) = _import_real_alk_modules()

    scenario_key = "alk-livekit-monitor__t1"
    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(
            connector=LiveAgentConnector.LIVEKIT.value,
            scenario_count=1,
        ),
        idempotency_key=f"lv-q5-real-alk-livekit-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )

    work_dir = tmp_path / "work"
    source_dir = work_dir / "source"
    output_dir = work_dir / "artifacts"
    source_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    job_path = tmp_path / "job.json"
    _write_alk_harness_job(
        job_path=job_path,
        alk_job_module=alk_job,
        job_id=str(job.id),
        connector=LiveAgentConnector.LIVEKIT.value,
        scenario_count=1,
    )
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"TARGET_API_KEY": "livekit-contract-target-key"}),
        encoding="utf-8",
    )
    sim_secrets_path = tmp_path / "sim_secrets.json"
    sim_secrets_path.write_text("{}", encoding="utf-8")

    execution_id_holder: list[str] = []
    ws_channel_holder: list[str] = []
    mid_call_observations: dict[str, Any] = {}

    async def on_execution_created(execution_id: str) -> None:
        execution_id_holder.append(execution_id)
        ws_channel_holder.append(await _asubscribe_live_channel(execution_id))

    transport = _DjangoPlatformTransport(outbound_module=outbound)
    storage = _InMemoryStorageClient()

    class _ContractLiveKitCallRunner:
        def __init__(self, adapter: Any, context: Any) -> None:
            self._adapter = adapter
            self._context = context

        async def run(self, scenario: _ContractScenario, runtime: Any) -> Any:
            del runtime
            execution_id = execution_id_holder[0]
            expires_at = _format_rfc3339_millis(
                datetime.now(UTC) + timedelta(minutes=10)
            )
            await self._adapter.call_connected(
                scenario_key=scenario.scenario_key,
                provider_call_id="lk-call-real-alk-1",
            )
            await self._adapter.call_monitor(
                scenario_key=scenario.scenario_key,
                provider=outbound.CallMonitorProvider.LIVEKIT,
                room_name=_LIVEKIT_ROOM_NAME,
                livekit_url=_LIVEKIT_TRAILING_SLASH_URL,
                expires_at=expires_at,
            )
            mid_call_observations["snapshot"] = await _run_sync_db(
                lambda: _fetch_live_snapshot(auth_client, execution_id)
            )
            mid_call_observations["cached_monitor"] = await _run_sync_db(
                lambda: get_livekit_monitor(
                    execution_id=execution_id, scenario_key=scenario.scenario_key
                )
            )
            mid_call_observations["expires_at"] = expires_at
            _assert_secret_absent_from_directory(
                work_dir, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
            )

            call_now = outbound.format_rfc3339_millis(datetime.now(UTC))
            return hosted_scheduler.CallOutcome(
                calls=(
                    hosted_scheduler.Call(
                        name="lookup_account",
                        arguments={},
                        result="ok",
                        ok=True,
                        error="",
                        refused=False,
                        at=0.2,
                    ),
                ),
                turns=2,
                started_at=call_now,
                ended_at=call_now,
                duration_ms=400,
                transcript_artifact=None,
                recording_artifacts=(),
            )

    deps = hosted_entrypoint.HostedEntrypointDeps(
        load_capabilities=lambda: parsed_capabilities,
        bundle_source=_ContractBundleSource(bundle_v2),
        scenario_source=_ContractScenarioSource(
            (scenario_key,), on_execution_created=on_execution_created
        ),
        build_transport=lambda: transport,
        build_provider=lambda _caps, _transport: _ContractProvisioner(process_runtime),
        build_world_factory=lambda _source, _bundle: _ContractWorldFactory(),
        build_call_runner=lambda adapter, context: _ContractLiveKitCallRunner(
            adapter, context
        ),
        secrets_path=secrets_path,
        simulator_secrets_path=sim_secrets_path,
        cancel_path=tmp_path / "cancel.signal",
        heartbeat_interval_seconds=0.5,
        flush_interval_seconds=0.1,
        install_sigterm_handler=lambda _cancel: lambda: None,
    )

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        exit_code = asyncio.run(
            hosted_entrypoint.run_job(job_path, source_dir, output_dir, deps=deps)
        )

    assert exit_code == hosted_entrypoint.EXIT_OK
    terminal_events = [
        event
        for event in transport.sent_events
        if event["type"] == LiveViewEventType.TERMINAL.value
    ]
    assert len(terminal_events) == 1, transport.sent_events
    assert terminal_events[0]["payload"]["stage"] == "completed", terminal_events[0]
    assert transport.rejected_events == []
    assert not any(
        event["type"] == LiveViewEventType.SCENARIO_RETRIED.value
        for event in transport.sent_events
    )

    record_cleanup(
        capability.attempt.id,
        provider_ref="contract-sandbox-alk-livekit",
        verified_absent=True,
    )
    execution_id = execution_id_holder[0]
    assert mid_call_observations["snapshot"]["run"]["listen_live"] == {
        "available": True,
        "reason": None,
    }
    assert mid_call_observations["cached_monitor"] is not None
    assert mid_call_observations["cached_monitor"]["room_name"] == _LIVEKIT_ROOM_NAME
    assert mid_call_observations["cached_monitor"]["livekit_url"] == _LIVEKIT_ORIGIN_URL
    assert (
        get_livekit_monitor(execution_id=execution_id, scenario_key=scenario_key)
        is None
    )
    final_snapshot = _fetch_live_snapshot(auth_client, execution_id)
    assert final_snapshot["run"]["status"] == LiveRunStatus.COMPLETED.value
    assert final_snapshot["trials"][0]["state"] == LiveTrialState.DONE.value
    assert final_snapshot["trials"][0]["verdict"] == LiveTrialVerdict.PASSED.value
    _assert_no_secrets_present(
        final_snapshot, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
    )

    stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt,
        event_type=AlkV14EventType.CALL_MONITOR.value,
    )
    assert stored_monitor.accepted is True
    assert stored_monitor.payload == {
        "scenario_key": scenario_key,
        "provider": CallMonitorProvider.LIVEKIT.value,
        "expires_at": mid_call_observations["expires_at"],
        "redacted": True,
    }
    _assert_no_secrets_present(
        stored_monitor.payload, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
    )

    live_events = _fetch_all_live_events(auth_client, execution_id)
    monitor_events = [
        event
        for event in live_events
        if event["type"] == AlkV14EventType.CALL_MONITOR.value
    ]
    assert len(monitor_events) == 1
    _assert_no_secrets_present(
        monitor_events, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
    )

    ws_frames = _drain_live_channel_frames(ws_channel_holder[0])
    ws_monitor_frames = [
        frame
        for frame in ws_frames
        if frame["type"] == LiveWsFrameType.EVENT.value
        and frame["event"]["type"] == AlkV14EventType.CALL_MONITOR.value
    ]
    assert len(ws_monitor_frames) == 1
    _assert_no_secrets_present(
        ws_monitor_frames, (_LIVEKIT_ROOM_NAME, _LIVEKIT_ORIGIN_URL)
    )


def test_real_alk_events_client_unknown_future_event_t4_against_local_platform(
    organization: Any,
    workspace: Any,
    auth_client: Any,
    tmp_path: Path,
) -> None:
    outbound, _, _, _, _, _, _ = _import_real_alk_modules()
    scenario_key = "alk-unknown-event-t4__t1"
    _, capability, execution, _ = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        scenario_keys=(scenario_key,),
    )
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )
    transport = _DjangoPlatformTransport(outbound_module=outbound)
    spool = outbound.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    builder = parsed_capabilities.event_builder()
    now = datetime.now(UTC)

    try:
        spool.append(
            builder(
                event_id=f"evt_hb1_{uuid.uuid4().hex[:8]}",
                stage=outbound.HarnessStage.RUNNING,
                type=outbound.OutboundEventType.HEARTBEAT,
                payload={"active": [scenario_key], "queued": 0},
                emitted_at=now,
            )
        )
        unknown_payload = {"scenario_key": scenario_key, "future_flag": True}
        spool.append(
            {
                "event_id": f"evt_future_{uuid.uuid4().hex[:8]}",
                "job_id": parsed_capabilities.job_id,
                "attempt_id": parsed_capabilities.attempt_id,
                "attempt_number": parsed_capabilities.attempt_number,
                "emitted_at": outbound.format_rfc3339_millis(
                    now + timedelta(seconds=1)
                ),
                "stage": outbound.HarnessStage.RUNNING.value,
                "type": "future_telemetry_v2",
                "payload": unknown_payload,
                "digest": outbound.event_payload_digest(unknown_payload),
            }
        )
        spool.append(
            builder(
                event_id=f"evt_turn1_{uuid.uuid4().hex[:8]}",
                stage=outbound.HarnessStage.RUNNING,
                type=outbound.OutboundEventType.SCENARIO_TURN,
                payload={
                    "scenario_key": scenario_key,
                    "turn": 0,
                    "role": outbound.ScenarioTurnRole.CALLER.value,
                    "participant": "caller",
                    "start_ms": 0,
                    "end_ms": 200,
                    "text": "Post-unknown turn still delivered.",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [],
                    "handoff": None,
                },
                emitted_at=now + timedelta(seconds=2),
            )
        )

        events_client = outbound.EventsClient(
            parsed_capabilities,
            spool,
            transport,
            retry_policy=outbound.RetryPolicy(max_attempts=1),
        )
        flush_result = events_client.flush()
        assert flush_result.error is None
        assert flush_result.acked_through_sequence == 3
        assert len(flush_result.rejected) == 1
        assert flush_result.rejected[0]["sequence"] == 2
        assert flush_result.rejected[0]["code"] == "event_type_unknown"
        assert spool.watermark() == 3
        assert spool.pending_since_watermark() == []

        spool.append(
            builder(
                event_id=f"evt_hb2_{uuid.uuid4().hex[:8]}",
                stage=outbound.HarnessStage.RUNNING,
                type=outbound.OutboundEventType.HEARTBEAT,
                payload={"active": [scenario_key], "queued": 0},
                emitted_at=now + timedelta(seconds=3),
            )
        )
        follow_up = events_client.flush()
        assert follow_up.error is None
        assert follow_up.rejected == []
        assert follow_up.acked_through_sequence == 4
    finally:
        with contextlib.suppress(Exception):
            spool.close()

    snapshot = _fetch_live_snapshot(auth_client, execution.id)
    assert snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
    assert snapshot["trials"][0]["turn_count"] == 1
    live_events = _fetch_all_live_events(auth_client, execution.id)
    assert [event["type"] for event in live_events] == [
        AlkV14EventType.HEARTBEAT.value,
        AlkV14EventType.SCENARIO_TURN.value,
        AlkV14EventType.HEARTBEAT.value,
    ]
