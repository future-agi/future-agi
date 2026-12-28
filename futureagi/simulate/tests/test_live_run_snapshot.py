"""Tests for live run read model, ended-reason mapping, Redis snapshot cache, and /live/ endpoint."""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from conftest import WorkspaceAwareAPIClient
from simulate.constants.live_ended_reasons import (
    ENDED_REASON_TEXT_BY_CODE,
    ENVIRONMENT_NOT_READY_TEXT,
    FailureDomain,
    LiveEndedReasonCode,
    resolve_live_ended_reason,
)
from simulate.constants.live_view import (
    PROVIDER_RATE_LIMITED_CODE,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenUnavailableReason,
    LiveRunStatus,
    LiveStageType,
    LiveTrialState,
    LiveTrialVerdict,
    LiveTurnRole,
    LiveViewEventType,
)
from simulate.models import (
    CallExecution,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    TestExecution,
)
from simulate.models.harness_versioning import VersionOrigin, VersionStatus
from simulate.selectors.live_run import (
    _build_live_run_snapshot_with_expiry,
    build_live_run_snapshot,
    get_live_run_snapshot,
    invalidate_live_run_snapshot,
    live_run_snapshot_cache_key,
    live_run_snapshot_epoch_cache_key,
    scoped_live_execution,
)
from simulate.serializers.hosted_harness import HARNESS_FAILURE_DOMAINS
from simulate.serializers.live_view import (
    LiveRunSnapshotSerializer,
    LiveTrialEndedReasonSerializer,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_cancel import Confirmation, record_confirmation
from simulate.services.hosted_harness import (
    project_terminal_job_onto_run,
    register_attempt,
    request_cancellation,
    rerun_calls_in_run,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.testing.fake_guest import FakeGuestReplayer, load_script
from simulate.tests.test_fake_guest import (
    BASE_URL,
    EXPECTED_SCRIPTS,
    _create_run_for_script,
    _forbid_sleep,
    _RecordingDjangoTransport,
    _trigger_real_stop,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


@pytest.fixture(autouse=True)
def _clear_snapshot_cache():
    cache.clear()
    yield
    cache.clear()


def _assert_snapshot_invariants(
    snapshot: dict[str, Any],
    *,
    job: HostedHarnessJob | None = None,
) -> None:
    serializer = LiveRunSnapshotSerializer(data=snapshot)
    assert serializer.is_valid(), serializer.errors

    counts = snapshot["run"]["counts"]
    critical = snapshot["run"]["critical"]
    trials = snapshot["trials"]

    assert counts["done"] == (
        counts["passed"] + counts["failed"] + counts["not_scored"]
    )
    assert counts["total"] == (
        counts["queued"]
        + counts["running"]
        + counts["grading"]
        + counts["done"]
        + counts["interrupted"]
        + counts["not_started"]
    )
    assert counts["total"] == len(trials)
    assert critical["passed"] + critical["failed"] <= critical["total"]

    if job is not None:
        receipt_keys = set(
            HostedHarnessReceipt.no_workspace_objects.filter(
                job=job,
                execution__isnull=False,
            ).values_list("execution__execution_key", flat=True)
        )
        for trial in trials:
            if trial["scenario_key"] in receipt_keys:
                assert trial["state"] != LiveTrialState.RUNNING.value


def _make_signed_event(
    attempt: HostedHarnessAttempt,
    *,
    sequence: int,
    event_type: str,
    stage: str,
    payload: dict[str, Any],
    emitted_at: datetime | None = None,
) -> dict[str, Any]:
    timestamp = (
        (emitted_at or timezone.now())
        .astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z")
    )
    return {
        "event_id": f"evt-{uuid.uuid4().hex}",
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


def _make_signed_receipt(
    attempt: HostedHarnessAttempt,
    execution: HostedHarnessExecution,
    *,
    receipt_status: str,
    call_payload: dict[str, Any] | None = None,
    failure: dict[str, Any] | None = None,
    sub_goals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": execution.execution_key,
        "scenario_id": str(execution.source_scenario.scenario_id),
        "scenario_attempt": 1,
        "world_index": 0,
        "status": receipt_status,
        "sub_goals": sub_goals if sub_goals is not None else [],
        "evaluations": [],
        "call": call_payload,
        "failure": failure,
        "reason": None,
    }
    body["digest"] = canonical_digest(body)
    return body


def _create_accepted_event(
    attempt: HostedHarnessAttempt,
    *,
    sequence: int,
    event_type: str,
    payload: dict[str, Any],
    stage: str = "running",
    emitted_at: datetime | None = None,
) -> HostedHarnessEvent:
    return HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"evt-{uuid.uuid4().hex}",
        attempt=attempt,
        sequence=sequence,
        stage=stage,
        event_type=event_type,
        payload=payload,
        digest=canonical_digest(payload),
        emitted_at=emitted_at or timezone.now(),
        accepted=True,
    )


def _run_fake_guest(
    run_job: HostedHarnessJob,
    script_name: str,
    *,
    on_post_json=None,
    cancel_after_steps: bool = False,
) -> None:
    script = load_script(script_name)
    cancel_event = threading.Event()
    transport = _RecordingDjangoTransport(on_post_json=on_post_json)
    replayer = FakeGuestReplayer(
        run_job,
        script,
        transport=transport,
        endpoint_base_url=BASE_URL,
        speed=0.0,
        sleep_fn=_forbid_sleep,
        start_time=datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC),
        cancel_event=cancel_event if cancel_after_steps else None,
        on_await_cancel=_trigger_real_stop if cancel_after_steps else None,
    )
    return replayer.run()


class TestLiveEndedReasonMapping:
    def test_environment_not_ready_codes_map_to_t16_copy(self):
        for code in (
            LiveEndedReasonCode.AGENT_NOT_READY_IN_TIME.value,
            LiveEndedReasonCode.WORLD_UNAVAILABLE.value,
            LiveEndedReasonCode.DEPENDENCY_NOT_READY_IN_TIME.value,
            LiveEndedReasonCode.SANDBOX_LAUNCH_FAILED.value,
        ):
            mapped = resolve_live_ended_reason(
                code=code, domain=FailureDomain.INFRASTRUCTURE.value
            )
            assert mapped["code"] == code
            assert mapped["domain"] == FailureDomain.INFRASTRUCTURE.value
            assert mapped["text"] == ENVIRONMENT_NOT_READY_TEXT
            serializer = LiveTrialEndedReasonSerializer(data=mapped)
            assert serializer.is_valid(), serializer.errors

    def test_provider_rate_limited_maps_to_non_agent_connectivity_text(self):
        mapped = resolve_live_ended_reason(code=PROVIDER_RATE_LIMITED_CODE)
        assert mapped["code"] == PROVIDER_RATE_LIMITED_CODE
        assert mapped["domain"] == FailureDomain.CONNECTIVITY.value
        assert "rate limit" in mapped["text"].lower()
        assert "not counted against the agent" in mapped["text"].lower()

    def test_unknown_code_never_exposes_raw_code_and_normalizes_domain(self):
        mapped = resolve_live_ended_reason(
            code="Future_Internal_Code_42",
            domain="not_a_real_domain",
        )
        assert mapped["code"] == "future_internal_code_42"
        assert mapped["domain"] in HARNESS_FAILURE_DOMAINS
        assert "future_internal_code_42" not in mapped["text"].lower()
        serializer = LiveTrialEndedReasonSerializer(data=mapped)
        assert serializer.is_valid(), serializer.errors

    def test_every_mapped_code_validates_against_contract_serializer(self):
        for code in ENDED_REASON_TEXT_BY_CODE:
            mapped = resolve_live_ended_reason(code=code)
            assert code not in mapped["text"]
            serializer = LiveTrialEndedReasonSerializer(data=mapped)
            assert serializer.is_valid(), (code, serializer.errors)


_T1_SCRIPT_CASES: tuple[tuple[str, bool, str], ...] = (
    ("chat_code_agent_happy", False, LiveRunStatus.COMPLETED.value),
    ("voice_vapi_happy", False, LiveRunStatus.COMPLETED.value),
    ("voice_provider_429", False, LiveRunStatus.COMPLETED.value),
    ("mcp_tool_log", False, LiveRunStatus.COMPLETED.value),
    ("multi_agent_handoffs", False, LiveRunStatus.COMPLETED.value),
    ("stalled_guest", False, LiveRunStatus.COMPLETED.value),
    ("infra_failures", False, LiveRunStatus.INTERRUPTED.value),
    ("legacy_guest_no_turns", False, LiveRunStatus.COMPLETED.value),
    ("voice_stop_confirmed", True, LiveRunStatus.STOPPED.value),
    ("voice_stop_unconfirmed", True, LiveRunStatus.STOP_UNCONFIRMED.value),
    ("sandbox_stop_cleanup_ok", True, LiveRunStatus.STOPPED.value),
    ("sandbox_stop_cleanup_failed", True, LiveRunStatus.CLEANUP_FAILED.value),
    ("endpoint_stop_never_confirmed", True, LiveRunStatus.STOP_UNCONFIRMED.value),
)


@pytest.mark.django_db
class TestCountInvariantsAcrossFakeGuestScripts:
    def test_t1_parametrize_covers_every_bundled_fake_guest_script(self):
        covered = {script_name for script_name, _, _ in _T1_SCRIPT_CASES}
        assert covered == set(EXPECTED_SCRIPTS)

    @pytest.mark.parametrize(
        ("script_name", "is_stop_script", "expected_status"),
        _T1_SCRIPT_CASES,
    )
    def test_t1_invariants_hold_at_every_step(
        self,
        organization,
        workspace,
        storage,
        script_name: str,
        is_stop_script: bool,
        expected_status: str,
    ):
        script = load_script(script_name)
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix=f"t1-{script_name}",
        )
        execution = TestExecution.no_workspace_objects.select_related(
            "hosted_harness_job"
        ).get(id=run_job.test_execution_id)

        # Pre-start snapshot (queued).
        initial_snapshot = build_live_run_snapshot(execution)
        _assert_snapshot_invariants(initial_snapshot, job=run_job)
        assert initial_snapshot["cursor"] == ""
        assert initial_snapshot["run"]["status"] == LiveRunStatus.QUEUED.value
        assert initial_snapshot["run"]["counts"]["queued"] == script.scenario_count

        samples_checked = 0

        def _sample_after_post(path: str, _payload: dict[str, object]) -> None:
            nonlocal samples_checked
            if not (path.endswith("/events/") or path.endswith("/results/")):
                return
            fresh_execution = TestExecution.no_workspace_objects.select_related(
                "run_test",
                "agent_definition",
                "hosted_harness_job",
                "hosted_harness_job__environment",
            ).get(id=run_job.test_execution_id)
            snapshot = build_live_run_snapshot(fresh_execution)
            _assert_snapshot_invariants(snapshot, job=run_job)
            samples_checked += 1

        _run_fake_guest(
            run_job,
            script_name,
            on_post_json=_sample_after_post,
            cancel_after_steps=is_stop_script,
        )

        assert samples_checked >= 3
        final_execution = TestExecution.no_workspace_objects.select_related(
            "run_test",
            "agent_definition",
            "hosted_harness_job",
            "hosted_harness_job__environment",
        ).get(id=run_job.test_execution_id)
        final_snapshot = build_live_run_snapshot(final_execution)
        _assert_snapshot_invariants(final_snapshot, job=run_job)
        assert final_snapshot["run"]["status"] == expected_status
        assert final_snapshot["run"]["ended_at"] is not None


@pytest.mark.django_db
class TestReceiptOverridesLiveEvents:
    def test_t2_trial_with_receipt_never_shows_running_and_overrides_live_turns(
        self, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t2-receipt"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])

        executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
        )
        first_execution = executions[0]
        scenario_key = first_execution.execution_key
        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )

        # Live events move the trial queued -> running (3 turns) -> grading.
        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": scenario_key, "world_index": 0},
        )
        for turn_index in range(3):
            _create_accepted_event(
                attempt,
                sequence=2 + turn_index,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                payload={
                    "scenario_key": scenario_key,
                    "turn": turn_index,
                    "role": LiveTurnRole.CALLER.value,
                    "participant": "Caller",
                    "start_ms": turn_index * 500,
                    "end_ms": turn_index * 500 + 300,
                    "text": f"Turn {turn_index}",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [],
                    "handoff": None,
                },
            )
        running_snapshot = build_live_run_snapshot(test_execution)
        running_row = next(
            row
            for row in running_snapshot["trials"]
            if row["scenario_key"] == scenario_key
        )
        assert running_row["state"] == LiveTrialState.RUNNING.value
        assert running_row["verdict"] is None
        assert running_row["turn_count"] == 3

        _create_accepted_event(
            attempt,
            sequence=5,
            event_type=LiveViewEventType.SCENARIO_GRADING.value,
            payload={"scenario_key": scenario_key},
        )
        grading_snapshot = build_live_run_snapshot(test_execution)
        grading_row = next(
            row
            for row in grading_snapshot["trials"]
            if row["scenario_key"] == scenario_key
        )
        assert grading_row["state"] == LiveTrialState.GRADING.value
        assert grading_row["verdict"] is None
        assert grading_snapshot["run"]["counts"]["grading"] == 1

        # Receipt lands with 5 turns and verdict=failed, overriding live events.
        now = timezone.now()
        receipt_body = _make_signed_receipt(
            attempt,
            first_execution,
            receipt_status="failed",
            call_payload={
                "started_at": (now - timedelta(seconds=10))
                .astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": 5,
                "transcript_artifact": None,
                "recording_artifacts": [],
                "stop_reason": "script_completed",
                "script_completed": True,
            },
            sub_goals=[{"name": "policy", "held": False, "judged": False}],
        )
        ingest_result_receipt(attempt, receipt_body, replay_usage=False)

        # Even if a late event or stale CallExecution.status=ONGOING appears, receipt wins.
        CallExecution.no_workspace_objects.filter(
            id=first_execution.call_execution_id
        ).update(status=CallExecution.CallStatus.ONGOING)
        _create_accepted_event(
            attempt,
            sequence=6,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": scenario_key, "world_index": 0},
        )

        after_receipt = build_live_run_snapshot(test_execution)
        _assert_snapshot_invariants(after_receipt, job=run_job)
        done_row = next(
            row
            for row in after_receipt["trials"]
            if row["scenario_key"] == scenario_key
        )
        assert done_row["state"] == LiveTrialState.DONE.value
        assert done_row["verdict"] == LiveTrialVerdict.FAILED.value
        assert done_row["turn_count"] == 5
        assert after_receipt["run"]["counts"]["running"] == 0
        assert after_receipt["run"]["counts"]["done"] == 1
        assert after_receipt["run"]["counts"]["failed"] == 1


