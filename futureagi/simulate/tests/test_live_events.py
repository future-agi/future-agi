"""Tests for LV-B3 live events catch-up endpoint and composite partial DB indexes."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.models.fields.json import KeyTextTransform
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _viewer_client
from conftest import WorkspaceAwareAPIClient
from simulate.constants.live_view import (
    AlkV14EventType,
    CallMonitorProvider,
    LiveToolCallStatus,
    LiveTurnRole,
    LiveViewEventType,
)
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessJob,
    RunTest,
    TestExecution,
)
from simulate.selectors.live_events import (
    InvalidLiveEventsCursorError,
    list_live_run_events,
    parse_live_events_cursor,
    scoped_live_events_execution,
)
from simulate.serializers.live_view import LiveRunEventsResponseSerializer
from simulate.services.hosted_harness import (
    begin_scenarios,
    canonical_digest,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import ingest_event_batch

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_live_view_flag(settings):
    settings.SIMULATE_LIVE_VIEW_ENABLED = True


_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SECRET_LISTEN_TOKEN = "SECRET_LIVE_EVENTS_CAPABILITY_TOKEN_a1b2c3d4"
_SECRET_LISTEN_URL = (
    f"wss://monitor.vapi.example/calls/call_777/listen?sig={_SECRET_LISTEN_TOKEN}"
)


def _events_url(test_execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{test_execution_id}/live/events/"


def _job_payload(*, scenario_count: int = 2) -> dict[str, Any]:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": scenario_count,
        "seed": 11,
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


def _setup_hosted_run(
    organization: Organization,
    *,
    workspace: Workspace | None,
    idempotency_key: str,
    scenario_keys: tuple[str, ...] = ("cancel-subscription__t1", "billing-refund__t1"),
    register_first_attempt: bool = True,
):
    job, _ = create_hosted_job(
        organization,
        _job_payload(scenario_count=len(scenario_keys)),
        idempotency_key=idempotency_key,
        workspace=workspace,
    )
    if not register_first_attempt:
        run_test = RunTest.no_workspace_objects.create(
            name="Unstarted live run",
            organization=organization,
            workspace=workspace,
        )
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            started_at=timezone.now(),
            total_scenarios=len(scenario_keys),
            total_calls=len(scenario_keys),
        )
        job.run_test = run_test
        job.test_execution = execution
        job.save(update_fields=["run_test", "test_execution", "updated_at"])
        return job, execution, None

    capability = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref=f"sandbox-{idempotency_key}",
    )
    provisioned = provision_scenarios(
        capability.attempt,
        {
            "operation": "provision",
            "name": "Live events test suite",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": key,
                    "name": f"Caller {index}",
                    "situation": "Needs assistance",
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
    execution = TestExecution.no_workspace_objects.get(id=job.test_execution_id)
    if execution.run_test.workspace_id != (workspace.id if workspace else None):
        RunTest.no_workspace_objects.filter(id=execution.run_test_id).update(
            workspace=workspace
        )
        execution.refresh_from_db()
    return job, execution, capability


def _build_event(
    capability: Any,
    *,
    sequence: int,
    event_type: str,
    payload: dict[str, Any],
    stage: str = "running",
    emitted_at: str = "2026-12-04T10:15:30.000Z",
    event_id: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id or f"evt_{capability.attempt.id.hex[:8]}_{sequence:05d}",
        "job_id": str(capability.attempt.job_id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": emitted_at,
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _turn_payload(
    scenario_key: str,
    *,
    turn: int,
    text: str = "Hello, how can I help?",
) -> dict[str, Any]:
    return {
        "scenario_key": scenario_key,
        "turn": turn,
        "role": LiveTurnRole.AGENT.value,
        "participant": "Support Agent",
        "start_ms": turn * 1000,
        "end_ms": turn * 1000 + 800,
        "text": text,
        "truncated": False,
        "interrupted": False,
        "tool_calls": [
            {
                "id": f"tc-{turn}",
                "name": "lookup_account",
                "status": LiveToolCallStatus.OK.value,
                "latency_ms": 95,
                "args_preview": '{"account":"a_1"}',
                "result_preview": '{"ok":true}',
            }
        ],
        "handoff": None,
    }


def _bulk_insert_log_events(
    attempt: HostedHarnessAttempt,
    *,
    count: int,
    start_sequence: int,
) -> None:
    base_time = datetime(2026, 12, 4, 10, 15, 0, tzinfo=UTC)
    rows = [
        HostedHarnessEvent(
            event_id=f"log_{attempt.id.hex[:8]}_{start_sequence + offset:06d}",
            attempt=attempt,
            sequence=start_sequence + offset,
            live_seq=None,
            stage="running",
            event_type="log",
            payload={"level": "debug", "message": f"noisy guest log #{offset}"},
            digest="sha256:" + "0" * 64,
            emitted_at=base_time + timedelta(milliseconds=offset),
            accepted=True,
        )
        for offset in range(count)
    ]
    HostedHarnessEvent.no_workspace_objects.bulk_create(rows)


def _assert_snake_case_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert _SNAKE_CASE_RE.match(key), f"Non-snake_case key: {key!r}"
            if key != "payload":
                _assert_snake_case_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            _assert_snake_case_keys(item)


def test_chatty_log_events_never_crowd_out_live_events(
    auth_client, organization, workspace
):
    """T6: 1,000+ chatty log events must never appear or crowd out live-view events."""
    _job, execution, capability = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-t6-logs",
    )
    assert capability is not None

    _bulk_insert_log_events(capability.attempt, count=600, start_sequence=1)

    batch_1 = [
        _build_event(
            capability,
            sequence=601,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": "cancel-subscription__t1"},
            emitted_at="2026-12-04T10:15:31.000Z",
        ),
        _build_event(
            capability,
            sequence=602,
            event_type="log",
            payload={"level": "info", "message": "interleaved log"},
            emitted_at="2026-12-04T10:15:31.100Z",
        ),
        _build_event(
            capability,
            sequence=603,
            event_type="baseline_frozen",
            payload={"inputs_digest": "sha256:" + "a" * 64, "baseline_ref": "store-1"},
            emitted_at="2026-12-04T10:15:31.200Z",
        ),
        _build_event(
            capability,
            sequence=604,
            event_type="unknown_future_event",
            payload={"future": True},
            emitted_at="2026-12-04T10:15:31.300Z",
        ),
        _build_event(
            capability,
            sequence=605,
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload=_turn_payload("cancel-subscription__t1", turn=0),
            emitted_at="2026-12-04T10:15:32.000Z",
        ),
    ]
    ingest_event_batch(capability.attempt, batch_1)

    _bulk_insert_log_events(capability.attempt, count=600, start_sequence=606)

    batch_2 = [
        _build_event(
            capability,
            sequence=1206,
            event_type=LiveViewEventType.HEARTBEAT.value,
            payload={"active": ["cancel-subscription__t1"], "queued": 1},
            emitted_at="2026-12-04T10:15:35.000Z",
        ),
        _build_event(
            capability,
            sequence=1207,
            event_type=LiveViewEventType.SCENARIO_GRADING.value,
            payload={"scenario_key": "cancel-subscription__t1"},
            emitted_at="2026-12-04T10:15:40.000Z",
        ),
    ]
    ingest_event_batch(capability.attempt, batch_2)

    assert (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=capability.attempt, event_type="log"
        ).count()
        == 1201
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        response = auth_client.get(_events_url(execution.id))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    serializer = LiveRunEventsResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    _assert_snake_case_keys(body)

    assert body["has_more"] is False
    assert body["cursor"] == "4"
    assert [
        (item["seq"], item["type"], item["scenario_key"]) for item in body["events"]
    ] == [
        (1, LiveViewEventType.SCENARIO_STARTED.value, "cancel-subscription__t1"),
        (2, LiveViewEventType.SCENARIO_TURN.value, "cancel-subscription__t1"),
        (3, LiveViewEventType.HEARTBEAT.value, None),
        (4, LiveViewEventType.SCENARIO_GRADING.value, "cancel-subscription__t1"),
    ]


def test_cursor_pagination_and_has_more_boundaries(
    auth_client, organization, workspace
):
    _job, execution, capability = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-pagination",
    )
    assert capability is not None

    events = [
        _build_event(
            capability,
            sequence=index,
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload=_turn_payload("cancel-subscription__t1", turn=index - 1),
            emitted_at=f"2026-12-04T10:15:3{index}.000Z",
        )
        for index in range(1, 6)
    ]
    ingest_event_batch(capability.attempt, events)

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        page_1 = auth_client.get(_events_url(execution.id), {"limit": 2})
        assert page_1.status_code == status.HTTP_200_OK
        body_1 = page_1.json()
        assert [item["seq"] for item in body_1["events"]] == [1, 2]
        assert body_1["cursor"] == "2"
        assert body_1["has_more"] is True

        page_2 = auth_client.get(
            _events_url(execution.id), {"after": body_1["cursor"], "limit": 2}
        )
        assert page_2.status_code == status.HTTP_200_OK
        body_2 = page_2.json()
        assert [item["seq"] for item in body_2["events"]] == [3, 4]
        assert body_2["cursor"] == "4"
        assert body_2["has_more"] is True

        page_3 = auth_client.get(
            _events_url(execution.id), {"after": body_2["cursor"], "limit": 2}
        )
        assert page_3.status_code == status.HTTP_200_OK
        body_3 = page_3.json()
        assert [item["seq"] for item in body_3["events"]] == [5]
        assert body_3["cursor"] == "5"
        assert body_3["has_more"] is False

        # Already caught up: empty page preserves the caller cursor.
        page_4 = auth_client.get(
            _events_url(execution.id), {"after": body_3["cursor"], "limit": 2}
        )
        assert page_4.status_code == status.HTTP_200_OK
        assert page_4.json() == {"events": [], "cursor": "5", "has_more": False}

        # Exact limit boundary (2 remaining events with limit=2 => has_more=False).
        exact = auth_client.get(_events_url(execution.id), {"after": "3", "limit": 2})
        assert exact.status_code == status.HTTP_200_OK
        exact_body = exact.json()
        assert [item["seq"] for item in exact_body["events"]] == [4, 5]
        assert exact_body["cursor"] == "5"
        assert exact_body["has_more"] is False

        # Blank after and "0" both start from seq 1.
        blank_after = auth_client.get(
            _events_url(execution.id), {"after": "", "limit": 1}
        )
        zero_after = auth_client.get(
            _events_url(execution.id), {"after": "0", "limit": 1}
        )
        assert [item["seq"] for item in blank_after.json()["events"]] == [1]
        assert [item["seq"] for item in zero_after.json()["events"]] == [1]

        # Cursor ahead of the current stream returns empty and echoes the cursor.
        ahead = auth_client.get(_events_url(execution.id), {"after": "999"})
        assert ahead.status_code == status.HTTP_200_OK
        assert ahead.json() == {"events": [], "cursor": "999", "has_more": False}


def test_empty_hosted_run_and_non_hosted_execution(
    auth_client, organization, workspace
):
    _job_with_attempt, exec_empty, _cap = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-empty-attempt",
    )
    _job_no_attempt, exec_no_attempt, _ = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-no-attempt",
        register_first_attempt=False,
    )
    legacy_run_test = RunTest.no_workspace_objects.create(
        name="Legacy non-hosted run",
        organization=organization,
        workspace=workspace,
    )
    legacy_execution = TestExecution.no_workspace_objects.create(
        run_test=legacy_run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        started_at=timezone.now(),
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        for target in (exec_empty, exec_no_attempt, legacy_execution):
            resp = auth_client.get(_events_url(target.id))
            assert resp.status_code == status.HTTP_200_OK
            assert resp.json() == {"events": [], "cursor": "", "has_more": False}

            resp_after = auth_client.get(_events_url(target.id), {"after": "12"})
            assert resp_after.status_code == status.HTTP_200_OK
            assert resp_after.json() == {
                "events": [],
                "cursor": "12",
                "has_more": False,
            }


def test_scenario_key_filter_and_pagination(auth_client, organization, workspace):
    _job, execution, capability = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-scenario-key",
    )
    assert capability is not None

    ingest_event_batch(
        capability.attempt,
        [
            _build_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
            _build_event(
                capability,
                sequence=2,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": "billing-refund__t1"},
            ),
            _build_event(
                capability,
                sequence=3,
                event_type=LiveViewEventType.HEARTBEAT.value,
                payload={"active": ["cancel-subscription__t1"], "queued": 0},
            ),
            _build_event(
                capability,
                sequence=4,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                payload=_turn_payload("cancel-subscription__t1", turn=0),
            ),
            _build_event(
                capability,
                sequence=5,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                payload=_turn_payload("billing-refund__t1", turn=0),
            ),
            _build_event(
                capability,
                sequence=6,
                event_type=LiveViewEventType.SCENARIO_GRADING.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
        ],
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        page_1 = auth_client.get(
            _events_url(execution.id),
            {"scenario_key": "cancel-subscription__t1", "limit": 2},
        )
        assert page_1.status_code == status.HTTP_200_OK
        body_1 = page_1.json()
        assert [
            (item["seq"], item["type"], item["scenario_key"])
            for item in body_1["events"]
        ] == [
            (1, LiveViewEventType.SCENARIO_STARTED.value, "cancel-subscription__t1"),
            (4, LiveViewEventType.SCENARIO_TURN.value, "cancel-subscription__t1"),
        ]
        assert body_1["cursor"] == "4"
        assert body_1["has_more"] is True

        page_2 = auth_client.get(
            _events_url(execution.id),
            {
                "scenario_key": "cancel-subscription__t1",
                "after": body_1["cursor"],
                "limit": 2,
            },
        )
        assert page_2.status_code == status.HTTP_200_OK
        body_2 = page_2.json()
        assert [
            (item["seq"], item["type"], item["scenario_key"])
            for item in body_2["events"]
        ] == [
            (6, LiveViewEventType.SCENARIO_GRADING.value, "cancel-subscription__t1"),
        ]
        assert body_2["cursor"] == "6"
        assert body_2["has_more"] is False

        unknown = auth_client.get(
            _events_url(execution.id),
            {"scenario_key": "unknown-scenario__t1"},
        )
        assert unknown.status_code == status.HTTP_200_OK
        assert unknown.json() == {"events": [], "cursor": "", "has_more": False}


def test_multi_attempt_contiguous_live_seq_pagination(
    auth_client, organization, workspace
):
    job, execution, cap_1 = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-multi-attempt",
    )
    assert cap_1 is not None

    ingest_event_batch(
        cap_1.attempt,
        [
            _build_event(
                cap_1,
                sequence=1,
                event_type=LiveViewEventType.HEARTBEAT.value,
                payload={"active": ["cancel-subscription__t1"], "queued": 1},
            ),
            _build_event(
                cap_1,
                sequence=2,
                event_type="log",
                payload={"level": "info", "message": "excluded"},
            ),
            _build_event(
                cap_1,
                sequence=3,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
        ],
    )

    cap_2 = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-lv-b3-attempt-2",
    )
    ingest_event_batch(
        cap_2.attempt,
        [
            _build_event(
                cap_2,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                payload=_turn_payload("cancel-subscription__t1", turn=0),
            ),
            _build_event(
                cap_2,
                sequence=2,
                event_type=LiveViewEventType.SCENARIO_GRADING.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
            _build_event(
                cap_2,
                sequence=3,
                stage="completed",
                event_type=LiveViewEventType.TERMINAL.value,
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

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        page_1 = auth_client.get(_events_url(execution.id), {"limit": 3})
        assert page_1.status_code == status.HTTP_200_OK
        body_1 = page_1.json()
        assert [(item["seq"], item["type"]) for item in body_1["events"]] == [
            (1, LiveViewEventType.HEARTBEAT.value),
            (2, LiveViewEventType.SCENARIO_STARTED.value),
            (3, LiveViewEventType.SCENARIO_TURN.value),
        ]
        assert body_1["cursor"] == "3"
        assert body_1["has_more"] is True

        page_2 = auth_client.get(
            _events_url(execution.id), {"after": body_1["cursor"], "limit": 3}
        )
        assert page_2.status_code == status.HTTP_200_OK
        body_2 = page_2.json()
        assert [(item["seq"], item["type"]) for item in body_2["events"]] == [
            (4, LiveViewEventType.SCENARIO_GRADING.value),
            (5, LiveViewEventType.TERMINAL.value),
        ]
        assert body_2["cursor"] == "5"
        assert body_2["has_more"] is False


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "-1",
        "+1",
        "abc",
        "1.5",
        "01",
        "00",
        "   ",
        " 5 ",
        "١",
        str(2**63),
        str(10**40),
    ],
)
def test_invalid_cursor_returns_400(
    auth_client, organization, workspace, bad_cursor: str
):
    _job, execution, _cap = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key=f"lv-b3-bad-cursor-{uuid.uuid4().hex[:8]}",
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        response = auth_client.get(_events_url(execution.id), {"after": bad_cursor})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "invalid_cursor"


def test_query_parameter_and_selector_validation(auth_client, organization, workspace):
    _job, execution, _cap = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-query-validation",
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        for bad_params in (
            {"limit": 0},
            {"limit": -5},
            {"limit": 501},
            {"limit": "not-an-int"},
            {"scenario_key": ""},
            {"scenario_key": "   "},
            {"unknown_param": "1"},
        ):
            resp = auth_client.get(_events_url(execution.id), bad_params)
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, bad_params

        max_limit_resp = auth_client.get(_events_url(execution.id), {"limit": 500})
        assert max_limit_resp.status_code == status.HTTP_200_OK

    with pytest.raises(InvalidLiveEventsCursorError):
        parse_live_events_cursor("-3")
    with pytest.raises(ValueError, match="limit"):
        list_live_run_events(execution, limit=0)
    with pytest.raises(ValueError, match="limit"):
        list_live_run_events(execution, limit=501)
    with pytest.raises(ValueError, match="limit"):
        list_live_run_events(execution, limit=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="scenario_key"):
        list_live_run_events(execution, scenario_key="")


def test_listen_url_never_leaks_and_defense_in_depth_filters(
    auth_client, organization, workspace
):
    """T17: call_monitor listen_url is redacted at ingest AND scrubbed on read."""
    _job, execution, capability = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-t17-listen",
    )
    assert capability is not None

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
                    "expires_at": "2026-12-04T10:30:00.000Z",
                },
            ),
        ],
    )

    # Simulate bypassed/corrupt DB rows to verify defense-in-depth at the read boundary.
    now = timezone.now()
    HostedHarnessEvent.no_workspace_objects.create(
        event_id="corrupt_monitor_row",
        attempt=capability.attempt,
        sequence=2,
        live_seq=2,
        stage="running",
        event_type=LiveViewEventType.CALL_MONITOR.value,
        payload={
            "scenario_key": "billing-refund__t1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": _SECRET_LISTEN_URL,
            "expires_at": None,
            "extra_secret": "drop-me",
        },
        digest="sha256:" + "1" * 64,
        emitted_at=now,
        accepted=True,
    )
    HostedHarnessEvent.no_workspace_objects.create(
        event_id="corrupt_nested_turn_row",
        attempt=capability.attempt,
        sequence=3,
        live_seq=3,
        stage="running",
        event_type=LiveViewEventType.SCENARIO_TURN.value,
        payload={
            **_turn_payload("billing-refund__t1", turn=0),
            "listen_url": _SECRET_LISTEN_URL,
            "nested": {"listenUrl": _SECRET_LISTEN_URL, "safe": "ok"},
        },
        digest="sha256:" + "2" * 64,
        emitted_at=now,
        accepted=True,
    )
    HostedHarnessEvent.no_workspace_objects.create(
        event_id="corrupt_rejected_row",
        attempt=capability.attempt,
        sequence=4,
        live_seq=4,
        stage="running",
        event_type=LiveViewEventType.HEARTBEAT.value,
        payload={"active": [], "queued": 0},
        digest="sha256:" + "3" * 64,
        emitted_at=now,
        accepted=False,
        rejection_code="event_payload_invalid",
    )
    HostedHarnessEvent.no_workspace_objects.create(
        event_id="corrupt_log_with_live_seq",
        attempt=capability.attempt,
        sequence=5,
        live_seq=5,
        stage="running",
        event_type="log",
        payload={"message": "must never appear"},
        digest="sha256:" + "4" * 64,
        emitted_at=now,
        accepted=True,
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        response = auth_client.get(_events_url(execution.id))

    assert response.status_code == status.HTTP_200_OK
    raw_json = response.content.decode("utf-8")
    assert _SECRET_LISTEN_TOKEN not in raw_json
    assert "listen_url" not in raw_json
    assert "listenUrl" not in raw_json
    assert "extra_secret" not in raw_json

    body = response.json()
    assert [item["seq"] for item in body["events"]] == [1, 2, 3]
    assert body["events"][0]["payload"] == {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": "2026-12-04T10:30:00.000Z",
        "redacted": True,
    }
    assert body["events"][1]["payload"] == {
        "scenario_key": "billing-refund__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": None,
        "redacted": True,
    }
    assert body["events"][2]["payload"]["nested"] == {"safe": "ok"}


def test_auth_flag_rbac_and_tenant_workspace_isolation(
    auth_client, user, organization, workspace
):
    job, execution, capability = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-isolation-main",
    )
    assert capability is not None
    ingest_event_batch(
        capability.attempt,
        [
            _build_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.HEARTBEAT.value,
                payload={"active": ["cancel-subscription__t1"], "queued": 1},
            )
        ],
    )

    # 1. Unauthenticated -> 401.
    anon_client = APIClient()
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert anon_client.get(_events_url(execution.id)).status_code == (
            status.HTTP_401_UNAUTHORIZED
        )

    # 2. Feature flag off -> 404 live_view_disabled.
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        disabled = auth_client.get(_events_url(execution.id))
        assert disabled.status_code == status.HTTP_404_NOT_FOUND
        assert disabled.json()["code"] == "live_view_disabled"

    # 3. Org allowlist rollout -> 200 for allowlisted org.
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
    ):
        allowlisted = auth_client.get(_events_url(execution.id))
        assert allowlisted.status_code == status.HTTP_200_OK
        assert len(allowlisted.json()["events"]) == 1

    # 4. Viewer role -> allowed to read (200).
    viewer = _viewer_client(organization, workspace)
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        viewer_resp = viewer.get(_events_url(execution.id))
        assert viewer_resp.status_code == status.HTTP_200_OK
        assert [item["seq"] for item in viewer_resp.json()["events"]] == [1]

    # 5. Cross-organization -> 404 not_found.
    other_org = Organization.objects.create(name="Other Org LV-B3")
    other_user = User.objects.create_user(
        email=f"other-org-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        organization=other_org,
    )
    other_ws = Workspace.no_workspace_objects.create(
        name="Other Default WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    other_org_client = WorkspaceAwareAPIClient()
    other_org_client.force_authenticate(user=other_user)
    other_org_client.set_workspace(other_ws)
    try:
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            cross_org = other_org_client.get(_events_url(execution.id))
            assert cross_org.status_code == status.HTTP_404_NOT_FOUND
            assert cross_org.json()["code"] == "not_found"
    finally:
        other_org_client.stop_workspace_injection()

    # 6. Cross-workspace isolation (both directions).
    second_ws = Workspace.no_workspace_objects.create(
        name="Secondary WS LV-B3",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user, workspace=second_ws, is_active=True
    )
    _job_ws2, execution_ws2, _cap_ws2 = _setup_hosted_run(
        organization,
        workspace=second_ws,
        idempotency_key="lv-b3-isolation-ws2",
    )

    ws2_client = WorkspaceAwareAPIClient()
    ws2_client.force_authenticate(user=user)
    ws2_client.set_workspace(second_ws)
    try:
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            # Non-default workspace B cannot read default workspace A's run.
            b_reads_a = ws2_client.get(_events_url(execution.id))
            assert b_reads_a.status_code == status.HTTP_404_NOT_FOUND
            assert b_reads_a.json()["code"] == "not_found"

            # Default workspace A cannot read non-default workspace B's run.
            a_reads_b = auth_client.get(_events_url(execution_ws2.id))
            assert a_reads_b.status_code == status.HTTP_404_NOT_FOUND
            assert a_reads_b.json()["code"] == "not_found"

            # Workspace B CAN read its own run.
            b_reads_b = ws2_client.get(_events_url(execution_ws2.id))
            assert b_reads_b.status_code == status.HTTP_200_OK
    finally:
        ws2_client.stop_workspace_injection()

    # 7. Authenticated caller with NO workspace (request.workspace is None, no header)
    # MUST NOT access workspace-owned runs (fail closed).
    no_ws_user = User.objects.create_user(
        email=f"no-ws-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        organization=organization,
    )
    no_ws_client = APIClient()
    no_ws_client.force_authenticate(user=no_ws_user)
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        no_ws_resp = no_ws_client.get(_events_url(execution.id))
        assert no_ws_resp.status_code == status.HTTP_404_NOT_FOUND
        assert no_ws_resp.json()["code"] == "not_found"

        no_ws_resp_b = no_ws_client.get(_events_url(execution_ws2.id))
        assert no_ws_resp_b.status_code == status.HTTP_404_NOT_FOUND
        assert no_ws_resp_b.json()["code"] == "not_found"

        # Unauthorized X-Workspace-Id header -> 403.
        forged_ws = no_ws_client.get(
            _events_url(execution_ws2.id),
            HTTP_X_WORKSPACE_ID=str(second_ws.id),
        )
        assert forged_ws.status_code == status.HTTP_403_FORBIDDEN

        # Malformed X-Workspace-Id header -> 403 (never 500).
        bad_ws_header = no_ws_client.get(
            _events_url(execution_ws2.id),
            HTTP_X_WORKSPACE_ID="not-a-uuid",
        )
        assert bad_ws_header.status_code == status.HTTP_403_FORBIDDEN

    # 8. Authorized X-Workspace-Id header fallback (no request.workspace set) -> 200.
    header_ws_client = APIClient()
    header_ws_client.force_authenticate(user=user)
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        header_ok = header_ws_client.get(
            _events_url(execution_ws2.id),
            HTTP_X_WORKSPACE_ID=str(second_ws.id),
        )
        assert header_ok.status_code == status.HTTP_200_OK

    # 9. Held-back verification run (verify_of set) -> 404 not_found.
    verify_job, verify_exec, _ = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-verify-run",
    )
    HostedHarnessJob.no_workspace_objects.filter(id=verify_job.id).update(verify_of=job)
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        verify_resp = auth_client.get(_events_url(verify_exec.id))
        assert verify_resp.status_code == status.HTTP_404_NOT_FOUND
        assert verify_resp.json()["code"] == "not_found"

        # Unknown execution ID -> 404 not_found.
        missing_resp = auth_client.get(_events_url(uuid.uuid4()))
        assert missing_resp.status_code == status.HTTP_404_NOT_FOUND
        assert missing_resp.json()["code"] == "not_found"

        # Soft-deleted RunTest -> 404 not_found.
        RunTest.no_workspace_objects.filter(id=execution.run_test_id).update(
            deleted=True
        )
        deleted_resp = auth_client.get(_events_url(execution.id))
        assert deleted_resp.status_code == status.HTTP_404_NOT_FOUND
        assert deleted_resp.json()["code"] == "not_found"


def test_constant_query_count_read_only_and_postgres_indexes(
    auth_client, organization, workspace
):
    job, execution, capability = _setup_hosted_run(
        organization,
        workspace=workspace,
        idempotency_key="lv-b3-perf-and-indexes",
    )
    assert capability is not None

    # Seed 1 live event and measure query count.
    ingest_event_batch(
        capability.attempt,
        [
            _build_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            )
        ],
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        with CaptureQueriesContext(connection) as small_queries:
            small_resp = auth_client.get(_events_url(execution.id))
        assert small_resp.status_code == status.HTTP_200_OK

    # Add 1,000 log events + 40 live events and verify query count stays identical (O(1))
    # and strictly read-only.
    _bulk_insert_log_events(capability.attempt, count=1000, start_sequence=2)
    ingest_event_batch(
        capability.attempt,
        [
            _build_event(
                capability,
                sequence=1002 + offset,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                payload=_turn_payload("cancel-subscription__t1", turn=offset),
            )
            for offset in range(40)
        ],
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        with CaptureQueriesContext(connection) as large_queries:
            large_resp = auth_client.get(_events_url(execution.id), {"limit": 200})
        assert large_resp.status_code == status.HTTP_200_OK
        assert len(large_resp.json()["events"]) == 41

        with CaptureQueriesContext(connection) as filtered_queries:
            filtered_resp = auth_client.get(
                _events_url(execution.id),
                {"scenario_key": "cancel-subscription__t1", "limit": 200},
            )
        assert filtered_resp.status_code == status.HTTP_200_OK
        assert len(filtered_resp.json()["events"]) == 41

    assert len(small_queries) == len(large_queries) == len(filtered_queries)
    assert len(large_queries) <= 4
    scoped = scoped_live_events_execution(
        test_execution_id=execution.id,
        organization=organization,
        workspace=workspace,
    )
    assert scoped is not None
    with CaptureQueriesContext(connection) as selector_queries:
        list_live_run_events(scoped, limit=200)
    assert len(selector_queries) == 2

    for query_entry in (*small_queries, *large_queries, *filtered_queries):
        sql_upper = query_entry["sql"].lstrip().upper()
        assert not sql_upper.startswith(("INSERT", "UPDATE", "DELETE")), (
            f"Read endpoint performed write SQL: {query_entry['sql']}"
        )

    # Verify both partial composite indexes exist in PostgreSQL and match our ORM queries.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT indexname
            FROM pg_indexes
            WHERE tablename = %s
            """,
            [HostedHarnessEvent._meta.db_table],
        )
        index_names = {row[0] for row in cursor.fetchall()}

    assert "idx_hevent_attempt_live_seq" in index_names
    assert "idx_hevent_attempt_scen_lseq" in index_names

    attempt_id = capability.attempt.id
    live_types = frozenset(LiveViewEventType.values)
    run_qs = (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt_id=attempt_id,
            live_seq__isnull=False,
            live_seq__gt=0,
            accepted=True,
            event_type__in=live_types,
        )
        .order_by("live_seq")
        .values("live_seq", "event_type", "emitted_at", "payload")[:201]
    )
    scenario_qs = (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt_id=attempt_id,
            live_seq__isnull=False,
            live_seq__gt=0,
            accepted=True,
            event_type__in=live_types,
        )
        .annotate(_payload_scenario_key=KeyTextTransform("scenario_key", "payload"))
        .filter(_payload_scenario_key="cancel-subscription__t1")
        .order_by("live_seq")
        .values("live_seq", "event_type", "emitted_at", "payload")[:201]
    )

    with connection.cursor() as cursor:
        # Refresh stats and disable seq/bitmap scans so Postgres evaluates the
        # direct ordered index scan cost on our tiny 1k-row fixture table.
        cursor.execute("ANALYZE simulate_hosted_harness_event")
        cursor.execute("SET LOCAL enable_seqscan = off")
        cursor.execute("SET LOCAL enable_bitmapscan = off")
        run_plan = run_qs.explain()
        scenario_plan = scenario_qs.explain()

    assert "idx_hevent_attempt_live_seq" in run_plan, run_plan
    assert "idx_hevent_attempt_scen_lseq" in scenario_plan, scenario_plan
    assert json.loads(large_resp.content)["cursor"] == "41"
    assert job.attempts.count() == 1
