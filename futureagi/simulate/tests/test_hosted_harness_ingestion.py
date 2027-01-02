"""Ingesting a user-stopped call: the call reads cancelled, its sealed evidence is accepted, and the trial keeps the
records two participants named and the workers a notice names."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from simulate.models import CallExecution
from simulate.services import hosted_harness_ingestion as ingestion

pytestmark = pytest.mark.django_db


def test_user_canceled_receipt_marks_the_call_cancelled() -> None:
    body = {
        "status": "errored",
        "failure": {"code": "user_canceled", "domain": "platform_sync"},
        # The call genuinely started and ended: still cancelled, never completed.
        "call": {
            "started_at": "2026-11-14T10:00:00.000Z",
            "ended_at": "2026-11-14T10:00:40.000Z",
        },
    }
    assert ingestion._call_lifecycle_status(body) == CallExecution.CallStatus.CANCELLED
    other = {**body, "failure": {"code": "call_failed", "domain": "infrastructure"}}
    assert ingestion._call_lifecycle_status(other) == CallExecution.CallStatus.COMPLETED


def test_artifact_upload_and_receipt_after_cancel_keep_the_transcript() -> None:
    # Cancel marks the attempt canceled before the guest seals; the upload and receipt guards read only supersede and
    # expiry, so the sealed transcript and the receipt naming it are still accepted.
    attempt = SimpleNamespace(
        attempt_number=1,
        job=SimpleNamespace(current_attempt_number=1, credentials_revoked_through=0),
        expires_at=timezone.now() + timedelta(minutes=5),
        terminal_stage="canceled",
    )
    ingestion._assert_current_attempt(attempt)


def test_shared_records_and_bypass_notice_are_kept_and_served(
    organization, workspace
) -> None:
    from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY
    from simulate.tests.test_harness_call_actors import _ingest

    shared = [
        {
            "key": "order_id=1042",
            "argument": "order_id",
            "value": "1042",
            "actions": [
                {
                    "who": "worker:order_lookup",
                    "tool": "list_refunds",
                    "outcome": "committed",
                    "write": None,
                },
                {
                    "who": "worker:refund",
                    "tool": "issue_refund",
                    "outcome": "committed",
                    "write": True,
                },
            ],
            "committed_writes": 1,
            "truncated": False,
        }
    ]
    notice = {
        "code": "worker_channel_bypassed",
        "message": "Refund worker reached the world without their own channel.",
        "workers": ["refund"],
    }
    metadata: dict = {}
    _ingest(
        organization,
        workspace,
        "multi-agent-shared-records",
        CallExecution.SimulationCallType.VOICE,
        {
            "messages": [],
            "world_actors": {
                "actions": [],
                "state_changes": [],
                "shared_records": shared,
            },
            "notices": [notice, {**notice, "workers": [1]}],
        },
        metadata,
    )
    trial = metadata[TRIAL_STATE_KEY]
    assert trial["shared_records"] == shared
    assert trial["notices"][0]["workers"] == ["refund"]
    # A malformed list is dropped, never kept half-read.
    assert "workers" not in trial["notices"][1]
    served = _served_trial(trial)
    bypass = next(
        one for one in served["notices"] if one["code"] == "worker_channel_bypassed"
    )
    assert bypass["workers"] == ["refund"]
    assert served["shared_records"][0]["committed_writes"] == 1


def _shared_record(key, truncated, **sealed):
    return {
        "key": f"order_id={key}",
        "argument": "order_id",
        "value": str(key),
        "actions": [{"who": "agent", "tool": "get_order", "outcome": "read"}],
        "committed_writes": 0,
        "truncated": truncated,
        **sealed,
    }


def _served_trial(trial):
    from simulate.selectors.call_detail import trial_state
    from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY
    from simulate.views.run_results_v3 import TrialStateSerializer

    call = SimpleNamespace(id="c1", call_metadata={})
    return TrialStateSerializer(
        trial_state(call, metadata={TRIAL_STATE_KEY: trial})
    ).data


def test_the_sealed_truncation_flags_are_kept_and_served_as_sealed(
    organization, workspace
) -> None:
    from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY
    from simulate.tests.test_harness_call_actors import _ingest

    shared = [
        _shared_record(1, True, actions_truncated=True),
        _shared_record(2, True, actions_truncated=False),
    ]
    metadata: dict = {}
    _ingest(
        organization,
        workspace,
        "multi-agent-shared-records-cut",
        CallExecution.SimulationCallType.VOICE,
        {
            "messages": [],
            "world_actors": {
                "actions": [],
                "state_changes": [],
                "shared_records": shared,
                "shared_records_truncated": True,
            },
        },
        metadata,
    )
    trial = metadata[TRIAL_STATE_KEY]
    assert trial["shared_records_truncated"] is True
    served = _served_trial(trial)
    assert served["shared_records_truncated"] is True
    assert [one["actions_truncated"] for one in served["shared_records"]] == [
        True,
        False,
    ]
    assert [one["truncation"] for one in served["shared_records"]] == [
        "actions",
        "records",
    ]


def test_a_trial_sealed_before_the_flags_serves_neither_as_known() -> None:
    # Only the record's own `truncated`: which bound was reached is not known, so neither flag is guessed.
    served = _served_trial({"shared_records": [_shared_record(1, True)]})
    assert served["shared_records_truncated"] is None
    assert served["shared_records"][0]["actions_truncated"] is None
    assert served["shared_records"][0]["truncated"] is True
    assert served["shared_records"][0]["truncation"] == "unknown"


def test_a_shared_record_nothing_cut_serves_no_truncation() -> None:
    served = _served_trial(
        {"shared_records": [_shared_record(1, False, actions_truncated=False)]}
    )
    assert served["shared_records"][0]["truncation"] is None


def test_a_read_on_a_shared_record_is_served_as_a_read_not_a_commit() -> None:
    record = _shared_record(1042, False)
    record["actions"] = [
        {
            "who": "worker:order_lookup",
            "tool": "get_order",
            "outcome": "committed",
            "write": False,
        },
        {
            "who": "worker:refund",
            "tool": "issue_refund",
            "outcome": "committed",
            "write": True,
        },
        {"who": "agent", "tool": "lookup", "outcome": "refused", "write": False},
    ]
    served = _served_trial({"shared_records": [record]})

    assert [one["outcome"] for one in served["shared_records"][0]["actions"]] == [
        "read",
        "committed",
        "refused",
    ]


def test_completed_receipt_with_turns_and_no_transcript_logs_warning(
    organization, workspace, caplog
) -> None:
    import logging
    import uuid
    from unittest.mock import patch

    from simulate.models import (
        HostedHarnessArtifact,
        HostedHarnessJob,
        HostedHarnessScenario,
        RunTest,
        Scenarios,
        TestExecution,
    )

    run_test = RunTest.objects.create(
        name="Missing transcript warning",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(run_test=run_test)
    scenario = Scenarios.objects.create(
        name="Lost transcript scenario",
        source="test",
        organization=organization,
        workspace=workspace,
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest="digest",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={},
        run_test=run_test,
        test_execution=execution,
    )
    base_call = {
        "started_at": "2026-12-10T10:00:00Z",
        "ended_at": "2026-12-10T10:00:51Z",
        "duration_ms": 51_000,
        "turns": 3,
        "recording_artifacts": [],
        "transcript_artifact": None,
    }
    missing_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
    )
    missing_reg = HostedHarnessScenario.no_workspace_objects.create(
        job=job, scenario_key="lost-transcript", call_execution=missing_call
    )

    cua_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    cua_reg = HostedHarnessScenario.no_workspace_objects.create(
        job=job, scenario_key="cua-call", call_execution=cua_call
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        scenario_key="cua-call",
        kind="screenshot",
        sha256="a" * 64,
        object_key="simulate/screenshots/step1.png",
        content_type="image/png",
        size=128,
    )

    caplog.clear()
    with (
        caplog.at_level(
            logging.WARNING, logger="simulate.services.hosted_harness_ingestion"
        ),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        ingestion._apply_receipt_to_call(
            missing_reg,
            {"status": "passed", "call": base_call, "sub_goals": [], "evaluations": []},
        )
        assert (
            "hosted receipt completed with turns but no transcript artifact"
            in caplog.text
        )

        caplog.clear()
        ingestion._apply_receipt_to_call(
            cua_reg,
            {"status": "passed", "call": base_call, "sub_goals": [], "evaluations": []},
        )
        assert (
            "hosted receipt completed with turns but no transcript artifact"
            not in caplog.text
        )


def test_target_metrics_stores_and_clears_provider_end_reason() -> None:
    call = SimpleNamespace(call_metadata={}, conversation_metrics_data={})

    ingestion._apply_target_metrics(call, {"provider_end_reason": "inactivity"})
    assert call.call_metadata["provider_end_reason"] == "inactivity"

    # A rerun without provider_end_reason clears the prior attempt's value.
    ingestion._apply_target_metrics(call, {})
    assert "provider_end_reason" not in call.call_metadata

    ingestion._apply_target_metrics(call, {"provider_end_reason": "user_hangup"})
    assert call.call_metadata["provider_end_reason"] == "user_hangup"

    ingestion._apply_target_metrics(call, None)
    assert "provider_end_reason" not in call.call_metadata


def test_voice_transcript_stores_and_clears_ttfw_and_media_connected_offset(
    organization, workspace
) -> None:
    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from simulate.tests.test_harness_call_actors import _ingest

    metadata: dict = {}
    call = _ingest(
        organization,
        workspace,
        "retell-ttfw-timing",
        CallExecution.SimulationCallType.VOICE,
        {
            "recording_offset_ms": 13_500,
            "media_connected_offset_ms": 12_000,
            "ttfw_ms": 1_500,
            "messages": [
                {
                    "role": "assistant",
                    "content": "Hello, how can I help?",
                    "started_speaking_at": 113.5,
                    "stopped_speaking_at": 115.0,
                }
            ],
        },
        metadata,
    )

    assert metadata["media_connected_offset_ms"] == 12_000
    assert metadata["ttfw_ms"] == 1_500
    # Turn offsets remain anchored on recording_offset_ms, never shifted by media_connected_offset_ms.
    row = call.transcripts.get()
    assert row.start_time_ms == 13_500
    assert row.end_time_ms == 15_000

    # Serializer exposes the fields from call_metadata cleanly.
    call.call_metadata = {**metadata, "provider_end_reason": "agent_hangup"}
    call.save(update_fields=["call_metadata"])
    serialized = CallExecutionDetailSerializer(call).data
    assert serialized["ttfw_ms"] == 1_500
    assert serialized["media_connected_offset_ms"] == 12_000
    assert serialized["provider_end_reason"] == "agent_hangup"

    # A rerun whose transcript omits those timing fields clears them.
    _ingest(
        organization,
        workspace,
        "retell-ttfw-timing-rerun",
        CallExecution.SimulationCallType.VOICE,
        {
            "messages": [
                {
                    "role": "assistant",
                    "content": "Hi again.",
                    "started_speaking_at": 200.0,
                    "stopped_speaking_at": 201.0,
                }
            ],
        },
        metadata,
    )
    assert "media_connected_offset_ms" not in metadata
    assert "ttfw_ms" not in metadata


def test_voice_transcript_keeps_zero_ttfw_and_rejects_negative_or_bool_timing(
    organization, workspace
) -> None:
    from simulate.tests.test_harness_call_actors import _ingest

    metadata: dict = {}
    _ingest(
        organization,
        workspace,
        "retell-ttfw-zero",
        CallExecution.SimulationCallType.VOICE,
        {
            "media_connected_offset_ms": 0,
            "ttfw_ms": 0,
            "messages": [{"role": "assistant", "content": "Hello."}],
        },
        metadata,
    )
    assert metadata["media_connected_offset_ms"] == 0
    assert metadata["ttfw_ms"] == 0

    # Negative TTFW indicates inconsistent clocks and is cleared rather than clamped to 0.
    _ingest(
        organization,
        workspace,
        "retell-ttfw-negative",
        CallExecution.SimulationCallType.VOICE,
        {
            "ttfw_ms": -50,
            "messages": [{"role": "assistant", "content": "Hello."}],
        },
        metadata,
    )
    assert "ttfw_ms" not in metadata

    # Booleans are not timing numbers and are ignored.
    metadata["ttfw_ms"] = 500
    metadata["media_connected_offset_ms"] = 1000
    _ingest(
        organization,
        workspace,
        "retell-ttfw-bool",
        CallExecution.SimulationCallType.VOICE,
        {
            "ttfw_ms": True,
            "media_connected_offset_ms": False,
            "messages": [{"role": "assistant", "content": "Hello."}],
        },
        metadata,
    )
    assert "ttfw_ms" not in metadata
    assert "media_connected_offset_ms" not in metadata


@pytest.mark.django_db
def test_ingested_voice_call_duration_follows_start_and_end_times(
    organization, workspace
) -> None:
    import uuid
    from unittest.mock import patch

    from simulate.models import (
        HostedHarnessJob,
        HostedHarnessScenario,
        RunTest,
        Scenarios,
        TestExecution,
    )

    run_test = RunTest.objects.create(
        name="Voice duration parity",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    scenario = Scenarios.objects.create(
        name="Billing",
        source="Billing support",
        organization=organization,
        workspace=workspace,
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4().hex,
        idempotency_key=uuid.uuid4().hex,
        request_digest="digest-duration",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={},
        run_test=run_test,
        test_execution=execution,
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
    )
    reg = HostedHarnessScenario.no_workspace_objects.create(
        job=job, scenario_key="voice-duration-case", call_execution=call
    )
    body = {
        "status": "passed",
        "call": {
            "started_at": "2026-12-10T10:00:00Z",
            "ended_at": "2026-12-10T10:00:42Z",
            "duration_ms": 120_000,
            "turns": 2,
            "recording_artifacts": [],
            "transcript_artifact": None,
        },
        "sub_goals": [],
        "evaluations": [],
    }

    with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
        ingestion._apply_receipt_to_call(reg, body)

    call.refresh_from_db()
    assert call.duration_seconds == 42

    fallback_body = {
        "status": "passed",
        "call": {
            "duration_ms": 19_400,
            "turns": 2,
            "recording_artifacts": [],
            "transcript_artifact": None,
        },
        "sub_goals": [],
        "evaluations": [],
    }
    with (
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
        patch(
            "simulate.services.hosted_harness_ingestion.receipt_call_times",
            return_value=(None, None),
        ),
    ):
        ingestion._apply_receipt_to_call(reg, fallback_body)

    call.refresh_from_db()
    assert call.duration_seconds == 19