@pytest.mark.django_db
class TestLegacyGuestNoTurns:
    def test_t5_legacy_guest_renders_clean_trial_states_with_zero_turns(
        self, auth_client, organization, workspace, storage
    ):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t5-legacy"
        )
        _run_fake_guest(run_job, "legacy_guest_no_turns")

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_snapshot_invariants(payload, job=run_job)
        assert payload["run"]["status"] == LiveRunStatus.COMPLETED.value
        assert payload["run"]["counts"] == {
            "total": 3,
            "queued": 0,
            "running": 0,
            "grading": 0,
            "done": 3,
            "passed": 2,
            "failed": 1,
            "not_scored": 0,
            "interrupted": 0,
            "not_started": 0,
        }
        assert all(trial["turn_count"] == 0 for trial in payload["trials"])
        assert all(
            trial["state"] == LiveTrialState.DONE.value for trial in payload["trials"]
        )


@pytest.mark.django_db
class TestInfraFailuresNotCountedAgainstAgent:
    def test_t16_infra_failures_render_friendly_text_and_count_in_not_scored(
        self, auth_client, organization, workspace, storage
    ):
        script = load_script("infra_failures")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t16-infra"
        )
        _run_fake_guest(run_job, "infra_failures")

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_snapshot_invariants(payload, job=run_job)

        assert payload["run"]["status"] == LiveRunStatus.INTERRUPTED.value
        assert payload["run"]["counts"] == {
            "total": 4,
            "queued": 0,
            "running": 0,
            "grading": 0,
            "done": 1,
            "passed": 1,
            "failed": 0,
            "not_scored": 0,
            "interrupted": 2,
            "not_started": 1,
        }
        assert payload["run"]["resume"]["resumable"] is True
        assert payload["run"]["resume"]["finished"] == 1
        assert payload["run"]["resume"]["unfinished"] == 3

        infra_trials = [
            trial
            for trial in payload["trials"]
            if trial["state"] == LiveTrialState.INTERRUPTED.value
        ]
        assert len(infra_trials) == 2
        assert {trial["ended_reason"]["code"] for trial in infra_trials} == {
            LiveEndedReasonCode.AGENT_NOT_READY_IN_TIME.value,
            LiveEndedReasonCode.WORLD_UNAVAILABLE.value,
        }
        for trial in infra_trials:
            assert trial["verdict"] is None
            assert trial["ended_reason"]["domain"] == FailureDomain.INFRASTRUCTURE.value
            assert trial["ended_reason"]["text"] == ENVIRONMENT_NOT_READY_TEXT

    def test_provider_rate_limited_is_interrupted_and_grading_error_on_completed_call_is_not_scored(
        self, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t16-429-grading"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
        )
        now = timezone.now()

        # Unrecovered provider_rate_limited -> interrupted (resumable, not agent failed).
        ingest_result_receipt(
            attempt,
            _make_signed_receipt(
                attempt,
                executions[0],
                receipt_status="errored",
                call_payload=None,
                failure={
                    "domain": FailureDomain.CONNECTIVITY.value,
                    "stage": "running",
                    "code": PROVIDER_RATE_LIMITED_CODE,
                    "message": "HTTP 429 from Vapi",
                },
            ),
            replay_usage=False,
        )

        # Grading-domain error on a completed call -> done + verdict=unmeasured (counts.not_scored).
        ingest_result_receipt(
            attempt,
            _make_signed_receipt(
                attempt,
                executions[1],
                receipt_status="errored",
                call_payload={
                    "started_at": (now - timedelta(seconds=4))
                    .astimezone(UTC)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "ended_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "duration_ms": 4000,
                    "turns": 3,
                    "transcript_artifact": None,
                    "recording_artifacts": [],
                    "stop_reason": "script_completed",
                    "script_completed": True,
                },
                failure={
                    "domain": FailureDomain.GRADING.value,
                    "stage": "grading",
                    "code": LiveEndedReasonCode.GRADING_FAILED.value,
                    "message": "Judge timed out",
                },
            ),
            replay_usage=False,
        )

        # Passed call with only not_applicable sub-goals -> done + verdict=unmeasured (counts.not_scored).
        ingest_result_receipt(
            attempt,
            _make_signed_receipt(
                attempt,
                executions[2],
                receipt_status="passed",
                call_payload={
                    "started_at": (now - timedelta(seconds=3))
                    .astimezone(UTC)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "ended_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "duration_ms": 3000,
                    "turns": 2,
                    "transcript_artifact": None,
                    "recording_artifacts": [],
                    "stop_reason": "script_completed",
                    "script_completed": True,
                },
                sub_goals=[
                    {
                        "name": "conditional_check",
                        "held": None,
                        "judged": False,
                        "verdict": "not_applicable",
                    }
                ],
            ),
            replay_usage=False,
        )

        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )
        snapshot = build_live_run_snapshot(test_execution)
        _assert_snapshot_invariants(snapshot, job=run_job)

        by_key = {trial["scenario_key"]: trial for trial in snapshot["trials"]}
        rate_limited = by_key[executions[0].execution_key]
        assert rate_limited["state"] == LiveTrialState.INTERRUPTED.value
        assert rate_limited["verdict"] is None
        assert rate_limited["ended_reason"]["code"] == PROVIDER_RATE_LIMITED_CODE
        assert (
            rate_limited["ended_reason"]["domain"] == FailureDomain.CONNECTIVITY.value
        )

        grading_err = by_key[executions[1].execution_key]
        assert grading_err["state"] == LiveTrialState.DONE.value
        assert grading_err["verdict"] == LiveTrialVerdict.UNMEASURED.value
        assert grading_err["ended_reason"]["domain"] == FailureDomain.GRADING.value

        no_score = by_key[executions[2].execution_key]
        assert no_score["state"] == LiveTrialState.DONE.value
        assert no_score["verdict"] == LiveTrialVerdict.UNMEASURED.value

        assert snapshot["run"]["counts"]["interrupted"] == 1
        assert snapshot["run"]["counts"]["done"] == 2
        assert snapshot["run"]["counts"]["not_scored"] == 2
        assert snapshot["run"]["counts"]["failed"] == 0

    @pytest.mark.parametrize(
        "stored_domain",
        [FailureDomain.ARTIFACT.value, FailureDomain.SIMULATOR.value],
        ids=["stored-now", "stored-before-ingest-settled-the-domain"],
    )
    def test_evidence_missing_after_a_call_is_done_and_not_scored(
        self, organization, workspace, stored_domain
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="evidence-missing"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        execution = (
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
            .first()
        )
        now = timezone.now()
        body = _make_signed_receipt(
            attempt,
            execution,
            receipt_status="errored",
            call_payload={
                "started_at": (now - timedelta(seconds=4)).isoformat(),
                "ended_at": now.isoformat(),
                "duration_ms": 4000,
                "turns": 3,
                "transcript_artifact": None,
                "recording_artifacts": [],
                "stop_reason": "script_completed",
                "script_completed": True,
            },
            failure={
                "domain": stored_domain,
                "stage": "grading",
                "code": LiveEndedReasonCode.EVIDENCE_MISSING.value,
                "message": "tool capture failed for this scenario's call",
            },
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run_job,
            attempt=attempt,
            scenario=execution.source_scenario,
            execution=execution,
            attempt_number=attempt.attempt_number,
            digest=body["digest"],
            status=body["status"],
            body=body,
        )

        snapshot = build_live_run_snapshot(
            TestExecution.no_workspace_objects.get(id=run_job.test_execution_id)
        )
        _assert_snapshot_invariants(snapshot, job=run_job)

        trial = next(
            row
            for row in snapshot["trials"]
            if row["scenario_key"] == execution.execution_key
        )
        assert trial["state"] == LiveTrialState.DONE.value
        assert trial["verdict"] == LiveTrialVerdict.UNMEASURED.value
        assert trial["ended_reason"]["domain"] == FailureDomain.ARTIFACT.value
        assert snapshot["run"]["counts"]["not_scored"] == 1
        assert snapshot["run"]["counts"]["interrupted"] == 0


@pytest.mark.django_db
class TestStoppedRunHonesty:
    def test_t20_stopped_run_shows_finished_done_and_unfinished_interrupted_or_not_started(
        self, auth_client, organization, workspace, storage
    ):
        script = load_script("voice_stop_confirmed")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t20-stop-ok"
        )
        _run_fake_guest(run_job, "voice_stop_confirmed", cancel_after_steps=True)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(
                f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
            )
        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        _assert_snapshot_invariants(payload, job=run_job)

        assert payload["run"]["status"] == LiveRunStatus.STOPPED.value
        assert payload["run"]["stop"] is not None
        assert payload["run"]["stop"]["status"] == "confirmed"
        assert payload["run"]["stops"] == [payload["run"]["stop"]]
        assert payload["run"]["resume"]["resumable"] is True
        assert payload["run"]["resume"]["finished"] == 1
        assert payload["run"]["resume"]["unfinished"] == 3
        assert payload["run"]["counts"] == {
            "total": 4,
            "queued": 0,
            "running": 0,
            "grading": 0,
            "done": 1,
            "passed": 1,
            "failed": 0,
            "not_scored": 0,
            "interrupted": 1,
            "not_started": 2,
        }

        states = [trial["state"] for trial in payload["trials"]]
        assert states.count(LiveTrialState.DONE.value) == 1
        assert states.count(LiveTrialState.INTERRUPTED.value) == 1
        assert states.count(LiveTrialState.NOT_STARTED.value) == 2
        for trial in payload["trials"]:
            assert trial["verdict"] != LiveTrialVerdict.FAILED.value

    def test_t20_stopped_run_without_missing_receipts_never_marks_unfinished_as_failed(
        self, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t20-no-receipts"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
        )
        now = timezone.now()

        # Trial 0 finished with passed receipt.
        ingest_result_receipt(
            attempt,
            _make_signed_receipt(
                attempt,
                executions[0],
                receipt_status="passed",
                call_payload={
                    "started_at": (now - timedelta(seconds=5))
                    .astimezone(UTC)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "ended_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "duration_ms": 5000,
                    "turns": 2,
                    "transcript_artifact": None,
                    "recording_artifacts": [],
                    "stop_reason": "script_completed",
                    "script_completed": True,
                },
                sub_goals=[{"name": "goal", "held": True, "judged": False}],
            ),
            replay_usage=False,
        )
        # Trial 1 started (no receipt ever lands); Trials 2 & 3 never started.
        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": executions[1].execution_key, "world_index": 0},
        )

        # Simulate stop requested -> job canceled & settled (open calls bulk-updated).
        request_cancellation(run_job, "user_canceled")
        run_job.refresh_from_db()
        run_job.state = HostedHarnessJob.State.CANCELED
        run_job.terminal_at = now
        run_job.save(update_fields=["state", "terminal_at", "updated_at"])
        record_confirmation(run_job.id, Confirmation.SANDBOX_ABSENT)
        run_job.refresh_from_db()
        project_terminal_job_onto_run(run_job, now)

        # Even if an open call had status FAILED, missing receipts stay interrupted/not_started.
        CallExecution.no_workspace_objects.filter(
            id=executions[1].call_execution_id
        ).update(status=CallExecution.CallStatus.FAILED)
        CallExecution.no_workspace_objects.filter(
            id=executions[2].call_execution_id
        ).update(status=CallExecution.CallStatus.FAILED)

        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )
        snapshot = build_live_run_snapshot(test_execution)
        _assert_snapshot_invariants(snapshot, job=run_job)
        assert snapshot["run"]["status"] == LiveRunStatus.STOPPED.value
        assert snapshot["run"]["counts"]["done"] == 1
        assert snapshot["run"]["counts"]["passed"] == 1
        assert snapshot["run"]["counts"]["failed"] == 0
        assert snapshot["run"]["counts"]["interrupted"] == 1
        assert snapshot["run"]["counts"]["not_started"] == 2

    def test_stop_requested_stays_non_terminal_until_confirmed(
        self, organization, workspace
    ):
        script = load_script("voice_stop_confirmed")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t20-pending"
        )
        register_attempt(run_job.id, endpoint_base_url=BASE_URL)
        request_cancellation(run_job, "user_canceled")

        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )
        snapshot = build_live_run_snapshot(test_execution)
        assert snapshot["run"]["status"] == LiveRunStatus.STOP_REQUESTED.value
        assert snapshot["run"]["ended_at"] is None
        assert snapshot["run"]["stop"]["status"] == "requested"


