"""Tests for per-trial live evidence selector and GET .../live/trials/{call_execution_id}/."""

from __future__ import annotations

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
    CallExecution,
    CallTranscript,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    SimulateEvalConfig,
)
from simulate.selectors.live_run import get_live_run_snapshot
from simulate.selectors.live_trial_evidence import (
    get_live_trial_evidence,
    scoped_live_trial_call,
)
from simulate.serializers.live_view import LiveTrialEvidenceResponseSerializer
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness import RERUN_EXECUTION_KEYS, register_attempt
from simulate.services.hosted_harness_ingestion import (
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.services.live_listen_cache import store_listen_url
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
    job.state = HostedHarnessJob.State.RUNNING
    job.current_stage = "running"
    job.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    attempt = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=job)
        .select_related("call_execution", "source_scenario")
        .order_by("execution_key")
    )
    return job, attempt, executions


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
            "url": None,
            "reason": LiveListenUnavailableReason.UNAVAILABLE.value,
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
        # Also populate the listen cache directly to verify LV-B5 never reads it.
        store_listen_url(
            execution_id=job.test_execution_id,
            scenario_key=target.execution_key,
            listen_url=secret_url,
            provider=CallMonitorProvider.VAPI.value,
        )

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                _trial_evidence_url(job.test_execution_id, target.call_execution_id)
            )
        assert response.status_code == status.HTTP_200_OK
        body_text = response.content.decode("utf-8")
        assert "topsecret999" not in body_text
        assert "wss://" not in body_text
        payload = response.json()
        _assert_valid_evidence(payload)
        assert payload["listen"]["available"] is False
        assert payload["listen"]["url"] is None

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

    def test_listen_stub_reports_accurate_reasons_without_leaking_urls(
        self, auth_client, organization, workspace
    ):
        job, attempt, executions = _create_vapi_running_job(
            organization, workspace, key_prefix="listen-reasons"
        )
        target = executions[0]
        url = _trial_evidence_url(job.test_execution_id, target.call_execution_id)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            # Queued Vapi trial -> not_connected.
            queued = auth_client.get(url).json()
            _assert_valid_evidence(queued)
            assert queued["listen"] == {
                "available": False,
                "url": None,
                "reason": LiveListenUnavailableReason.NOT_CONNECTED.value,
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
                "url": None,
                "reason": LiveListenUnavailableReason.CALL_ENDED.value,
            }

        # Non-Vapi running trial -> provider_unsupported.
        job.payload = {
            **(job.payload or {}),
            "agent": {"connector": LiveAgentConnector.RETELL.value},
        }
        job.save(update_fields=["payload", "updated_at"])
        retell_target = executions[1]
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            retell_payload = auth_client.get(
                _trial_evidence_url(
                    job.test_execution_id, retell_target.call_execution_id
                )
            ).json()
            _assert_valid_evidence(retell_payload)
            assert retell_payload["listen"] == {
                "available": False,
                "url": None,
                "reason": LiveListenUnavailableReason.PROVIDER_UNSUPPORTED.value,
            }


@pytest.mark.django_db
class TestLiveTrialEvidenceReceiptAuthority:
    def test_receipt_overrides_live_turns_populates_subgoals_evals_recording_and_never_running_t2(
        self, auth_client, organization, workspace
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

        # Now land an authoritative receipt with sub_goals, evaluations, and recording.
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
                "recording_artifacts": [],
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

        # Persist authoritative voice transcript, tool trace, and recording URLs on the call.
        call_execution.refresh_from_db()
        call_execution.simulation_call_type = CallExecution.SimulationCallType.VOICE
        call_execution.recording_url = "https://storage.example/recordings/combined.wav"
        call_execution.stereo_recording_url = (
            "https://storage.example/recordings/stereo.wav"
        )
        call_execution.call_metadata = {
            **(call_execution.call_metadata or {}),
            "hosted_harness_artifacts": {
                "recording_combined": {
                    "url": "https://storage.example/recordings/combined.wav"
                },
                "recording_stereo": {
                    "url": "https://storage.example/recordings/stereo.wav"
                },
                "recording_customer": {
                    "url": "https://storage.example/recordings/customer.wav"
                },
                "recording_assistant": {
                    "url": "https://storage.example/recordings/assistant.wav"
                },
            },
        }
        call_execution.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "id": "tc-voice-1",
                        "name": "verify_identity",
                        "status": "ok",
                        "latency_ms": 110,
                        "arguments": {"email": "a@example.com"},
                        "result": {"verified": True},
                        "start_time_ms": 3400,
                    }
                ]
            }
        }
        call_execution.save(
            update_fields=[
                "simulation_call_type",
                "recording_url",
                "stereo_recording_url",
                "call_metadata",
                "provider_call_data",
                "updated_at",
            ]
        )
        CallTranscript.objects.bulk_create(
            [
                CallTranscript(
                    call_execution=call_execution,
                    speaker_role=CallTranscript.SpeakerRole.USER,
                    content="Authoritative receipt caller turn.",
                    start_time_ms=0,
                    end_time_ms=3100,
                ),
                CallTranscript(
                    call_execution=call_execution,
                    speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
                    content="Authoritative receipt agent turn.",
                    start_time_ms=3400,
                    end_time_ms=7200,
                ),
            ]
        )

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
        assert post_payload["recording"] == {
            "combined_url": "https://storage.example/recordings/combined.wav",
            "stereo_url": "https://storage.example/recordings/stereo.wav",
            "customer_url": "https://storage.example/recordings/customer.wav",
            "assistant_url": "https://storage.example/recordings/assistant.wav",
            "duration_ms": 66000,
        }
        assert post_payload["listen"] == {
            "available": False,
            "url": None,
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
            "url": None,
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
        self, organization, workspace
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
            receipt = _make_signed_receipt(
                attempt,
                exec_item,
                receipt_status="passed",
                call_payload={
                    "started_at": timezone.now().isoformat().replace("+00:00", "Z"),
                    "ended_at": (timezone.now() + timedelta(seconds=30))
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "duration_ms": 30000,
                    "turns": turn_total,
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
            CallTranscript.objects.bulk_create(
                [
                    CallTranscript(
                        call_execution=exec_item.call_execution,
                        speaker_role=(
                            CallTranscript.SpeakerRole.USER
                            if idx % 2 == 0
                            else CallTranscript.SpeakerRole.ASSISTANT
                        ),
                        content=f"Final turn {idx}",
                        start_time_ms=idx * 1000,
                        end_time_ms=(idx + 1) * 1000,
                    )
                    for idx in range(turn_total)
                ]
            )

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
