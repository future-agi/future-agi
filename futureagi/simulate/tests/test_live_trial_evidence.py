"""Tests for per-trial live evidence selector and GET .../live/trials/{call_execution_id}/."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization, User, Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.evals_metric import EvalTemplate
from simulate.constants.live_view import (
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenUnavailableReason,
    LiveToolCallStatus,
    LiveTrialEvalKind,
    LiveTrialState,
    LiveTrialSubGoalResult,
    LiveTurnRole,
    LiveViewEventType,
)
from simulate.models import (
    ChatMessageModel,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    SimulateEvalConfig,
)
from simulate.models import (
    TestExecution as TestExecutionModel,
)
from simulate.selectors.live_run import get_live_run_snapshot
from simulate.selectors.live_trial_evidence import (
    get_live_trial_evidence,
    scoped_live_trial_call,
)
from simulate.serializers.live_view import LiveTrialEvidenceResponseSerializer
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness import (
    RERUN_EXECUTION_KEYS,
    HostedHarnessError,
    register_attempt,
    rerun_calls_in_run,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_artifact,
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.services.scoring_status import EVAL_STATUSES
from simulate.testing.fake_guest import FakeGuestReplayer, load_script
from simulate.tests.test_fake_guest import (
    BASE_URL,
    _create_run_for_script,
    _forbid_sleep,
    _RecordingDjangoTransport,
)
from simulate.tests.test_live_run_snapshot import (
    _make_signed_event,
    _make_signed_receipt,
)


@pytest.fixture(autouse=True)
def _clear_caches():
    cache.clear()
    yield
    cache.clear()


def _trial_evidence_url(
    test_execution_id: uuid.UUID | str,
    call_execution_id: uuid.UUID | str,
) -> str:
    return (
        f"/simulate/v3/test-executions/{test_execution_id}"
        f"/live/trials/{call_execution_id}/"
    )


def _assert_valid_evidence(payload: dict[str, Any]) -> None:
    serializer = LiveTrialEvidenceResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors


def _make_turn_payload(
    *,
    scenario_key: str,
    turn: int,
    role: str = LiveTurnRole.CALLER.value,
    participant: str = "Caller",
    start_ms: int = 0,
    end_ms: int | None = 1200,
    text: str = "Hello",
    truncated: bool = False,
    interrupted: bool = False,
    tool_calls: list[dict[str, Any]] | None = None,
    handoff: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "scenario_key": scenario_key,
        "turn": turn,
        "role": role,
        "participant": participant,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "text": text,
        "truncated": truncated,
        "interrupted": interrupted,
        "tool_calls": tool_calls if tool_calls is not None else [],
        "handoff": handoff,
    }


def _create_vapi_running_job(
    organization: Organization,
    workspace: Workspace,
    *,
    key_prefix: str,
) -> tuple[HostedHarnessJob, HostedHarnessAttempt, list[HostedHarnessExecution]]:
    script = load_script("legacy_guest_no_turns")
    job = _create_run_for_script(organization, workspace, script, key_prefix=key_prefix)
    job.payload = {
        **(job.payload or {}),
        "agent": {"connector": LiveAgentConnector.VAPI.value},
    }
    job.artifact_level = "traces-and-recordings"
    job.state = HostedHarnessJob.State.RUNNING
    job.current_stage = "running"
    job.save(
        update_fields=[
            "payload",
            "artifact_level",
            "state",
            "current_stage",
            "updated_at",
        ]
    )
    attempt = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=job)
        .select_related("call_execution", "source_scenario")
        .order_by("execution_key")
    )
    return job, attempt, executions


def _upload_hosted_artifact(
    storage: Any,
    *,
    attempt: HostedHarnessAttempt,
    scenario_key: str,
    kind: str,
    payload: bytes,
    content_type: str = "application/json",
) -> str:
    del storage  # fixture patches storage client used by ingest_artifact
    digest = hashlib.sha256(payload).hexdigest()
    ingest_artifact(
        attempt,
        digest=digest,
        kind=kind,
        size=len(payload),
        content_type=content_type,
        scenario_key=scenario_key,
        stream=io.BytesIO(payload),
    )
    return digest


def _store_recovered_artifact(
    storage: Any,
    *,
    job: HostedHarnessJob,
    scenario_key: str,
    kind: str,
    payload: bytes,
    content_type: str = "application/json",
) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    key = f"hosted/{job.id}/{scenario_key}/recovered-{kind}-{digest[:12]}"
    storage.objects[key] = payload
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=digest,
        kind=kind,
        size=len(payload),
        content_type=content_type,
        object_key=key,
        scenario_key=scenario_key,
    )
    return digest


@pytest.mark.django_db
class TestLiveTrialEvidencePreReceipt:
    def test_live_turns_deduplicate_by_latest_live_seq_and_isolate_by_scenario_key(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="live-dedup"
        )
        target = executions[0]
        other = executions[1]
        base_time = timezone.now()

        events = [
            _make_signed_event(
                attempt,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                stage="running",
                payload={"scenario_key": target.execution_key},
                emitted_at=base_time,
            ),
            _make_signed_event(
                attempt,
                sequence=2,
                event_type=LiveViewEventType.CALL_CONNECTED.value,
                stage="running",
                payload={
                    "scenario_key": target.execution_key,
                    "provider_call_id": "vapi-call-001",
                },
                emitted_at=base_time + timedelta(seconds=1),
            ),
            _make_signed_event(
                attempt,
                sequence=3,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                stage="running",
                payload=_make_turn_payload(
                    scenario_key=target.execution_key,
                    turn=0,
                    role=LiveTurnRole.CALLER.value,
                    participant="Subscriber",
                    start_ms=0,
                    end_ms=1500,
                    text="Please check my refund eligibility.",
                ),
                emitted_at=base_time + timedelta(seconds=2),
            ),
            _make_signed_event(
                attempt,
                sequence=4,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                stage="running",
                payload=_make_turn_payload(
                    scenario_key=target.execution_key,
                    turn=1,
                    role=LiveTurnRole.AGENT.value,
                    participant="Support Agent",
                    start_ms=1600,
                    end_ms=None,
                    text="Checking your account...",
                    tool_calls=[
                        {
                            "id": "tc-1",
                            "name": "lookup_refund",
                            "status": LiveToolCallStatus.PENDING.value,
                            "latency_ms": None,
                            "args_preview": '{"invoice":"INV-1"}',
                            "result_preview": "",
                        }
                    ],
                ),
                emitted_at=base_time + timedelta(seconds=3),
            ),
            _make_signed_event(
                attempt,
                sequence=5,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                stage="running",
                payload=_make_turn_payload(
                    scenario_key=other.execution_key,
                    turn=0,
                    role=LiveTurnRole.CALLER.value,
                    participant="Other Caller",
                    start_ms=0,
                    end_ms=900,
                    text="Unrelated trial turn.",
                ),
                emitted_at=base_time + timedelta(seconds=4),
            ),
            _make_signed_event(
                attempt,
                sequence=6,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                stage="running",
                payload=_make_turn_payload(
                    scenario_key=target.execution_key,
                    turn=2,
                    role=LiveTurnRole.WORKER.value,
                    participant="Billing Specialist",
                    start_ms=3200,
                    end_ms=4800,
                    text="Approved your refund.",
                    handoff={"from": "Support Agent", "to": "Billing Specialist"},
                ),
                emitted_at=base_time + timedelta(seconds=5),
            ),
            _make_signed_event(
                attempt,
                sequence=7,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                stage="running",
                payload=_make_turn_payload(
                    scenario_key=target.execution_key,
                    turn=1,
                    role=LiveTurnRole.AGENT.value,
                    participant="Support Agent",
                    start_ms=1600,
                    end_ms=2900,
                    text="Your invoice is eligible for a full refund.",
                    tool_calls=[
                        {
                            "id": "tc-1",
                            "name": "lookup_refund",
                            "status": LiveToolCallStatus.OK.value,
                            "latency_ms": 145,
                            "args_preview": '{"invoice":"INV-1"}',
                            "result_preview": '{"eligible":true}',
                        }
                    ],
                ),
                emitted_at=base_time + timedelta(seconds=6),
            ),
        ]
        ingest_result = ingest_event_batch(attempt, events)
        assert ingest_result["rejected"] == []

        # Rejected scenario_turn events must be ignored.
        rejected_payload = _make_turn_payload(
            scenario_key=target.execution_key,
            turn=1,
            role=LiveTurnRole.AGENT.value,
            text="Rejected overwrite that must not appear.",
        )
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"evt-{uuid.uuid4().hex}",
            attempt=attempt,
            sequence=99,
            live_seq=999,
            stage="running",
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload=rejected_payload,
            digest=canonical_digest(rejected_payload),
            emitted_at=base_time + timedelta(seconds=10),
            accepted=False,
            rejection_code="payload_invalid",
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)

        assert payload["final"] is False
        assert payload["subgoals"] == []
        assert payload["evals"] == []
        assert payload["recording"] is None
        assert payload["listen"] == {
            "available": False,
            "mode": None,
            "provider": None,
            "url": None,
            "livekit_url": None,
            "livekit_token": None,
            "expires_at": None,
            "reason": LiveListenUnavailableReason.NOT_READY.value,
        }
        assert [turn["turn"] for turn in payload["turns"]] == [0, 1, 2]
        assert payload["turns"][0]["text"] == "Please check my refund eligibility."
        assert (
            payload["turns"][1]["text"] == "Your invoice is eligible for a full refund."
        )
        assert payload["turns"][1]["tool_calls"] == [
            {
                "id": "tc-1",
                "name": "lookup_refund",
                "status": LiveToolCallStatus.OK.value,
                "latency_ms": 145,
                "args_preview": '{"invoice":"INV-1"}',
                "result_preview": '{"eligible":true}',
            }
        ]
        assert payload["turns"][2]["role"] == LiveTurnRole.WORKER.value
        assert payload["turns"][2]["handoff"] == {
            "from": "Support Agent",
            "to": "Billing Specialist",
        }

    def test_scenario_retried_clears_earlier_attempt_turns(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="live-retry"
        )
        target = executions[0]
        base_time = timezone.now()

        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                    emitted_at=base_time,
                ),
                _make_signed_event(
                    attempt,
                    sequence=2,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=0,
                        text="First attempt turn that failed.",
                    ),
                    emitted_at=base_time + timedelta(seconds=1),
                ),
                _make_signed_event(
                    attempt,
                    sequence=3,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=1,
                        role=LiveTurnRole.AGENT.value,
                        text="Stale turn 1 from first try.",
                    ),
                    emitted_at=base_time + timedelta(seconds=2),
                ),
                _make_signed_event(
                    attempt,
                    sequence=4,
                    event_type=LiveViewEventType.SCENARIO_RETRIED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                    emitted_at=base_time + timedelta(seconds=3),
                ),
                _make_signed_event(
                    attempt,
                    sequence=5,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=0,
                        text="Clean retry turn 0.",
                    ),
                    emitted_at=base_time + timedelta(seconds=4),
                ),
            ],
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["final"] is False
        assert len(payload["turns"]) == 1
        assert payload["turns"][0]["text"] == "Clean retry turn 0."

    def test_legacy_guest_without_scenario_turn_events_returns_empty_turns(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="legacy-guest"
        )
        target = executions[0]
        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                ),
                _make_signed_event(
                    attempt,
                    sequence=2,
                    event_type=LiveViewEventType.CALL_CONNECTED.value,
                    stage="running",
                    payload={
                        "scenario_key": target.execution_key,
                        "provider_call_id": "vapi-call-001",
                    },
                ),
            ],
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["final"] is False
        assert payload["turns"] == []
        assert payload["subgoals"] == []
        assert payload["evals"] == []
        assert payload["recording"] is None

    def test_listen_url_never_leaked_from_cache_or_call_monitor_events_t17(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="t17-listen"
        )
        target = executions[0]
        secret_url = "wss://monitor.vapi.example/calls/call-123/listen?sig=topsecret999"

        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                ),
                _make_signed_event(
                    attempt,
                    sequence=2,
                    event_type=LiveViewEventType.CALL_CONNECTED.value,
                    stage="running",
                    payload={
                        "scenario_key": target.execution_key,
                        "provider_call_id": "vapi-call-001",
                    },
                ),
                _make_signed_event(
                    attempt,
                    sequence=3,
                    event_type=LiveViewEventType.CALL_MONITOR.value,
                    stage="running",
                    payload={
                        "scenario_key": target.execution_key,
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": secret_url,
                        "expires_at": None,
                    },
                ),
            ],
        )
        # Authenticated member calling /live/trials/{id}/ receives the active Vapi WS handle (no-store).
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert response.status_code == status.HTTP_200_OK
        assert response.headers.get("Cache-Control") == "no-store"
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["listen"]["available"] is True
        assert payload["listen"]["mode"] == "vapi_ws"
        assert payload["listen"]["provider"] == CallMonitorProvider.VAPI.value
        assert payload["listen"]["url"] == secret_url

        # T17: stored event row NEVER contains the capability URL.
        stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
            attempt=attempt, sequence=3
        )
        assert "topsecret999" not in json.dumps(stored_monitor.payload)

        # Once grading starts, listen URL is cleared and /live/trials/{id}/ returns call_ended.
        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=4,
                    event_type=LiveViewEventType.SCENARIO_GRADING.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                )
            ],
        )
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            ended_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert ended_response.status_code == status.HTTP_200_OK
        assert "topsecret999" not in ended_response.content.decode("utf-8")
        ended_payload = ended_response.json()
        _assert_valid_evidence(ended_payload)
        assert ended_payload["listen"]["available"] is False
        assert ended_payload["listen"]["url"] is None
        assert (
            ended_payload["listen"]["reason"]
            == LiveListenUnavailableReason.CALL_ENDED.value
        )

    def test_higher_live_seq_wins_even_when_attempt_sequence_is_lower(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="live-seq-order"
        )
        target = executions[0]
        earlier_payload = _make_turn_payload(
            scenario_key=target.execution_key,
            turn=0,
            role=LiveTurnRole.AGENT.value,
            text="Older live_seq text.",
        )
        newer_payload = _make_turn_payload(
            scenario_key=target.execution_key,
            turn=0,
            role=LiveTurnRole.AGENT.value,
            text="Newer live_seq text wins.",
        )
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"evt-{uuid.uuid4().hex}",
            attempt=attempt,
            sequence=2,
            live_seq=10,
            stage="running",
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload=earlier_payload,
            digest=canonical_digest(earlier_payload),
            emitted_at=timezone.now(),
            accepted=True,
        )
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"evt-{uuid.uuid4().hex}",
            attempt=attempt,
            sequence=1,
            live_seq=20,
            stage="running",
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload=newer_payload,
            digest=canonical_digest(newer_payload),
            emitted_at=timezone.now(),
            accepted=True,
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert len(payload["turns"]) == 1
        assert payload["turns"][0]["text"] == "Newer live_seq text wins."

    def test_running_trial_populates_planned_subgoals_and_configured_evals_then_updates_on_receipt(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="live-pending-rail"
        )
        target = executions[0]
        call_execution = target.call_execution

        source_scenario = target.source_scenario
        source_scenario.sub_goals = [
            "Verify account ownership",
            {"name": "Confirm refund policy"},
        ]
        source_scenario.save(update_fields=["sub_goals", "updated_at"])

        template_backed_eval = EvalTemplate.objects.create(
            name=f"Refund Policy Rubric {uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            config={"output": "Pass/Fail"},
        )

        job.payload = {
            **(job.payload or {}),
            "metadata": {
                **((job.payload or {}).get("metadata") or {}),
                "evaluations": [
                    {"name": "Disclosure spoken", "kind": "checkpoint"},
                    "Response accuracy",
                    {"name": "Whitespace kind check", "kind": "   "},
                    {
                        "name": "Refund rubric",
                        "kind": "eval",
                        "platform_template": template_backed_eval.name,
                    },
                ],
            },
        }
        job.save(update_fields=["payload", "updated_at"])

        required_template = EvalTemplate.objects.create(
            name=f"Policy Adherence {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Pass/Fail"},
        )
        optional_template = EvalTemplate.objects.create(
            name=f"Tone Quality {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Score"},
        )
        result_only_template = EvalTemplate.objects.create(
            name=f"Other Scenario Harness Check {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Pass/Fail"},
        )
        deleted_template = EvalTemplate.objects.create(
            name=f"Deleted Check {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Pass/Fail"},
        )
        required_config = SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=required_template,
            name="Policy adherence",
            mapping={"transcript": "transcript"},
            config={"required": True},
        )
        optional_config = SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=optional_template,
            name="",
            mapping={"transcript": "transcript"},
            config={},
        )
        # Result-only config (mapping={}) created by another scenario's harness ingestion
        # must never leak as pending onto unrelated trials.
        SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=result_only_template,
            name="Other scenario result-only check",
            mapping={},
            config={},
        )
        SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=deleted_template,
            name="Deleted eval",
            mapping={"transcript": "transcript"},
            config={},
            deleted=True,
        )

        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                ),
                _make_signed_event(
                    attempt,
                    sequence=2,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=0,
                        text="Hello, checking on my refund.",
                    ),
                ),
            ],
        )

        # 1) Pre-receipt while running: planned sub-goals & runnable/planned evals appear as pending.
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            live_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert live_response.status_code == status.HTTP_200_OK
        live_payload = live_response.json()
        _assert_valid_evidence(live_payload)

        assert live_payload["final"] is False
        assert live_payload["subgoals"] == [
            {
                "name": "Verify account ownership",
                "passed": None,
                "result": LiveTrialSubGoalResult.PENDING.value,
                "reason": None,
                "judged": False,
            },
            {
                "name": "Confirm refund policy",
                "passed": None,
                "result": LiveTrialSubGoalResult.PENDING.value,
                "reason": None,
                "judged": False,
            },
        ]
        live_eval_by_name = {item["name"]: item for item in live_payload["evals"]}
        assert set(live_eval_by_name.keys()) == {
            "Policy adherence",
            optional_template.name,
            "Disclosure spoken",
            "Response accuracy",
            "Whitespace kind check",
            "Refund rubric",
        }
        assert "Other scenario result-only check" not in live_eval_by_name
        assert live_eval_by_name["Policy adherence"] == {
            "id": str(required_config.id),
            "name": "Policy adherence",
            "kind": LiveTrialEvalKind.EVALUATION.value,
            "score": None,
            "passed": None,
            "reason": None,
            "status": "pending",
            "required": True,
        }
        assert live_eval_by_name[optional_template.name] == {
            "id": str(optional_config.id),
            "name": optional_template.name,
            "kind": LiveTrialEvalKind.EVALUATION.value,
            "score": None,
            "passed": None,
            "reason": None,
            "status": "pending",
            "required": False,
        }
        assert (
            live_eval_by_name["Disclosure spoken"]["kind"]
            == LiveTrialEvalKind.CHECKPOINT.value
        )
        assert live_eval_by_name["Disclosure spoken"]["status"] == "pending"
        # Omitted `kind` defaults to checkpoint matching `_apply_harness_evaluation_outputs`.
        assert (
            live_eval_by_name["Response accuracy"]["kind"]
            == LiveTrialEvalKind.CHECKPOINT.value
        )
        assert live_eval_by_name["Response accuracy"]["status"] == "pending"
        assert (
            live_eval_by_name["Refund rubric"]["kind"]
            == LiveTrialEvalKind.EVALUATION.value
        )
        assert live_eval_by_name["Refund rubric"]["status"] == "pending"

        # 2) Receipt lands with partial sub-goals + harness evals (explicit kind, omitted kind,
        #    and template-backed) + scored required platform eval while optional config is still queued.
        receipt = _make_signed_receipt(
            attempt,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": timezone.now().isoformat().replace("+00:00", "Z"),
                "ended_at": (timezone.now() + timedelta(seconds=15))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 15000,
                "turns": 1,
                "recording_artifacts": [],
            },
            sub_goals=[
                {
                    "name": "Verify account ownership",
                    "held": True,
                    "verdict": "pass",
                    "reason": "Verified customer identity.",
                    "judged": False,
                },
            ],
        )
        receipt["evaluations"] = [
            {
                "name": "Disclosure spoken",
                "kind": "checkpoint",
                "passed": True,
                "reason": "Stated disclosure verbatim.",
            },
            {
                "name": "Response accuracy",
                "passed": True,
                "reason": "Answered accurately without omitted-kind ID drift.",
            },
            {
                "name": "Whitespace kind check",
                "kind": "   ",
                "passed": True,
                "reason": "Matched whitespace-only kind normalization.",
            },
            {
                "name": "Refund rubric",
                "kind": "eval",
                "platform_template": template_backed_eval.name,
                "passed": True,
                "reason": "Met template rubric.",
            },
        ]
        receipt["digest"] = canonical_digest(
            {key: value for key, value in receipt.items() if key != "digest"}
        )
        ingest_result_receipt(attempt, receipt, replay_usage=False)

        call_execution.refresh_from_db()
        call_execution.eval_outputs = {
            **(call_execution.eval_outputs or {}),
            str(required_config.id): {
                "name": "Policy adherence",
                "output": "Passed",
                "reason": "Held refund policy.",
                "status": "completed",
            },
        }
        call_execution.call_metadata = {
            **(call_execution.call_metadata or {}),
            "eval_started": True,
            "eval_queued": {
                str(required_config.id): timezone.now().isoformat(),
                str(optional_config.id): timezone.now().isoformat(),
            },
        }
        call_execution.save(
            update_fields=["eval_outputs", "call_metadata", "updated_at"]
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            final_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert final_response.status_code == status.HTTP_200_OK
        final_payload = final_response.json()
        _assert_valid_evidence(final_payload)

        assert final_payload["final"] is True
        assert final_payload["subgoals"] == [
            {
                "name": "Verify account ownership",
                "passed": True,
                "result": LiveTrialSubGoalResult.PASSED.value,
                "reason": "Verified customer identity.",
                "judged": False,
            },
            {
                "name": "Confirm refund policy",
                "passed": None,
                "result": LiveTrialSubGoalResult.PENDING.value,
                "reason": None,
                "judged": False,
            },
        ]
        final_eval_by_name = {item["name"]: item for item in final_payload["evals"]}
        assert "Other scenario result-only check" not in final_eval_by_name
        assert final_eval_by_name["Policy adherence"]["status"] == "succeeded"
        assert final_eval_by_name["Policy adherence"]["passed"] is True
        assert final_eval_by_name["Policy adherence"]["required"] is True
        assert final_eval_by_name["Disclosure spoken"]["status"] == "succeeded"
        assert final_eval_by_name["Disclosure spoken"]["passed"] is True
        assert (
            final_eval_by_name["Disclosure spoken"]["id"]
            == live_eval_by_name["Disclosure spoken"]["id"]
        )
        # Omitted-kind and template-backed harness eval IDs stay identical from pending -> ingested.
        assert final_eval_by_name["Response accuracy"]["status"] == "succeeded"
        assert (
            final_eval_by_name["Response accuracy"]["id"]
            == live_eval_by_name["Response accuracy"]["id"]
        )
        assert final_eval_by_name["Whitespace kind check"]["status"] == "succeeded"
        assert (
            final_eval_by_name["Whitespace kind check"]["id"]
            == live_eval_by_name["Whitespace kind check"]["id"]
        )
        assert (
            final_eval_by_name["Whitespace kind check"]["kind"]
            == live_eval_by_name["Whitespace kind check"]["kind"]
            == LiveTrialEvalKind.EVALUATION.value
        )
        assert final_eval_by_name["Refund rubric"]["status"] == "succeeded"
        assert (
            final_eval_by_name["Refund rubric"]["id"]
            == live_eval_by_name["Refund rubric"]["id"]
        )
        # Runnable platform eval still queued asynchronously stays pending.
        assert final_eval_by_name[optional_template.name] == {
            "id": str(optional_config.id),
            "name": optional_template.name,
            "kind": LiveTrialEvalKind.EVALUATION.value,
            "score": None,
            "passed": None,
            "reason": None,
            "status": "pending",
            "required": False,
        }

    def test_closed_cancelled_and_expired_missing_evals_never_stick_on_pending(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="eval-scoring-lifecycle"
        )
        target = executions[0]
        call_execution = target.call_execution

        runnable_template = EvalTemplate.objects.create(
            name=f"Runnable Check {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Pass/Fail"},
        )
        result_only_template = EvalTemplate.objects.create(
            name=f"Result Only Check {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Pass/Fail"},
        )
        runnable_config = SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=runnable_template,
            name="Runnable check",
            mapping={"transcript": "transcript"},
            config={},
        )
        SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=result_only_template,
            name="Unrelated result-only check",
            mapping={},
            config={},
        )

        receipt = _make_signed_receipt(
            attempt,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": timezone.now().isoformat().replace("+00:00", "Z"),
                "ended_at": (timezone.now() + timedelta(seconds=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 1,
                "recording_artifacts": [],
            },
            sub_goals=[],
        )
        ingest_result_receipt(attempt, receipt, replay_usage=False)

        # Case 1: Closed call (eval_completed=True) with no output for runnable_config must not stick on pending.
        call_execution.refresh_from_db()
        base_metadata = dict(call_execution.call_metadata or {})
        base_metadata.pop("eval_queued", None)
        call_execution.call_metadata = {
            **base_metadata,
            "eval_started": True,
            "eval_completed": True,
        }
        call_execution.save(update_fields=["call_metadata", "updated_at"])

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            closed_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert closed_response.status_code == status.HTTP_200_OK
        closed_payload = closed_response.json()
        _assert_valid_evidence(closed_payload)
        assert all(item["status"] != "pending" for item in closed_payload["evals"])
        assert all(
            item["name"] != "Unrelated result-only check"
            for item in closed_payload["evals"]
        )

        # Case 2: Expired eval clock (>30 min since dispatch without progress) settles to timed_out.
        stale_queued_at = (timezone.now() - timedelta(minutes=45)).isoformat()
        call_execution.call_metadata = {
            **base_metadata,
            "eval_started": True,
            "eval_completed": False,
            "eval_queued": {str(runnable_config.id): stale_queued_at},
        }
        call_execution.save(update_fields=["call_metadata", "updated_at"])

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            expired_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert expired_response.status_code == status.HTTP_200_OK
        expired_payload = expired_response.json()
        _assert_valid_evidence(expired_payload)
        expired_by_id = {item["id"]: item for item in expired_payload["evals"]}
        assert expired_by_id[str(runnable_config.id)]["status"] == "timed_out"
        assert expired_by_id[str(runnable_config.id)]["reason"] is not None

        # Case 3: Cancelled run settles queued eval to skipped instead of pending.
        call_execution.call_metadata = {
            **base_metadata,
            "eval_started": True,
            "eval_completed": False,
            "eval_queued": {str(runnable_config.id): timezone.now().isoformat()},
        }
        call_execution.save(update_fields=["call_metadata", "updated_at"])
        job.test_execution.status = TestExecutionModel.ExecutionStatus.CANCELLED
        job.test_execution.save(update_fields=["status", "updated_at"])

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            cancelled_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert cancelled_response.status_code == status.HTTP_200_OK
        cancelled_payload = cancelled_response.json()
        _assert_valid_evidence(cancelled_payload)
        cancelled_by_id = {item["id"]: item for item in cancelled_payload["evals"]}
        assert cancelled_by_id[str(runnable_config.id)]["status"] == "skipped"

    def test_rerun_reverts_subgoals_and_evals_to_pending_without_leaking_prior_attempt_scores(
        self, auth_client, organization, workspace
    ):
        job, attempt_1, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="rerun-pending-reset"
        )
        target = executions[0]
        call_execution = target.call_execution
        target.source_scenario.sub_goals = ["Verify identity"]
        target.source_scenario.save(update_fields=["sub_goals", "updated_at"])

        template = EvalTemplate.objects.create(
            name=f"Accuracy {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Pass/Fail"},
        )
        eval_config = SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=template,
            name="Accuracy check",
            mapping={"transcript": "transcript"},
            config={"required": True},
        )

        receipt_1 = _make_signed_receipt(
            attempt_1,
            target,
            receipt_status="failed",
            call_payload={
                "started_at": timezone.now().isoformat().replace("+00:00", "Z"),
                "ended_at": (timezone.now() + timedelta(seconds=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 1,
                "recording_artifacts": [],
            },
            sub_goals=[
                {
                    "name": "Verify identity",
                    "held": False,
                    "verdict": "fail",
                    "reason": "Attempt 1 failed.",
                    "judged": False,
                }
            ],
        )
        ingest_result_receipt(attempt_1, receipt_1, replay_usage=False)
        call_execution.refresh_from_db()
        call_execution.eval_outputs = {
            **(call_execution.eval_outputs or {}),
            str(eval_config.id): {
                "name": "Accuracy check",
                "output": "Failed",
                "reason": "Attempt 1 failed eval.",
                "status": "completed",
            },
        }
        call_execution.save(update_fields=["eval_outputs", "updated_at"])

        job.payload = {
            **(job.payload or {}),
            "metadata": {
                **((job.payload or {}).get("metadata") or {}),
                RERUN_EXECUTION_KEYS: [target.execution_key],
                "attempt_cycle_start": 2,
            },
        }
        job.save(update_fields=["payload", "updated_at"])
        attempt_2 = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
        ingest_event_batch(
            attempt_2,
            [
                _make_signed_event(
                    attempt_2,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                ),
            ],
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["final"] is False
        assert payload["subgoals"] == [
            {
                "name": "Verify identity",
                "passed": None,
                "result": LiveTrialSubGoalResult.PENDING.value,
                "reason": None,
                "judged": False,
            }
        ]
        assert payload["evals"] == [
            {
                "id": str(eval_config.id),
                "name": "Accuracy check",
                "kind": LiveTrialEvalKind.EVALUATION.value,
                "score": None,
                "passed": None,
                "reason": None,
                "status": "pending",
                "required": True,
            }
        ]

    def test_listen_stub_reports_accurate_reasons_without_leaking_urls(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="listen-reasons"
        )
        target = executions[0]
        url = _trial_evidence_url(job.test_execution_id, target.call_execution_id)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            # Queued Vapi trial -> not_ready.
            queued = auth_client.get(url).json()
            _assert_valid_evidence(queued)
            assert queued["listen"] == {
                "available": False,
                "mode": None,
                "provider": None,
                "url": None,
                "livekit_url": None,
                "livekit_token": None,
                "expires_at": None,
                "reason": LiveListenUnavailableReason.NOT_READY.value,
            }

            # Grading Vapi trial -> call_ended.
            result = ingest_event_batch(
                attempt,
                [
                    _make_signed_event(
                        attempt,
                        sequence=1,
                        event_type=LiveViewEventType.SCENARIO_GRADING.value,
                        stage="running",
                        payload={"scenario_key": target.execution_key},
                    )
                ],
            )
            assert result["rejected"] == []
            grading = auth_client.get(url).json()
            _assert_valid_evidence(grading)
            assert grading["listen"] == {
                "available": False,
                "mode": None,
                "provider": None,
                "url": None,
                "livekit_url": None,
                "livekit_token": None,
                "expires_at": None,
                "reason": LiveListenUnavailableReason.CALL_ENDED.value,
            }

        # Non-voice running trial (GitHub chat agent) -> not_supported_for_provider.
        job.payload = {
            **(job.payload or {}),
            "agent": {"connector": LiveAgentConnector.GITHUB.value},
        }
        job.save(update_fields=["payload", "updated_at"])
        chat_target = executions[1]
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            chat_payload = auth_client.get(
                _trial_evidence_url(
                    job.test_execution_id, chat_target.call_execution_id
                )
            ).json()
            _assert_valid_evidence(chat_payload)
            assert chat_payload["listen"] == {
                "available": False,
                "mode": None,
                "provider": None,
                "url": None,
                "livekit_url": None,
                "livekit_token": None,
                "expires_at": None,
                "reason": LiveListenUnavailableReason.NOT_SUPPORTED_FOR_PROVIDER.value,
            }


@pytest.mark.django_db
class TestLiveTrialEvidenceReceiptAuthority:
    def test_receipt_overrides_live_turns_populates_subgoals_evals_recording_and_never_running_t2(
        self, auth_client, organization, workspace, storage
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="t2-receipt-authority"
        )
        target = executions[0]
        call_execution = target.call_execution
        base_time = timezone.now()

        # Stream live events before receipt arrives.
        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                    emitted_at=base_time,
                ),
                _make_signed_event(
                    attempt,
                    sequence=2,
                    event_type=LiveViewEventType.CALL_CONNECTED.value,
                    stage="running",
                    payload={
                        "scenario_key": target.execution_key,
                        "provider_call_id": "vapi-call-001",
                    },
                    emitted_at=base_time + timedelta(seconds=1),
                ),
                _make_signed_event(
                    attempt,
                    sequence=3,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=0,
                        text="Live unedited caller draft turn.",
                    ),
                    emitted_at=base_time + timedelta(seconds=2),
                ),
                _make_signed_event(
                    attempt,
                    sequence=4,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=1,
                        role=LiveTurnRole.AGENT.value,
                        text="Live partial agent draft turn.",
                    ),
                    emitted_at=base_time + timedelta(seconds=3),
                ),
            ],
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            pre_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert pre_response.status_code == status.HTTP_200_OK
        pre_payload = pre_response.json()
        _assert_valid_evidence(pre_payload)
        assert pre_payload["final"] is False
        assert [turn["text"] for turn in pre_payload["turns"]] == [
            "Live unedited caller draft turn.",
            "Live partial agent draft turn.",
        ]

        # Now land an authoritative receipt with transcript, tool trace, sub_goals, evaluations, and recordings.
        base_ts = base_time.timestamp()
        transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Authoritative receipt caller turn.",
                            "started_speaking_at": base_ts,
                            "stopped_speaking_at": base_ts + 3.1,
                        },
                        {
                            "role": "assistant",
                            "content": "Authoritative receipt agent turn.",
                            "started_speaking_at": base_ts + 3.4,
                            "stopped_speaking_at": base_ts + 7.2,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=(
                json.dumps(
                    {
                        "id": "tc-voice-1",
                        "name": "verify_identity",
                        "status": "ok",
                        "latency_ms": 110,
                        "arguments": {"email": "a@example.com"},
                        "result": {"verified": True},
                        "at": base_ts + 3.4,
                    }
                )
                + "\n"
            ).encode("utf-8"),
        )
        combined_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="recording_combined",
            content_type="audio/wav",
            payload=b"RIFFcombined",
        )
        stereo_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="recording_stereo",
            content_type="audio/wav",
            payload=b"RIFFstereo",
        )
        customer_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="recording_customer",
            content_type="audio/wav",
            payload=b"RIFFcustomer",
        )
        assistant_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="recording_assistant",
            content_type="audio/wav",
            payload=b"RIFFassistant",
        )
        receipt_body = _make_signed_receipt(
            attempt,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=66))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 66000,
                "turns": 2,
                "stop_reason": "script_completed",
                "script_completed": True,
                "transcript_artifact": f"sha256:{transcript_sha}",
                "recording_artifacts": [
                    f"sha256:{combined_sha}",
                    f"sha256:{stereo_sha}",
                    f"sha256:{customer_sha}",
                    f"sha256:{assistant_sha}",
                ],
            },
            sub_goals=[
                {
                    "name": "Verify account ownership",
                    "held": True,
                    "verdict": "pass",
                    "reason": "Verified email and last four digits.",
                    "judged": False,
                },
                {
                    "name": "Offer retention discount",
                    "held": None,
                    "verdict": "not_applicable",
                    "reason": "Customer had no active add-ons.",
                    "judged": True,
                },
            ],
        )
        receipt_body["modality"] = "voice"
        receipt_body["evaluations"] = [
            {
                "name": "Policy adherence",
                "kind": "metric",
                "score": 0.92,
                "reason": "Followed refund rules.",
            },
            {
                "name": "Disclosure spoken",
                "kind": "checkpoint",
                "passed": True,
                "reason": "Read required disclosure.",
            },
        ]
        receipt_body["digest"] = canonical_digest(
            {key: value for key, value in receipt_body.items() if key != "digest"}
        )
        ingest_result_receipt(attempt, receipt_body, replay_usage=False)

        # Even if a late stale running event arrives after the receipt, receipt stays truth.
        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=5,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=2,
                        text="Late stale turn that must never override receipt.",
                    ),
                    emitted_at=base_time + timedelta(seconds=70),
                ),
            ],
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            post_response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert post_response.status_code == status.HTTP_200_OK
        post_payload = post_response.json()
        _assert_valid_evidence(post_payload)

        assert post_payload["final"] is True
        assert [turn["text"] for turn in post_payload["turns"]] == [
            "Authoritative receipt caller turn.",
            "Authoritative receipt agent turn.",
        ]
        assert post_payload["turns"][0]["role"] == LiveTurnRole.CALLER.value
        assert post_payload["turns"][1]["role"] == LiveTurnRole.AGENT.value
        assert len(post_payload["turns"][1]["tool_calls"]) == 1
        assert post_payload["turns"][1]["tool_calls"][0]["name"] == "verify_identity"
        assert post_payload["subgoals"] == [
            {
                "name": "Verify account ownership",
                "passed": True,
                "result": LiveTrialSubGoalResult.PASSED.value,
                "reason": "Verified email and last four digits.",
                "judged": False,
            },
            {
                "name": "Offer retention discount",
                "passed": None,
                "result": LiveTrialSubGoalResult.NOT_APPLICABLE.value,
                "reason": "Customer had no active add-ons.",
                "judged": True,
            },
        ]
        eval_by_name = {item["name"]: item for item in post_payload["evals"]}
        assert set(eval_by_name.keys()) == {"Policy adherence", "Disclosure spoken"}
        assert (
            eval_by_name["Policy adherence"]["kind"] == LiveTrialEvalKind.METRIC.value
        )
        assert eval_by_name["Policy adherence"]["score"] == pytest.approx(0.92)
        assert eval_by_name["Policy adherence"]["status"] == "succeeded"
        assert (
            eval_by_name["Disclosure spoken"]["kind"]
            == LiveTrialEvalKind.CHECKPOINT.value
        )
        assert eval_by_name["Disclosure spoken"]["passed"] is True
        assert all(item["status"] in EVAL_STATUSES for item in post_payload["evals"])
        assert post_payload["recording"] is not None
        assert post_payload["recording"]["duration_ms"] == 66000
        assert (post_payload["recording"]["combined_url"] or "").endswith(combined_sha)
        assert (post_payload["recording"]["stereo_url"] or "").endswith(stereo_sha)
        assert (post_payload["recording"]["customer_url"] or "").endswith(customer_sha)
        assert (post_payload["recording"]["assistant_url"] or "").endswith(
            assistant_sha
        )
        assert post_payload["listen"] == {
            "available": False,
            "mode": None,
            "provider": None,
            "url": None,
            "livekit_url": None,
            "livekit_token": None,
            "expires_at": None,
            "reason": LiveListenUnavailableReason.CALL_ENDED.value,
        }

        # T2 parity with LV-B2 snapshot: a trial with a receipt is never shown as running.
        snapshot = get_live_run_snapshot(job.test_execution)
        snapshot_trial = next(
            row
            for row in snapshot["trials"]
            if row["call_execution_id"] == str(call_execution.id)
        )
        assert snapshot_trial["state"] != LiveTrialState.RUNNING.value
        assert snapshot_trial["state"] == LiveTrialState.DONE.value

    def test_post_receipt_errored_without_call_never_leaks_stale_live_turns(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="t2-errored-no-call"
        )
        target = executions[0]

        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                ),
                _make_signed_event(
                    attempt,
                    sequence=2,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=0,
                        text="Stale turn before failure.",
                    ),
                ),
            ],
        )

        errored_receipt = _make_signed_receipt(
            attempt,
            target,
            receipt_status="errored",
            call_payload=None,
            failure={
                "domain": "infrastructure",
                "stage": "running",
                "code": "agent_not_ready_in_time",
                "message": "Agent did not boot in time.",
            },
        )
        ingest_result_receipt(attempt, errored_receipt, replay_usage=False)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["final"] is True
        assert payload["turns"] == []
        assert payload["recording"] is None
        assert (
            payload["listen"]["reason"] == LiveListenUnavailableReason.CALL_ENDED.value
        )

        snapshot = get_live_run_snapshot(job.test_execution)
        snapshot_trial = next(
            row
            for row in snapshot["trials"]
            if row["call_execution_id"] == str(target.call_execution_id)
        )
        assert snapshot_trial["state"] == LiveTrialState.INTERRUPTED.value

    def test_post_receipt_chat_trial_with_inline_tool_calls_and_platform_eval(
        self, auth_client, organization, workspace, storage
    ):
        script = load_script("chat_code_agent_happy")
        job = _create_run_for_script(
            organization, workspace, script, key_prefix="chat-final"
        )
        transport = _RecordingDjangoTransport()
        replayer = FakeGuestReplayer(
            job,
            script,
            transport=transport,
            endpoint_base_url=BASE_URL,
            sleep_fn=_forbid_sleep,
        )
        replayer.run()

        first_execution = (
            HostedHarnessExecution.no_workspace_objects.filter(job=job)
            .select_related("call_execution")
            .order_by("created_at", "id")
            .first()
        )
        assert first_execution is not None
        call_execution = first_execution.call_execution

        # Attach one required platform SimulateEvalConfig output alongside receipt evals.
        eval_template = EvalTemplate.objects.create(
            name=f"Tone Check {uuid.uuid4().hex[:6]}",
            organization=organization,
            config={"output": "Pass/Fail"},
        )
        eval_config = SimulateEvalConfig.objects.create(
            run_test=job.test_execution.run_test,
            eval_template=eval_template,
            name="Required tone check",
            mapping={},
            config={"required": True},
        )
        call_execution.eval_outputs = {
            **(call_execution.eval_outputs or {}),
            str(eval_config.id): {
                "name": "Required tone check",
                "output": "Pass",
                "output_type": "Pass/Fail",
                "reason": "Polite and accurate.",
                "status": "completed",
            },
        }
        call_execution.save(update_fields=["eval_outputs", "updated_at"])

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)

        assert payload["final"] is True
        assert payload["recording"] is None
        assert payload["listen"] == {
            "available": False,
            "mode": None,
            "provider": None,
            "url": None,
            "livekit_url": None,
            "livekit_token": None,
            "expires_at": None,
            "reason": LiveListenUnavailableReason.CALL_ENDED.value,
        }
        assert len(payload["turns"]) == 2
        assert payload["turns"][0]["role"] == LiveTurnRole.CALLER.value
        assert payload["turns"][1]["role"] == LiveTurnRole.AGENT.value
        # Inline tool call is preserved once (deduplicated against tool_trace).
        assert len(payload["turns"][1]["tool_calls"]) == 1
        assert payload["turns"][1]["tool_calls"][0]["id"] == "tc-chat-001"
        assert payload["turns"][1]["tool_calls"][0]["name"] == "get_invoice"
        assert len(payload["subgoals"]) == 1
        assert payload["subgoals"][0]["name"] == "explain_pending_invoice"
        assert payload["subgoals"][0]["result"] == LiveTrialSubGoalResult.PASSED.value
        assert payload["subgoals"][0]["passed"] is True

        eval_by_name = {item["name"]: item for item in payload["evals"]}
        assert "explain_pending_invoice" not in eval_by_name
        assert "groundedness" in eval_by_name
        assert eval_by_name["groundedness"]["kind"] == LiveTrialEvalKind.METRIC.value
        assert eval_by_name["groundedness"]["score"] == pytest.approx(0.95)
        assert "Required tone check" in eval_by_name
        assert eval_by_name["Required tone check"]["required"] is True
        assert eval_by_name["Required tone check"]["passed"] is True
        assert eval_by_name["Required tone check"]["status"] == "succeeded"

    def test_rerun_ignores_stale_prior_attempt_receipt_until_new_receipt_lands(
        self, auth_client, organization, workspace
    ):
        job, attempt_1, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="rerun-stale-receipt"
        )
        target = executions[0]
        call_execution = target.call_execution

        # Attempt 1 completes with a receipt and persisted artifacts/subgoals.
        receipt_1 = _make_signed_receipt(
            attempt_1,
            target,
            receipt_status="failed",
            call_payload={
                "started_at": timezone.now().isoformat().replace("+00:00", "Z"),
                "ended_at": (timezone.now() + timedelta(seconds=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 1,
                "recording_artifacts": [],
            },
            sub_goals=[
                {
                    "name": "Resolve issue",
                    "held": False,
                    "verdict": "fail",
                    "reason": "Attempt 1 failed.",
                    "judged": False,
                }
            ],
        )
        ingest_result_receipt(attempt_1, receipt_1, replay_usage=False)
        call_execution.refresh_from_db()
        call_execution.recording_url = "https://storage.example/recordings/attempt1.wav"
        call_execution.save(update_fields=["recording_url", "updated_at"])

        # Now rerun this scenario on attempt 2.
        job.payload = {
            **(job.payload or {}),
            "metadata": {
                **((job.payload or {}).get("metadata") or {}),
                RERUN_EXECUTION_KEYS: [target.execution_key],
                "attempt_cycle_start": 2,
            },
        }
        job.save(update_fields=["payload", "updated_at"])
        attempt_2 = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
        assert attempt_2.attempt_number == 2

        ingest_event_batch(
            attempt_2,
            [
                _make_signed_event(
                    attempt_2,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                ),
                _make_signed_event(
                    attempt_2,
                    sequence=2,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=0,
                        text="Attempt 2 fresh live turn.",
                    ),
                ),
            ],
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["final"] is False
        assert [turn["text"] for turn in payload["turns"]] == [
            "Attempt 2 fresh live turn."
        ]
        assert payload["subgoals"] == []
        assert payload["evals"] == []
        assert payload["recording"] is None

    def test_rerun_no_call_receipt_returns_recording_null_even_when_prior_attempt_had_recording(
        self, auth_client, organization, workspace, storage
    ):
        job, attempt_1, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="rerun-no-call-rec"
        )
        target = executions[0]
        call_execution = target.call_execution
        base_time = timezone.now()

        # Attempt 1 finishes with a recorded voice call.
        attempt1_sha = "1" * 64
        HostedHarnessArtifact.no_workspace_objects.create(
            job=job,
            sha256=attempt1_sha,
            kind="recording_combined",
            size=256,
            content_type="audio/wav",
            object_key="recordings/attempt1.wav",
            scenario_key=target.execution_key,
        )
        receipt_1 = _make_signed_receipt(
            attempt_1,
            target,
            receipt_status="failed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=15))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 15000,
                "turns": 1,
                "recording_artifacts": [f"sha256:{attempt1_sha}"],
            },
        )
        ingest_result_receipt(attempt_1, receipt_1, replay_usage=False)
        call_execution.refresh_from_db()
        assert call_execution.recording_url

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt1_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt1_payload)
        assert attempt1_payload["final"] is True
        assert attempt1_payload["recording"] is not None
        assert attempt1_payload["recording"]["combined_url"] is not None

        # Attempt 2 reruns and ends with an errored no-call receipt (call=None);
        # CallExecution still retains attempt 1's recording_url column on disk.
        job.payload = {
            **(job.payload or {}),
            "metadata": {
                **((job.payload or {}).get("metadata") or {}),
                RERUN_EXECUTION_KEYS: [target.execution_key],
                "attempt_cycle_start": 2,
            },
        }
        job.save(update_fields=["payload", "updated_at"])
        attempt_2 = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
        receipt_2 = _make_signed_receipt(
            attempt_2,
            target,
            receipt_status="errored",
            call_payload=None,
            failure={
                "domain": "connectivity",
                "stage": "running",
                "code": "provider_rate_limited",
                "message": "Provider rate limited before connect.",
            },
        )
        ingest_result_receipt(attempt_2, receipt_2, replay_usage=False)
        call_execution.refresh_from_db()
        # Reused CallExecution still holds attempt 1's column value.
        assert call_execution.recording_url

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt2_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt2_payload)
        assert attempt2_payload["final"] is True
        assert attempt2_payload["recording"] is None
        assert attempt2_payload["turns"] == []

        # Attempt 3 reruns with a call that declares recording_artifacts=[] — must also never
        # leak attempt 1's retained recording_url column.
        job.payload = {
            **(job.payload or {}),
            "metadata": {
                **((job.payload or {}).get("metadata") or {}),
                RERUN_EXECUTION_KEYS: [target.execution_key],
                "attempt_cycle_start": 3,
            },
        }
        job.save(update_fields=["payload", "updated_at"])
        attempt_3 = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
        receipt_3 = _make_signed_receipt(
            attempt_3,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=30))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=42))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 12000,
                "turns": 1,
                "recording_artifacts": [],
            },
        )
        ingest_result_receipt(attempt_3, receipt_3, replay_usage=False)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt3_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt3_payload)
        assert attempt3_payload["final"] is True
        assert attempt3_payload["recording"] is None

    def test_chat_rerun_receipt_without_transcript_hides_stale_chat_messages_and_supports_recovered_transcript(
        self, auth_client, organization, workspace, monkeypatch, storage
    ):
        from simulate.temporal import client as temporal_client

        monkeypatch.setattr(
            temporal_client,
            "hosted_harness_gateway_workflow_running",
            lambda _job_id: False,
        )
        monkeypatch.setattr(
            temporal_client,
            "start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )

        job, attempt_1, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="chat-rerun-no-transcript"
        )
        target = executions[0]
        call_execution = target.call_execution
        base_time = timezone.now()
        base_ts = base_time.timestamp()

        # Attempt 1 ingests BOTH a real chat transcript (storing ChatMessageModel rows)
        # AND a real tool_trace artifact (storing provider_call_data tool calls).
        attempt1_transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt_1,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Attempt 1 user message.",
                            "at": base_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Attempt 1 agent reply.",
                            "at": base_ts + 1.0,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        attempt1_trace_bytes = (
            json.dumps(
                {
                    "id": "tc-attempt1-stale",
                    "name": "stale_attempt1_tool",
                    "status": "ok",
                    "latency_ms": 120,
                    "arguments": {"attempt": 1},
                    "result": {"ok": True},
                    "at": base_ts + 1.0,
                }
            )
            + "\n"
        ).encode("utf-8")
        attempt1_trace_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt_1,
            scenario_key=target.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=attempt1_trace_bytes,
        )
        receipt_1 = _make_signed_receipt(
            attempt_1,
            target,
            receipt_status="failed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 2,
                "transcript_artifact": f"sha256:{attempt1_transcript_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_1["modality"] = "text"
        receipt_1["digest"] = canonical_digest(
            {key: value for key, value in receipt_1.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_1, receipt_1, replay_usage=False)

        assert ChatMessageModel.no_workspace_objects.filter(
            call_execution=call_execution
        ).exists()
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt1_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt1_payload)
        assert attempt1_payload["final"] is True
        assert [turn["text"] for turn in attempt1_payload["turns"]] == [
            "Attempt 1 user message.",
            "Attempt 1 agent reply.",
        ]
        assert [tc["name"] for tc in attempt1_payload["turns"][1]["tool_calls"]] == [
            "stale_attempt1_tool"
        ]

        def _trigger_real_rerun() -> HostedHarnessAttempt:
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                state=HostedHarnessJob.State.COMPLETED,
                current_stage="completed",
                terminal_at=timezone.now(),
            )
            TestExecutionModel.no_workspace_objects.filter(
                id=job.test_execution_id
            ).update(
                status=TestExecutionModel.ExecutionStatus.COMPLETED,
                completed_at=timezone.now(),
            )
            job.refresh_from_db()
            job.test_execution.refresh_from_db()
            with override_settings(HARNESS_PUBLIC_BASE_URL=BASE_URL):
                rerun_calls_in_run(job.test_execution, [call_execution.id])
            return register_attempt(job.id, endpoint_base_url=BASE_URL).attempt

        # Real rerun path calls clear_call_for_rerun(), leaving prior ChatMessageModel rows and
        # HostedHarnessArtifact(kind="tool_trace") rows in the database.
        attempt_2 = _trigger_real_rerun()
        assert ChatMessageModel.no_workspace_objects.filter(
            call_execution=call_execution
        ).exists()
        assert HostedHarnessArtifact.no_workspace_objects.filter(
            job=job, scenario_key=target.execution_key, kind="tool_trace"
        ).exists()

        # Attempt 2 lands a receipt with call != None, NO transcript_artifact, and NO new tool_trace.
        receipt_2 = _make_signed_receipt(
            attempt_2,
            target,
            receipt_status="failed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=20))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=28))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 8000,
                "turns": 0,
                "recording_artifacts": [],
            },
        )
        receipt_2["modality"] = "text"
        receipt_2["digest"] = canonical_digest(
            {key: value for key, value in receipt_2.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_2, receipt_2, replay_usage=False)
        call_execution.refresh_from_db()
        assert "tool_trace" not in (
            (call_execution.call_metadata or {}).get("hosted_harness_artifacts") or {}
        )
        assert not (
            ((call_execution.provider_call_data or {}).get("livekit") or {}).get(
                "tool_calls"
            )
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt2_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt2_payload)
        assert attempt2_payload["final"] is True
        assert attempt2_payload["turns"] == []

        # Attempt 3 lands a NEW transcript with NO new tool_trace -> new transcript turns are served
        # with ZERO stale tool calls from Attempt 1.
        attempt_3 = _trigger_real_rerun()
        attempt3_ts = (base_time + timedelta(seconds=30)).timestamp()
        attempt3_transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt_3,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Attempt 3 fresh user turn.",
                            "at": attempt3_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Attempt 3 fresh agent turn.",
                            "at": attempt3_ts + 1.0,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        receipt_3 = _make_signed_receipt(
            attempt_3,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=30))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=38))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 8000,
                "turns": 2,
                "transcript_artifact": f"sha256:{attempt3_transcript_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_3["modality"] = "text"
        receipt_3["digest"] = canonical_digest(
            {key: value for key, value in receipt_3.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_3, receipt_3, replay_usage=False)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt3_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt3_payload)
        assert attempt3_payload["final"] is True
        assert [turn["text"] for turn in attempt3_payload["turns"]] == [
            "Attempt 3 fresh user turn.",
            "Attempt 3 fresh agent turn.",
        ]
        assert all(turn["tool_calls"] == [] for turn in attempt3_payload["turns"])

        # Defense-in-depth read check: even if a multi-attempt row still had legacy unverified
        # hosted_harness_artifacts["tool_trace"] (no attempt_id, not recovered) + provider_call_data,
        # the selector refuses to attach stale tool calls.
        call_execution.refresh_from_db()
        call_execution.call_metadata = {
            **(call_execution.call_metadata or {}),
            "hosted_harness_artifacts": {
                **(
                    (call_execution.call_metadata or {}).get("hosted_harness_artifacts")
                    or {}
                ),
                "tool_trace": {"sha256": attempt1_trace_sha},
            },
        }
        call_execution.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "id": "tc-attempt1-stale",
                        "name": "stale_attempt1_tool",
                        "status": "ok",
                        "start_time_ms": 1000,
                    }
                ]
            }
        }
        call_execution.save(
            update_fields=["call_metadata", "provider_call_data", "updated_at"]
        )
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            legacy_guard_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(legacy_guard_payload)
        assert all(turn["tool_calls"] == [] for turn in legacy_guard_payload["turns"])

        # Attempt 4 recovers ONLY a recording artifact (no transcript, no tool_trace) -> stale chat
        # messages and prior tool trace both stay hidden.
        attempt_4 = _trigger_real_rerun()
        rec_only_sha = _store_recovered_artifact(
            storage,
            job=job,
            scenario_key=target.execution_key,
            kind="recording_combined",
            content_type="audio/wav",
            payload=b"RIFFrec-only",
        )
        receipt_4 = _make_signed_receipt(
            attempt_4,
            target,
            receipt_status="failed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=45))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=51))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 6000,
                "turns": 0,
                "recording_artifacts": [],
            },
        )
        receipt_4["modality"] = "text"
        receipt_4["digest"] = canonical_digest(
            {key: value for key, value in receipt_4.items() if key != "digest"}
        )
        ingest_result_receipt(
            attempt_4,
            receipt_4,
            recovered_artifact_ids=[f"sha256:{rec_only_sha}"],
            replay_usage=False,
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt4_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt4_payload)
        assert attempt4_payload["final"] is True
        assert attempt4_payload["turns"] == []

        # Attempt 5 recovers BOTH a transcript and a tool_trace via offline recovery -> both are served.
        attempt_5 = _trigger_real_rerun()
        recovered_ts = (base_time + timedelta(seconds=60)).timestamp()
        recovered_transcript_sha = _store_recovered_artifact(
            storage,
            job=job,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Recovered user turn.",
                            "at": recovered_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Recovered agent turn.",
                            "at": recovered_ts + 1.5,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        recovered_trace_sha = _store_recovered_artifact(
            storage,
            job=job,
            scenario_key=target.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=(
                json.dumps(
                    {
                        "id": "tc-attempt5-recovered",
                        "name": "recovered_attempt5_tool",
                        "status": "ok",
                        "latency_ms": 75,
                        "arguments": {"attempt": 5},
                        "result": {"recovered": True},
                        "at": recovered_ts + 1.5,
                    }
                )
                + "\n"
            ).encode("utf-8"),
        )
        receipt_5 = _make_signed_receipt(
            attempt_5,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=60))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=68))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 8000,
                "turns": 2,
                "recording_artifacts": [],
            },
        )
        receipt_5["modality"] = "text"
        receipt_5["digest"] = canonical_digest(
            {key: value for key, value in receipt_5.items() if key != "digest"}
        )
        ingest_result_receipt(
            attempt_5,
            receipt_5,
            recovered_artifact_ids=[
                f"sha256:{recovered_transcript_sha}",
                f"sha256:{recovered_trace_sha}",
            ],
            replay_usage=False,
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt5_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt5_payload)
        assert attempt5_payload["final"] is True
        assert [turn["text"] for turn in attempt5_payload["turns"]] == [
            "Recovered user turn.",
            "Recovered agent turn.",
        ]
        assert [tc["name"] for tc in attempt5_payload["turns"][1]["tool_calls"]] == [
            "recovered_attempt5_tool"
        ]

        # Attempt 6 re-uploads the EXACT SAME tool_trace bytes as Attempt 1 (content-addressed dedup)
        # via ingest_artifact -> current attempt provenance succeeds and serves Attempt 6's tool call.
        attempt_6 = _trigger_real_rerun()
        attempt6_ts = (base_time + timedelta(seconds=80)).timestamp()
        attempt6_transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt_6,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Attempt 6 user turn.",
                            "at": attempt6_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Attempt 6 agent turn.",
                            "at": attempt6_ts + 1.0,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        _upload_hosted_artifact(
            storage,
            attempt=attempt_6,
            scenario_key=target.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=attempt1_trace_bytes,
        )
        receipt_6 = _make_signed_receipt(
            attempt_6,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=80))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=88))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 8000,
                "turns": 2,
                "transcript_artifact": f"sha256:{attempt6_transcript_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_6["modality"] = "text"
        receipt_6["digest"] = canonical_digest(
            {key: value for key, value in receipt_6.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_6, receipt_6, replay_usage=False)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            attempt6_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(attempt6_payload)
        assert attempt6_payload["final"] is True
        assert [turn["text"] for turn in attempt6_payload["turns"]] == [
            "Attempt 6 user turn.",
            "Attempt 6 agent turn.",
        ]
        assert [tc["name"] for tc in attempt6_payload["turns"][1]["tool_calls"]] == [
            "stale_attempt1_tool"
        ]

    def test_pre_migration_legacy_attempt_preserves_uploaded_tool_trace_on_first_delivery_and_duplicate_replay(
        self, auth_client, organization, workspace, monkeypatch, storage
    ):
        from simulate.temporal import client as temporal_client

        monkeypatch.setattr(
            temporal_client,
            "hosted_harness_gateway_workflow_running",
            lambda _job_id: False,
        )
        monkeypatch.setattr(
            temporal_client,
            "start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )

        job, attempt_1, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="legacy-pre-migration-trace"
        )
        # Post-migration attempts created by register_attempt initialize uploaded_tool_traces={}.
        assert attempt_1.uploaded_tool_traces == {}

        # Simulate an in-flight attempt created before migration 0143 (uploaded_tool_traces=NULL).
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_1.id).update(
            uploaded_tool_traces=None
        )
        attempt_1.refresh_from_db()
        assert attempt_1.uploaded_tool_traces is None

        target_a = executions[0]
        target_b = executions[1]
        call_a = target_a.call_execution
        call_b = target_b.call_execution
        base_time = timezone.now()
        base_ts = base_time.timestamp()

        # Pre-deploy upload for target_a (artifact row exists; attempt.uploaded_tool_traces stays NULL).
        transcript_a_sha = _store_recovered_artifact(
            storage,
            job=job,
            scenario_key=target_a.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Legacy caller turn A.",
                            "at": base_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Legacy agent turn A.",
                            "at": base_ts + 1.0,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        legacy_trace_a_sha = _store_recovered_artifact(
            storage,
            job=job,
            scenario_key=target_a.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=(
                json.dumps(
                    {
                        "id": "tc-legacy-a",
                        "name": "legacy_pre_deploy_tool_a",
                        "status": "ok",
                        "latency_ms": 80,
                        "arguments": {"k": "a"},
                        "result": {"ok": True},
                        "at": base_ts + 1.0,
                    }
                )
                + "\n"
            ).encode("utf-8"),
        )

        # Rolling deploy: target_b uploads AFTER deploy on the same legacy attempt (marks __partial__).
        transcript_b_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt_1,
            scenario_key=target_b.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Rolling caller turn B.",
                            "at": base_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Rolling agent turn B.",
                            "at": base_ts + 1.0,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        _upload_hosted_artifact(
            storage,
            attempt=attempt_1,
            scenario_key=target_b.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=(
                json.dumps(
                    {
                        "id": "tc-rolling-b",
                        "name": "rolling_post_deploy_tool_b",
                        "status": "ok",
                        "latency_ms": 60,
                        "arguments": {"k": "b"},
                        "result": {"ok": True},
                        "at": base_ts + 1.0,
                    }
                )
                + "\n"
            ).encode("utf-8"),
        )

        # (a) First receipt delivery for target_a preserves its pre-deploy tool_trace even though
        # target_b uploaded post-deploy on the same legacy attempt.
        receipt_a = _make_signed_receipt(
            attempt_1,
            target_a,
            receipt_status="passed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 2,
                "transcript_artifact": f"sha256:{transcript_a_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_a["modality"] = "text"
        receipt_a["digest"] = canonical_digest(
            {key: value for key, value in receipt_a.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_1, receipt_a, replay_usage=False)

        call_a.refresh_from_db()
        assert (call_a.call_metadata or {}).get("hosted_harness_artifacts", {}).get(
            "tool_trace", {}
        ).get("sha256") == legacy_trace_a_sha
        assert [
            item["name"]
            for item in ((call_a.provider_call_data or {}).get("livekit") or {}).get(
                "tool_calls", []
            )
        ] == ["legacy_pre_deploy_tool_a"]
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            payload_a = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_a.id)
            ).json()
        _assert_valid_evidence(payload_a)
        assert [tc["name"] for tc in payload_a["turns"][1]["tool_calls"]] == [
            "legacy_pre_deploy_tool_a"
        ]

        # target_b's post-deploy trace also works cleanly.
        receipt_b = _make_signed_receipt(
            attempt_1,
            target_b,
            receipt_status="passed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 2,
                "transcript_artifact": f"sha256:{transcript_b_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_b["modality"] = "text"
        receipt_b["digest"] = canonical_digest(
            {key: value for key, value in receipt_b.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_1, receipt_b, replay_usage=False)
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            payload_b = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_b.id)
            ).json()
        _assert_valid_evidence(payload_b)
        assert [tc["name"] for tc in payload_b["turns"][1]["tool_calls"]] == [
            "rolling_post_deploy_tool_b"
        ]

        # (b) Duplicate receipt replay on a pre-migration attempt (even with uploaded_tool_traces=NULL
        # and no attempt_id on hosted_harness_artifacts["tool_trace"]) preserves livekit.tool_calls.
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_1.id).update(
            uploaded_tool_traces=None
        )
        call_a.refresh_from_db()
        artifacts_a = dict(
            (call_a.call_metadata or {}).get("hosted_harness_artifacts") or {}
        )
        trace_meta_a = dict(artifacts_a["tool_trace"])
        trace_meta_a.pop("attempt_id", None)
        artifacts_a["tool_trace"] = trace_meta_a
        call_a.call_metadata = {
            **(call_a.call_metadata or {}),
            "hosted_harness_artifacts": artifacts_a,
        }
        call_a.save(update_fields=["call_metadata", "updated_at"])

        _replayed_receipt, created = ingest_result_receipt(
            attempt_1, receipt_a, replay_usage=False
        )
        assert created is False
        call_a.refresh_from_db()
        assert [
            item["name"]
            for item in ((call_a.provider_call_data or {}).get("livekit") or {}).get(
                "tool_calls", []
            )
        ] == ["legacy_pre_deploy_tool_a"]
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            replayed_payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_a.id)
            ).json()
        _assert_valid_evidence(replayed_payload)
        assert [tc["name"] for tc in replayed_payload["turns"][1]["tool_calls"]] == [
            "legacy_pre_deploy_tool_a"
        ]

        # (c) Suspended Attempt 1 upload finishing AFTER a replacement legacy Attempt 2 starts:
        # ingest_artifact re-validates attempt currency under final locks and fences Attempt 1
        # (never inserting the artifact or recording uploaded_tool_traces), and Attempt 2's receipt
        # cannot inherit Attempt 1's trace (nor any unverified created_at >= attempt_2.created_at row).
        suspended_trace_bytes = (
            json.dumps(
                {
                    "id": "tc-attempt1-suspended",
                    "name": "suspended_attempt1_tool",
                    "status": "ok",
                    "latency_ms": 95,
                    "arguments": {"race": True},
                    "result": {"ok": True},
                    "at": base_ts + 1.5,
                }
            )
            + "\n"
        ).encode("utf-8")
        suspended_trace_sha = hashlib.sha256(suspended_trace_bytes).hexdigest()
        replacement_holder: dict[str, HostedHarnessAttempt] = {}
        original_put_object = storage.put_object

        def _suspend_and_register_legacy_attempt_2(
            bucket_name, object_name, data, length, content_type=None, metadata=None
        ):
            original_put_object(
                bucket_name,
                object_name,
                data,
                length,
                content_type=content_type,
                metadata=metadata,
            )
            if (
                suspended_trace_sha in object_name
                and "attempt_2" not in replacement_holder
            ):
                HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                    state=HostedHarnessJob.State.COMPLETED,
                    current_stage="completed",
                    terminal_at=timezone.now(),
                )
                TestExecutionModel.no_workspace_objects.filter(
                    id=job.test_execution_id
                ).update(
                    status=TestExecutionModel.ExecutionStatus.COMPLETED,
                    completed_at=timezone.now(),
                )
                job.refresh_from_db()
                job.test_execution.refresh_from_db()
                with override_settings(HARNESS_PUBLIC_BASE_URL=BASE_URL):
                    rerun_calls_in_run(job.test_execution, [call_a.id])
                next_attempt = register_attempt(
                    job.id, endpoint_base_url=BASE_URL
                ).attempt
                HostedHarnessAttempt.no_workspace_objects.filter(
                    id=next_attempt.id
                ).update(uploaded_tool_traces=None)
                next_attempt.refresh_from_db()
                replacement_holder["attempt_2"] = next_attempt

        monkeypatch.setattr(
            storage, "put_object", _suspend_and_register_legacy_attempt_2
        )
        with pytest.raises(HostedHarnessError) as exc_info:
            ingest_artifact(
                attempt_1,
                digest=suspended_trace_sha,
                kind="tool_trace",
                size=len(suspended_trace_bytes),
                content_type="application/x-ndjson",
                scenario_key=target_a.execution_key,
                stream=io.BytesIO(suspended_trace_bytes),
            )
        monkeypatch.setattr(storage, "put_object", original_put_object)
        assert exc_info.value.code == "attempt_superseded"
        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert not HostedHarnessArtifact.no_workspace_objects.filter(
            job=job, sha256=suspended_trace_sha
        ).exists()

        attempt_2 = replacement_holder["attempt_2"]
        # Even if a pre-deploy unverified tool_trace row existed with created_at >= attempt_2.created_at,
        # Attempt 2 (legacy, no upload/recovery/manifest provenance) must NOT inherit it.
        unverified_late_sha = _store_recovered_artifact(
            storage,
            job=job,
            scenario_key=target_a.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=suspended_trace_bytes,
        )
        HostedHarnessArtifact.no_workspace_objects.filter(
            job=job, sha256=unverified_late_sha
        ).update(created_at=attempt_2.created_at + timedelta(seconds=1))

        receipt_a2 = _make_signed_receipt(
            attempt_2,
            target_a,
            receipt_status="passed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=30))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=38))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 8000,
                "turns": 2,
                "transcript_artifact": f"sha256:{transcript_a_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_a2["modality"] = "text"
        receipt_a2["digest"] = canonical_digest(
            {key: value for key, value in receipt_a2.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_2, receipt_a2, replay_usage=False)
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            payload_a2 = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_a.id)
            ).json()
        _assert_valid_evidence(payload_a2)
        assert all(turn["tool_calls"] == [] for turn in payload_a2["turns"])

        # (d) Legacy Attempt 3 (uploaded_tool_traces=NULL) with verified manifest provenance for
        # attempt_3 preserves its trace on first delivery AND duplicate replay.
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            current_stage="completed",
            terminal_at=timezone.now(),
        )
        TestExecutionModel.no_workspace_objects.filter(id=job.test_execution_id).update(
            status=TestExecutionModel.ExecutionStatus.COMPLETED,
            completed_at=timezone.now(),
        )
        job.refresh_from_db()
        job.test_execution.refresh_from_db()
        with override_settings(HARNESS_PUBLIC_BASE_URL=BASE_URL):
            rerun_calls_in_run(job.test_execution, [call_a.id])
        attempt_3 = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_3.id).update(
            uploaded_tool_traces=None
        )
        legacy_trace_a3_sha = _store_recovered_artifact(
            storage,
            job=job,
            scenario_key=target_a.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=(
                json.dumps(
                    {
                        "id": "tc-legacy-a3",
                        "name": "legacy_attempt3_tool",
                        "status": "ok",
                        "latency_ms": 55,
                        "arguments": {"attempt": 3},
                        "result": {"ok": True},
                        "at": base_ts + 1.0,
                    }
                )
                + "\n"
            ).encode("utf-8"),
        )
        manifest_body = {
            "entries": [
                {
                    "artifact_id": f"sha256:{legacy_trace_a3_sha}",
                    "kind": "tool_trace",
                    "scenario_key": target_a.execution_key,
                }
            ]
        }
        HostedHarnessManifest.no_workspace_objects.create(
            attempt=attempt_3,
            digest=canonical_digest(manifest_body),
            complete=True,
            body=manifest_body,
        )
        receipt_a3 = _make_signed_receipt(
            attempt_3,
            target_a,
            receipt_status="passed",
            call_payload={
                "started_at": (base_time + timedelta(seconds=60))
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=68))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 8000,
                "turns": 2,
                "transcript_artifact": f"sha256:{transcript_a_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_a3["modality"] = "text"
        receipt_a3["digest"] = canonical_digest(
            {key: value for key, value in receipt_a3.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_3, receipt_a3, replay_usage=False)
        ingest_result_receipt(attempt_3, receipt_a3, replay_usage=False)
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            payload_a3 = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_a.id)
            ).json()
        _assert_valid_evidence(payload_a3)
        assert [tc["name"] for tc in payload_a3["turns"][1]["tool_calls"]] == [
            "legacy_attempt3_tool"
        ]

    def test_fenced_upload_never_deletes_replacement_attempts_same_digest_object(
        self, auth_client, organization, workspace, monkeypatch, storage
    ):
        from simulate.temporal import client as temporal_client

        monkeypatch.setattr(
            temporal_client,
            "hosted_harness_gateway_workflow_running",
            lambda _job_id: False,
        )
        monkeypatch.setattr(
            temporal_client,
            "start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )

        job, attempt_1, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="fenced-same-digest"
        )
        target = executions[0]
        call_execution = target.call_execution
        base_time = timezone.now()
        base_ts = base_time.timestamp()

        shared_trace_bytes = (
            json.dumps(
                {
                    "id": "tc-shared-digest",
                    "name": "shared_digest_tool",
                    "status": "ok",
                    "latency_ms": 42,
                    "arguments": {"shared": True},
                    "result": {"ok": True},
                    "at": base_ts + 1.0,
                }
            )
            + "\n"
        ).encode("utf-8")
        shared_trace_sha = hashlib.sha256(shared_trace_bytes).hexdigest()
        replacement_holder: dict[str, HostedHarnessAttempt] = {}
        attempt_2_uploaded = False
        removed_keys: list[str] = []
        original_put_object = storage.put_object

        def _upload_attempt_2_same_digest():
            nonlocal attempt_2_uploaded
            if attempt_2_uploaded:
                return
            attempt_2_uploaded = True
            ingest_artifact(
                replacement_holder["attempt_2"],
                digest=shared_trace_sha,
                kind="tool_trace",
                size=len(shared_trace_bytes),
                content_type="application/x-ndjson",
                scenario_key=target.execution_key,
                stream=io.BytesIO(shared_trace_bytes),
            )

        def _remove_object(_bucket_name, object_name):
            if "attempt_2" in replacement_holder:
                _upload_attempt_2_same_digest()
            removed_keys.append(object_name)
            storage.objects.pop(object_name, None)

        monkeypatch.setattr(storage, "remove_object", _remove_object, raising=False)

        def _supersede_attempt_before_final_tx(
            bucket_name, object_name, data, length, content_type=None, metadata=None
        ):
            original_put_object(
                bucket_name,
                object_name,
                data,
                length,
                content_type=content_type,
                metadata=metadata,
            )
            if (
                shared_trace_sha in object_name
                and "attempt_2" not in replacement_holder
            ):
                HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                    state=HostedHarnessJob.State.COMPLETED,
                    current_stage="completed",
                    terminal_at=timezone.now(),
                )
                TestExecutionModel.no_workspace_objects.filter(
                    id=job.test_execution_id
                ).update(
                    status=TestExecutionModel.ExecutionStatus.COMPLETED,
                    completed_at=timezone.now(),
                )
                job.refresh_from_db()
                job.test_execution.refresh_from_db()
                with override_settings(HARNESS_PUBLIC_BASE_URL=BASE_URL):
                    rerun_calls_in_run(job.test_execution, [call_execution.id])
                replacement_holder["attempt_2"] = register_attempt(
                    job.id, endpoint_base_url=BASE_URL
                ).attempt

        monkeypatch.setattr(storage, "put_object", _supersede_attempt_before_final_tx)
        with pytest.raises(HostedHarnessError) as exc_info:
            ingest_artifact(
                attempt_1,
                digest=shared_trace_sha,
                kind="tool_trace",
                size=len(shared_trace_bytes),
                content_type="application/x-ndjson",
                scenario_key=target.execution_key,
                stream=io.BytesIO(shared_trace_bytes),
            )
        monkeypatch.setattr(storage, "put_object", original_put_object)

        assert exc_info.value.code == "attempt_superseded"
        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert removed_keys == []
        assert not HostedHarnessArtifact.no_workspace_objects.filter(
            job=job, sha256=shared_trace_sha
        ).exists()

        _upload_attempt_2_same_digest()
        attempt_2 = replacement_holder["attempt_2"]
        artifact = HostedHarnessArtifact.no_workspace_objects.get(
            job=job, sha256=shared_trace_sha
        )
        assert (
            storage.get_object("bucket", artifact.object_key).read()
            == shared_trace_bytes
        )

        transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt_2,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Attempt 2 caller turn.",
                            "at": base_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Attempt 2 agent turn.",
                            "at": base_ts + 1.0,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        receipt_2 = _make_signed_receipt(
            attempt_2,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 2,
                "transcript_artifact": f"sha256:{transcript_sha}",
                "recording_artifacts": [],
            },
        )
        receipt_2["modality"] = "text"
        receipt_2["digest"] = canonical_digest(
            {key: value for key, value in receipt_2.items() if key != "digest"}
        )
        ingest_result_receipt(attempt_2, receipt_2, replay_usage=False)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            payload = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            ).json()
        _assert_valid_evidence(payload)
        assert payload["final"] is True
        assert [tc["name"] for tc in payload["turns"][1]["tool_calls"]] == [
            "shared_digest_tool"
        ]

    def test_recorded_tool_error_merges_into_existing_pending_inline_tool_call(
        self, auth_client, organization, workspace, storage
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="tool-merge-pending"
        )
        target = executions[0]
        call_execution = target.call_execution
        base_time = timezone.now()
        base_ts = base_time.timestamp()

        # Turn 1 holds an inline pending tool call; Turn 2 is a later agent turn so we also
        # assert the merged outcome stays on Turn 1 (preserving original turn placement).
        transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Please refund invoice INV-99.",
                            "at": base_ts,
                        },
                        {
                            "role": "assistant",
                            "content": "Processing your refund now.",
                            "at": base_ts + 0.5,
                            "tool_calls": [
                                {
                                    "id": "tc-merge-1",
                                    "name": "charge_refund",
                                    "status": LiveToolCallStatus.PENDING.value,
                                    "latency_ms": None,
                                    "args_preview": '{"invoice_id":"INV-99"}',
                                    "result_preview": "",
                                }
                            ],
                        },
                        {
                            "role": "assistant",
                            "content": "Sorry, that failed.",
                            "at": base_ts + 2.0,
                        },
                    ]
                }
            ).encode("utf-8"),
        )
        _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=(
                json.dumps(
                    {
                        "id": "tc-merge-1",
                        "name": "charge_refund",
                        "status": "error",
                        "latency_ms": 240,
                        "arguments": {"invoice_id": "INV-99"},
                        "error": "billing gateway returned 502",
                        "at": base_ts + 0.5,
                    }
                )
                + "\n"
            ).encode("utf-8"),
        )
        receipt = _make_signed_receipt(
            attempt,
            target,
            receipt_status="failed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=8))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 8000,
                "turns": 3,
                "transcript_artifact": f"sha256:{transcript_sha}",
                "recording_artifacts": [],
            },
        )
        receipt["modality"] = "text"
        receipt["digest"] = canonical_digest(
            {key: value for key, value in receipt.items() if key != "digest"}
        )
        ingest_result_receipt(attempt, receipt, replay_usage=False)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["final"] is True
        assert len(payload["turns"]) == 3
        # Merged in place on turn 1 (not duplicated, not moved to turn 2).
        assert payload["turns"][2]["tool_calls"] == []
        assert len(payload["turns"][1]["tool_calls"]) == 1
        merged_tool = payload["turns"][1]["tool_calls"][0]
        assert merged_tool["id"] == "tc-merge-1"
        assert merged_tool["status"] == LiveToolCallStatus.ERROR.value
        assert merged_tool["latency_ms"] == 240
        assert merged_tool["result_preview"] == "billing gateway returned 502"

    def test_world_actor_actions_are_separated_from_agent_tool_calls_with_actor_attribution(
        self, auth_client, organization, workspace, storage
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="world-actor-sep"
        )
        target = executions[0]
        call_execution = target.call_execution
        base_time = timezone.now()
        base_ts = base_time.timestamp()

        # Pass transcript, call_actors (resolved/summary/events), world_actors.actions, and tool_trace
        # through real receipt ingestion — no synthetic call_metadata keys.
        transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Please refund and cancel shipment.",
                            "started_speaking_at": base_ts,
                            "stopped_speaking_at": base_ts + 1.0,
                        },
                        {
                            "role": "assistant",
                            "content": "Submitting your refund for manager approval.",
                            "started_speaking_at": base_ts + 1.2,
                            "stopped_speaking_at": base_ts + 2.5,
                        },
                        {
                            "role": "actor",
                            "actor": "finance_mgr",
                            "name": "Finance Manager",
                            "content": "I have approved the refund.",
                            "started_speaking_at": base_ts + 2.8,
                            "stopped_speaking_at": base_ts + 3.4,
                        },
                    ],
                    "call_actors": {
                        "resolved": [
                            {
                                "id": "finance_mgr",
                                "name": "Finance Manager",
                                "role": "finance",
                                "channel": "audio_handoff",
                            },
                            {
                                "id": "warehouse_ops",
                                "name": "Warehouse Ops",
                                "role": "warehouse",
                                "channel": "world",
                            },
                        ],
                        "summary": [
                            {
                                "actor": "billing_auditor",
                                "name": "Billing Auditor",
                                "triggered": True,
                                "delivered": 0,
                            }
                        ],
                        "events": [
                            {
                                "actor": "compliance_bot",
                                "name": "Compliance Bot",
                                "kind": "acted",
                                "at": base_ts + 6.0,
                            }
                        ],
                    },
                    "world_actors": {
                        "actions": [
                            {
                                "action_id": "wa-finance-1",
                                "actor_id": "finance_mgr",
                                "actor_name": "Finance Manager",
                                "name": "approve_refund",
                                "outcome": "committed",
                                "arguments": {"ticket_id": "APR-1"},
                                "result": {"approved": True},
                                "at": base_ts + 3.0,
                            },
                            {
                                "action_id": "wa-warehouse-1",
                                "actor_id": "warehouse_ops",
                                "name": "hold_shipment",
                                "ok": False,
                                "refused": True,
                                "outcome": "refused",
                                "refusal_code": "already_dispatched",
                                "at": base_ts + 4.5,
                            },
                            {
                                "action_id": "wa-billing-1",
                                "actor_id": "billing_auditor",
                                "name": "flag_ledger",
                                "outcome": "committed",
                                "at": base_ts + 5.2,
                            },
                            {
                                "action_id": "wa-compliance-1",
                                "actor_id": "compliance_bot",
                                "name": "log_audit_entry",
                                "outcome": "committed",
                                "at": base_ts + 6.0,
                            },
                        ]
                    },
                }
            ).encode("utf-8"),
        )
        _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="tool_trace",
            content_type="application/x-ndjson",
            payload=(
                json.dumps(
                    {
                        "id": "tc-agent-1",
                        "name": "request_refund_approval",
                        "status": "ok",
                        "latency_ms": 90,
                        "arguments": {"amount": 250},
                        "result": {"ticket_id": "APR-1"},
                        "at": base_ts + 1.2,
                    }
                )
                + "\n"
            ).encode("utf-8"),
        )
        receipt = _make_signed_receipt(
            attempt,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=12))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 12000,
                "turns": 3,
                "transcript_artifact": f"sha256:{transcript_sha}",
                "recording_artifacts": [],
            },
        )
        receipt["modality"] = "voice"
        receipt["digest"] = canonical_digest(
            {key: value for key, value in receipt.items() if key != "digest"}
        )
        ingest_result_receipt(attempt, receipt, replay_usage=False)
        call_execution.refresh_from_db()
        assert set(
            (call_execution.call_metadata or {}).get("harness_call_actors", {}).keys()
        ) == {"resolved", "summary", "events"}

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, call_execution.id)
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["final"] is True

        # Agent turn carries ONLY the agent's own tool call — never any world-actor action.
        agent_turns = [
            turn
            for turn in payload["turns"]
            if turn["role"] == LiveTurnRole.AGENT.value
        ]
        assert len(agent_turns) == 1
        assert [tc["name"] for tc in agent_turns[0]["tool_calls"]] == [
            "request_refund_approval"
        ]

        # Finance Manager's action stays attributed to Finance Manager's spoken actor turn (role=caller).
        finance_turns = [
            turn
            for turn in payload["turns"]
            if turn["participant"] == "Finance Manager"
        ]
        assert len(finance_turns) == 1
        assert finance_turns[0]["role"] == LiveTurnRole.CALLER.value
        assert [tc["name"] for tc in finance_turns[0]["tool_calls"]] == [
            "approve_refund"
        ]
        assert finance_turns[0]["tool_calls"][0]["id"] == "wa-finance-1"

        # Silent world actors without actor_name resolve display names from resolved/summary/events.
        warehouse_turns = [
            turn for turn in payload["turns"] if turn["participant"] == "Warehouse Ops"
        ]
        assert len(warehouse_turns) == 1
        assert warehouse_turns[0]["role"] == LiveTurnRole.SYSTEM.value
        assert warehouse_turns[0]["tool_calls"][0]["id"] == "wa-warehouse-1"
        assert warehouse_turns[0]["tool_calls"][0]["name"] == "hold_shipment"
        assert (
            warehouse_turns[0]["tool_calls"][0]["status"]
            == LiveToolCallStatus.ERROR.value
        )
        assert (
            warehouse_turns[0]["tool_calls"][0]["result_preview"]
            == "already_dispatched"
        )

        billing_turns = [
            turn
            for turn in payload["turns"]
            if turn["participant"] == "Billing Auditor"
        ]
        assert len(billing_turns) == 1
        assert billing_turns[0]["role"] == LiveTurnRole.SYSTEM.value
        assert [tc["name"] for tc in billing_turns[0]["tool_calls"]] == ["flag_ledger"]

        compliance_turns = [
            turn for turn in payload["turns"] if turn["participant"] == "Compliance Bot"
        ]
        assert len(compliance_turns) == 1
        assert compliance_turns[0]["role"] == LiveTurnRole.SYSTEM.value
        assert [tc["name"] for tc in compliance_turns[0]["tool_calls"]] == [
            "log_audit_entry"
        ]
        assert [turn["turn"] for turn in payload["turns"]] == list(
            range(len(payload["turns"]))
        )

    def test_interleaved_receipt_commit_between_call_lookup_and_receipt_lookup_returns_consistent_evidence(
        self, organization, workspace, monkeypatch, storage
    ):
        from simulate.selectors import live_trial_evidence as module

        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="interleave-snapshot"
        )
        target = executions[0]
        base_time = timezone.now()

        # Pre-receipt live turns exist and caller already loaded pre-receipt CallExecution.
        ingest_event_batch(
            attempt,
            [
                _make_signed_event(
                    attempt,
                    sequence=1,
                    event_type=LiveViewEventType.SCENARIO_STARTED.value,
                    stage="running",
                    payload={"scenario_key": target.execution_key},
                    emitted_at=base_time,
                ),
                _make_signed_event(
                    attempt,
                    sequence=2,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=target.execution_key,
                        turn=0,
                        text="Live draft before commit.",
                    ),
                    emitted_at=base_time + timedelta(seconds=1),
                ),
            ],
        )
        pre_receipt_call = scoped_live_trial_call(
            execution=job.test_execution,
            call_execution_id=target.call_execution_id,
        )
        assert pre_receipt_call is not None
        assert "hosted_harness_receipt" not in (pre_receipt_call.call_metadata or {})

        # Prepare a complete receipt + uploaded recording artifact to commit right between
        # the caller's CallExecution lookup and the selector's receipt lookup.
        base_ts = base_time.timestamp()
        transcript_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="transcript",
            payload=json.dumps(
                {
                    "messages": [
                        {
                            "role": "assistant",
                            "content": "Committed final transcript.",
                            "started_speaking_at": base_ts,
                            "stopped_speaking_at": base_ts + 2.0,
                        }
                    ]
                }
            ).encode("utf-8"),
        )
        rec_sha = _upload_hosted_artifact(
            storage,
            attempt=attempt,
            scenario_key=target.execution_key,
            kind="recording_combined",
            content_type="audio/wav",
            payload=b"RIFFinterleaved",
        )
        receipt_body = _make_signed_receipt(
            attempt,
            target,
            receipt_status="passed",
            call_payload={
                "started_at": base_time.isoformat().replace("+00:00", "Z"),
                "ended_at": (base_time + timedelta(seconds=25))
                .isoformat()
                .replace("+00:00", "Z"),
                "duration_ms": 25000,
                "turns": 1,
                "transcript_artifact": f"sha256:{transcript_sha}",
                "recording_artifacts": [f"sha256:{rec_sha}"],
            },
            sub_goals=[
                {
                    "name": "Interleaved subgoal",
                    "held": True,
                    "verdict": "pass",
                    "judged": False,
                }
            ],
        )
        receipt_body["modality"] = "voice"
        receipt_body["evaluations"] = [
            {
                "name": "Interleaved metric",
                "kind": "metric",
                "score": 0.88,
                "reason": "Consistent post-commit score.",
            }
        ]
        receipt_body["digest"] = canonical_digest(
            {key: value for key, value in receipt_body.items() if key != "digest"}
        )

        original_loader = module._load_current_trial_receipt
        interleaved_once = {"done": False}

        def _commit_receipt_before_lookup(
            *, job, harness_execution, registration, scenario_key
        ):
            if not interleaved_once["done"]:
                interleaved_once["done"] = True
                ingest_result_receipt(attempt, receipt_body, replay_usage=False)
            return original_loader(
                job=job,
                harness_execution=harness_execution,
                registration=registration,
                scenario_key=scenario_key,
            )

        monkeypatch.setattr(
            module, "_load_current_trial_receipt", _commit_receipt_before_lookup
        )

        evidence = get_live_trial_evidence(job.test_execution, pre_receipt_call)
        _assert_valid_evidence(evidence)
        assert evidence["final"] is True
        # Must reflect freshly reloaded CallExecution metadata/evals/recording alongside transcript!
        assert [turn["text"] for turn in evidence["turns"]] == [
            "Committed final transcript."
        ]
        assert [goal["name"] for goal in evidence["subgoals"]] == [
            "Interleaved subgoal"
        ]
        assert any(
            item["name"] == "Interleaved metric"
            and item["score"] == pytest.approx(0.88)
            for item in evidence["evals"]
        )
        assert evidence["recording"] is not None
        assert evidence["recording"]["combined_url"] is not None
        assert evidence["recording"]["duration_ms"] == 25000


@pytest.mark.django_db
class TestLiveTrialEvidenceAccessAndPerformance:
    def test_mismatched_unknown_and_deleted_call_execution_return_404(
        self, auth_client, organization, workspace
    ):
        job_a, _attempt_a, execs_a = _create_vapi_running_job(
            organization, workspace, key_prefix="mismatch-a"
        )
        job_b, _attempt_b, execs_b = _create_vapi_running_job(
            organization, workspace, key_prefix="mismatch-b"
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            # Call from Run B requested under Run A -> 404.
            mismatched = auth_client.get(
                _trial_evidence_url(
                    job_a.test_execution_id, execs_b[0].call_execution_id
                )
            )
            assert mismatched.status_code == status.HTTP_404_NOT_FOUND
            assert mismatched.json()["code"] == "not_found"

            # Random unknown call UUID -> 404.
            unknown = auth_client.get(
                _trial_evidence_url(job_a.test_execution_id, uuid.uuid4())
            )
            assert unknown.status_code == status.HTTP_404_NOT_FOUND
            assert unknown.json()["code"] == "not_found"

            # Soft-deleted call -> 404.
            deleted_call = execs_a[0].call_execution
            deleted_call.deleted = True
            deleted_call.save(update_fields=["deleted", "updated_at"])
            deleted_resp = auth_client.get(
                _trial_evidence_url(job_a.test_execution_id, deleted_call.id)
            )
            assert deleted_resp.status_code == status.HTTP_404_NOT_FOUND
            assert deleted_resp.json()["code"] == "not_found"

    def test_cross_org_cross_workspace_viewer_and_flag_off_access(
        self, auth_client, organization, workspace, user
    ):
        from accounts.tests.test_rbac_regressions import _viewer_client

        job, _attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="access-scope"
        )
        url = _trial_evidence_url(
            job.test_execution_id, executions[0].call_execution_id
        )

        # Flag off -> 404 live_view_disabled.
        with override_settings(
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        ):
            disabled = auth_client.get(url)
            assert disabled.status_code == status.HTTP_404_NOT_FOUND
            assert disabled.json()["code"] == "live_view_disabled"

        # Viewer in same org & workspace -> 200 allowed.
        viewer = _viewer_client(organization, workspace)
        with override_settings(
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
        ):
            viewer_resp = viewer.get(url)
            assert viewer_resp.status_code == status.HTTP_200_OK
            _assert_valid_evidence(viewer_resp.json())

        # Cross-org -> 404 not_found.
        other_org = Organization.objects.create(name="Other Trial Org")
        other_user = User.objects.create_user(
            email=f"other-trial-{uuid.uuid4().hex[:8]}@example.com",
            password="test-password-123",
            organization=other_org,
        )
        other_workspace = Workspace.objects.create(
            name="Other Trial Workspace",
            organization=other_org,
            created_by=other_user,
            is_default=True,
        )
        other_org_client = WorkspaceAwareAPIClient()
        other_org_client.force_authenticate(user=other_user)
        other_org_client.set_workspace(other_workspace)

        # Cross-workspace in same org -> 404 not_found.
        isolated_workspace = Workspace.objects.create(
            name="Isolated Trial Workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        other_ws_client = WorkspaceAwareAPIClient()
        other_ws_client.force_authenticate(user=user)
        other_ws_client.set_workspace(isolated_workspace)

        try:
            with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
                cross_org_resp = other_org_client.get(url)
                assert cross_org_resp.status_code == status.HTTP_404_NOT_FOUND
                assert cross_org_resp.json()["code"] == "not_found"

                cross_ws_resp = other_ws_client.get(url)
                assert cross_ws_resp.status_code == status.HTTP_404_NOT_FOUND
                assert cross_ws_resp.json()["code"] == "not_found"
        finally:
            other_org_client.stop_workspace_injection()
            other_ws_client.stop_workspace_injection()

    def test_o1_bounded_sql_queries_and_strictly_read_only_live_and_final(
        self, organization, workspace, storage
    ):
        # 1) Live mode: 2 turns vs 20 turns must execute the exact same bounded O(1) SQL count.
        job_small, attempt_small, execs_small = _create_vapi_running_job(
            organization, workspace, key_prefix="o1-small"
        )
        job_large, attempt_large, execs_large = _create_vapi_running_job(
            organization, workspace, key_prefix="o1-large"
        )
        ingest_event_batch(
            attempt_small,
            [
                _make_signed_event(
                    attempt_small,
                    sequence=idx + 1,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=execs_small[0].execution_key,
                        turn=idx,
                        text=f"Small turn {idx}",
                    ),
                )
                for idx in range(2)
            ],
        )
        ingest_event_batch(
            attempt_large,
            [
                _make_signed_event(
                    attempt_large,
                    sequence=idx + 1,
                    event_type=LiveViewEventType.SCENARIO_TURN.value,
                    stage="running",
                    payload=_make_turn_payload(
                        scenario_key=execs_large[0].execution_key,
                        turn=idx,
                        text=f"Large turn {idx}",
                    ),
                )
                for idx in range(20)
            ],
        )

        with CaptureQueriesContext(connection) as small_live_ctx:
            small_call = scoped_live_trial_call(
                execution=job_small.test_execution,
                call_execution_id=execs_small[0].call_execution_id,
            )
            assert small_call is not None
            small_live = get_live_trial_evidence(job_small.test_execution, small_call)
        with CaptureQueriesContext(connection) as large_live_ctx:
            large_call = scoped_live_trial_call(
                execution=job_large.test_execution,
                call_execution_id=execs_large[0].call_execution_id,
            )
            assert large_call is not None
            large_live = get_live_trial_evidence(job_large.test_execution, large_call)

        assert len(small_live["turns"]) == 2
        assert len(large_live["turns"]) == 20
        assert len(small_live_ctx) == len(large_live_ctx)
        assert len(large_live_ctx) <= 8

        # 2) Final mode: 2 transcript rows vs 20 transcript rows must also be O(1) SQL queries.
        for _job, attempt, exec_item, turn_total in (
            (job_small, attempt_small, execs_small[0], 2),
            (job_large, attempt_large, execs_large[0], 20),
        ):
            started_at = timezone.now()
            base_ts = started_at.timestamp()
            transcript_sha = _upload_hosted_artifact(
                storage,
                attempt=attempt,
                scenario_key=exec_item.execution_key,
                kind="transcript",
                payload=json.dumps(
                    {
                        "messages": [
                            {
                                "role": "user" if idx % 2 == 0 else "assistant",
                                "content": f"Final turn {idx}",
                                "started_speaking_at": base_ts + idx,
                                "stopped_speaking_at": base_ts + idx + 0.8,
                            }
                            for idx in range(turn_total)
                        ]
                    }
                ).encode("utf-8"),
            )
            receipt = _make_signed_receipt(
                attempt,
                exec_item,
                receipt_status="passed",
                call_payload={
                    "started_at": started_at.isoformat().replace("+00:00", "Z"),
                    "ended_at": (started_at + timedelta(seconds=30))
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "duration_ms": 30000,
                    "turns": turn_total,
                    "transcript_artifact": f"sha256:{transcript_sha}",
                    "recording_artifacts": [],
                },
                sub_goals=[
                    {
                        "name": f"Subgoal {idx}",
                        "held": True,
                        "verdict": "pass",
                        "judged": False,
                    }
                    for idx in range(turn_total)
                ],
            )
            receipt["modality"] = "voice"
            receipt["evaluations"] = [
                {
                    "name": f"Metric {idx}",
                    "kind": "metric",
                    "score": 0.9,
                }
                for idx in range(turn_total)
            ]
            receipt["digest"] = canonical_digest(
                {key: value for key, value in receipt.items() if key != "digest"}
            )
            ingest_result_receipt(attempt, receipt, replay_usage=False)

        with CaptureQueriesContext(connection) as small_final_ctx:
            small_call_final = scoped_live_trial_call(
                execution=job_small.test_execution,
                call_execution_id=execs_small[0].call_execution_id,
            )
            assert small_call_final is not None
            small_final = get_live_trial_evidence(
                job_small.test_execution, small_call_final
            )
        with CaptureQueriesContext(connection) as large_final_ctx:
            large_call_final = scoped_live_trial_call(
                execution=job_large.test_execution,
                call_execution_id=execs_large[0].call_execution_id,
            )
            assert large_call_final is not None
            large_final = get_live_trial_evidence(
                job_large.test_execution, large_call_final
            )

        assert small_final["final"] is True
        assert large_final["final"] is True
        assert len(small_final["turns"]) == 2
        assert len(large_final["turns"]) == 20
        assert len(small_final_ctx) == len(large_final_ctx)
        assert len(large_final_ctx) <= 8

        # Strictly read-only: zero mutating SQL statements across both live and final reads.
        all_sql = [
            entry["sql"]
            for ctx in (
                small_live_ctx,
                large_live_ctx,
                small_final_ctx,
                large_final_ctx,
            )
            for entry in ctx.captured_queries
        ]
        for statement in all_sql:
            normalized = statement.lstrip().upper()
            assert not normalized.startswith(("INSERT", "UPDATE", "DELETE")), statement


def test_consistent_live_trial_read_uses_repeatable_read_only_in_autocommit(
    monkeypatch,
):
    from contextlib import contextmanager

    from simulate.selectors import live_trial_evidence as module

    executed_sql: list[str] = []

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql: str) -> None:
            executed_sql.append(sql)

    class _FakeConnection:
        vendor = "postgresql"
        in_atomic_block = False

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    atomic_entered = {"count": 0}

    @contextmanager
    def _fake_atomic():
        atomic_entered["count"] += 1
        yield

    monkeypatch.setattr(module, "connection", _FakeConnection())
    monkeypatch.setattr(module.transaction, "atomic", _fake_atomic)

    with module.consistent_live_trial_read():
        pass

    assert atomic_entered["count"] == 1
    assert executed_sql == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"]


@pytest.fixture(autouse=True)
def _enable_live_view_flag(settings):
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