@pytest.mark.django_db
class TestLiveRunDerivedMetadata:
    def test_last_event_at_ignores_platform_poll_heartbeat_and_uses_guest_event(
        self, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="meta-liveness"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        # Platform poll updates heartbeat_at with zero guest events -> last_event_at must stay null.
        attempt.heartbeat_at = timezone.now()
        attempt.save(update_fields=["heartbeat_at", "updated_at"])

        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )
        before_events = build_live_run_snapshot(test_execution)
        assert before_events["run"]["last_event_at"] is None

        guest_time = timezone.now() - timedelta(seconds=25)
        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.HEARTBEAT.value,
            payload={"active": [], "queued": 4},
            emitted_at=guest_time,
        )
        # Platform poll bumps heartbeat_at to now; last_event_at must remain guest_time.
        attempt.heartbeat_at = timezone.now()
        attempt.save(update_fields=["heartbeat_at", "updated_at"])

        after_guest_event = build_live_run_snapshot(test_execution)
        assert after_guest_event["run"]["last_event_at"] == (
            guest_time.astimezone(UTC).isoformat().replace("+00:00", "Z")
        )

    def test_cursor_excludes_log_events_and_prefers_job_live_event_seq(
        self, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="meta-cursor"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        first_execution = (
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .order_by("execution_key")
            .first()
        )
        assert first_execution is not None

        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": first_execution.execution_key, "world_index": 0},
        )
        _create_accepted_event(
            attempt,
            sequence=2,
            event_type="log",
            payload={"level": "info", "message": "noisy log line"},
        )
        _create_accepted_event(
            attempt,
            sequence=3,
            event_type="log",
            payload={"level": "debug", "message": "another log line"},
        )

        test_execution = TestExecution.no_workspace_objects.select_related(
            "hosted_harness_job"
        ).get(id=run_job.test_execution_id)
        snapshot = build_live_run_snapshot(test_execution)
        assert snapshot["cursor"] == "1"

        # When LV-B1's platform-assigned per-run counter is present, read it directly.
        test_execution.hosted_harness_job.live_event_seq = 14
        snapshot_with_counter = build_live_run_snapshot(test_execution)
        assert snapshot_with_counter["cursor"] == "14"

    def test_listen_live_availability_transitions(self, organization, workspace):
        # Non-Vapi run -> provider_unsupported.
        chat_job = _create_run_for_script(
            organization,
            workspace,
            load_script("chat_code_agent_happy"),
            key_prefix="listen-chat",
        )
        chat_snapshot = build_live_run_snapshot(
            TestExecution.no_workspace_objects.get(id=chat_job.test_execution_id)
        )
        assert chat_snapshot["run"]["agent"]["type_stage"] == LiveStageType.CHAT.value
        assert (
            chat_snapshot["run"]["agent"]["connector"]
            == LiveAgentConnector.GITHUB.value
        )
        assert chat_snapshot["run"]["listen_live"] == {
            "available": False,
            "reason": LiveListenUnavailableReason.PROVIDER_UNSUPPORTED.value,
        }

        # Vapi run transitions: not_connected -> unavailable (connected without monitor)
        # -> available (active monitor) -> expired -> call_ended (terminal).
        vapi_job = _create_run_for_script(
            organization,
            workspace,
            load_script("voice_stop_confirmed"),
            key_prefix="listen-vapi",
        )
        attempt = register_attempt(vapi_job.id, endpoint_base_url=BASE_URL).attempt
        vapi_job.state = HostedHarnessJob.State.RUNNING
        vapi_job.save(update_fields=["state", "updated_at"])
        first_execution = (
            HostedHarnessExecution.no_workspace_objects.filter(job=vapi_job)
            .order_by("execution_key")
            .first()
        )
        assert first_execution is not None
        test_execution = TestExecution.no_workspace_objects.get(
            id=vapi_job.test_execution_id
        )
        now = timezone.now()

        assert build_live_run_snapshot(test_execution, server_now=now)["run"][
            "listen_live"
        ] == {
            "available": False,
            "reason": LiveListenUnavailableReason.NOT_CONNECTED.value,
        }

        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.CALL_CONNECTED.value,
            payload={
                "scenario_key": first_execution.execution_key,
                "provider_call_id": "vapi-call-1",
            },
        )
        assert build_live_run_snapshot(test_execution, server_now=now)["run"][
            "listen_live"
        ] == {
            "available": False,
            "reason": LiveListenUnavailableReason.UNAVAILABLE.value,
        }

        monitor_expiry = now + timedelta(minutes=5)
        _create_accepted_event(
            attempt,
            sequence=2,
            event_type=LiveViewEventType.CALL_MONITOR.value,
            payload={
                "scenario_key": first_execution.execution_key,
                "provider": CallMonitorProvider.VAPI.value,
                "expires_at": monitor_expiry.astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z"),
                "redacted": True,
            },
        )
        assert build_live_run_snapshot(test_execution, server_now=now)["run"][
            "listen_live"
        ] == {"available": True, "reason": None}

        assert build_live_run_snapshot(
            test_execution, server_now=monitor_expiry + timedelta(seconds=1)
        )["run"]["listen_live"] == {
            "available": False,
            "reason": LiveListenUnavailableReason.EXPIRED.value,
        }

        vapi_job.state = HostedHarnessJob.State.COMPLETED
        vapi_job.terminal_at = now
        vapi_job.save(update_fields=["state", "terminal_at", "updated_at"])
        refreshed_execution = TestExecution.no_workspace_objects.select_related(
            "hosted_harness_job"
        ).get(id=vapi_job.test_execution_id)
        assert build_live_run_snapshot(refreshed_execution, server_now=now)["run"][
            "listen_live"
        ] == {
            "available": False,
            "reason": LiveListenUnavailableReason.CALL_ENDED.value,
        }

    def test_critical_counts_and_versions_and_multi_agent_projection(
        self, organization, workspace
    ):
        script = load_script("multi_agent_handoffs")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="meta-critical"
        )
        environment = run_job.environment
        assert environment is not None

        env_version = HarnessEnvironmentVersion.no_workspace_objects.create(
            job=environment,
            organization=organization,
            workspace=workspace,
            version_number=2,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.AUTHORING,
            hash="sha256:" + "a" * 64,
            archive_object_key="harness/env-v2.tar.gz",
            archive_sha256="a" * 64,
            archive_size=128,
            documents={"contract": {"workers": [{"id": "shipping-worker"}]}},
        )
        suite_version = HarnessSuiteVersion.no_workspace_objects.create(
            job=environment,
            organization=organization,
            workspace=workspace,
            version_number=7,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.AUTHORING,
            hash="sha256:" + "b" * 64,
            archive_object_key="harness/suite-v7.tar.gz",
            archive_sha256="b" * 64,
            archive_size=128,
            scenario_count=script.scenario_count,
        )
        executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
        )
        for index, harness_exec in enumerate(executions):
            HarnessSuiteMember.no_workspace_objects.create(
                suite_version=suite_version,
                scenario=harness_exec.source_scenario,
                scenario_key=harness_exec.source_scenario.scenario_key,
                number=index + 1,
                content={
                    "name": f"Scenario {index + 1}",
                    "must_pass": index < 2,
                },
            )
        run_job.environment_version = env_version
        run_job.suite_version = suite_version
        run_job.save(
            update_fields=["environment_version", "suite_version", "updated_at"]
        )

        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        now = timezone.now()
        call_payload = {
            "started_at": (now - timedelta(seconds=3))
            .astimezone(UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "ended_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "duration_ms": 3000,
            "turns": 2,
            "transcript_artifact": None,
            "recording_artifacts": [],
            "stop_reason": "script_completed",
            "script_completed": True,
        }
        ingest_result_receipt(
            attempt,
            _make_signed_receipt(
                attempt,
                executions[0],
                receipt_status="passed",
                call_payload=call_payload,
            ),
            replay_usage=False,
        )
        ingest_result_receipt(
            attempt,
            _make_signed_receipt(
                attempt,
                executions[1],
                receipt_status="failed",
                call_payload=call_payload,
            ),
            replay_usage=False,
        )

        test_execution = TestExecution.no_workspace_objects.select_related(
            "hosted_harness_job__environment_version",
            "hosted_harness_job__suite_version",
        ).get(id=run_job.test_execution_id)
        snapshot = build_live_run_snapshot(test_execution)
        _assert_snapshot_invariants(snapshot, job=run_job)

        assert snapshot["run"]["agent"]["multi_agent"] is True
        assert snapshot["run"]["versions"]["environment_label"] == "v2"
        assert snapshot["run"]["versions"]["suite_label"] == "v7"
        assert snapshot["run"]["critical"] == {"total": 2, "passed": 1, "failed": 1}


@pytest.mark.django_db
class TestLiveRunSnapshotCache:
    def test_cache_hit_fresh_server_now_and_invalidation_on_ingest_and_cancel(
        self,
        auth_client,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cache-lifecycle"
        )
        with django_capture_on_commit_callbacks(execute=True):
            attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])
        first_execution = (
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
            .first()
        )
        assert first_execution is not None

        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
        epoch_key = live_run_snapshot_epoch_cache_key(run_job.test_execution_id)

        def _current_snapshot_key() -> str:
            epoch = cache.get(epoch_key) or "0"
            return live_run_snapshot_cache_key(run_job.test_execution_id, epoch=epoch)

        assert cache.get(_current_snapshot_key()) is None

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            first_response = auth_client.get(url)
            assert first_response.status_code == status.HTTP_200_OK
            assert cache.get(_current_snapshot_key()) is not None

            # Second GET hits cache: only workspace middleware + scoped_live_execution (2 SQL queries),
            # and direct get_live_run_snapshot executes 0 SQL queries on warm cache.
            later = timezone.now() + timedelta(seconds=20)
            with (
                patch("simulate.selectors.live_run.timezone.now", return_value=later),
                CaptureQueriesContext(connection) as hit_queries,
            ):
                second_response = auth_client.get(url)
            assert second_response.status_code == status.HTTP_200_OK
            assert len(hit_queries) == 2, [entry["sql"] for entry in hit_queries]
            assert second_response.json()["server_now"] == (
                later.astimezone(UTC).isoformat().replace("+00:00", "Z")
            )

            cached_execution = TestExecution.no_workspace_objects.get(
                id=run_job.test_execution_id
            )
            with CaptureQueriesContext(connection) as selector_hit_queries:
                cached_snapshot = get_live_run_snapshot(
                    cached_execution, use_cache=True, server_now=later
                )
            assert len(selector_hit_queries) == 0
            assert cached_snapshot["server_now"] == second_response.json()["server_now"]

            # Event ingestion bumps cache epoch on commit.
            epoch_before_event = cache.get(epoch_key)
            with django_capture_on_commit_callbacks(execute=True):
                ingest_event_batch(
                    attempt,
                    [
                        _make_signed_event(
                            attempt,
                            sequence=1,
                            event_type=LiveViewEventType.SCENARIO_STARTED.value,
                            stage="running",
                            payload={
                                "scenario_key": first_execution.execution_key,
                                "world_index": 0,
                            },
                        )
                    ],
                )
            assert cache.get(epoch_key) != epoch_before_event
            assert cache.get(_current_snapshot_key()) is None
            after_event = auth_client.get(url).json()
            assert after_event["cursor"] == "1"
            assert after_event["run"]["counts"]["running"] == 1
            assert cache.get(_current_snapshot_key()) is not None

            # Receipt ingestion bumps cache epoch on commit.
            now = timezone.now()
            epoch_before_receipt = cache.get(epoch_key)
            with django_capture_on_commit_callbacks(execute=True):
                ingest_result_receipt(
                    attempt,
                    _make_signed_receipt(
                        attempt,
                        first_execution,
                        receipt_status="passed",
                        call_payload={
                            "started_at": (now - timedelta(seconds=2))
                            .astimezone(UTC)
                            .isoformat()
                            .replace("+00:00", "Z"),
                            "ended_at": now.astimezone(UTC)
                            .isoformat()
                            .replace("+00:00", "Z"),
                            "duration_ms": 2000,
                            "turns": 2,
                            "transcript_artifact": None,
                            "recording_artifacts": [],
                            "stop_reason": "script_completed",
                            "script_completed": True,
                        },
                    ),
                    replay_usage=False,
                )
            assert cache.get(epoch_key) != epoch_before_receipt
            assert cache.get(_current_snapshot_key()) is None
            after_receipt = auth_client.get(url).json()
            assert after_receipt["run"]["counts"]["done"] == 1
            assert after_receipt["run"]["counts"]["passed"] == 1

            # Cancellation + confirmation bump cache epoch on commit.
            epoch_before_cancel = cache.get(epoch_key)
            with django_capture_on_commit_callbacks(execute=True):
                request_cancellation(run_job, "user_canceled")
            assert cache.get(epoch_key) != epoch_before_cancel
            after_cancel = auth_client.get(url).json()
            assert after_cancel["run"]["status"] == LiveRunStatus.STOP_REQUESTED.value

            run_job.refresh_from_db()
            run_job.state = HostedHarnessJob.State.CANCELED
            run_job.terminal_at = now
            run_job.save(update_fields=["state", "terminal_at", "updated_at"])
            epoch_before_confirm = cache.get(epoch_key)
            with django_capture_on_commit_callbacks(execute=True):
                record_confirmation(run_job.id, Confirmation.SANDBOX_ABSENT)
            assert cache.get(epoch_key) != epoch_before_confirm
            after_confirm = auth_client.get(url).json()
            assert after_confirm["run"]["status"] == LiveRunStatus.STOPPED.value

    def test_concurrent_invalidation_cannot_be_poisoned_by_inflight_stale_read(
        self,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cache-race"
        )
        with django_capture_on_commit_callbacks(execute=True):
            attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])
        first_execution = (
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .order_by("execution_key")
            .first()
        )
        assert first_execution is not None
        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )

        # Simulate an event committing and invalidating AFTER Request A started reading DB
        # but BEFORE Request A wrote its stale snapshot back to cache.
        def _build_with_intervening_event(execution, *, server_now=None):
            stale_snapshot, expiry = _build_live_run_snapshot_with_expiry(
                execution, server_now=server_now
            )
            _create_accepted_event(
                attempt,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={
                    "scenario_key": first_execution.execution_key,
                    "world_index": 0,
                },
            )
            with django_capture_on_commit_callbacks(execute=True):
                invalidate_live_run_snapshot(run_job.test_execution_id)
            return stale_snapshot, expiry

        with patch(
            "simulate.selectors.live_run._build_live_run_snapshot_with_expiry",
            side_effect=_build_with_intervening_event,
        ):
            first_read = get_live_run_snapshot(test_execution, use_cache=True)
        assert first_read["cursor"] == ""

        # Next read sees the bumped epoch, ignores Request A's stale cache write, and returns cursor=1.
        second_read = get_live_run_snapshot(test_execution, use_cache=True)
        assert second_read["cursor"] == "1"
        assert second_read["run"]["counts"]["running"] == 1

    def test_resume_committed_between_scope_load_and_snapshot_cannot_poison_new_epoch(
        self,
        organization,
        workspace,
        storage,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("voice_stop_confirmed")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cache-resume-race"
        )
        _run_fake_guest(run_job, "voice_stop_confirmed", cancel_after_steps=True)

        # Request A loads execution + stopped job BEFORE reading cache epoch.
        stale_execution = scoped_live_execution(
            test_execution_id=run_job.test_execution_id,
            organization=organization,
            workspace=workspace,
        )
        assert stale_execution is not None
        assert (
            stale_execution.hosted_harness_job.state == HostedHarnessJob.State.CANCELED
        )

        unfinished_call_ids = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .order_by("execution_key")
            .values_list("call_execution_id", flat=True)
        )[1:]

        # Concurrent resume commits and bumps cache epoch BEFORE Request A calls get_live_run_snapshot.
        with (
            override_settings(HARNESS_PUBLIC_BASE_URL="https://platform.example"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow",
                return_value=None,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            rerun_calls_in_run(stale_execution, unfinished_call_ids)

        # Request A misses cache under the new epoch and reloads fresh projection inputs instead
        # of caching the stale pre-resume stopped job under the new epoch.
        first_snapshot = get_live_run_snapshot(stale_execution, use_cache=True)
        _assert_snapshot_invariants(first_snapshot)
        assert first_snapshot["run"]["status"] == LiveRunStatus.QUEUED.value

        # Subsequent warm-cache reads under the same epoch also observe queued, never stale stopped.
        fresh_execution = scoped_live_execution(
            test_execution_id=run_job.test_execution_id,
            organization=organization,
            workspace=workspace,
        )
        assert fresh_execution is not None
        with CaptureQueriesContext(connection) as hit_queries:
            second_snapshot = get_live_run_snapshot(fresh_execution, use_cache=True)
        assert len(hit_queries) == 0
        assert second_snapshot["run"]["status"] == LiveRunStatus.QUEUED.value

    def test_queued_rerun_excludes_prior_cycle_events_before_register_attempt(
        self,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("voice_stop_confirmed")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="rerun-stale-events"
        )
        with django_capture_on_commit_callbacks(execute=True):
            attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])

        executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
        )
        now = timezone.now()

        # Trial 0 completes with a passed receipt.
        with django_capture_on_commit_callbacks(execute=True):
            ingest_result_receipt(
                attempt,
                _make_signed_receipt(
                    attempt,
                    executions[0],
                    receipt_status="passed",
                    call_payload={
                        "started_at": (now - timedelta(seconds=10))
                        .astimezone(UTC)
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "ended_at": now.astimezone(UTC)
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "duration_ms": 10000,
                        "turns": 2,
                        "transcript_artifact": None,
                        "recording_artifacts": [],
                        "stop_reason": "script_completed",
                        "script_completed": True,
                    },
                ),
                replay_usage=False,
            )

        # Trial 1 emits live events (started, connected, active Vapi monitor, turns, grading)
        # before the run is stopped without a receipt for trial 1.
        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={"scenario_key": executions[1].execution_key, "world_index": 0},
        )
        _create_accepted_event(
            attempt,
            sequence=2,
            event_type=LiveViewEventType.CALL_CONNECTED.value,
            payload={
                "scenario_key": executions[1].execution_key,
                "provider_call_id": "vapi-prior-call",
            },
        )
        _create_accepted_event(
            attempt,
            sequence=3,
            event_type=LiveViewEventType.CALL_MONITOR.value,
            payload={
                "scenario_key": executions[1].execution_key,
                "provider": CallMonitorProvider.VAPI.value,
                "expires_at": (now + timedelta(minutes=10))
                .astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z"),
                "redacted": True,
            },
        )
        _create_accepted_event(
            attempt,
            sequence=4,
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload={
                "scenario_key": executions[1].execution_key,
                "turn": 0,
                "role": LiveTurnRole.CALLER.value,
                "text": "Prior attempt caller turn",
            },
        )
        _create_accepted_event(
            attempt,
            sequence=5,
            event_type=LiveViewEventType.SCENARIO_GRADING.value,
            payload={"scenario_key": executions[1].execution_key},
        )

        # Stop and settle the run so rerun_calls_in_run can re-queue unfinished trials.
        request_cancellation(run_job, "user_canceled")
        run_job.refresh_from_db()
        run_job.state = HostedHarnessJob.State.CANCELED
        run_job.terminal_at = now
        run_job.save(update_fields=["state", "terminal_at", "updated_at"])
        record_confirmation(run_job.id, Confirmation.PROVIDER_CALL_ENDED)
        run_job.refresh_from_db()
        project_terminal_job_onto_run(run_job, now)

        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )
        rerun_call_ids = [item.call_execution_id for item in executions[1:]]
        with (
            override_settings(HARNESS_PUBLIC_BASE_URL="https://platform.example"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow",
                return_value=None,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            rerun_calls_in_run(test_execution, rerun_call_ids)

        # Snapshot between rerun_calls_in_run committing and register_attempt running.
        queued_execution = scoped_live_execution(
            test_execution_id=run_job.test_execution_id,
            organization=organization,
            workspace=workspace,
        )
        assert queued_execution is not None
        snapshot = get_live_run_snapshot(
            queued_execution, use_cache=True, server_now=now
        )
        _assert_snapshot_invariants(snapshot)

        assert snapshot["run"]["status"] == LiveRunStatus.QUEUED.value
        assert snapshot["cursor"] == "5"
        assert snapshot["run"]["listen_live"] == {
            "available": False,
            "reason": LiveListenUnavailableReason.NOT_CONNECTED.value,
        }

        by_key = {trial["scenario_key"]: trial for trial in snapshot["trials"]}
        assert by_key[executions[0].execution_key]["state"] == LiveTrialState.DONE.value
        assert (
            by_key[executions[0].execution_key]["verdict"]
            == LiveTrialVerdict.PASSED.value
        )

        reset_trial = by_key[executions[1].execution_key]
        assert reset_trial["state"] == LiveTrialState.QUEUED.value
        assert reset_trial["verdict"] is None
        assert reset_trial["ended_reason"] is None
        assert reset_trial["started_at"] is None
        assert reset_trial["ended_at"] is None
        assert reset_trial["turn_count"] == 0

    def test_warm_cache_rebuilds_when_listen_monitor_expires(
        self, organization, workspace
    ):
        script = load_script("voice_stop_confirmed")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cache-listen-expiry"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])
        first_execution = (
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .order_by("execution_key")
            .first()
        )
        assert first_execution is not None
        now = timezone.now()
        expires_at = now + timedelta(seconds=10)
        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.CALL_CONNECTED.value,
            payload={
                "scenario_key": first_execution.execution_key,
                "provider_call_id": "vapi-exp-1",
            },
        )
        _create_accepted_event(
            attempt,
            sequence=2,
            event_type=LiveViewEventType.CALL_MONITOR.value,
            payload={
                "scenario_key": first_execution.execution_key,
                "provider": CallMonitorProvider.VAPI.value,
                "expires_at": expires_at.astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z"),
                "redacted": True,
            },
        )
        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )

        before_expiry = get_live_run_snapshot(
            test_execution, use_cache=True, server_now=now
        )
        assert before_expiry["run"]["listen_live"] == {
            "available": True,
            "reason": None,
        }

        after_expiry = get_live_run_snapshot(
            test_execution,
            use_cache=True,
            server_now=expires_at + timedelta(seconds=1),
        )
        assert after_expiry["run"]["listen_live"] == {
            "available": False,
            "reason": LiveListenUnavailableReason.EXPIRED.value,
        }

    def test_cache_failure_fails_open_and_logs(self, organization, workspace, caplog):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cache-fail-open"
        )
        test_execution = TestExecution.no_workspace_objects.get(
            id=run_job.test_execution_id
        )

        with (
            caplog.at_level(logging.WARNING, logger="simulate.selectors.live_run"),
            patch(
                "simulate.selectors.live_run.cache.get",
                side_effect=RuntimeError("redis unavailable"),
            ),
            patch(
                "simulate.selectors.live_run.cache.set",
                side_effect=RuntimeError("redis unavailable"),
            ),
        ):
            snapshot = get_live_run_snapshot(test_execution, use_cache=True)

        _assert_snapshot_invariants(snapshot, job=run_job)
        messages = [record.getMessage() for record in caplog.records]
        assert "live_run_snapshot_cache_read_failed" in messages
        assert "live_run_snapshot_cache_write_failed" in messages


