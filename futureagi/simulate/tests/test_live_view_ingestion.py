"""Tests for ALK v1.4 live-view event ingestion, guest liveness, and listen URL redaction."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.constants.live_view import (
    AlkV14EventType,
    CallMonitorProvider,
    LiveToolCallStatus,
    LiveTurnRole,
)
from simulate.models import (
    HostedHarnessEvent,
    HostedHarnessScenario,
    SimulatorAgent,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    begin_scenarios,
    canonical_digest,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
    request_cancellation,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_harness_ingestion import (
    _event_payload_error,
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.services.live_listen_cache import (
    DEFAULT_LISTEN_CALL_LENGTH_SECONDS,
    LISTEN_URL_MAX_TTL_SECONDS,
    compute_listen_url_ttl_seconds,
    get_listen_monitor,
    get_listen_url,
    listen_url_cache_key,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_live_view_for_ingestion_tests(settings):
    settings.SIMULATE_LIVE_VIEW_ENABLED = True


_ATTEMPTS_BASE = "/simulate/api/harness/attempts"
_SECRET_LISTEN_TOKEN = "SUPER_SECRET_VAPI_CAPABILITY_TOKEN_9f8e7d6c"
_SECRET_LISTEN_URL = (
    f"wss://monitor.vapi.example/calls/call_991/listen?sig={_SECRET_LISTEN_TOKEN}"
)


@pytest.fixture(autouse=True)
def _clear_django_cache():
    cache.clear()
    yield
    cache.clear()


def _job_payload(
    *,
    max_duration_seconds: int = 600,
    scenario_count: int = 2,
    agent_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {
            "connector": "vapi",
            "config": dict(agent_config or {}),
            "secret_refs": {},
        },
        "scenario_count": scenario_count,
        "seed": 7,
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


def _headers(capability) -> dict[str, str]:
    return {
        "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
        "HTTP_X_HARNESS_FENCE": capability.fence,
    }


def _setup_running_attempt(
    organization,
    *,
    idempotency_key: str,
    scenario_keys: tuple[str, ...] = ("cancel-subscription__t1", "billing-refund__t1"),
    max_duration_seconds: int = 600,
    agent_config: dict[str, Any] | None = None,
):
    job, _ = create_hosted_job(
        organization,
        _job_payload(
            max_duration_seconds=max_duration_seconds,
            scenario_count=len(scenario_keys),
            agent_config=agent_config,
        ),
        idempotency_key=idempotency_key,
    )
    capability = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-live-view-1",
    )
    provisioned = provision_scenarios(
        capability.attempt,
        {
            "operation": "provision",
            "name": "Live view ingestion suite",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": key,
                    "name": f"Caller {index}",
                    "situation": "Needs help",
                    "outcome": "Resolved",
                }
                for index, key in enumerate(scenario_keys, start=1)
            ],
        },
    )["result"]
    capability.attempt.job.refresh_from_db()
    capability.attempt.refresh_from_db()
    begin_scenarios(
        capability.attempt,
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": list(scenario_keys),
        },
    )
    job.refresh_from_db()
    capability.attempt.refresh_from_db()
    return job, capability


def _build_event(
    capability,
    *,
    sequence: int,
    event_type: str,
    payload: dict[str, Any],
    stage: str = "running",
    event_id: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id or f"event_{capability.attempt.id.hex[:8]}_{sequence:04d}",
        "job_id": str(capability.attempt.job_id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": "2026-12-04T10:15:30.000Z",
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _valid_scenario_turn(
    scenario_key: str = "cancel-subscription__t1", **overrides: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "scenario_key": scenario_key,
        "turn": 0,
        "role": LiveTurnRole.AGENT.value,
        "participant": "Support Agent",
        "start_ms": 100,
        "end_ms": 1250,
        "text": "I can help with your cancellation.",
        "truncated": False,
        "interrupted": False,
        "tool_calls": [
            {
                "id": "tc-1",
                "name": "lookup_subscription",
                "status": LiveToolCallStatus.OK.value,
                "latency_ms": 140,
                "args_preview": '{"user_id":"u_1"}',
                "result_preview": '{"active":true}',
            }
        ],
        "handoff": None,
    }
    payload.update(overrides)
    return payload


def _repo_examples() -> dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[3]
    examples_path = repo_root / "api_contracts" / "harness" / "live-view.examples.json"
    return json.loads(examples_path.read_text(encoding="utf-8"))


def test_all_six_v14_contract_examples_ingest_cleanly_over_http(organization) -> None:
    examples = _repo_examples()["alk_v14_events"]
    future_expiry = (timezone.now() + timedelta(minutes=20)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    call_monitor_payload = {
        **examples[AlkV14EventType.CALL_MONITOR.value],
        "expires_at": future_expiry,
    }
    job, capability = _setup_running_attempt(
        organization,
        idempotency_key="v14-all-examples-http",
        scenario_keys=("cancel-subscription__t1", "billing-escalation__t1"),
    )
    events = [
        _build_event(
            capability,
            sequence=1,
            event_type=AlkV14EventType.HEARTBEAT.value,
            payload=examples[AlkV14EventType.HEARTBEAT.value],
        ),
        _build_event(
            capability,
            sequence=2,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=examples[AlkV14EventType.SCENARIO_TURN.value],
        ),
        _build_event(
            capability,
            sequence=3,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=examples["scenario_turn_handoff"],
        ),
        _build_event(
            capability,
            sequence=4,
            event_type=AlkV14EventType.PROVIDER_PAUSED.value,
            payload=examples[AlkV14EventType.PROVIDER_PAUSED.value],
        ),
        _build_event(
            capability,
            sequence=5,
            event_type=AlkV14EventType.PROVIDER_RESUMED.value,
            payload=examples[AlkV14EventType.PROVIDER_RESUMED.value],
        ),
        _build_event(
            capability,
            sequence=6,
            event_type=AlkV14EventType.CALL_MONITOR.value,
            payload=call_monitor_payload,
        ),
        _build_event(
            capability,
            sequence=7,
            event_type=AlkV14EventType.SCENARIO_GRADING.value,
            payload=examples[AlkV14EventType.SCENARIO_GRADING.value],
        ),
    ]

    client = APIClient()
    response = client.post(
        f"{_ATTEMPTS_BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": events},
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 200, response.content
    assert response.json() == {"acked_through_sequence": 7, "rejected": []}
    stored = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=capability.attempt
        ).order_by("sequence")
    )
    assert len(stored) == 7
    assert all(row.accepted for row in stored)
    call_monitor_row = stored[5]
    assert call_monitor_row.event_type == AlkV14EventType.CALL_MONITOR
    assert call_monitor_row.payload == {
        "scenario_key": call_monitor_payload["scenario_key"],
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": future_expiry,
        "redacted": True,
    }
    assert "listen_url" not in call_monitor_row.payload
    # Sequence 7 was scenario_grading for the same scenario, so cache stays clear.
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key=call_monitor_payload["scenario_key"],
        )
        is None
    )


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        (AlkV14EventType.HEARTBEAT.value, {"active": [], "queued": 0}),
        (AlkV14EventType.HEARTBEAT.value, {"active": ["s1", "s2"], "queued": 10}),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(role=LiveTurnRole.CALLER.value),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(role=LiveTurnRole.WORKER.value),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(role=LiveTurnRole.SYSTEM.value),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(
                participant="",
                end_ms=None,
                text="",
                tool_calls=[],
                handoff={"from": "coordinator", "to": "billing_worker"},
            ),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(
                participant="p" * 120,
                text="t" * 4000,
                tool_calls=[
                    {
                        "id": "i" * 128,
                        "name": "n" * 255,
                        "status": LiveToolCallStatus.PENDING.value,
                        "latency_ms": None,
                        "args_preview": "a" * 500,
                        "result_preview": "r" * 500,
                    },
                    {
                        "id": "tc-2",
                        "name": "refund",
                        "status": LiveToolCallStatus.ERROR.value,
                        "latency_ms": 0,
                        "args_preview": "",
                        "result_preview": "",
                    },
                ],
            ),
        ),
        (AlkV14EventType.SCENARIO_GRADING.value, {"scenario_key": "s1"}),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {"provider": "vapi", "status_code": 429, "retry_after_s": 0, "queued": 0},
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {
                "provider": "retell",
                "status_code": 503,
                "retry_after_s": 3600,
                "queued": 4,
            },
        ),
        (AlkV14EventType.PROVIDER_RESUMED.value, {"provider": "vapi"}),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "ws://localhost:8080/listen",
                "expires_at": None,
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://monitor.vapi.example/calls/123",
                "expires_at": "2026-12-04T10:45:00+00:00",
            },
        ),
    ],
)
def test_v14_payload_validators_accept_valid_boundary_payloads(
    event_type: str, payload: dict[str, Any]
) -> None:
    assert _event_payload_error(event_type, "running", payload) is None


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        # heartbeat
        (AlkV14EventType.HEARTBEAT.value, {"active": ["s1"], "queued": -1}),
        (AlkV14EventType.HEARTBEAT.value, {"active": ["s1"], "queued": True}),
        (AlkV14EventType.HEARTBEAT.value, {"active": ["s1", "s1"], "queued": 0}),
        (AlkV14EventType.HEARTBEAT.value, {"active": [""], "queued": 0}),
        (AlkV14EventType.HEARTBEAT.value, {"active": ["   "], "queued": 0}),
        (AlkV14EventType.HEARTBEAT.value, {"active": ["x" * 256], "queued": 0}),
        (
            AlkV14EventType.HEARTBEAT.value,
            {"active": [f"s{i}" for i in range(5001)], "queued": 0},
        ),
        (AlkV14EventType.HEARTBEAT.value, {"active": ["s1"]}),
        # scenario_turn
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(scenario_key="")),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(scenario_key="s" * 256),
        ),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(turn=-1)),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(turn=True)),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(role="assistant")),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(participant="p" * 121),
        ),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(start_ms=-1)),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(start_ms=False)),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(end_ms=-1)),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(end_ms=True)),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(text="x" * 4001)),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(truncated="false")),
        (AlkV14EventType.SCENARIO_TURN.value, _valid_scenario_turn(interrupted=0)),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(
                tool_calls=[
                    {
                        "id": f"tc-{index}",
                        "name": "fn",
                        "status": LiveToolCallStatus.OK.value,
                        "latency_ms": 1,
                        "args_preview": "",
                        "result_preview": "",
                    }
                    for index in range(101)
                ]
            ),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(
                tool_calls=[
                    {
                        "id": "tc-1",
                        "name": "fn",
                        "status": "invalid_status",
                        "latency_ms": 1,
                        "args_preview": "",
                        "result_preview": "",
                    }
                ]
            ),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(
                tool_calls=[
                    {
                        "id": "tc-1",
                        "name": "fn",
                        "status": LiveToolCallStatus.OK.value,
                        "latency_ms": 1,
                        "args_preview": "a" * 501,
                        "result_preview": "",
                    }
                ]
            ),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(
                tool_calls=[
                    {
                        "id": "tc-1",
                        "name": "fn",
                        "status": LiveToolCallStatus.OK.value,
                        "latency_ms": 1,
                        "args_preview": "",
                        "result_preview": "r" * 501,
                    }
                ]
            ),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(handoff={"from": "", "to": "worker"}),
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            _valid_scenario_turn(handoff={"from": "a", "to": "b" * 121}),
        ),
        # scenario_grading
        (AlkV14EventType.SCENARIO_GRADING.value, {"scenario_key": ""}),
        (AlkV14EventType.SCENARIO_GRADING.value, {"scenario_key": "   "}),
        (AlkV14EventType.SCENARIO_GRADING.value, {"scenario_key": "x" * 256}),
        # provider_paused
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {"provider": "vapi", "status_code": 500, "retry_after_s": 10, "queued": 1},
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {
                "provider": "vapi",
                "status_code": 429,
                "retry_after_s": 3601,
                "queued": 1,
            },
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {"provider": "vapi", "status_code": 429, "retry_after_s": -1, "queued": 1},
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {"provider": "vapi", "status_code": 429, "retry_after_s": 10, "queued": -1},
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {"provider": "", "status_code": 429, "retry_after_s": 10, "queued": 1},
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {
                "provider": "p" * 65,
                "status_code": 429,
                "retry_after_s": 10,
                "queued": 1,
            },
        ),
        # provider_resumed
        (AlkV14EventType.PROVIDER_RESUMED.value, {"provider": ""}),
        (AlkV14EventType.PROVIDER_RESUMED.value, {"provider": "p" * 65}),
        # call_monitor
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": "retell",
                "listen_url": "wss://monitor.example/call",
                "expires_at": None,
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "http://insecure.example/call",
                "expires_at": None,
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://",
                "expires_at": None,
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://monitor.example:99999/call",
                "expires_at": None,
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://monitor.example/" + "a" * 2040,
                "expires_at": None,
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://monitor.example/call",
                "expires_at": "2026-12-04T10:45:00",
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://monitor.example/call",
                "expires_at": "not-a-timestamp",
            },
        ),
    ],
)
def test_v14_payload_validators_reject_invalid_payloads(
    event_type: str, payload: dict[str, Any]
) -> None:
    error = _event_payload_error(event_type, "running", payload)
    assert error is not None


def test_t4_unknown_future_event_type_rejects_per_event_without_breaking_batch_or_run(
    organization,
) -> None:
    _, capability = _setup_running_attempt(
        organization, idempotency_key="t4-unknown-future-event"
    )
    batch = [
        _build_event(
            capability,
            sequence=1,
            event_type=AlkV14EventType.HEARTBEAT.value,
            payload={"active": ["cancel-subscription__t1"], "queued": 1},
        ),
        _build_event(
            capability,
            sequence=2,
            event_type="browser_step_v2_future",
            payload={"step": 1, "url": "https://example.com"},
        ),
        _build_event(
            capability,
            sequence=3,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_valid_scenario_turn("cancel-subscription__t1", turn=0),
        ),
    ]

    result = ingest_event_batch(capability.attempt, batch)

    assert result["acked_through_sequence"] == 3
    assert [(item["sequence"], item["code"]) for item in result["rejected"]] == [
        (2, "event_type_unknown")
    ]
    rows = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=capability.attempt
        ).order_by("sequence")
    )
    assert [(row.sequence, row.accepted, row.rejection_code) for row in rows] == [
        (1, True, None),
        (2, False, "event_type_unknown"),
        (3, True, None),
    ]
    assert rows[1].payload is None

    # Subsequent batch continues cleanly on the same attempt.
    followup = _build_event(
        capability,
        sequence=4,
        event_type=AlkV14EventType.PROVIDER_RESUMED.value,
        payload={"provider": "vapi"},
    )
    next_result = ingest_event_batch(capability.attempt, [followup])
    assert next_result == {"acked_through_sequence": 4, "rejected": []}


def test_v14_payload_over_32kb_is_rejected_per_event_while_siblings_succeed(
    organization,
) -> None:
    _, capability = _setup_running_attempt(organization, idempotency_key="v14-32kb-cap")
    oversized_tools = [
        {
            "id": f"tc-{index}",
            "name": "inspect_record",
            "status": LiveToolCallStatus.OK.value,
            "latency_ms": 10,
            "args_preview": "a" * 500,
            "result_preview": "r" * 500,
        }
        for index in range(40)
    ]
    batch = [
        _build_event(
            capability,
            sequence=1,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_valid_scenario_turn(
                "cancel-subscription__t1", tool_calls=oversized_tools
            ),
        ),
        _build_event(
            capability,
            sequence=2,
            event_type=AlkV14EventType.HEARTBEAT.value,
            payload={"active": ["cancel-subscription__t1"], "queued": 0},
        ),
    ]

    result = ingest_event_batch(capability.attempt, batch)

    assert result["acked_through_sequence"] == 2
    assert [(item["sequence"], item["code"]) for item in result["rejected"]] == [
        (1, "event_payload_too_large")
    ]


def test_v14_scenario_scoped_events_reject_unregistered_scenario_keys_and_nul_keys(
    organization,
) -> None:
    _, capability = _setup_running_attempt(
        organization, idempotency_key="v14-scenario-unknown"
    )
    batch = [
        _build_event(
            capability,
            sequence=1,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_valid_scenario_turn("unknown-scenario"),
        ),
        _build_event(
            capability,
            sequence=2,
            event_type=AlkV14EventType.SCENARIO_GRADING.value,
            payload={"scenario_key": "unknown-scenario"},
        ),
        _build_event(
            capability,
            sequence=3,
            event_type=AlkV14EventType.CALL_MONITOR.value,
            payload={
                "scenario_key": "unknown-scenario",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": _SECRET_LISTEN_URL,
                "expires_at": None,
            },
        ),
        _build_event(
            capability,
            sequence=4,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_valid_scenario_turn("cancel-subscription__t1\x00"),
        ),
        # NUL inside turn text is cleaned and accepted without rejecting the event.
        _build_event(
            capability,
            sequence=5,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload=_valid_scenario_turn(
                "cancel-subscription__t1", text="hello\x00world"
            ),
        ),
    ]

    result = ingest_event_batch(capability.attempt, batch)

    assert result["acked_through_sequence"] == 5
    assert [(item["sequence"], item["code"]) for item in result["rejected"]] == [
        (1, "scenario_unknown"),
        (2, "scenario_unknown"),
        (3, "scenario_unknown"),
        (4, "event_payload_invalid"),
    ]
    stored_turn = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt, sequence=5
    )
    assert stored_turn.accepted is True
    assert stored_turn.payload["text"] == "helloworld"


def test_t3_and_t15_platform_poll_updates_heartbeat_at_never_last_guest_event_at(
    organization, monkeypatch
) -> None:
    _, capability = _setup_running_attempt(
        organization, idempotency_key="t3-t15-guest-liveness"
    )
    attempt = capability.attempt
    assert attempt.last_guest_event_at is None

    gateway = object.__new__(HostedHarnessGateway)
    monkeypatch.setattr(gateway, "inspect", lambda _: {"exit_code": None})

    # Platform 15s poll before any guest event updates heartbeat_at only.
    t_poll_0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    with patch("django.utils.timezone.now", return_value=t_poll_0):
        assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    assert attempt.heartbeat_at == t_poll_0
    assert attempt.last_guest_event_at is None

    # Guest emits a heartbeat event at t0 -> advances both heartbeat_at and last_guest_event_at.
    t_guest_1 = t_poll_0 + timedelta(seconds=5)
    with patch("django.utils.timezone.now", return_value=t_guest_1):
        res = ingest_event_batch(
            attempt,
            [
                _build_event(
                    capability,
                    sequence=1,
                    event_type=AlkV14EventType.HEARTBEAT.value,
                    payload={"active": ["cancel-subscription__t1"], "queued": 1},
                )
            ],
        )
    assert res["rejected"] == []
    attempt.refresh_from_db()
    assert attempt.heartbeat_at == t_guest_1
    assert attempt.last_guest_event_at == t_guest_1

    # Guest stalls; platform polls 20s later -> heartbeat_at advances, last_guest_event_at stays frozen (stalled > 15s).
    t_poll_stalled = t_guest_1 + timedelta(seconds=20)
    with patch("django.utils.timezone.now", return_value=t_poll_stalled):
        assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    assert attempt.heartbeat_at == t_poll_stalled
    assert attempt.last_guest_event_at == t_guest_1
    assert (t_poll_stalled - t_guest_1) >= timedelta(seconds=15)

    # All-rejected batch does NOT clear stall / advance last_guest_event_at.
    t_rejected = t_poll_stalled + timedelta(seconds=2)
    with patch("django.utils.timezone.now", return_value=t_rejected):
        rejected_res = ingest_event_batch(
            attempt,
            [
                _build_event(
                    capability,
                    sequence=2,
                    event_type="unknown_v99_event",
                    payload={"x": 1},
                )
            ],
        )
    assert rejected_res["rejected"][0]["code"] == "event_type_unknown"
    attempt.refresh_from_db()
    assert attempt.last_guest_event_at == t_guest_1

    # Offline spool replay (live_delivery=False) does NOT advance last_guest_event_at.
    t_offline = t_rejected + timedelta(seconds=2)
    with patch("django.utils.timezone.now", return_value=t_offline):
        ingest_event_batch(
            attempt,
            [
                _build_event(
                    capability,
                    sequence=3,
                    event_type=AlkV14EventType.HEARTBEAT.value,
                    payload={"active": [], "queued": 0},
                )
            ],
            live_delivery=False,
        )
    attempt.refresh_from_db()
    assert attempt.last_guest_event_at == t_guest_1

    # Batch-level validation error leaves last_guest_event_at untouched.
    bad_event = _build_event(
        capability,
        sequence=4,
        event_type=AlkV14EventType.HEARTBEAT.value,
        payload={"active": [], "queued": 0},
    )
    bad_event["stage"] = "running\x00"
    with pytest.raises(HostedHarnessError):
        ingest_event_batch(attempt, [bad_event])
    attempt.refresh_from_db()
    assert attempt.last_guest_event_at == t_guest_1

    # Next valid live guest event clears the stall.
    t_guest_2 = t_offline + timedelta(seconds=3)
    with patch("django.utils.timezone.now", return_value=t_guest_2):
        ok_res = ingest_event_batch(
            attempt,
            [
                _build_event(
                    capability,
                    sequence=4,
                    event_type=AlkV14EventType.SCENARIO_TURN.value,
                    payload=_valid_scenario_turn("cancel-subscription__t1"),
                )
            ],
        )
    assert ok_res["rejected"] == []
    attempt.refresh_from_db()
    assert attempt.last_guest_event_at == t_guest_2
    assert attempt.heartbeat_at == t_guest_2


def test_t17_call_monitor_redacts_before_db_caches_in_redis_and_never_logs_url(
    organization, caplog
) -> None:
    job, capability = _setup_running_attempt(
        organization,
        idempotency_key="t17-listen-url-containment",
        max_duration_seconds=600,
    )
    future_expiry = (timezone.now() + timedelta(seconds=180)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    monitor_payload = {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "listen_url": _SECRET_LISTEN_URL,
        "expires_at": future_expiry,
    }
    invalid_monitor_payload = {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "listen_url": f"http://insecure.vapi.example/?sig={_SECRET_LISTEN_TOKEN}",
        "expires_at": None,
    }

    with caplog.at_level(logging.DEBUG):
        result = ingest_event_batch(
            capability.attempt,
            [
                _build_event(
                    capability,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload=monitor_payload,
                ),
                _build_event(
                    capability,
                    sequence=2,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload=invalid_monitor_payload,
                ),
            ],
        )

    assert result["acked_through_sequence"] == 2
    assert [(item["sequence"], item["code"]) for item in result["rejected"]] == [
        (2, "event_payload_invalid")
    ]
    assert _SECRET_LISTEN_TOKEN not in result["rejected"][0]["message"]

    # Database row must NEVER contain listen_url or token.
    accepted_row = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt, sequence=1
    )
    assert accepted_row.payload == {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": future_expiry,
        "redacted": True,
    }
    assert "listen_url" not in accepted_row.payload
    assert _SECRET_LISTEN_TOKEN not in json.dumps(accepted_row.payload)
    rejected_row = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt, sequence=2
    )
    assert rejected_row.payload is None
    assert _SECRET_LISTEN_TOKEN not in (rejected_row.rejection_message or "")

    # Raw URL lives ONLY in Redis cache under the dedicated key.
    expected_key = listen_url_cache_key(
        job.test_execution_id, "cancel-subscription__t1"
    )
    assert (
        expected_key
        == f"live_run:listen_url:{job.test_execution_id}:cancel-subscription__t1"
    )
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        == _SECRET_LISTEN_URL
    )
    monitor_entry = get_listen_monitor(
        execution_id=job.test_execution_id,
        scenario_key="cancel-subscription__t1",
    )
    assert monitor_entry == {
        "listen_url": _SECRET_LISTEN_URL,
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": future_expiry,
    }
    assert _SECRET_LISTEN_TOKEN not in caplog.text


def test_t17_listen_url_ttl_bounds_and_expired_handling(organization) -> None:
    now = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    assert compute_listen_url_ttl_seconds(now=now) == LISTEN_URL_MAX_TTL_SECONDS
    assert (
        compute_listen_url_ttl_seconds(max_call_seconds=7200, now=now)
        == LISTEN_URL_MAX_TTL_SECONDS
    )
    assert compute_listen_url_ttl_seconds(max_call_seconds=450, now=now) == 450
    assert (
        compute_listen_url_ttl_seconds(
            expires_at=now + timedelta(seconds=120),
            max_call_seconds=450,
            now=now,
        )
        == 120
    )
    assert (
        compute_listen_url_ttl_seconds(
            expires_at=now + timedelta(seconds=5000),
            max_call_seconds=7200,
            now=now,
        )
        == LISTEN_URL_MAX_TTL_SECONDS
    )
    assert (
        compute_listen_url_ttl_seconds(
            expires_at=now - timedelta(seconds=1),
            max_call_seconds=450,
            now=now,
        )
        == 0
    )

    job, capability = _setup_running_attempt(
        organization,
        idempotency_key="t17-ttl-and-expiry",
        max_duration_seconds=500,
    )
    # 1. expires_at earlier than call length -> cache.set receives timeout <= 120.
    short_expiry = (timezone.now() + timedelta(seconds=120)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    with patch(
        "simulate.services.live_listen_cache.cache.set", wraps=cache.set
    ) as mock_set:
        ingest_event_batch(
            capability.attempt,
            [
                _build_event(
                    capability,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload={
                        "scenario_key": "cancel-subscription__t1",
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_LISTEN_URL,
                        "expires_at": short_expiry,
                    },
                )
            ],
        )
    assert mock_set.call_count == 1
    assert 0 < mock_set.call_args.kwargs["timeout"] <= 120

    # Reading after expires_at has passed returns None and evicts the key.
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key="cancel-subscription__t1",
            now=timezone.now() + timedelta(seconds=180),
        )
        is None
    )

    # 2. Already-expired call_monitor is stored redacted in DB but never cached.
    past_expiry = (timezone.now() - timedelta(seconds=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    res = ingest_event_batch(
        capability.attempt,
        [
            _build_event(
                capability,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "billing-refund__t1",
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_LISTEN_URL,
                    "expires_at": past_expiry,
                },
            )
        ],
    )
    assert res["rejected"] == []
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key="billing-refund__t1",
        )
        is None
    )


def test_t17_listen_url_cleared_on_grading_receipt_terminal_and_cancel(
    organization,
    django_capture_on_commit_callbacks,
) -> None:
    # A. Cleared on scenario_grading (per-trial isolation) and not resurrected by duplicate redelivery.
    job_a, cap_a = _setup_running_attempt(
        organization, idempotency_key="t17-clear-grading-and-terminal"
    )
    monitor_1 = _build_event(
        cap_a,
        sequence=1,
        event_id="evt_mon_1",
        event_type=AlkV14EventType.CALL_MONITOR.value,
        payload={
            "scenario_key": "cancel-subscription__t1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": _SECRET_LISTEN_URL,
            "expires_at": None,
        },
    )
    monitor_2 = _build_event(
        cap_a,
        sequence=2,
        event_id="evt_mon_2",
        event_type=AlkV14EventType.CALL_MONITOR.value,
        payload={
            "scenario_key": "billing-refund__t1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": "wss://monitor.vapi.example/calls/call_992/listen?sig=tok2",
            "expires_at": None,
        },
    )
    ingest_event_batch(cap_a.attempt, [monitor_1, monitor_2])
    assert (
        get_listen_url(
            execution_id=job_a.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        == _SECRET_LISTEN_URL
    )
    assert (
        get_listen_url(
            execution_id=job_a.test_execution_id,
            scenario_key="billing-refund__t1",
        )
        is not None
    )

    # Grading trial 1 clears trial 1 only; trial 2 remains cached.
    ingest_event_batch(
        cap_a.attempt,
        [
            _build_event(
                cap_a,
                sequence=3,
                event_type=AlkV14EventType.SCENARIO_GRADING.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            )
        ],
    )
    assert (
        get_listen_url(
            execution_id=job_a.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )
    assert (
        get_listen_url(
            execution_id=job_a.test_execution_id,
            scenario_key="billing-refund__t1",
        )
        is not None
    )

    # Redelivering duplicate monitor_1 does NOT resurrect cleared URL.
    dup_res = ingest_event_batch(cap_a.attempt, [monitor_1])
    assert dup_res["rejected"] == []
    assert (
        get_listen_url(
            execution_id=job_a.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )

    # Terminal event clears remaining cached listen URLs for the run.
    ingest_event_batch(
        cap_a.attempt,
        [
            _build_event(
                cap_a,
                sequence=4,
                stage="completed",
                event_type="terminal",
                payload={
                    "stage": "completed",
                    "reason": None,
                    "failure": None,
                    "scenario_counts": {
                        "passed": 2,
                        "failed": 0,
                        "errored": 0,
                        "skipped": 0,
                    },
                },
            )
        ],
    )
    assert (
        get_listen_url(
            execution_id=job_a.test_execution_id,
            scenario_key="billing-refund__t1",
        )
        is None
    )

    # B. Cleared when a trial receipt lands directly without scenario_grading.
    job_b, cap_b = _setup_running_attempt(
        organization, idempotency_key="t17-clear-on-receipt"
    )
    ingest_event_batch(
        cap_b.attempt,
        [
            _build_event(
                cap_b,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_LISTEN_URL,
                    "expires_at": None,
                },
            )
        ],
    )
    assert (
        get_listen_url(
            execution_id=job_b.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        == _SECRET_LISTEN_URL
    )
    registration = HostedHarnessScenario.no_workspace_objects.get(
        job=job_b, scenario_key="cancel-subscription__t1"
    )
    receipt_body: dict[str, Any] = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job_b.id),
        "attempt_id": str(cap_b.attempt.id),
        "attempt_number": cap_b.attempt.attempt_number,
        "scenario_key": "cancel-subscription__t1",
        "scenario_id": str(registration.scenario_id),
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": {
            "started_at": "2026-12-04T10:12:00.000Z",
            "ended_at": "2026-12-04T10:12:30.000Z",
            "duration_ms": 30000,
            "turns": 4,
            "transcript_artifact": None,
            "recording_artifacts": [],
        },
        "failure": None,
    }
    receipt_body["digest"] = canonical_digest(receipt_body)
    ingest_result_receipt(cap_b.attempt, receipt_body, replay_usage=False)
    assert (
        get_listen_url(
            execution_id=job_b.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )

    # C. Cleared immediately on run stop/cancellation.
    job_c, cap_c = _setup_running_attempt(
        organization, idempotency_key="t17-clear-on-cancel"
    )
    ingest_event_batch(
        cap_c.attempt,
        [
            _build_event(
                cap_c,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_LISTEN_URL,
                    "expires_at": None,
                },
            )
        ],
    )
    assert (
        get_listen_url(
            execution_id=job_c.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        == _SECRET_LISTEN_URL
    )
    with django_capture_on_commit_callbacks(execute=True):
        request_cancellation(job_c, "user_canceled")
    assert (
        get_listen_url(
            execution_id=job_c.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )


def test_t17_cache_errors_fail_safely_and_never_log_listen_url(
    organization, caplog
) -> None:
    job, capability = _setup_running_attempt(
        organization, idempotency_key="t17-cache-failure-modes"
    )
    event = _build_event(
        capability,
        sequence=1,
        event_type=AlkV14EventType.CALL_MONITOR.value,
        payload={
            "scenario_key": "cancel-subscription__t1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": _SECRET_LISTEN_URL,
            "expires_at": None,
        },
    )

    # Cache write failure: ingestion fails open (event accepted + redacted), logs without URL.
    with (
        caplog.at_level(logging.WARNING),
        patch(
            "simulate.services.live_listen_cache.cache.set",
            side_effect=ConnectionError("redis unreachable"),
        ),
    ):
        res = ingest_event_batch(capability.attempt, [event])

    assert res == {"acked_through_sequence": 1, "rejected": []}
    row = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt, sequence=1
    )
    assert row.payload["redacted"] is True
    assert "listen_url" not in row.payload
    assert "live listen cache write failed" in caplog.text
    assert _SECRET_LISTEN_TOKEN not in caplog.text

    # Cache read failure: fails closed (returns None), logs without URL.
    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        patch(
            "simulate.services.live_listen_cache.cache.get",
            side_effect=ConnectionError("redis unreachable"),
        ),
    ):
        assert (
            get_listen_url(
                execution_id=job.test_execution_id,
                scenario_key="cancel-subscription__t1",
            )
            is None
        )
    assert "live listen cache read failed" in caplog.text
    assert _SECRET_LISTEN_TOKEN not in caplog.text


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        (
            AlkV14EventType.HEARTBEAT.value,
            {"active": ["s1"], "queued": 0, "future_metric": 42},
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            {
                **_valid_scenario_turn(
                    tool_calls=[
                        {
                            "id": "tc-1",
                            "name": "lookup",
                            "status": LiveToolCallStatus.OK.value,
                            "latency_ms": 12,
                            "args_preview": "{}",
                            "result_preview": "{}",
                            "future_tool_meta": {"v": 2},
                        }
                    ],
                    handoff={"from": "a", "to": "b", "future_reason": "escalate"},
                ),
                "future_turn_flag": True,
            },
        ),
        (
            AlkV14EventType.SCENARIO_GRADING.value,
            {"scenario_key": "s1", "future_grader_version": "2.0"},
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {
                "provider": "vapi",
                "status_code": 429,
                "retry_after_s": 10,
                "queued": 2,
                "future_region": "us-east",
            },
        ),
        (
            AlkV14EventType.PROVIDER_RESUMED.value,
            {"provider": "vapi", "future_elapsed_ms": 10500},
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://monitor.vapi.example/calls/123",
                "expires_at": None,
                "future_control_url": "wss://ignored.vapi.example/control",
            },
        ),
    ],
)
def test_v14_payload_validators_ignore_unknown_additive_fields_forward_compat(
    event_type: str, payload: dict[str, Any]
) -> None:
    assert _event_payload_error(event_type, "running", payload) is None


def test_call_monitor_redaction_strips_unknown_additive_fields_before_db(
    organization,
) -> None:
    _, capability = _setup_running_attempt(
        organization, idempotency_key="call-monitor-additive-redaction"
    )
    payload = {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "listen_url": _SECRET_LISTEN_URL,
        "expires_at": None,
        "future_control_url": "wss://secret-control.vapi.example/token=abc",
    }
    res = ingest_event_batch(
        capability.attempt,
        [
            _build_event(
                capability,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload=payload,
            )
        ],
    )
    assert res == {"acked_through_sequence": 1, "rejected": []}
    row = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt, sequence=1
    )
    assert row.payload == {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": None,
        "redacted": True,
    }


def test_platform_assigned_live_seq_is_contiguous_across_attempts_and_excludes_non_live_events(
    organization,
) -> None:
    job, cap_1 = _setup_running_attempt(
        organization, idempotency_key="contiguous-live-seq"
    )
    assert job.live_event_seq == 0

    hb_event = _build_event(
        cap_1,
        sequence=1,
        event_id="live_seq_evt_1",
        event_type=AlkV14EventType.HEARTBEAT.value,
        payload={"active": ["cancel-subscription__t1"], "queued": 1},
    )
    log_event = _build_event(
        cap_1,
        sequence=2,
        event_id="live_seq_evt_2",
        event_type="log",
        payload={"level": "info", "message": "excluded from live_seq"},
    )
    baseline_event = _build_event(
        cap_1,
        sequence=3,
        event_id="live_seq_evt_3",
        event_type="baseline_frozen",
        payload={"inputs_digest": "sha256:" + "a" * 64, "baseline_ref": "store-1"},
    )
    rejected_event = _build_event(
        cap_1,
        sequence=4,
        event_id="live_seq_evt_4",
        event_type="unknown_future_type",
        payload={"x": 1},
    )
    turn_event = _build_event(
        cap_1,
        sequence=5,
        event_id="live_seq_evt_5",
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        payload=_valid_scenario_turn("cancel-subscription__t1", turn=0),
    )
    res_1 = ingest_event_batch(
        cap_1.attempt,
        [hb_event, log_event, baseline_event, rejected_event, turn_event],
    )
    assert res_1["acked_through_sequence"] == 5
    assert [(r["sequence"], r["code"]) for r in res_1["rejected"]] == [
        (4, "event_type_unknown")
    ]
    job.refresh_from_db()
    assert job.live_event_seq == 2

    rows_1 = list(
        HostedHarnessEvent.no_workspace_objects.filter(attempt=cap_1.attempt).order_by(
            "sequence"
        )
    )
    assert [(row.sequence, row.event_type, row.live_seq) for row in rows_1] == [
        (1, AlkV14EventType.HEARTBEAT.value, 1),
        (2, "log", None),
        (3, "baseline_frozen", None),
        (4, "unknown_future_type", None),
        (5, AlkV14EventType.SCENARIO_TURN.value, 2),
    ]

    # Duplicate redelivery of hb_event must NOT advance live_event_seq or create gaps.
    dup = ingest_event_batch(cap_1.attempt, [hb_event])
    assert dup == {"acked_through_sequence": 5, "rejected": []}
    job.refresh_from_db()
    assert job.live_event_seq == 2

    # Register attempt 2 on the same run: guest sequence restarts at 1, live_seq continues at 3.
    cap_2 = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-live-view-2",
    )
    res_2 = ingest_event_batch(
        cap_2.attempt,
        [
            _build_event(
                cap_2,
                sequence=1,
                event_type=AlkV14EventType.SCENARIO_GRADING.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
            _build_event(
                cap_2,
                sequence=2,
                stage="completed",
                event_type="terminal",
                payload={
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
            ),
        ],
    )
    assert res_2 == {"acked_through_sequence": 2, "rejected": []}
    job.refresh_from_db()
    assert job.live_event_seq == 4

    all_live_seqs = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt__job=job, live_seq__isnull=False
        )
        .order_by("live_seq")
        .values_list("live_seq", flat=True)
    )
    assert all_live_seqs == [1, 2, 3, 4]


def test_t17_ttl_bounds_honor_call_start_time_and_exhausted_deadlines() -> None:
    now = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    assert (
        compute_listen_url_ttl_seconds(
            max_call_seconds=180,
            call_started_at=now - timedelta(seconds=30),
            deadline_at=now + timedelta(seconds=7200),
            now=now,
        )
        == 150
    )
    # Exhausted call length returns 0.
    assert (
        compute_listen_url_ttl_seconds(
            max_call_seconds=180,
            call_started_at=now - timedelta(seconds=180),
            deadline_at=now + timedelta(seconds=7200),
            now=now,
        )
        == 0
    )
    # Future-skewed call_started_at never inflates TTL past max_call_seconds.
    assert (
        compute_listen_url_ttl_seconds(
            max_call_seconds=180,
            call_started_at=now + timedelta(seconds=60),
            deadline_at=now + timedelta(seconds=7200),
            now=now,
        )
        == 180
    )
    # Already-expired job deadline returns 0 even if call length and provider expiry are future.
    assert (
        compute_listen_url_ttl_seconds(
            max_call_seconds=180,
            call_started_at=now,
            deadline_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(seconds=120),
            now=now,
        )
        == 0
    )
    assert compute_listen_url_ttl_seconds(max_call_seconds=0, now=now) == 0


def test_t17_short_call_in_long_multi_scenario_run_bounds_ttl_to_call_length(
    organization,
) -> None:
    # 1. Explicit voice_call_timeout_seconds=180 inside a 20-scenario 7200s run.
    scenario_keys = tuple(f"multi-call-{index}__t1" for index in range(20))
    job, capability = _setup_running_attempt(
        organization,
        idempotency_key="t17-short-call-long-run-voice-timeout",
        scenario_keys=scenario_keys,
        max_duration_seconds=7200,
        agent_config={"voice_call_timeout_seconds": 180},
    )
    assert job.deadline_at > timezone.now() + timedelta(seconds=3600)

    # Simulate call started 40s ago -> remaining call length is 140s.
    reg = HostedHarnessScenario.no_workspace_objects.select_related(
        "call_execution"
    ).get(job=job, scenario_key=scenario_keys[0])
    started_at = timezone.now() - timedelta(seconds=40)
    reg.call_execution.started_at = started_at
    reg.call_execution.save(update_fields=["started_at", "updated_at"])

    with patch(
        "simulate.services.live_listen_cache.cache.set", wraps=cache.set
    ) as mock_set:
        res = ingest_event_batch(
            capability.attempt,
            [
                _build_event(
                    capability,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload={
                        "scenario_key": scenario_keys[0],
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_LISTEN_URL,
                        "expires_at": None,
                    },
                )
            ],
        )
    assert res["rejected"] == []
    assert mock_set.call_count == 1
    assert 0 < mock_set.call_args.kwargs["timeout"] <= 140
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key=scenario_keys[0],
            now=started_at + timedelta(seconds=181),
        )
        is None
    )

    # 2. SimulatorAgent.max_call_duration_in_minutes=3 (180s) inside a 20-scenario 7200s run.
    job_sim, cap_sim = _setup_running_attempt(
        organization,
        idempotency_key="t17-short-call-long-run-sim-agent",
        scenario_keys=scenario_keys,
        max_duration_seconds=7200,
    )
    sim_agent = SimulatorAgent.objects.create(
        organization=organization,
        name="Short call simulator",
        max_call_duration_in_minutes=3,
    )
    job_sim.test_execution.simulator_agent = sim_agent
    job_sim.test_execution.save(update_fields=["simulator_agent", "updated_at"])
    reg_sim = HostedHarnessScenario.no_workspace_objects.select_related(
        "call_execution"
    ).get(job=job_sim, scenario_key=scenario_keys[0])
    reg_sim.call_execution.started_at = timezone.now() - timedelta(seconds=30)
    reg_sim.call_execution.save(update_fields=["started_at", "updated_at"])

    with patch(
        "simulate.services.live_listen_cache.cache.set", wraps=cache.set
    ) as mock_set_sim:
        ingest_event_batch(
            cap_sim.attempt,
            [
                _build_event(
                    cap_sim,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload={
                        "scenario_key": scenario_keys[0],
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_LISTEN_URL,
                        "expires_at": None,
                    },
                )
            ],
        )
    assert mock_set_sim.call_count == 1
    assert 0 < mock_set_sim.call_args.kwargs["timeout"] <= 150

    # 3. No explicit timeout or simulator agent on a 7200s run uses default per-call timeout (480s), never 3600s.
    job_def, cap_def = _setup_running_attempt(
        organization,
        idempotency_key="t17-default-call-length-long-run",
        scenario_keys=scenario_keys,
        max_duration_seconds=7200,
    )
    with patch(
        "simulate.services.live_listen_cache.cache.set", wraps=cache.set
    ) as mock_set_def:
        ingest_event_batch(
            cap_def.attempt,
            [
                _build_event(
                    cap_def,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload={
                        "scenario_key": scenario_keys[0],
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_LISTEN_URL,
                        "expires_at": None,
                    },
                )
            ],
        )
    assert mock_set_def.call_count == 1
    assert (
        0
        < mock_set_def.call_args.kwargs["timeout"]
        <= DEFAULT_LISTEN_CALL_LENGTH_SECONDS
    )


def test_t17_expired_deadline_or_exhausted_call_duration_never_caches_listen_url(
    organization,
) -> None:
    # A. Already-expired job deadline rejects caching even when provider expires_at is future.
    job_dead, cap_dead = _setup_running_attempt(
        organization,
        idempotency_key="t17-expired-job-deadline",
        max_duration_seconds=600,
        agent_config={"voice_call_timeout_seconds": 300},
    )
    job_dead.deadline_at = timezone.now() - timedelta(seconds=5)
    job_dead.save(update_fields=["deadline_at", "updated_at"])
    future_expiry = (timezone.now() + timedelta(seconds=240)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    with patch(
        "simulate.services.live_listen_cache.cache.set", wraps=cache.set
    ) as mock_set_dead:
        res_dead = ingest_event_batch(
            cap_dead.attempt,
            [
                _build_event(
                    cap_dead,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload={
                        "scenario_key": "cancel-subscription__t1",
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_LISTEN_URL,
                        "expires_at": future_expiry,
                    },
                )
            ],
        )
    assert res_dead == {"acked_through_sequence": 1, "rejected": []}
    assert mock_set_dead.call_count == 0
    assert (
        get_listen_url(
            execution_id=job_dead.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )

    # B. Already-exhausted per-call duration (started_at + timeout <= now) never caches.
    job_old, cap_old = _setup_running_attempt(
        organization,
        idempotency_key="t17-exhausted-call-duration",
        max_duration_seconds=7200,
        agent_config={"voice_call_timeout_seconds": 180},
    )
    reg_old = HostedHarnessScenario.no_workspace_objects.select_related(
        "call_execution"
    ).get(job=job_old, scenario_key="cancel-subscription__t1")
    reg_old.call_execution.started_at = timezone.now() - timedelta(seconds=200)
    reg_old.call_execution.save(update_fields=["started_at", "updated_at"])

    with patch(
        "simulate.services.live_listen_cache.cache.set", wraps=cache.set
    ) as mock_set_old:
        res_old = ingest_event_batch(
            cap_old.attempt,
            [
                _build_event(
                    cap_old,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload={
                        "scenario_key": "cancel-subscription__t1",
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_LISTEN_URL,
                        "expires_at": None,
                    },
                )
            ],
        )
    assert res_old == {"acked_through_sequence": 1, "rejected": []}
    assert mock_set_old.call_count == 0
    assert (
        get_listen_url(
            execution_id=job_old.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )


@pytest.mark.parametrize(
    "cleanup_trigger",
    ["scenario_grading", "receipt", "terminal", "cancel"],
)
def test_t17_delayed_monitor_publish_cannot_resurrect_cleared_url(
    organization, cleanup_trigger: str
) -> None:
    from simulate.services import hosted_harness_ingestion as ingestion_module

    job, capability = _setup_running_attempt(
        organization,
        idempotency_key=f"t17-delayed-publish-{cleanup_trigger}",
    )
    original_apply = ingestion_module._apply_pending_listen_ops
    captured_monitor_publish: list[dict[str, Any]] = []

    def defer_first_publish(**kwargs: Any) -> None:
        if not captured_monitor_publish:
            captured_monitor_publish.append(kwargs)
            return
        original_apply(**kwargs)

    # Step 1: Commit call_monitor in DB, pausing before cache publication enters listen_cache_lock.
    with patch.object(
        ingestion_module, "_apply_pending_listen_ops", side_effect=defer_first_publish
    ):
        res = ingest_event_batch(
            capability.attempt,
            [
                _build_event(
                    capability,
                    sequence=1,
                    event_type=AlkV14EventType.CALL_MONITOR.value,
                    payload={
                        "scenario_key": "cancel-subscription__t1",
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_LISTEN_URL,
                        "expires_at": None,
                    },
                )
            ],
        )
    assert res == {"acked_through_sequence": 1, "rejected": []}
    assert len(captured_monitor_publish) == 1

    # Step 2: Concurrent lifecycle cleanup commits and clears cache before delayed publish resumes.
    if cleanup_trigger == "scenario_grading":
        ingest_event_batch(
            capability.attempt,
            [
                _build_event(
                    capability,
                    sequence=2,
                    event_type=AlkV14EventType.SCENARIO_GRADING.value,
                    payload={"scenario_key": "cancel-subscription__t1"},
                )
            ],
        )
    elif cleanup_trigger == "terminal":
        ingest_event_batch(
            capability.attempt,
            [
                _build_event(
                    capability,
                    sequence=2,
                    stage="completed",
                    event_type="terminal",
                    payload={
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
            ],
        )
    elif cleanup_trigger == "receipt":
        registration = HostedHarnessScenario.no_workspace_objects.get(
            job=job, scenario_key="cancel-subscription__t1"
        )
        receipt_body: dict[str, Any] = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(job.id),
            "attempt_id": str(capability.attempt.id),
            "attempt_number": capability.attempt.attempt_number,
            "scenario_key": "cancel-subscription__t1",
            "scenario_id": str(registration.scenario_id),
            "scenario_attempt": 1,
            "world_index": 0,
            "status": "passed",
            "sub_goals": [],
            "evaluations": [],
            "call": {
                "started_at": "2026-12-04T10:12:00.000Z",
                "ended_at": "2026-12-04T10:12:30.000Z",
                "duration_ms": 30000,
                "turns": 4,
                "transcript_artifact": None,
                "recording_artifacts": [],
            },
            "failure": None,
        }
        receipt_body["digest"] = canonical_digest(receipt_body)
        ingest_result_receipt(capability.attempt, receipt_body, replay_usage=False)
    else:
        request_cancellation(job, "user_canceled")

    # Step 3: Delayed monitor publish resumes; revalidation inside listen_cache_lock refuses to restore URL.
    with patch(
        "simulate.services.live_listen_cache.cache.set", wraps=cache.set
    ) as mock_set:
        original_apply(**captured_monitor_publish[0])

    assert mock_set.call_count == 0
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )


@pytest.mark.django_db(transaction=True)
def test_t17_concurrent_threads_serialize_monitor_write_and_cancel_cleanup(
    organization,
) -> None:
    from simulate.services import harness_agent_versions as lock_module
    from simulate.services import live_listen_cache as listen_cache_module

    job, capability = _setup_running_attempt(
        organization, idempotency_key="t17-two-thread-lock-serialization"
    )
    monitor_wrote = threading.Event()
    cancel_requesting_lock = threading.Event()
    cancel_acquired_lock = threading.Event()
    release_monitor_lock = threading.Event()
    order: list[str] = []
    errors: list[BaseException] = []

    original_store = listen_cache_module.store_listen_url
    original_advisory_lock = lock_module.advisory_xact_lock

    def paused_store(**kwargs: Any) -> bool:
        stored = original_store(**kwargs)
        order.append("monitor_wrote")
        monitor_wrote.set()
        assert release_monitor_lock.wait(timeout=10)
        return stored

    def instrumented_lock(name: str) -> None:
        is_cancel_listen_lock = (
            threading.current_thread().name == "cancel-thread"
            and name.startswith("live-listen:")
        )
        if is_cancel_listen_lock:
            cancel_requesting_lock.set()
        original_advisory_lock(name)
        if is_cancel_listen_lock:
            order.append("cancel_acquired_lock")
            cancel_acquired_lock.set()

    def run_monitor() -> None:
        try:
            ingest_event_batch(
                capability.attempt,
                [
                    _build_event(
                        capability,
                        sequence=1,
                        event_type=AlkV14EventType.CALL_MONITOR.value,
                        payload={
                            "scenario_key": "cancel-subscription__t1",
                            "provider": CallMonitorProvider.VAPI.value,
                            "listen_url": _SECRET_LISTEN_URL,
                            "expires_at": None,
                        },
                    )
                ],
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connections.close_all()

    def run_cancel() -> None:
        try:
            assert monitor_wrote.wait(timeout=10)
            request_cancellation(job, "user_canceled")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connections.close_all()

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.store_listen_url",
            side_effect=paused_store,
        ),
        patch.object(lock_module, "advisory_xact_lock", side_effect=instrumented_lock),
    ):
        monitor_thread = threading.Thread(target=run_monitor, name="monitor-thread")
        cancel_thread = threading.Thread(target=run_cancel, name="cancel-thread")
        monitor_thread.start()
        cancel_thread.start()

        assert cancel_requesting_lock.wait(timeout=10)
        assert not cancel_acquired_lock.is_set()
        order.append("monitor_releasing")
        release_monitor_lock.set()

        monitor_thread.join(timeout=10)
        cancel_thread.join(timeout=10)

    assert not monitor_thread.is_alive()
    assert not cancel_thread.is_alive()
    assert errors == []
    assert order == ["monitor_wrote", "monitor_releasing", "cancel_acquired_lock"]
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )


def test_is_valid_listen_url_enforces_wss_and_vapi_host_suffix_in_production() -> None:
    from django.test import override_settings

    from simulate.services.hosted_harness_ingestion import _is_valid_listen_url

    with override_settings(
        DEBUG=False,
        TESTING=False,
        ALLOW_FAKE_HARNESS_GUEST=False,
        LIVE_VIEW_VAPI_LISTEN_HOST_SUFFIXES=(".vapi.ai",),
    ):
        assert (
            _is_valid_listen_url(
                "wss://phone-call-websocket.us-west-2.vapi.ai/listen?k=1"
            )
            is True
        )
        assert _is_valid_listen_url("wss://vapi.ai/listen") is True
        assert (
            _is_valid_listen_url("ws://phone-call-websocket.us-west-2.vapi.ai/listen")
            is False
        )
        assert _is_valid_listen_url("wss://evilvapi.ai/listen") is False
        assert _is_valid_listen_url("wss://attacker.example/listen") is False
        assert _is_valid_listen_url("ws://localhost:8080/listen") is False
        assert (
            _is_valid_listen_url("wss://user:pass@phone-call-websocket.vapi.ai/listen")
            is False
        )
        assert _is_valid_listen_url(r"wss://attacker.example\.vapi.ai/listen") is False
        assert _is_valid_listen_url(r"wss://attacker.example\@vapi.ai/listen") is False
        assert _is_valid_listen_url("wss://bad_host.vapi.ai/listen") is False

    # DEBUG=True alone without TESTING/ALLOW_FAKE_HARNESS_GUEST must NOT allow insecure ws://
    with override_settings(
        ENV_TYPE="local",
        DEBUG=True,
        TESTING=False,
        TEST=False,
        ALLOW_FAKE_HARNESS_GUEST=False,
        LIVE_VIEW_VAPI_LISTEN_HOST_SUFFIXES=(".vapi.ai", "localhost"),
    ):
        assert _is_valid_listen_url("ws://localhost:8080/listen") is False
        assert (
            _is_valid_listen_url("ws://phone-call-websocket.us-west-2.vapi.ai/listen")
            is False
        )
        assert _is_valid_listen_url("wss://localhost:8080/listen") is True

    # Production ENV_TYPE must reject fake-guest ws:// and synthetic suffixes even if ALLOW_FAKE_HARNESS_GUEST=True
    with override_settings(
        ENV_TYPE="production",
        DEBUG=True,
        TESTING=False,
        TEST=False,
        ALLOW_FAKE_HARNESS_GUEST=True,
        LIVE_VIEW_VAPI_LISTEN_HOST_SUFFIXES=(".vapi.ai",),
    ):
        assert _is_valid_listen_url("ws://localhost:8080/listen") is False
        assert _is_valid_listen_url("wss://monitor.vapi.example/listen") is False
        assert (
            _is_valid_listen_url("ws://phone-call-websocket.us-west-2.vapi.ai/listen")
            is False
        )

    # Local/test ENV_TYPE with ALLOW_FAKE_HARNESS_GUEST=True permits fake-guest ws:// and synthetic suffixes
    with override_settings(
        ENV_TYPE="local",
        DEBUG=False,
        TESTING=False,
        TEST=False,
        ALLOW_FAKE_HARNESS_GUEST=True,
        LIVE_VIEW_VAPI_LISTEN_HOST_SUFFIXES=(".vapi.ai",),
    ):
        assert _is_valid_listen_url("ws://localhost:8080/listen") is True
        assert _is_valid_listen_url("wss://monitor.vapi.example/listen") is True
        assert (
            _is_valid_listen_url("ws://phone-call-websocket.us-west-2.vapi.ai/listen")
            is True
        )
        assert _is_valid_listen_url("ws://attacker.example/listen") is False


def test_call_monitor_cached_on_retried_call_after_prior_scenario_grading(
    organization,
) -> None:
    from simulate.models import CallExecution
    from simulate.services.live_listen import resolve_trial_listen
    from simulate.services.live_listen_cache import get_listen_url

    job, capability = _setup_running_attempt(
        organization, idempotency_key="retry-after-grading-listen"
    )
    attempt = capability.attempt
    call = CallExecution.no_workspace_objects.filter(
        test_execution_id=job.test_execution_id,
    ).first()
    assert call is not None
    retry_listen_url = (
        "wss://monitor.vapi.example/calls/retry-call-001/listen?sig=retry123"
    )
    future_expiry = (timezone.now() + timedelta(minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )

    res = ingest_event_batch(
        attempt,
        [
            _build_event(
                capability,
                sequence=1,
                event_type="scenario_started",
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
            _build_event(
                capability,
                sequence=2,
                event_type=AlkV14EventType.SCENARIO_GRADING.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
            _build_event(
                capability,
                sequence=3,
                event_type="scenario_retried",
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
            _build_event(
                capability,
                sequence=4,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": retry_listen_url,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    assert res == {"acked_through_sequence": 4, "rejected": []}
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        == retry_listen_url
    )
    resolved = resolve_trial_listen(
        job,
        call,
        job.test_execution,
        trial_is_running=True,
        scenario_key="cancel-subscription__t1",
    )
    assert resolved["available"] is True
    assert resolved["url"] == retry_listen_url


def test_ingest_event_batch_invalidates_snapshot_only_when_projected_state_changes(
    organization,
) -> None:
    job, capability = _setup_running_attempt(
        organization, idempotency_key="snapshot-invalidate-selective"
    )
    attempt = capability.attempt
    hb_event = _build_event(
        capability,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        payload={"active": ["cancel-subscription__t1"], "queued": 0},
    )
    started_event = _build_event(
        capability,
        sequence=2,
        event_type="scenario_started",
        payload={"scenario_key": "cancel-subscription__t1"},
    )
    invalid_event = _build_event(
        capability,
        sequence=3,
        event_type="unknown_future_event",
        payload={"foo": "bar"},
    )

    with patch(
        "simulate.selectors.live_run.invalidate_live_run_snapshot"
    ) as mock_invalidate:
        res_hb = ingest_event_batch(attempt, [hb_event])
        assert res_hb["rejected"] == []
        mock_invalidate.assert_not_called()

        res_started = ingest_event_batch(attempt, [started_event])
        assert res_started["rejected"] == []
        mock_invalidate.assert_called_once_with(job.test_execution_id)

        mock_invalidate.reset_mock()

        res_dup = ingest_event_batch(attempt, [started_event])
        assert res_dup["rejected"] == []
        mock_invalidate.assert_not_called()

        res_rej = ingest_event_batch(attempt, [invalid_event])
        assert len(res_rej["rejected"]) == 1
        mock_invalidate.assert_not_called()

        turn_event = _build_event(
            capability,
            sequence=4,
            event_type=AlkV14EventType.SCENARIO_TURN.value,
            payload={
                "scenario_key": "cancel-subscription__t1",
                "turn": 1,
                "role": "caller",
                "participant": "Caller",
                "start_ms": 0,
                "end_ms": 500,
                "text": "Hello",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            },
        )
        res_turn = ingest_event_batch(attempt, [turn_event])
        assert res_turn["rejected"] == []
        mock_invalidate.assert_not_called()


def test_call_monitor_batch_uses_constant_queries_independent_of_batch_size(
    organization,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    scenario_keys = tuple(f"bulk-monitor-{index:02d}__t1" for index in range(1, 21))
    _job, capability = _setup_running_attempt(
        organization,
        idempotency_key="bulk-call-monitor-o1-queries",
        scenario_keys=scenario_keys,
    )
    attempt = capability.attempt
    future_expiry = (timezone.now() + timedelta(minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )

    small_batch = [
        _build_event(
            capability,
            sequence=1,
            event_type=AlkV14EventType.CALL_MONITOR.value,
            payload={
                "scenario_key": scenario_keys[0],
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": "wss://monitor.vapi.example/calls/small-1/listen?sig=s1",
                "expires_at": future_expiry,
            },
        )
    ]
    large_batch = [
        _build_event(
            capability,
            sequence=offset + 2,
            event_type=AlkV14EventType.CALL_MONITOR.value,
            payload={
                "scenario_key": scenario_key,
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": f"wss://monitor.vapi.example/calls/large-{offset}/listen?sig=l{offset}",
                "expires_at": future_expiry,
            },
        )
        for offset, scenario_key in enumerate(scenario_keys[1:])
    ]

    with CaptureQueriesContext(connection) as small_ctx:
        res_small = ingest_event_batch(attempt, small_batch)
    assert res_small == {"acked_through_sequence": 1, "rejected": []}

    with CaptureQueriesContext(connection) as large_ctx:
        res_large = ingest_event_batch(attempt, large_batch)
    assert res_large == {"acked_through_sequence": 20, "rejected": []}

    # Batch of 19 call_monitor events must stay O(1) vs a 1-event batch (no per-event N+1).
    assert len(large_ctx) <= len(small_ctx) + 2, (
        f"Expected O(1) SQL queries for 19 call_monitor events, "
        f"got {len(large_ctx)} vs {len(small_ctx)} for 1 event"
    )


def test_retried_call_monitor_gets_fresh_ttl_when_attempt_1_started_over_480s_ago(
    organization,
) -> None:
    from django.core.cache import cache

    from simulate.models import CallExecution
    from simulate.services.live_listen import resolve_trial_listen
    from simulate.services.live_listen_cache import (
        get_listen_monitor,
        listen_url_cache_key,
    )

    scenario_key = "cancel-subscription__t1"
    job, capability = _setup_running_attempt(
        organization,
        idempotency_key="retry-fresh-ttl-over-480s",
        scenario_keys=(scenario_key,),
    )
    attempt = capability.attempt
    now = timezone.now()
    old_start = now - timedelta(seconds=600)

    call = CallExecution.no_workspace_objects.filter(
        test_execution_id=job.test_execution_id,
    ).first()
    assert call is not None
    CallExecution.no_workspace_objects.filter(id=call.id).update(started_at=old_start)

    res_1 = ingest_event_batch(
        attempt,
        [
            _build_event(
                capability,
                sequence=1,
                event_type="scenario_started",
                payload={"scenario_key": scenario_key},
            ),
            _build_event(
                capability,
                sequence=2,
                event_type="call_connected",
                payload={
                    "scenario_key": scenario_key,
                    "provider_call_id": "vapi-attempt-1-call",
                },
            ),
        ],
    )
    assert res_1 == {"acked_through_sequence": 2, "rejected": []}
    HostedHarnessEvent.no_workspace_objects.filter(
        attempt=attempt, sequence__in=(1, 2)
    ).update(created_at=old_start)

    retry_url = "wss://monitor.vapi.example/calls/retry-fresh-ttl/listen?sig=fresh"
    future_expiry = (now + timedelta(minutes=8)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    res_2 = ingest_event_batch(
        attempt,
        [
            _build_event(
                capability,
                sequence=3,
                event_type="scenario_retried",
                payload={"scenario_key": scenario_key},
            ),
            _build_event(
                capability,
                sequence=4,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": retry_url,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    assert res_2 == {"acked_through_sequence": 4, "rejected": []}

    cached = get_listen_monitor(
        execution_id=job.test_execution_id,
        scenario_key=scenario_key,
    )
    assert cached is not None
    assert cached["listen_url"] == retry_url
    raw_cached = cache.get(listen_url_cache_key(job.test_execution_id, scenario_key))
    assert isinstance(raw_cached, dict)
    cache_expires_at = datetime.fromisoformat(
        raw_cached["cache_expires_at"].replace("Z", "+00:00")
    )
    remaining_seconds = (cache_expires_at - timezone.now()).total_seconds()
    assert remaining_seconds > 200, (
        f"Expected fresh TTL > 200s, got {remaining_seconds}"
    )

    resolved = resolve_trial_listen(
        job,
        call,
        job.test_execution,
        trial_is_running=True,
        scenario_key=scenario_key,
    )
    assert resolved["available"] is True
    assert resolved["url"] == retry_url


def test_ingest_event_batch_dark_launch_flag_off_skips_live_view_work_but_redacts_listen_url(
    organization,
) -> None:
    """When SIMULATE_LIVE_VIEW_ENABLED=False, skip job lock, live_seq, liveness, epoch bump, and publish."""
    from django.db import connection
    from django.test import override_settings
    from django.test.utils import CaptureQueriesContext

    from simulate.services.live_listen_cache import get_listen_url

    job, capability = _setup_running_attempt(
        organization, idempotency_key="p1-4-dark-launch-off"
    )
    attempt = capability.attempt
    secret_url = (
        "wss://monitor.vapi.example/calls/dark-launch/listen?sig=TOP_SECRET_999"
    )
    future_expiry = (timezone.now() + timedelta(minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    batch = [
        _build_event(
            capability,
            sequence=1,
            event_type="stage_changed",
            stage="running",
            payload={"from": "booting", "to": "running"},
        ),
        _build_event(
            capability,
            sequence=2,
            event_type="scenario_started",
            stage="running",
            payload={"scenario_key": "cancel-subscription__t1"},
        ),
        _build_event(
            capability,
            sequence=3,
            event_type=AlkV14EventType.CALL_MONITOR.value,
            stage="running",
            payload={
                "scenario_key": "cancel-subscription__t1",
                "provider": CallMonitorProvider.VAPI.value,
                "listen_url": secret_url,
                "expires_at": future_expiry,
            },
        ),
    ]

    with (
        override_settings(
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        ),
        patch(
            "simulate.selectors.live_run.invalidate_live_run_snapshot"
        ) as mock_invalidate,
        patch("simulate.selectors.live_run.update_live_run_liveness") as mock_liveness,
        patch(
            "simulate.services.hosted_harness_ingestion.publish_live_run_events"
        ) as mock_publish,
        CaptureQueriesContext(connection) as queries,
    ):
        result = ingest_event_batch(attempt, batch)

    assert result["rejected"] == []
    mock_invalidate.assert_not_called()
    mock_liveness.assert_not_called()
    mock_publish.assert_not_called()

    job_lock_queries = [
        q["sql"]
        for q in queries
        if "simulate_hostedharnessjob" in q["sql"].lower()
        and "for update" in q["sql"].lower()
    ]
    assert job_lock_queries == []

    job.refresh_from_db()
    assert job.live_event_seq == 0
    stored_events = list(
        HostedHarnessEvent.no_workspace_objects.filter(attempt=attempt).order_by(
            "sequence"
        )
    )
    assert len(stored_events) == 3
    assert all(ev.live_seq is None for ev in stored_events)
    monitor_row = stored_events[2]
    assert "listen_url" not in (monitor_row.payload or {})
    assert secret_url not in str(monitor_row.payload)
    assert (
        get_listen_url(
            execution_id=job.test_execution_id,
            scenario_key="cancel-subscription__t1",
        )
        is None
    )