@pytest.mark.django_db
class TestLiveRunSnapshotQueryBounds:
    def test_bounded_o1_read_only_sql_queries_with_no_n_plus_1(
        self, organization, workspace, storage
    ):
        small_script = load_script("legacy_guest_no_turns")
        large_script = load_script("voice_vapi_happy")

        small_job = _create_run_for_script(
            organization, workspace, small_script, key_prefix="bounds-small"
        )
        large_job = _create_run_for_script(
            organization, workspace, large_script, key_prefix="bounds-large"
        )
        _run_fake_guest(small_job, "legacy_guest_no_turns")
        _run_fake_guest(large_job, "voice_vapi_happy")

        def _measure(job: HostedHarnessJob) -> list[str]:
            execution = TestExecution.no_workspace_objects.select_related(
                "run_test",
                "agent_definition",
                "agent_version",
                "run_test__agent_version",
                "hosted_harness_job",
                "hosted_harness_job__environment",
                "hosted_harness_job__agent_version",
                "hosted_harness_job__environment_version",
                "hosted_harness_job__suite_version",
                "hosted_harness_job__environment__environment_version",
            ).get(id=job.test_execution_id)
            with CaptureQueriesContext(connection) as queries:
                snapshot = build_live_run_snapshot(execution)
            _assert_snapshot_invariants(snapshot, job=job)
            return [entry["sql"] for entry in queries]

        small_sql = _measure(small_job)
        large_sql = _measure(large_job)

        # Query count must stay constant regardless of 3 vs 52 trials (zero N+1).
        assert len(small_sql) == len(large_sql)
        assert len(large_sql) <= 8

        # Strictly read-only: zero INSERT/UPDATE/DELETE statements on read.
        for statement in small_sql + large_sql:
            normalized = statement.lstrip().upper()
            assert not normalized.startswith(("INSERT", "UPDATE", "DELETE")), statement


@pytest.mark.django_db
class TestRunLiveSnapshotEndpoint:
    def test_cross_org_isolation_even_with_hot_cache(
        self, auth_client, organization, workspace
    ):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="endpoint-org"
        )
        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"

        other_org = Organization.objects.create(name="Other Org Live View")
        other_user = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            password="test-password-123",
            organization=other_org,
        )
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=other_org,
            created_by=other_user,
            is_default=True,
        )
        other_client = WorkspaceAwareAPIClient()
        other_client.force_authenticate(user=other_user)
        other_client.set_workspace(other_workspace)

        try:
            with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
                owner_response = auth_client.get(url)
                assert owner_response.status_code == status.HTTP_200_OK

                # Cache is now warm for this test_execution_id; other org must still get 404.
                cross_org_response = other_client.get(url)
                assert cross_org_response.status_code == status.HTTP_404_NOT_FOUND
                assert cross_org_response.json()["code"] == "not_found"
        finally:
            other_client.stop_workspace_injection()

    def test_cross_workspace_isolation_returns_404(
        self, auth_client, organization, workspace, user
    ):
        other_workspace = Workspace.objects.create(
            name="Isolated Workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="endpoint-ws"
        )
        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"

        other_ws_client = WorkspaceAwareAPIClient()
        other_ws_client.force_authenticate(user=user)
        other_ws_client.set_workspace(other_workspace)
        try:
            with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
                assert auth_client.get(url).status_code == status.HTTP_200_OK
                ws_response = other_ws_client.get(url)
                assert ws_response.status_code == status.HTTP_404_NOT_FOUND
                assert ws_response.json()["code"] == "not_found"
        finally:
            other_ws_client.stop_workspace_injection()

    def test_viewer_can_read_live_snapshot_and_flag_off_returns_404(
        self, organization, workspace
    ):
        from accounts.tests.test_rbac_regressions import _viewer_client

        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="endpoint-viewer"
        )
        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
        viewer = _viewer_client(organization, workspace)

        with override_settings(
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        ):
            disabled_response = viewer.get(url)
            assert disabled_response.status_code == status.HTTP_404_NOT_FOUND
            assert disabled_response.json()["code"] == "live_view_disabled"

        with override_settings(
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
        ):
            viewer_response = viewer.get(url)
            assert viewer_response.status_code == status.HTTP_200_OK
            _assert_snapshot_invariants(viewer_response.json(), job=run_job)

    def test_authenticated_caller_without_accessible_workspace_gets_404_even_with_hot_cache(
        self, auth_client, organization, workspace, user
    ):
        default_ws_job = _create_run_for_script(
            organization,
            workspace,
            load_script("legacy_guest_no_turns"),
            key_prefix="endpoint-no-ws-default",
        )
        isolated_workspace = Workspace.objects.create(
            name="Private Workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        set_workspace_context(
            workspace=isolated_workspace,
            organization=organization,
            user=user,
        )
        try:
            isolated_job = _create_run_for_script(
                organization,
                isolated_workspace,
                load_script("legacy_guest_no_turns"),
                key_prefix="endpoint-no-ws-isolated",
            )
        finally:
            set_workspace_context(
                workspace=workspace,
                organization=organization,
                user=user,
            )

        default_url = (
            f"/simulate/v3/test-executions/{default_ws_job.test_execution_id}/live/"
        )
        isolated_url = (
            f"/simulate/v3/test-executions/{isolated_job.test_execution_id}/live/"
        )

        isolated_client = WorkspaceAwareAPIClient()
        isolated_client.force_authenticate(user=user)
        isolated_client.set_workspace(isolated_workspace)

        no_ws_user = User.objects.create_user(
            email=f"no-ws-{uuid.uuid4().hex[:8]}@example.com",
            password="test-password-123",
            organization=organization,
        )
        no_ws_client = APIClient()
        no_ws_client.force_authenticate(user=no_ws_user)

        try:
            with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
                # Warm Redis caches for both runs via authorized workspace clients.
                assert auth_client.get(default_url).status_code == status.HTTP_200_OK
                assert (
                    isolated_client.get(isolated_url).status_code == status.HTTP_200_OK
                )

                # Authenticated caller in same org with request.workspace=None must NEVER
                # read another workspace's run, even when cache is warm.
                clear_workspace_context()
                for target_url in (default_url, isolated_url):
                    resp = no_ws_client.get(target_url)
                    assert resp.status_code == status.HTTP_404_NOT_FOUND
                    assert resp.json()["code"] == "not_found"

        finally:
            isolated_client.stop_workspace_injection()

    def test_inaccessible_workspace_header_returns_403(self, organization, user):
        isolated_workspace = Workspace.objects.create(
            name="Restricted Workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        set_workspace_context(
            workspace=isolated_workspace,
            organization=organization,
            user=user,
        )
        try:
            isolated_job = _create_run_for_script(
                organization,
                isolated_workspace,
                load_script("legacy_guest_no_turns"),
                key_prefix="endpoint-403-ws",
            )
        finally:
            clear_workspace_context()
        no_ws_user = User.objects.create_user(
            email=f"denied-ws-{uuid.uuid4().hex[:8]}@example.com",
            password="test-password-123",
            organization=organization,
        )
        client = APIClient()
        client.force_authenticate(user=no_ws_user)
        url = f"/simulate/v3/test-executions/{isolated_job.test_execution_id}/live/"

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            denied = client.get(url, HTTP_X_WORKSPACE_ID=str(isolated_workspace.id))
        assert denied.status_code == status.HTTP_403_FORBIDDEN


def test_snapshot_orders_events_by_live_seq_and_resets_connected_on_retry(
    organization, workspace
):
    from simulate.selectors.live_run import _project_attempt_events
    from simulate.services.hosted_harness import register_attempt
    from simulate.services.hosted_harness_ingestion import canonical_digest

    job = _create_run_for_script(
        organization,
        workspace,
        load_script("legacy_guest_no_turns"),
        key_prefix="snap-live-seq-retry",
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="snap-live-seq-retry-sandbox",
    ).attempt
    now = timezone.now()

    def _ev(*, seq: int, live_seq: int, event_type: str, payload: dict):
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"evt-{uuid.uuid4().hex}",
            attempt=attempt,
            sequence=seq,
            live_seq=live_seq,
            stage="running",
            event_type=event_type,
            payload=payload,
            digest=canonical_digest(payload),
            emitted_at=now,
            accepted=True,
        )

    _ev(
        seq=101,
        live_seq=1010,
        event_type=LiveViewEventType.SCENARIO_STARTED.value,
        payload={"scenario_key": "s-retry"},
    )
    _ev(
        seq=102,
        live_seq=1011,
        event_type=LiveViewEventType.CALL_CONNECTED.value,
        payload={"scenario_key": "s-retry"},
    )
    _ev(
        seq=105,
        live_seq=1012,
        event_type=LiveViewEventType.SCENARIO_TURN.value,
        payload={"scenario_key": "s-retry", "turn": 0, "role": "caller", "text": "old"},
    )
    _ev(
        seq=103,
        live_seq=1015,
        event_type=LiveViewEventType.SCENARIO_RETRIED.value,
        payload={"scenario_key": "s-retry"},
    )

    projection = _project_attempt_events(job, attempt)
    trial_state = projection.by_scenario_key["s-retry"]
    assert trial_state.started is True
    assert trial_state.connected is False
    assert trial_state.grading is False
    assert trial_state.turn_count == 0


def test_load_trial_sources_caps_at_max_live_view_trials(organization, workspace):
    from simulate.constants.live_view import MAX_LIVE_VIEW_TRIALS
    from simulate.selectors.live_run import _load_trial_sources

    job = _create_run_for_script(
        organization,
        workspace,
        load_script("legacy_guest_no_turns"),
        key_prefix="snap-trial-cap",
    )
    execution = job.test_execution
    assert execution is not None
    seed_call = CallExecution.no_workspace_objects.filter(
        test_execution=execution
    ).first()
    assert seed_call is not None
    CallExecution.no_workspace_objects.bulk_create(
        [
            CallExecution(
                test_execution=execution,
                scenario_id=seed_call.scenario_id,
                status=CallExecution.CallStatus.REGISTERED,
                call_metadata={"harness_scenario_key": f"sc-cap-{index:04d}"},
            )
            for index in range(MAX_LIVE_VIEW_TRIALS + 15)
        ]
    )

    sources = _load_trial_sources(execution, None, frozenset())
    assert len(sources) == MAX_LIVE_VIEW_TRIALS


@override_settings(SIMULATE_LIVE_VIEW_ENABLED=True)
def test_cached_snapshot_overlays_fresh_heartbeat_liveness_without_invalidating_cache(
    organization, workspace, django_capture_on_commit_callbacks
):
    from simulate.constants.live_view import AlkV14EventType
    from simulate.models import HostedHarnessScenario
    from simulate.selectors.live_run import get_live_run_snapshot
    from simulate.services.hosted_harness import register_attempt
    from simulate.services.hosted_harness_ingestion import (
        canonical_digest,
        ingest_event_batch,
    )

    job = _create_run_for_script(
        organization,
        workspace,
        load_script("legacy_guest_no_turns"),
        key_prefix="snap-heartbeat-liveness",
    )
    capability = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="snap-heartbeat-liveness-sandbox",
    )
    execution = job.test_execution
    assert execution is not None
    registered_key = (
        HostedHarnessExecution.no_workspace_objects.filter(job=job)
        .values_list("execution_key", flat=True)
        .first()
        or HostedHarnessScenario.no_workspace_objects.filter(job=job)
        .values_list("scenario_key", flat=True)
        .first()
    )
    assert isinstance(registered_key, str) and registered_key

    t0 = timezone.now()
    first_event = {
        "event_id": f"evt-{uuid.uuid4().hex}",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "sequence": 1,
        "emitted_at": t0.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "stage": "running",
        "type": LiveViewEventType.SCENARIO_STARTED.value,
        "payload": {"scenario_key": registered_key},
        "digest": canonical_digest({"scenario_key": registered_key}),
    }
    with (
        django_capture_on_commit_callbacks(execute=True),
        patch(
            "simulate.services.hosted_harness_ingestion.timezone.now", return_value=t0
        ),
    ):
        res_start = ingest_event_batch(capability.attempt, [first_event])
    assert res_start["rejected"] == []

    initial_snapshot = get_live_run_snapshot(execution, use_cache=True, server_now=t0)
    assert initial_snapshot["cursor"] == "1"
    initial_last_event_at = initial_snapshot["run"]["last_event_at"]
    assert initial_last_event_at is not None

    t_hb = t0 + timedelta(seconds=18)
    hb_payload = {"active": [registered_key], "queued": 0}
    hb_event = {
        "event_id": f"evt-{uuid.uuid4().hex}",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "sequence": 2,
        "emitted_at": t_hb.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "stage": "running",
        "type": AlkV14EventType.HEARTBEAT.value,
        "payload": hb_payload,
        "digest": canonical_digest(hb_payload),
    }
    with (
        django_capture_on_commit_callbacks(execute=True),
        patch(
            "simulate.services.hosted_harness_ingestion.timezone.now", return_value=t_hb
        ),
    ):
        res_hb = ingest_event_batch(capability.attempt, [hb_event])
    assert res_hb["rejected"] == []

    t_poll = t0 + timedelta(seconds=20)
    with patch(
        "simulate.selectors.live_run._build_live_run_snapshot_with_expiry",
        side_effect=AssertionError("Expected snapshot cache hit, not DB rebuild"),
    ):
        cached_snapshot = get_live_run_snapshot(
            execution, use_cache=True, server_now=t_poll
        )

    assert cached_snapshot["cursor"] == "2"
    refreshed_last = datetime.fromisoformat(
        cached_snapshot["run"]["last_event_at"].replace("Z", "+00:00")
    )
    server_now_dt = datetime.fromisoformat(
        cached_snapshot["server_now"].replace("Z", "+00:00")
    )
    assert (server_now_dt - refreshed_last).total_seconds() == pytest.approx(
        2.0, abs=0.05
    )
    assert cached_snapshot["run"]["last_event_at"] != initial_last_event_at


def test_write_liveness_cache_uses_atomic_redis_lua_eval_and_prevents_regression(
    organization, workspace
):
    from simulate.selectors.live_run import (
        _LIVENESS_UPDATE_LUA,
        _read_liveness_cache,
        _write_liveness_cache,
    )

    execution_id = str(uuid.uuid4())
    t_old = datetime(2026, 12, 5, 10, 0, 10, tzinfo=UTC)
    t_new = datetime(2026, 12, 5, 10, 0, 25, 123456, tzinfo=UTC)

    class _FakeAtomicRedisClient:
        def __init__(self) -> None:
            self.hashes: dict[str, dict[str, str]] = {}
            self.ttls: dict[str, int] = {}
            self.eval_calls: list[tuple[str, int, tuple[str, ...]]] = []
            self._lock = threading.Lock()

        def eval(self, script: str, numkeys: int, *args: str):
            assert script == _LIVENESS_UPDATE_LUA
            assert numkeys == 1
            key, ts_arg, iso_arg, cursor_arg, ttl_arg = args
            self.eval_calls.append((script, numkeys, args))
            incoming_ts_us = int(ts_arg)
            incoming_cursor = int(cursor_arg)
            with self._lock:
                bucket = self.hashes.setdefault(key, {})
                cur_ts_us = int(bucket.get("ts_us", "-1"))
                cur_cursor = int(bucket.get("cursor", "-1"))
                if incoming_ts_us >= 0 and incoming_ts_us > cur_ts_us and iso_arg:
                    bucket["ts_us"] = ts_arg
                    bucket["last_event_at"] = iso_arg
                if incoming_cursor > 0 and incoming_cursor > cur_cursor:
                    bucket["cursor"] = cursor_arg
                self.ttls[key] = int(ttl_arg)
                return [bucket.get("last_event_at", ""), bucket.get("cursor", "")]

        def hmget(self, key: str, *fields: str):
            with self._lock:
                bucket = self.hashes.get(key, {})
                return [
                    bucket[f].encode("utf-8") if f in bucket else None for f in fields
                ]

    fake_redis = _FakeAtomicRedisClient()
    with patch(
        "simulate.selectors.live_run._get_liveness_redis_client",
        return_value=fake_redis,
    ):
        _write_liveness_cache(
            execution_id,
            last_event_at=t_new.isoformat().replace("+00:00", "Z"),
            cursor=12,
        )
        # Older out-of-order write must NEVER regress last_event_at or cursor.
        _write_liveness_cache(
            execution_id,
            last_event_at=t_old.isoformat().replace("+00:00", "Z"),
            cursor=9,
        )
        read_back = _read_liveness_cache(execution_id)

    assert len(fake_redis.eval_calls) == 2
    assert read_back == {
        "last_event_at": t_new.isoformat().replace("+00:00", "Z"),
        "cursor": 12,
    }


def test_write_liveness_cache_local_lock_prevents_overlapping_callback_regression():
    from django.core.cache.backends.locmem import LocMemCache

    from simulate.selectors.live_run import (
        _read_liveness_cache,
        _write_liveness_cache,
    )

    execution_id = str(uuid.uuid4())
    t_base = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
    t_old = datetime(2026, 12, 5, 10, 0, 10, tzinfo=UTC)
    t_new = datetime(2026, 12, 5, 10, 0, 25, tzinfo=UTC)

    local_cache = LocMemCache(f"liveness-lock-test-{uuid.uuid4().hex}", {})
    orig_get = local_cache.get
    first_reader_entered = threading.Event()
    release_first_reader = threading.Event()
    get_call_count = 0

    def _delayed_first_get(key, *args, **kwargs):
        nonlocal get_call_count
        result = orig_get(key, *args, **kwargs)
        if execution_id in str(key):
            get_call_count += 1
            if get_call_count == 1:
                first_reader_entered.set()
                release_first_reader.wait(timeout=2.0)
        return result

    errors: list[BaseException] = []

    def _run_write(ts: datetime, cursor: int) -> None:
        try:
            _write_liveness_cache(
                execution_id,
                last_event_at=ts.isoformat().replace("+00:00", "Z"),
                cursor=cursor,
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with patch("simulate.selectors.live_run.cache", local_cache):
        _write_liveness_cache(
            execution_id,
            last_event_at=t_base.isoformat().replace("+00:00", "Z"),
            cursor=1,
        )
        with patch.object(local_cache, "get", side_effect=_delayed_first_get):
            older_thread = threading.Thread(target=_run_write, args=(t_old, 5))
            newer_thread = threading.Thread(target=_run_write, args=(t_new, 10))
            older_thread.start()
            assert first_reader_entered.wait(timeout=2.0)
            newer_thread.start()
            threading.Event().wait(0.05)
            release_first_reader.set()
            older_thread.join(timeout=5.0)
            newer_thread.join(timeout=5.0)

        assert not errors
        assert _read_liveness_cache(execution_id) == {
            "last_event_at": t_new.isoformat().replace("+00:00", "Z"),
            "cursor": 10,
        }


@pytest.mark.django_db
def test_voice_turn_count_counts_agent_turns_only_during_streaming_and_after_receipt(
    organization, workspace
):
    script = load_script("voice_vapi_happy")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="voice-turn-parity"
    )
    attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
    run_job.state = HostedHarnessJob.State.RUNNING
    run_job.save(update_fields=["state", "updated_at"])

    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
        .select_related("source_scenario", "call_execution")
        .order_by("execution_key")
    )
    first_exec, second_exec = executions[0], executions[1]
    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )

    # Trial 1: [caller, agent] -> 1 agent turn
    _create_accepted_event(
        attempt,
        sequence=1,
        event_type=LiveViewEventType.SCENARIO_STARTED.value,
        payload={"scenario_key": first_exec.execution_key, "world_index": 0},
    )
    for idx, role in enumerate([LiveTurnRole.CALLER.value, LiveTurnRole.AGENT.value]):
        _create_accepted_event(
            attempt,
            sequence=2 + idx,
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload={
                "scenario_key": first_exec.execution_key,
                "turn": idx,
                "role": role,
                "participant": "Caller"
                if role == LiveTurnRole.CALLER.value
                else "Agent",
                "start_ms": idx * 500,
                "end_ms": idx * 500 + 300,
                "text": f"Turn {idx}",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            },
        )

    # Trial 2: [agent, caller, agent, caller] -> 2 agent turns
    _create_accepted_event(
        attempt,
        sequence=10,
        event_type=LiveViewEventType.SCENARIO_STARTED.value,
        payload={"scenario_key": second_exec.execution_key, "world_index": 1},
    )
    for idx, role in enumerate(
        [
            LiveTurnRole.AGENT.value,
            LiveTurnRole.CALLER.value,
            LiveTurnRole.AGENT.value,
            LiveTurnRole.CALLER.value,
        ]
    ):
        _create_accepted_event(
            attempt,
            sequence=11 + idx,
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload={
                "scenario_key": second_exec.execution_key,
                "turn": idx,
                "role": role,
                "participant": "Caller"
                if role == LiveTurnRole.CALLER.value
                else "Agent",
                "start_ms": idx * 500,
                "end_ms": idx * 500 + 300,
                "text": f"Turn {idx}",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            },
        )

    streaming_snapshot = build_live_run_snapshot(test_execution)
    streaming_by_key = {
        row["scenario_key"]: row for row in streaming_snapshot["trials"]
    }
    assert streaming_by_key[first_exec.execution_key]["turn_count"] == 1
    assert streaming_by_key[second_exec.execution_key]["turn_count"] == 2

    # Post-receipt: conversation_metrics_data["turn_count"] (written by alk_simulate_ingestion)
    # wins over receipt.call.turns (total message count) so Live View matches Results & Share.
    now = timezone.now()
    for exec_row, total_messages, agent_turns in (
        (first_exec, 2, 1),
        (second_exec, 4, 2),
    ):
        receipt_body = _make_signed_receipt(
            attempt,
            exec_row,
            receipt_status="passed",
            call_payload={
                "started_at": (now - timedelta(seconds=10))
                .astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z"),
                "ended_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "duration_ms": 10000,
                "turns": total_messages,
                "transcript_artifact": None,
                "recording_artifacts": [],
                "stop_reason": "script_completed",
                "script_completed": True,
            },
        )
        ingest_result_receipt(attempt, receipt_body, replay_usage=False)
        CallExecution.no_workspace_objects.filter(id=exec_row.call_execution_id).update(
            conversation_metrics_data={
                "turn_count": agent_turns,
                "message_count": total_messages,
            }
        )

    post_receipt_snapshot = build_live_run_snapshot(test_execution)
    post_by_key = {row["scenario_key"]: row for row in post_receipt_snapshot["trials"]}
    assert post_by_key[first_exec.execution_key]["turn_count"] == 1
    assert post_by_key[second_exec.execution_key]["turn_count"] == 2


@pytest.mark.django_db
def test_canceled_job_without_confirmation_reports_terminal_stop_unconfirmed_across_all_surfaces(
    organization, workspace
):
    from simulate.constants.live_view import TERMINAL_LIVE_RUN_STATUSES
    from simulate.selectors.harness_submit import (
        derive_live_run_status as derive_submit_status,
    )
    from simulate.selectors.live_run import derive_live_run_status
    from simulate.selectors.run_share import derive_run_status as derive_share_status
    from simulate.services.run_groups import _derive_base_live_status

    now = timezone.now()
    script = load_script("sandbox_stop_cleanup_ok")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="vel3-unconfirmed-cancel"
    )
    run_job.state = HostedHarnessJob.State.CANCELED
    run_job.terminal_at = now
    run_job.save(update_fields=["state", "terminal_at", "updated_at"])
    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )
    test_execution.status = TestExecution.ExecutionStatus.CANCELLED
    test_execution.completed_at = now
    test_execution.save(update_fields=["status", "completed_at", "updated_at"])

    # No cancel record / cancel_status is None -> terminal stop_unconfirmed across all 4 surfaces.
    assert (
        derive_live_run_status(test_execution, run_job)
        == LiveRunStatus.STOP_UNCONFIRMED
    )
    assert derive_submit_status(run_job) == LiveRunStatus.STOP_UNCONFIRMED
    assert (
        derive_share_status(test_execution, run_job) == LiveRunStatus.STOP_UNCONFIRMED
    )
    assert _derive_base_live_status(run_job) == LiveRunStatus.STOP_UNCONFIRMED

    snapshot = build_live_run_snapshot(test_execution)
    assert snapshot["run"]["status"] == LiveRunStatus.STOP_UNCONFIRMED.value
    assert snapshot["run"]["ended_at"] is not None
    assert LiveRunStatus.STOP_UNCONFIRMED in TERMINAL_LIVE_RUN_STATUSES

    # Remote endpoint stop with no cancel record -> terminal stop_unconfirmed across all 4 surfaces.
    endpoint_script = load_script("endpoint_stop_never_confirmed")
    endpoint_job = _create_run_for_script(
        organization, workspace, endpoint_script, key_prefix="vel3-endpoint-cancel"
    )
    endpoint_job.state = HostedHarnessJob.State.CANCELED
    endpoint_job.terminal_at = now
    endpoint_job.save(update_fields=["state", "terminal_at", "updated_at"])
    endpoint_execution = TestExecution.no_workspace_objects.get(
        id=endpoint_job.test_execution_id
    )
    endpoint_execution.status = TestExecution.ExecutionStatus.CANCELLED
    endpoint_execution.completed_at = now
    endpoint_execution.save(update_fields=["status", "completed_at", "updated_at"])
    assert (
        derive_live_run_status(endpoint_execution, endpoint_job)
        == LiveRunStatus.STOP_UNCONFIRMED
    )
    assert derive_submit_status(endpoint_job) == LiveRunStatus.STOP_UNCONFIRMED
    assert (
        derive_share_status(endpoint_execution, endpoint_job)
        == LiveRunStatus.STOP_UNCONFIRMED
    )
    assert _derive_base_live_status(endpoint_job) == LiveRunStatus.STOP_UNCONFIRMED


@pytest.mark.django_db
def test_human_scenario_title_replaces_machine_evidence_and_case_slugs(
    organization, workspace
):
    from simulate.models import HostedHarnessScenario, Scenarios

    script = load_script("chat_code_agent_happy")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="vel5-human-titles"
    )
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
        .select_related("source_scenario", "call_execution", "call_execution__scenario")
        .order_by("execution_key")
    )
    first_exec, second_exec = executions[0], executions[1]
    HostedHarnessScenario.no_workspace_objects.filter(
        id=first_exec.source_scenario_id
    ).update(name="evidence-5c9e632b011d")
    CallExecution.no_workspace_objects.filter(id=first_exec.call_execution_id).update(
        call_metadata={
            **(first_exec.call_execution.call_metadata or {}),
            "title": "Prevent duplicate refund on retry",
        }
    )
    HostedHarnessScenario.no_workspace_objects.filter(
        id=second_exec.source_scenario_id
    ).update(name="case-002")
    CallExecution.no_workspace_objects.filter(id=second_exec.call_execution_id).update(
        call_metadata={
            **(second_exec.call_execution.call_metadata or {}),
            "summary": "Update workspace seat count",
        }
    )
    Scenarios.no_workspace_objects.filter(
        id=first_exec.call_execution.scenario_id
    ).update(name="evidence-5c9e632b011d", metadata={})

    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )
    snapshot = build_live_run_snapshot(test_execution)
    by_key = {row["scenario_key"]: row["scenario_name"] for row in snapshot["trials"]}
    assert by_key[first_exec.execution_key] == "Prevent duplicate refund on retry"
    assert by_key[second_exec.execution_key] == "Update workspace seat count"


@pytest.mark.django_db
def test_resume_in_place_exposes_trial_attempt_number_retried_count_and_original_stop(
    organization, workspace
):
    from simulate.services.harness_cancel import (
        Confirmation,
        record_confirmation,
    )
    from simulate.services.hosted_harness import request_cancellation

    script = load_script("sandbox_stop_cleanup_ok")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="vel-d2-attempt-num"
    )
    attempt_1 = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
        .select_related("source_scenario", "call_execution")
        .order_by("execution_key")
    )
    now = timezone.now()
    # Trial 0 finished in attempt 1; trials 1, 2, 3 unfinished when stopped.
    receipt_1 = _make_signed_receipt(
        attempt_1,
        executions[0],
        receipt_status="passed",
        call_payload={
            "started_at": (now - timedelta(seconds=10))
            .astimezone(UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "ended_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "duration_ms": 10000,
            "turns": 2,
            "transcript_artifact": None,
            "recording_artifacts": [],
            "stop_reason": "script_completed",
            "script_completed": True,
        },
    )
    ingest_result_receipt(attempt_1, receipt_1, replay_usage=False)

    request_cancellation(run_job, "user_canceled")
    run_job.refresh_from_db()
    run_job.state = HostedHarnessJob.State.CANCELED
    run_job.terminal_at = now
    run_job.save(update_fields=["state", "terminal_at", "updated_at"])
    record_confirmation(run_job.id, Confirmation.SANDBOX_ABSENT)

    # Simulate resume-in-place into attempt 2 for the 3 unfinished trials.
    rerun_keys = [ex.execution_key for ex in executions[1:]]
    payload = dict(run_job.payload or {})
    meta = dict(payload.get("metadata") or {})
    meta["rerun_execution_keys"] = rerun_keys
    meta["attempt_cycle_start"] = 2
    payload["metadata"] = meta
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=HostedHarnessJob.State.RUNNING,
        current_attempt_number=2,
        terminal_at=None,
        cancel_requested_at=None,
        payload=payload,
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=run_job,
        attempt_number=2,
        state=HostedHarnessAttempt.State.RUNNING,
        expires_at=now + timedelta(hours=1),
    )
    TestExecution.no_workspace_objects.filter(id=run_job.test_execution_id).update(
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={
            "resumes": [
                {
                    "at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "by": None,
                    "calls": 3,
                }
            ]
        },
    )

    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )
    snapshot = build_live_run_snapshot(test_execution)
    _assert_snapshot_invariants(
        snapshot, job=HostedHarnessJob.no_workspace_objects.get(id=run_job.id)
    )
    by_key = {row["scenario_key"]: row for row in snapshot["trials"]}
    assert by_key[executions[0].execution_key]["attempt_number"] == 1
    for retried_exec in executions[1:]:
        assert by_key[retried_exec.execution_key]["attempt_number"] == 2
    assert snapshot["run"]["resume"]["retried_count"] == 3
    assert len(snapshot["run"]["stops"]) >= 1


@pytest.mark.django_db
def test_voice_streaming_turn_count_uses_agent_allowlist_and_matches_shared_transcript_fallback(
    organization, workspace
):
    from simulate.models import CallTranscript, SimulationRunShareLink
    from simulate.selectors.run_share import build_shared_run_report

    script = load_script("voice_vapi_happy")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="r5-voice-turns"
    )
    attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
    run_job.state = HostedHarnessJob.State.RUNNING
    run_job.save(update_fields=["state", "updated_at"])

    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run_job).order_by(
            "execution_key"
        )
    )
    target_exec = executions[0]
    _create_accepted_event(
        attempt,
        sequence=1,
        event_type=LiveViewEventType.SCENARIO_STARTED.value,
        payload={"scenario_key": target_exec.execution_key, "world_index": 0},
    )
    roles = [
        "caller",
        "agent",
        "user",
        "worker",
        "",
        "system",
        "assistant",
        "bot",
    ]
    for idx, role in enumerate(roles):
        payload: dict[str, Any] = {
            "scenario_key": target_exec.execution_key,
            "turn": idx,
            "participant": role or "unknown",
            "start_ms": idx * 1000,
            "end_ms": idx * 1000 + 500,
            "text": f"line {idx}",
            "truncated": False,
            "interrupted": False,
            "tool_calls": [],
            "handoff": None,
        }
        if role:
            payload["role"] = role
        _create_accepted_event(
            attempt,
            sequence=2 + idx,
            event_type=LiveViewEventType.SCENARIO_TURN.value,
            payload=payload,
        )

    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )
    streaming_snapshot = build_live_run_snapshot(test_execution)
    streaming_row = next(
        row
        for row in streaming_snapshot["trials"]
        if row["scenario_key"] == target_exec.execution_key
    )
    # Only explicit agent allow-list roles ("agent", "assistant", "bot") count while streaming.
    assert streaming_row["turn_count"] == 3

    # Settle with missing metrics and missing receipt call.turns, leaving only CallTranscript rows.
    now = timezone.now()
    call = CallExecution.no_workspace_objects.get(id=target_exec.call_execution_id)
    call.status = CallExecution.CallStatus.COMPLETED
    call.simulation_call_type = CallExecution.SimulationCallType.VOICE
    call.started_at = now - timedelta(seconds=10)
    call.ended_at = now
    call.completed_at = now
    call.conversation_metrics_data = {}
    call.save(
        update_fields=[
            "status",
            "simulation_call_type",
            "started_at",
            "ended_at",
            "completed_at",
            "conversation_metrics_data",
            "updated_at",
        ]
    )
    CallTranscript.no_workspace_objects.bulk_create(
        [
            CallTranscript(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.USER,
                content="Hi",
                start_time_ms=0,
                end_time_ms=100,
            ),
            CallTranscript(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
                content="Hello",
                start_time_ms=200,
                end_time_ms=300,
            ),
            CallTranscript(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.SYSTEM,
                content="Notice",
                start_time_ms=400,
                end_time_ms=500,
            ),
            CallTranscript(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
                content="Done",
                start_time_ms=600,
                end_time_ms=700,
            ),
        ]
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run_job,
        attempt=attempt,
        scenario=target_exec.source_scenario,
        execution=target_exec,
        attempt_number=1,
        digest="sha256:" + "a" * 64,
        status="passed",
        body={"status": "passed", "call": {}},
    )
    run_job.state = HostedHarnessJob.State.COMPLETED
    run_job.terminal_at = now
    run_job.save(update_fields=["state", "terminal_at", "updated_at"])
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.completed_at = now
    test_execution.save(update_fields=["status", "completed_at", "updated_at"])
    test_execution = TestExecution.no_workspace_objects.get(id=test_execution.id)

    settled_snapshot = build_live_run_snapshot(test_execution)
    settled_live_row = next(
        row
        for row in settled_snapshot["trials"]
        if row["scenario_key"] == target_exec.execution_key
    )
    link = SimulationRunShareLink.no_workspace_objects.create(
        test_execution=test_execution,
        organization=organization,
        workspace=workspace,
        token=uuid.uuid4().hex.ljust(64, "0")[:64],
    )
    shared_report = build_shared_run_report(link)
    shared_row = next(
        row
        for row in shared_report["trials"]
        if row["scenario_key"] == target_exec.execution_key
    )
    assert settled_live_row["turn_count"] == 2
    assert shared_row["turn_count"] == 2


@pytest.mark.django_db
def test_retried_count_matches_between_live_snapshot_and_resume_state(
    organization, workspace
):
    from simulate.selectors.run_resume import resume_state

    script = load_script("sandbox_stop_cleanup_ok")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="r5-retried-parity"
    )
    now = timezone.now()
    attempt_1 = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
    attempt_2 = HostedHarnessAttempt.no_workspace_objects.create(
        job=run_job,
        attempt_number=2,
        state=HostedHarnessAttempt.State.COMPLETED,
        expires_at=now + timedelta(hours=1),
    )
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run_job).order_by(
            "execution_key"
        )
    )
    # 1 trial settled on attempt 1, 2 trials settled on attempt 2, with empty resumes history & no rerun_keys.
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run_job,
        attempt=attempt_1,
        scenario=executions[0].source_scenario,
        execution=executions[0],
        attempt_number=1,
        digest="sha256:" + "1" * 64,
        status="passed",
        body={"status": "passed", "call": {"turns": 1}},
    )
    for idx, retried_exec in enumerate(executions[1:3], start=2):
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run_job,
            attempt=attempt_2,
            scenario=retried_exec.source_scenario,
            execution=retried_exec,
            attempt_number=2,
            digest="sha256:" + str(idx) * 64,
            status="passed",
            body={"status": "passed", "call": {"turns": 2}},
        )
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_attempt_number=2,
        terminal_at=now,
    )
    TestExecution.no_workspace_objects.filter(id=run_job.test_execution_id).update(
        status=TestExecution.ExecutionStatus.COMPLETED,
        completed_at=now,
    )
    run_job.refresh_from_db()
    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )

    live_retried = build_live_run_snapshot(test_execution)["run"]["resume"][
        "retried_count"
    ]
    state_default = resume_state(test_execution)
    state_with_job = resume_state(test_execution, run_job)
    assert live_retried == 2
    assert state_default.retried_count == 2
    assert state_with_job.retried_count == 2


@pytest.mark.django_db
@override_settings(SIMULATE_LIVE_VIEW_ENABLED=True)
def test_results_table_exposes_human_scenario_name_and_attempt_number(
    organization, workspace
):
    from simulate.models import HostedHarnessScenario
    from simulate.services.run_results_v3 import build_call_rows
    from simulate.views.run_results_v3 import RunCallSerializer

    script = load_script("sandbox_stop_cleanup_ok")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="r5-results-name-attempt"
    )
    now = timezone.now()
    attempt_1 = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
    attempt_2 = HostedHarnessAttempt.no_workspace_objects.create(
        job=run_job,
        attempt_number=2,
        state=HostedHarnessAttempt.State.COMPLETED,
        expires_at=now + timedelta(hours=1),
    )
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
        .select_related("source_scenario", "call_execution")
        .order_by("execution_key")
    )
    first_exec, second_exec = executions[0], executions[1]
    HostedHarnessScenario.no_workspace_objects.filter(
        id=first_exec.source_scenario_id
    ).update(name="Update workspace seat count")
    HostedHarnessScenario.no_workspace_objects.filter(
        id=second_exec.source_scenario_id
    ).update(name="evidence-5c9e632b011d")
    CallExecution.no_workspace_objects.filter(id=second_exec.call_execution_id).update(
        call_metadata={
            **(second_exec.call_execution.call_metadata or {}),
            "title": "Deliver billing receipt",
        }
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run_job,
        attempt=attempt_1,
        scenario=first_exec.source_scenario,
        execution=first_exec,
        attempt_number=1,
        digest="sha256:" + "c" * 64,
        status="passed",
        body={"status": "passed", "attempt_number": 1, "call": {"turns": 1}},
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run_job,
        attempt=attempt_2,
        scenario=second_exec.source_scenario,
        execution=second_exec,
        attempt_number=2,
        digest="sha256:" + "d" * 64,
        status="passed",
        body={"status": "passed", "attempt_number": 2, "call": {"turns": 2}},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_attempt_number=2,
        terminal_at=now,
    )
    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )
    calls = list(
        CallExecution.no_workspace_objects.filter(
            id__in=[first_exec.call_execution_id, second_exec.call_execution_id]
        ).select_related("scenario")
    )
    rows, _ = build_call_rows(test_execution, calls)
    by_id = {row["id"]: row for row in rows}
    first_row = by_id[str(first_exec.call_execution_id)]
    second_row = by_id[str(second_exec.call_execution_id)]

    assert first_row["scenario"] == "Update workspace seat count"
    assert first_row["attempt_number"] == 1
    assert second_row["scenario"] == "Deliver billing receipt"
    assert second_row["attempt_number"] == 2
    for row in rows:
        serializer = RunCallSerializer(data=row)
        assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
def test_non_hosted_dataset_scenario_preserves_human_name_in_live_view(
    organization, workspace
):
    from simulate.models import RunTest, Scenarios
    from simulate.services.run_results_v3 import build_call_rows

    run_test = RunTest.no_workspace_objects.create(
        name="Classic voice run",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    scenario = Scenarios.objects.create(
        name="Classic Billing Refund Inquiry",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={},
    )

    snapshot = build_live_run_snapshot(execution)
    serializer = LiveRunSnapshotSerializer(data=snapshot)
    assert serializer.is_valid(), serializer.errors
    assert len(snapshot["trials"]) == 1
    trial = snapshot["trials"][0]
    assert trial["scenario_name"] == "Classic Billing Refund Inquiry"
    assert trial["scenario_name"] != str(call.id)

    results_rows, _ = build_call_rows(execution, [call])
    assert results_rows[0]["scenario"] == "Classic Billing Refund Inquiry"


@pytest.mark.django_db
def test_results_table_preserves_dev_scenario_name_when_live_view_flag_off(
    organization, workspace
):
    """When SIMULATE_LIVE_VIEW_ENABLED=False, build_call_rows preserves call.scenario.name."""
    from simulate.models import HostedHarnessScenario
    from simulate.services.run_results_v3 import build_call_rows

    script = load_script("sandbox_stop_cleanup_ok")
    run_job = _create_run_for_script(
        organization, workspace, script, key_prefix="p1-4-results-flag-off"
    )
    execution_row = (
        HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
        .select_related("source_scenario", "call_execution", "call_execution__scenario")
        .order_by("execution_key")
        .first()
    )
    assert execution_row is not None
    HostedHarnessScenario.no_workspace_objects.filter(
        id=execution_row.source_scenario_id
    ).update(name="Resolved Human Title")
    test_execution = TestExecution.no_workspace_objects.get(
        id=run_job.test_execution_id
    )
    calls = list(
        CallExecution.no_workspace_objects.filter(
            id=execution_row.call_execution_id
        ).select_related("scenario")
    )
    original_name = calls[0].scenario.name

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        rows_off, _ = build_call_rows(test_execution, calls)
    assert rows_off[0]["scenario"] == original_name

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
    ):
        rows_org_on, _ = build_call_rows(test_execution, calls)
    assert rows_org_on[0]["scenario"] == "Resolved Human Title"


@pytest.mark.django_db
@override_settings(SIMULATE_LIVE_VIEW_ENABLED=True)
def test_cached_snapshot_overlays_scenario_turns_without_invalidating_cache_chat_and_voice(
    organization, workspace, django_capture_on_commit_callbacks
):
    """scenario_turn updates cached snapshot turn_count & cursor via overlay without DB rebuild."""
    from simulate.constants.live_view import AlkV14EventType
    from simulate.selectors.live_run import get_live_run_snapshot
    from simulate.services.hosted_harness import register_attempt
    from simulate.services.hosted_harness_ingestion import (
        canonical_digest,
        ingest_event_batch,
    )

    for script_name, expected_delta in (
        ("chat_code_agent_happy", 2),
        ("voice_vapi_happy", 1),
    ):
        job = _create_run_for_script(
            organization,
            workspace,
            load_script(script_name),
            key_prefix=f"p2-8-turn-overlay-{script_name}",
        )
        capability = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref=f"sbx-overlay-{script_name}",
        )
        execution = job.test_execution
        assert execution is not None
        registered_key = (
            HostedHarnessExecution.no_workspace_objects.filter(job=job)
            .values_list("execution_key", flat=True)
            .first()
        )
        assert isinstance(registered_key, str) and registered_key
        t0 = timezone.now()

        start_event = {
            "event_id": f"evt-{uuid.uuid4().hex}",
            "job_id": str(job.id),
            "attempt_id": str(capability.attempt.id),
            "attempt_number": capability.attempt.attempt_number,
            "sequence": 1,
            "emitted_at": t0.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "stage": "running",
            "type": LiveViewEventType.SCENARIO_STARTED.value,
            "payload": {"scenario_key": registered_key},
            "digest": canonical_digest({"scenario_key": registered_key}),
        }
        with django_capture_on_commit_callbacks(execute=True):
            assert (
                ingest_event_batch(capability.attempt, [start_event])["rejected"] == []
            )

        warm = get_live_run_snapshot(execution, use_cache=True, server_now=t0)
        assert warm["cursor"] == "1"
        warm_trial = next(
            t for t in warm["trials"] if t["scenario_key"] == registered_key
        )
        assert warm_trial["turn_count"] == 0

        t1 = t0 + timedelta(seconds=3)
        caller_payload = {
            "scenario_key": registered_key,
            "turn": 1,
            "role": "caller",
            "participant": "Caller",
            "start_ms": 0,
            "end_ms": 500,
            "text": "Hi there",
            "truncated": False,
            "interrupted": False,
            "tool_calls": [],
            "handoff": None,
        }
        agent_payload = {
            "scenario_key": registered_key,
            "turn": 2,
            "role": "agent",
            "participant": "Agent",
            "start_ms": 600,
            "end_ms": 1200,
            "text": "How can I help?",
            "truncated": False,
            "interrupted": False,
            "tool_calls": [],
            "handoff": None,
        }
        turn_batch = [
            {
                "event_id": f"evt-{uuid.uuid4().hex}",
                "job_id": str(job.id),
                "attempt_id": str(capability.attempt.id),
                "attempt_number": capability.attempt.attempt_number,
                "sequence": 2,
                "emitted_at": t1.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "stage": "running",
                "type": AlkV14EventType.SCENARIO_TURN.value,
                "payload": caller_payload,
                "digest": canonical_digest(caller_payload),
            },
            {
                "event_id": f"evt-{uuid.uuid4().hex}",
                "job_id": str(job.id),
                "attempt_id": str(capability.attempt.id),
                "attempt_number": capability.attempt.attempt_number,
                "sequence": 3,
                "emitted_at": (t1 + timedelta(seconds=1)).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
                "stage": "running",
                "type": AlkV14EventType.SCENARIO_TURN.value,
                "payload": agent_payload,
                "digest": canonical_digest(agent_payload),
            },
        ]
        with django_capture_on_commit_callbacks(execute=True):
            assert ingest_event_batch(capability.attempt, turn_batch)["rejected"] == []

        with patch(
            "simulate.selectors.live_run._build_live_run_snapshot_with_expiry",
            side_effect=AssertionError(
                "scenario_turn must NOT invalidate snapshot cache"
            ),
        ):
            overlaid = get_live_run_snapshot(
                execution, use_cache=True, server_now=t1 + timedelta(seconds=2)
            )

        assert overlaid["cursor"] == "3"
        overlaid_trial = next(
            t for t in overlaid["trials"] if t["scenario_key"] == registered_key
        )
        assert overlaid_trial["turn_count"] == expected_delta

        # Parity check against a cold DB rebuild
        cold = get_live_run_snapshot(
            execution, use_cache=False, server_now=t1 + timedelta(seconds=2)
        )
        cold_trial = next(
            t for t in cold["trials"] if t["scenario_key"] == registered_key
        )
        assert overlaid_trial["turn_count"] == cold_trial["turn_count"]


@pytest.mark.django_db
def test_get_live_run_snapshot_single_flight_lock_prevents_cold_stampede(
    organization, workspace
):
    """Concurrent cold snapshot requests coalesce via Redis/cache single-flight lock."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from simulate.selectors import live_run as live_run_module

    job = _create_run_for_script(
        organization,
        workspace,
        load_script("chat_code_agent_happy"),
        key_prefix="p2-8-single-flight",
    )
    execution = job.test_execution
    assert execution is not None
    invalidate_live_run_snapshot(execution.id)

    now = timezone.now()
    precomputed_snapshot, precomputed_expiry = (
        live_run_module._build_live_run_snapshot_with_expiry(execution, server_now=now)
    )
    build_calls = 0
    build_lock = threading.Lock()
    build_started = threading.Event()
    allow_finish = threading.Event()

    def _slow_build(_exec, *, server_now=None):
        nonlocal build_calls
        with build_lock:
            build_calls += 1
        build_started.set()
        allow_finish.wait(timeout=2.0)
        return precomputed_snapshot, precomputed_expiry

    with (
        patch.object(
            live_run_module, "_load_projection_execution", return_value=execution
        ),
        patch.object(
            live_run_module,
            "_build_live_run_snapshot_with_expiry",
            side_effect=_slow_build,
        ),
    ):
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [
                pool.submit(
                    live_run_module.get_live_run_snapshot,
                    execution,
                    use_cache=True,
                    server_now=now,
                )
                for _ in range(8)
            ]
            assert build_started.wait(timeout=2.0)
            allow_finish.set()
            results = [f.result(timeout=5.0) for f in futures]

    assert build_calls == 1
    assert len(results) == 8
    assert all(res["run"]["test_execution_id"] == str(execution.id) for res in results)
