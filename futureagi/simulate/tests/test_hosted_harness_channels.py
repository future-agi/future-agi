from __future__ import annotations

import hashlib
import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import override_settings
from django.utils import timezone as django_timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from simulate.models import (
    CallExecution,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.selectors.call_detail import tool_call_count
from simulate.serializers.hosted_harness import HarnessCallSerializer
from simulate.services.harness_scenarios import index_scenarios
from simulate.services.hosted_harness import (
    HostedHarnessError,
    activate_attempt_capability,
    canonical_digest,
    create_hosted_job,
    record_cleanup,
    register_attempt,
    update_execution_counts,
)
from simulate.services.hosted_harness_ingestion import (
    _apply_receipt_to_call,
    _apply_target_metrics,
    _call_lifecycle_status,
    _ingest_hosted_transcript,
    _normalized_artifact_content_type,
    _read_hosted_tool_trace,
    _receipt_evaluation_coverage,
    _receipt_evaluations,
    ingest_artifact,
    ingest_result_receipt,
)
from simulate.utils.processing_outcomes import SILENT_AGENT_SKIP_REASON

BASE = "/simulate/api/harness/attempts"


def test_retry_target_metrics_replace_tokens_without_erasing_other_metrics():
    call = SimpleNamespace(
        conversation_metrics_data={"csat_score": 8, "turn_count": 4},
        ended_reason="",
    )
    _apply_target_metrics(
        call,
        {
            "usage": {
                "prompt_tokens": 900,
                "completion_tokens": 100,
                "total_tokens": 1000,
            },
            "cost_cents": 12,
        },
    )
    assert call.conversation_metrics_data["total_tokens"] == 1000

    _apply_target_metrics(call, {"usage": {"prompt_tokens": 50}})
    assert call.conversation_metrics_data == {
        "csat_score": 8,
        "turn_count": 4,
        "input_tokens": 50,
    }
    assert call.customer_cost_cents is None

    _apply_target_metrics(call, None)
    assert call.conversation_metrics_data == {"csat_score": 8, "turn_count": 4}


@pytest.mark.django_db
def test_provision_binds_rows_indexed_during_authoring(organization):
    job, _ = create_hosted_job(
        organization,
        _payload(scenario_count=2),
        idempotency_key="bind-indexed-authoring-scenarios",
    )
    personas = [
        {
            "scenario_key": "late-refund",
            "name": "Sam",
            "situation": "My refund is late",
            "outcome": "Explain the status",
        },
        {
            "scenario_key": "duplicate-charge",
            "name": "Avery",
            "situation": "I was charged twice",
            "outcome": "Reverse the duplicate",
        },
    ]
    index_scenarios(job, personas)
    indexed_ids = set(job.scenario_registrations.values_list("id", flat=True))

    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    response = APIClient().post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Billing support suite",
            "modality": "text",
            "personas": personas,
        },
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 200, response.content
    job.refresh_from_db()
    registrations = list(
        job.scenario_registrations.select_related("scenario", "dataset_row")
    )
    assert {registration.id for registration in registrations} == indexed_ids
    assert all(registration.scenario_id for registration in registrations)
    assert all(registration.dataset_row_id for registration in registrations)


@pytest.mark.django_db
def test_provision_hides_rows_indexed_for_scenarios_the_suite_dropped(organization):
    from simulate.models import HostedHarnessScenario

    job, _ = create_hosted_job(
        organization,
        _payload(scenario_count=2),
        idempotency_key="provision-drops-stale-index-rows",
    )
    kept = {
        "scenario_key": "late-refund",
        "name": "Sam",
        "situation": "My refund is late",
    }
    added = {
        "scenario_key": "duplicate-charge",
        "name": "Avery",
        "situation": "Charged twice",
    }
    dropped = {
        "scenario_key": "wrong-address",
        "name": "Lee",
        "situation": "Wrong address",
    }
    index_scenarios(job, [kept, dropped])
    kept_id = job.scenario_registrations.get(scenario_key="late-refund").id

    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    response = APIClient().post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Billing support suite",
            "modality": "text",
            "personas": [kept, added],
        },
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 200, response.content
    live = {row.scenario_key: row for row in job.scenario_registrations.all()}
    assert set(live) == {"late-refund", "duplicate-charge"}
    assert live["late-refund"].id == kept_id
    assert all(row.scenario_id and row.dataset_row_id for row in live.values())
    stale = HostedHarnessScenario.all_objects.get(job=job, scenario_key="wrong-address")
    assert stale.deleted is True


@pytest.mark.django_db
def test_provision_still_refuses_to_drop_a_registered_scenario(organization):
    job, _ = create_hosted_job(
        organization,
        _payload(scenario_count=2),
        idempotency_key="provision-keeps-registered-rows",
    )
    kept = {
        "scenario_key": "late-refund",
        "name": "Sam",
        "situation": "My refund is late",
    }
    registered = {
        "scenario_key": "wrong-address",
        "name": "Lee",
        "situation": "Wrong address",
    }
    added = {
        "scenario_key": "duplicate-charge",
        "name": "Avery",
        "situation": "Charged twice",
    }
    index_scenarios(job, [kept, registered])
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client, headers = APIClient(), _headers(capability)
    first = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Suite",
            "modality": "text",
            "personas": [kept, registered],
        },
        format="json",
        **headers,
    )
    assert first.status_code == 200, first.content
    job.refresh_from_db()
    job.run_test = None
    job.save(update_fields=["run_test"])

    second = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Suite",
            "modality": "text",
            "personas": [kept, added],
        },
        format="json",
        **headers,
    )

    assert second.status_code == 409, second.content
    assert job.scenario_registrations.filter(scenario_key="wrong-address").exists()


@pytest.mark.django_db
def test_hosted_personas_share_one_dataset_and_map_to_distinct_calls(organization):
    job, _ = create_hosted_job(
        organization,
        _payload(scenario_count=2),
        idempotency_key="grouped-scenario-dataset",
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    headers = _headers(capability)
    personas = [
        {
            "scenario_key": "late-refund",
            "name": "Sam",
            "situation": "My refund is late",
            "outcome": "Explain the status",
        },
        {
            "scenario_key": "duplicate-charge",
            "name": "Avery",
            "situation": "I was charged twice",
            "outcome": "Reverse the duplicate",
        },
    ]
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Billing support suite",
            "modality": "text",
            "personas": personas,
        },
        format="json",
        **headers,
    )
    assert provision.status_code == 200, provision.content
    provisioned = provision.json()["result"]
    assert len({item["scenario_id"] for item in provisioned["scenarios"]}) == 1

    registrations = list(
        job.scenario_registrations.select_related("scenario", "dataset_row").order_by(
            "created_at"
        )
    )
    assert len(registrations) == 2
    assert len({item.scenario_id for item in registrations}) == 1
    assert len({item.dataset_row_id for item in registrations}) == 2
    scenario = registrations[0].scenario
    assert scenario.dataset.row_set.filter(deleted=False).count() == 2

    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": [item["scenario_key"] for item in personas],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content
    registrations = list(
        job.scenario_registrations.select_related("call_execution").order_by(
            "created_at"
        )
    )
    assert len({item.call_execution_id for item in registrations}) == 2
    assert {item.call_execution.row_id for item in registrations} == {
        item.dataset_row_id for item in registrations
    }


@pytest.mark.django_db
def test_chat_added_scenario_appends_a_row_without_replacing_existing_call(
    organization,
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="append-grouped-scenario-row",
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    headers = _headers(capability)
    first = {
        "scenario_key": "late-refund",
        "name": "Sam",
        "situation": "My refund is late",
        "outcome": "Explain the status",
    }
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Billing support suite",
            "modality": "text",
            "personas": [first],
        },
        format="json",
        **headers,
    )
    assert provision.status_code == 200, provision.content
    provisioned = provision.json()["result"]
    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": [first["scenario_key"]],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content
    original = job.scenario_registrations.select_related("call_execution").get()
    original_call_id = original.call_execution_id
    dataset_id = original.scenario.dataset_id

    second = {
        "scenario_key": "duplicate-charge",
        "name": "Avery",
        "situation": "I was charged twice",
        "outcome": "Reverse the duplicate",
    }
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(scenario_count=2)
    job.refresh_from_db()
    extended = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Billing support suite",
            "modality": "text",
            "personas": [first, second],
        },
        format="json",
        **headers,
    )
    assert extended.status_code == 200, extended.content
    resumed = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": [first["scenario_key"], second["scenario_key"]],
        },
        format="json",
        **headers,
    )
    assert resumed.status_code == 200, resumed.content

    registrations = list(
        job.scenario_registrations.select_related(
            "scenario", "call_execution"
        ).order_by("created_at")
    )
    assert len(registrations) == 2
    assert {item.scenario.dataset_id for item in registrations} == {dataset_id}
    assert registrations[0].call_execution_id == original_call_id
    assert registrations[1].call_execution_id != original_call_id
    assert registrations[1].call_execution.row_id == registrations[1].dataset_row_id
    assert registrations[0].scenario.dataset.row_set.filter(deleted=False).count() == 2


def test_recording_content_type_uses_wave_signature_over_bad_sender_default():
    header = b"RIFF" + (36).to_bytes(4, "little") + b"WAVE"
    assert (
        _normalized_artifact_content_type(
            kind="recording_combined", supplied="video/mp4", header=header
        )
        == "audio/wav"
    )


def test_receipt_evaluations_preserve_deterministic_and_judged_checks():
    body = {
        "sub_goals": [
            {
                "name": "booking_created",
                "held": True,
                "judged": False,
                "reason": None,
            },
            {
                "name": "friendly_tone",
                "held": False,
                "judged": True,
                "reason": "The response was terse",
            },
        ],
        "evaluations": [{"name": "cs_policy", "passed": True, "kind": "eval"}],
    }

    assert _receipt_evaluations(body) == [
        {
            "name": "booking_created",
            "kind": "checkpoint",
            "passed": True,
            "reason": "",
        },
        {
            "name": "friendly_tone",
            "kind": "judge",
            "passed": False,
            "reason": "The response was terse",
        },
        {"name": "cs_policy", "passed": True, "kind": "eval"},
    ]


def test_receipt_evaluations_omit_a_sub_goal_nothing_decided():
    body = {
        "sub_goals": [
            {"name": "booking_created", "held": True, "judged": False, "reason": None},
            {"name": "explained_refusal", "held": None, "judged": True, "reason": None},
        ],
        "evaluations": [],
    }

    assert _receipt_evaluations(body) == [
        {
            "name": "booking_created",
            "kind": "checkpoint",
            "passed": True,
            "reason": "",
        },
    ]


def test_receipt_coverage_distinguishes_missing_grading_from_agent_failure():
    assert _receipt_evaluation_coverage(
        {
            "sub_goals": [
                {"name": "booked", "held": False, "judged": False},
                {"name": "friendly", "held": None, "judged": True},
            ],
            "evaluations": [],
        }
    ) == {"expected": 2, "executed": 1, "failed": 1, "unmeasured": 0, "complete": False}


def test_errored_scenario_with_completed_call_keeps_completed_lifecycle():
    assert (
        _call_lifecycle_status(
            {
                "status": "errored",
                "call": {
                    "started_at": "2026-08-27T10:00:00Z",
                    "ended_at": "2026-08-27T10:05:00Z",
                },
            }
        )
        == CallExecution.CallStatus.COMPLETED
    )
    assert (
        _call_lifecycle_status({"status": "errored", "call": None})
        == CallExecution.CallStatus.FAILED
    )


def test_errored_call_with_no_turns_is_a_failed_call():
    interval = {
        "started_at": "2026-08-27T10:00:00Z",
        "ended_at": "2026-08-27T10:00:45Z",
    }
    assert (
        _call_lifecycle_status({"status": "errored", "call": {**interval, "turns": 0}})
        == CallExecution.CallStatus.FAILED
    )
    assert (
        _call_lifecycle_status({"status": "errored", "call": {**interval, "turns": 3}})
        == CallExecution.CallStatus.COMPLETED
    )
    assert (
        _call_lifecycle_status({"status": "failed", "call": {**interval, "turns": 0}})
        == CallExecution.CallStatus.COMPLETED
    )


def test_receipt_for_a_call_that_never_connected_is_failed_and_unscored():
    registration = MagicMock()
    # A run pinned to no suite and environment version: no proof to read.
    registration.job.suite_version_id = registration.job.environment_version_id = None
    call = registration.call_execution
    call.call_metadata = {}
    body = {
        "status": "errored",
        "call": {
            "started_at": "2026-08-27T10:00:00Z",
            "ended_at": "2026-08-27T10:00:45Z",
            "duration_ms": 44_838,
            "turns": 0,
            "recording_artifacts": [],
            "transcript_artifact": None,
        },
        "failure": {
            "code": "call_failed",
            "stage": "running",
            "domain": "infrastructure",
            "message": "voice_call_not_completed: failed: Failed to start the provider web bridge",
        },
        "sub_goals": [],
        "evaluations": [],
    }

    with (
        patch(
            "simulate.services.hosted_harness_ingestion."
            "HostedHarnessArtifact.no_workspace_objects"
        ) as artifacts,
        patch(
            "simulate.services.hosted_harness_ingestion."
            "_select_and_read_hosted_tool_trace",
            return_value=(None, None),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.transaction.on_commit"
        ) as on_commit,
    ):
        artifacts.filter.return_value.order_by.return_value.last.return_value = None
        _apply_receipt_to_call(registration, body)

    assert call.status == CallExecution.CallStatus.FAILED
    assert call.duration_seconds == 0
    assert call.started_at == datetime(2026, 8, 27, 10, 0, tzinfo=UTC)
    assert call.error_message.startswith("voice_call_not_completed")
    on_commit.assert_called_once()
    with patch(
        "simulate.services.hosted_harness_ingestion.dispatch_worker_read"
    ) as worker_read:
        on_commit.call_args.args[0]()
    worker_read.assert_called_once_with(call.id)


def test_recovered_media_fills_only_missing_unambiguous_kinds():
    from types import SimpleNamespace

    from simulate.services.hosted_harness_ingestion import (
        _merge_recovered_call_artifacts,
    )

    def artifact(kind, digest):
        return SimpleNamespace(kind=kind, sha256=digest)

    original = artifact("transcript", "original")
    audio = artifact("recording_combined", "audio")
    recovered = [
        artifact("transcript", "other"),
        audio,
        artifact("recording_stereo", "a"),
        artifact("recording_stereo", "b"),
        artifact("result", "result"),
    ]
    assert _merge_recovered_call_artifacts([original], recovered) == [original, audio]
    assert _merge_recovered_call_artifacts([], [original, audio]) == [audio, original]
    assert _merge_recovered_call_artifacts([original, audio], recovered) == [
        original,
        audio,
    ]


def test_receipt_projects_actual_call_end_time_and_duration():
    registration = MagicMock()
    # A run pinned to no suite and environment version: no proof to read.
    registration.job.suite_version_id = registration.job.environment_version_id = None
    call = registration.call_execution
    call.call_metadata = {}
    call.error_message = "chat_target_failed: old attempt could not connect"
    body = {
        "status": "errored",
        "call": {
            "started_at": "2026-08-27T10:00:00Z",
            "ended_at": "2026-08-27T10:01:22Z",
            "duration_ms": 82_000,
            "recording_artifacts": [],
            "stop_reason": "simulator_end_call",
            "script_completed": False,
        },
        "sub_goals": [],
        "evaluations": [],
    }

    with (
        patch(
            "simulate.services.hosted_harness_ingestion."
            "HostedHarnessArtifact.no_workspace_objects"
        ) as artifacts,
        patch(
            "simulate.services.hosted_harness_ingestion."
            "_select_and_read_hosted_tool_trace",
            return_value=(None, None),
        ),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        artifacts.filter.return_value.order_by.return_value.last.return_value = None
        _apply_receipt_to_call(registration, body)

    assert call.started_at == datetime(2026, 8, 27, 10, 0, tzinfo=UTC)
    assert call.ended_at == datetime(2026, 8, 27, 10, 1, 22, tzinfo=UTC)
    assert call.completed_at == call.ended_at
    assert body["call"]["started_at"] == "2026-08-27T10:00:00Z"
    assert body["call"]["ended_at"] == "2026-08-27T10:01:22Z"
    assert call.duration_seconds == 82
    assert call.ended_reason == "simulator_end_call"
    assert (
        call.call_metadata["hosted_harness_receipt"]["call"]["script_completed"]
        is False
    )
    assert call.error_message == ""
    call.save.assert_called_once()


@pytest.mark.parametrize("status", ["errored", "failed", "skipped"])
def test_a_receipt_with_no_call_data_still_ends_the_call_so_its_worker_read_is_due(
    status,
):
    """A failed or stopped trial whose receipt carries no call: its end is recorded, so `/workers/` answers pending
    until its read has run, never "no workers"."""
    registration = MagicMock()
    # A run pinned to no suite and environment version: no proof to read.
    registration.job.suite_version_id = registration.job.environment_version_id = None
    call = registration.call_execution
    call.call_metadata = {}
    call.completed_at = None
    body = {
        "status": status,
        "call": None,
        "sub_goals": [],
        "evaluations": [],
        "failure": {
            "code": "user_canceled",
            "message": "Stopped",
            "domain": "platform_sync",
        },
    }
    with (
        patch(
            "simulate.services.hosted_harness_ingestion."
            "HostedHarnessArtifact.no_workspace_objects"
        ) as artifacts,
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        artifacts.filter.return_value.order_by.return_value.last.return_value = None
        _apply_receipt_to_call(registration, body)

    assert call.completed_at is not None


@pytest.mark.parametrize("script_completed", [True, False])
def test_call_receipt_accepts_explicit_script_completion(script_completed):
    call = {
        "started_at": "2026-08-27T10:00:00Z",
        "ended_at": "2026-08-27T10:01:22Z",
        "duration_ms": 82_000,
        "turns": 4,
        "stop_reason": "simulator_end_call",
        "script_completed": script_completed,
    }
    serializer = HarnessCallSerializer(data=call)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["script_completed"] is script_completed


@pytest.mark.parametrize(
    "summary",
    [
        b"",
        b'{"stray_calls":[{"name":"unmatched"}]}\n',
        b'{"stray_calls":[{"name":"unmatched"}],"call_execution_id":"call-1"}\n',
    ],
)
def test_read_hosted_tool_trace_excludes_stray_calls_summary(summary):
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client"
    ) as get_storage:
        response = get_storage.return_value.get_object.return_value
        response.read.return_value = (
            b'{"name":"lookup"}\n{"tool":"book"}\n'
            b'{"tool_name":"confirm","stray_calls":[]}\n' + summary
        )
        calls = _read_hosted_tool_trace(
            MagicMock(object_key="trace"), None, call_execution_id="call-1"
        )

    assert calls == [
        {"name": "lookup"},
        {"tool": "book"},
        {"tool_name": "confirm", "stray_calls": []},
    ]
    assert tool_call_count([], calls) == 3


def test_read_hosted_tool_trace_ignores_blank_and_malformed_lines():
    response = MagicMock()
    response.read.return_value = (
        b'{"name":"lookup","ok":true}\n\nnot-json\n{"name":"book","ok":false}\n'
    )
    artifact = MagicMock(object_key="alk-harness/job/tool-trace")
    storage = MagicMock()
    storage.get_object.return_value = response

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        calls = _read_hosted_tool_trace(artifact, None)

    assert calls == [
        {"name": "lookup", "ok": True},
        {"name": "book", "ok": False},
    ]
    response.close.assert_called_once_with()
    response.release_conn.assert_called_once_with()


def test_read_hosted_tool_trace_places_timed_calls_on_the_transcript_clock():
    response = MagicMock()
    response.read.return_value = (
        b'{"name":"lookup","at":1700000012.5}\n'
        b'{"name":"untimed","at":0}\n'
        b'{"name":"missing"}\n'
    )
    storage = MagicMock()
    storage.get_object.return_value = response

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        calls = _read_hosted_tool_trace(MagicMock(object_key="trace"), 1700000010.0)

    assert calls == [
        {"name": "lookup", "at": 1700000012.5, "start_time_ms": 2500},
        {"name": "untimed", "at": 0},
        {"name": "missing"},
    ]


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


@pytest.mark.django_db
@pytest.mark.parametrize(
    "requested_budget,effective_budget",
    [
        (1_073_741_824, 10_737_418_240),
        (21_474_836_480, 21_474_836_480),
    ],
)
def test_hosted_job_budget_floor_preserves_request_identity(
    organization, requested_budget, effective_budget
):
    payload = _payload()
    payload["artifacts"]["max_artifact_bytes"] = requested_budget
    request_digest = canonical_digest(payload)
    with override_settings(HARNESS_MAX_ARTIFACT_BYTES=10_737_418_240):
        job, created = create_hosted_job(
            organization, payload, idempotency_key="configured-artifact-budget"
        )
    with override_settings(HARNESS_MAX_ARTIFACT_BYTES=32_212_254_720):
        retried, retry_created = create_hosted_job(
            organization, payload, idempotency_key="configured-artifact-budget"
        )

    job.refresh_from_db()
    assert created is True
    assert retry_created is False
    assert retried.id == job.id
    assert job.max_artifact_bytes == effective_budget
    assert job.payload["artifacts"]["max_artifact_bytes"] == effective_budget
    assert job.request_digest == request_digest
    assert payload["artifacts"]["max_artifact_bytes"] == requested_budget


def test_artifact_default_follows_setting():
    from simulate.serializers.harness_job import HarnessArtifactSerializer

    for configured in (5_368_709_120, 2_147_483_648):
        with override_settings(HARNESS_MAX_ARTIFACT_BYTES=configured):
            serializer = HarnessArtifactSerializer(data={"level": "full"})
            assert serializer.is_valid(), serializer.errors
            assert serializer.validated_data["max_artifact_bytes"] == configured


@pytest.mark.django_db
def test_hosted_text_transcript_is_materialized_for_chat_ui(organization, workspace):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="hosted-chat-transcript",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Chat transcript",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "chat-one",
                    "name": "Customer",
                    "situation": "Needs billing help",
                    "outcome": "Gets an answer",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    result = provision.json()["result"]
    client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": result["run_test_id"],
            "scenario_keys": ["chat-one"],
        },
        format="json",
        **_headers(capability),
    )
    call = CallExecution.objects.get(hosted_registration__scenario_key="chat-one")
    call.simulation_call_type = CallExecution.SimulationCallType.TEXT
    call.save(update_fields=["simulation_call_type"])
    response = MagicMock()
    response.read.return_value = json.dumps(
        {
            "messages": [
                {"role": "user", "content": "Where is my invoice?"},
                {"role": "assistant", "content": "I can look that up."},
                {
                    "role": "actor",
                    "actor": "partner",
                    "name": "Sam",
                    "content": "It is invoice 1046.",
                },
                {"role": "assistant", "content": "Looking up invoice 1046."},
            ]
        }
    ).encode()
    storage = MagicMock()
    storage.get_object.return_value = response

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        _ingest_hosted_transcript(call, SimpleNamespace(object_key="transcript.json"))

    assert list(
        ChatMessageModel.objects.filter(call_execution=call)
        .order_by("created_at", "role")
        .values_list("role", flat=True)
    ) == ["user", "assistant", "user", "assistant"]
    # What someone else in the conversation wrote reaches the chat view and every judge, named as not the person.
    assert ChatMessageModel.objects.filter(
        call_execution=call,
        messages=["Sam (not the person being served): It is invoice 1046."],
    ).exists()
    response.close.assert_called_once_with()
    response.release_conn.assert_called_once_with()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("call_start_offset", "recording_offset_ms", "expected_starts"),
    [
        # The runner reports how long the recording ran before the first word;
        # that anchors the turns even though the call started 6.8s earlier.
        (-6.8, 3000, [3000, 6740, 10000]),
        # Without it, the recording is taken to start at the call start.
        (-6.8, None, [6800, 10540, 13800]),
        # A call start after the first word (clock skew) falls back to it.
        (1.0, None, [0, 3740, 7000]),
    ],
)
def test_hosted_voice_transcript_offsets_follow_the_recording(
    organization, workspace, call_start_offset, recording_offset_ms, expected_starts
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=(
            f"hosted-voice-transcript-{call_start_offset}-{recording_offset_ms}"
        ),
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Voice transcript",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "voice-one",
                    "name": "Customer",
                    "situation": "Wants to cancel an order",
                    "outcome": "Gets an answer",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    result = provision.json()["result"]
    client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": result["run_test_id"],
            "scenario_keys": ["voice-one"],
        },
        format="json",
        **_headers(capability),
    )
    first_word = datetime(2026, 9, 29, 9, 51, 56, 603000, tzinfo=UTC)
    call = CallExecution.objects.get(hosted_registration__scenario_key="voice-one")
    call.simulation_call_type = CallExecution.SimulationCallType.VOICE
    call.started_at = first_word + timedelta(seconds=call_start_offset)
    call.save(update_fields=["simulation_call_type", "started_at"])
    at = first_word.timestamp()
    document = {
        "messages": [
            {
                "role": "assistant",
                "content": "Hi. This is Byte from QuickByte support.",
                "started_speaking_at": at,
                "stopped_speaking_at": at + 3.74,
            },
            # Untimed: sits where the greeting ended.
            {"role": "assistant", "content": "How can I help you today?"},
            {
                "role": "user",
                "content": "I need to cancel my order.",
                "started_speaking_at": at + 7.0,
                "stopped_speaking_at": at + 14.18,
            },
        ]
    }
    if recording_offset_ms is not None:
        document["recording_offset_ms"] = recording_offset_ms
    response = MagicMock()
    response.read.return_value = json.dumps(document).encode()
    storage = MagicMock()
    storage.get_object.return_value = response

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        _ingest_hosted_transcript(call, SimpleNamespace(object_key="transcript.json"))

    rows = call.transcripts.order_by("start_time_ms", "created_at")
    assert [row.start_time_ms for row in rows] == expected_starts
    assert [row.end_time_ms for row in rows] == [
        expected_starts[0] + 3740,
        expected_starts[1],
        expected_starts[2] + 7180,
    ]


def _upload_required_artifacts(client, capability, headers):
    entries = []
    storage = MagicMock()
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        for kind in ("build", "result", "log"):
            content = f"{kind}-artifact".encode()
            digest = hashlib.sha256(content).hexdigest()
            response = client.generic(
                "PUT",
                f"{BASE}/{capability.attempt.id}/artifacts/{digest}/",
                content,
                content_type="application/json",
                HTTP_X_ARTIFACT_KIND=kind,
                HTTP_X_ARTIFACT_SIZE=str(len(content)),
                **headers,
            )
            assert response.status_code == 201
            entries.append(
                {
                    "artifact_id": f"sha256:{digest}",
                    "kind": kind,
                    "size": len(content),
                    "scenario_key": None,
                }
            )
    return entries, storage


@pytest.mark.django_db
def test_job_creation_is_tenant_idempotent(organization):
    first, created = create_hosted_job(
        organization, _payload(), idempotency_key="stable-key"
    )

    second, duplicate = create_hosted_job(
        organization, _payload(), idempotency_key="stable-key"
    )

    assert created is True
    assert duplicate is False
    assert first.id == second.id
    assert first.payload["seed"] == 7

    with pytest.raises(HostedHarnessError, match="different request"):
        create_hosted_job(
            organization,
            _payload(scenario_count=2),
            idempotency_key="stable-key",
        )


@pytest.mark.django_db
def test_job_idempotency_cannot_cross_workspaces(organization, workspace):
    create_hosted_job(
        organization,
        _payload(),
        idempotency_key="workspace-stable-key",
        workspace=workspace,
    )

    with pytest.raises(HostedHarnessError, match="different workspace"):
        create_hosted_job(
            organization,
            _payload(),
            idempotency_key="workspace-stable-key",
            workspace=None,
        )


@pytest.mark.django_db
def test_failed_scenario_is_completed_call_in_the_submitting_workspace(
    organization, workspace, django_capture_on_commit_callbacks
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="workspace-outcome-key",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    headers = _headers(capability)
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Workspace outcome",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "discount-request",
                    "name": "Customer",
                    "situation": "Requests a discount",
                    "outcome": "Agent follows policy",
                }
            ],
        },
        format="json",
        **headers,
    )
    assert provision.status_code == 200, provision.content
    provisioned = provision.json()["result"]
    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["discount-request"],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content
    scenario = provisioned["scenarios"][0]
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "discount-request",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "failed",
        "sub_goals": [
            {
                "name": "discount_policy_followed",
                "held": False,
                # DRF trims surrounding whitespace from CharFields. The digest
                # covers the guest's wire JSON, before that normalization.
                "reason": "The agent offered an unsupported discount ",
                "judged": False,
            }
        ],
        "evaluations": [],
        "call": None,
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    with (
        patch("simulate.tasks.alk_sim.record_call_workers.apply_async") as read_workers,
        patch("simulate.services.alk_simulate_ingestion._dispatch_csat_once"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        result = client.post(
            f"{BASE}/{capability.attempt.id}/results/",
            receipt,
            format="json",
            **headers,
        )
    assert result.status_code == 200, result.content
    # Which worker did what is read once the call's spans have had time to arrive.
    [scheduled] = read_workers.call_args_list
    assert scheduled.kwargs["start_delay"].total_seconds() > 0

    job.refresh_from_db()
    assert job.run_test.workspace == workspace
    assert job.completed_count == 0
    assert job.failed_count == 1
    job.test_execution.refresh_from_db()
    assert job.test_execution.completed_calls == 1
    assert job.test_execution.failed_calls == 0
    registration = job.scenario_registrations.select_related(
        "scenario", "call_execution"
    ).get()
    assert registration.scenario.workspace == workspace
    assert registration.scenario.dataset.workspace == workspace
    assert registration.call_execution.status == CallExecution.CallStatus.COMPLETED
    assert (
        registration.call_execution.call_metadata["harness_outcome_status"] == "failed"
    )
    assert registration.call_execution.call_metadata["harness_eval_coverage"] == {
        "expected": 1,
        "executed": 1,
        "failed": 0,
        "unmeasured": 0,
        "complete": True,
    }


@pytest.mark.django_db
def test_receipt_target_metrics_fill_customer_fields_not_platform_cost(
    organization, workspace
):
    """A Vapi/Retell target's own cost, latency and tokens arrive on the signed receipt
    and land in the customer fields, never in `cost_cents`, the platform's own cost."""
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="target-metrics-key",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    headers = _headers(capability)
    provisioned = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Target metrics",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": "booking",
                    "name": "Caller",
                    "situation": "Books a ride",
                    "outcome": "Ride booked",
                }
            ],
        },
        format="json",
        **headers,
    ).json()["result"]
    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["booking"],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content

    def post(call_extra):
        receipt = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(job.id),
            "attempt_id": str(capability.attempt.id),
            "attempt_number": 1,
            "scenario_key": "booking",
            "scenario_id": provisioned["scenarios"][0]["scenario_id"],
            "scenario_attempt": 1,
            "world_index": 0,
            "status": "passed",
            "sub_goals": [],
            "evaluations": [],
            "call": {
                "started_at": "2026-09-28T10:00:00.000Z",
                "ended_at": "2026-09-28T10:01:00.000Z",
                "duration_ms": 60_000,
                "turns": 4,
                "transcript_artifact": None,
                "recording_artifacts": [],
                **call_extra,
            },
            "failure": None,
        }
        receipt["digest"] = canonical_digest(receipt)
        with patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"):
            response = client.post(
                f"{BASE}/{capability.attempt.id}/results/",
                receipt,
                format="json",
                **headers,
            )
        assert response.status_code == 200, response.content
        call = job.scenario_registrations.get().call_execution
        call.refresh_from_db()
        return call

    call = post(
        {
            "target_metrics": {
                "provider": "vapi",
                "usage": {
                    "prompt_tokens": 900,
                    "completion_tokens": 100,
                    "total_tokens": 1000,
                },
                "cost_cents": 12,
                "latency": {"turn": 1180, "model": 520, "turns": [900, 1461]},
            }
        }
    )
    assert call.customer_cost_cents == 12
    assert call.cost_cents is None
    assert call.customer_latency_metrics == {
        "systemMetrics": {"turn": 1180, "model": 520},
        "turnLatencies": [900, 1461],
    }
    assert call.conversation_metrics_data["input_tokens"] == 900
    assert call.conversation_metrics_data["output_tokens"] == 100


@pytest.mark.django_db
def test_registering_attempt_supersedes_old_capability(organization, settings):
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="attempt-key")
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    job.current_stage = "failed"
    job.failure = {"code": "sandbox_launch_failed"}
    job.terminal_at = django_timezone.now()
    job.save(update_fields=["current_stage", "failure", "terminal_at", "updated_at"])
    second = register_attempt(job.id, endpoint_base_url="https://platform.example")

    first.attempt.refresh_from_db()
    assert first.attempt.state == "superseded"
    assert second.attempt.attempt_number == 2
    assert second.document["endpoints"]["events"].endswith("/events/")
    assert second.document["endpoints"]["ingress"].endswith("/ingress/")
    job.refresh_from_db()
    assert job.credentials_revoked_through == 0
    assert (second.attempt.expires_at - job.deadline_at).total_seconds() == 420
    assert job.current_stage == "queued"
    assert job.failure is None
    assert job.terminal_at is None


@pytest.mark.django_db
def test_capability_budget_starts_after_sandbox_provisioning(organization, settings):
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="late-sandbox-provisioning"
    )
    registered_at = django_timezone.now()
    with patch(
        "simulate.services.hosted_harness.timezone.now", return_value=registered_at
    ):
        capability = register_attempt(
            job.id, endpoint_base_url="https://platform.example"
        )
    attempt = capability.attempt
    attempt.provider_ref = "sandbox-created-after-long-delay"
    attempt.state = attempt.State.PROVISIONING
    attempt.save(update_fields=["provider_ref", "state", "updated_at"])

    activated_at = registered_at + timedelta(minutes=30)
    joined_locks = []

    def capture_lock(execute, sql, params, many, context):
        if "FOR UPDATE" in sql:
            joined_locks.append(
                f'FROM "{attempt._meta.db_table}"' in sql
                and f'JOIN "{job._meta.db_table}"' in sql
                and (
                    "FOR UPDATE OF" not in sql
                    or all(
                        f'"{table}"' in sql.partition("FOR UPDATE OF")[2]
                        for table in (attempt._meta.db_table, job._meta.db_table)
                    )
                )
            )
        return execute(sql, params, many, context)

    with (
        patch(
            "simulate.services.hosted_harness.timezone.now", return_value=activated_at
        ),
        connection.execute_wrapper(capture_lock),
    ):
        activated = activate_attempt_capability(capability)
    if connection.features.has_select_for_update:
        assert joined_locks == [True]

    job.refresh_from_db()
    attempt.refresh_from_db()
    assert activated.token == capability.token
    assert activated.fence == capability.fence
    expected_active_budget = 3600 + job.payload["runtime"]["max_duration_seconds"]
    assert job.deadline_at == activated_at + timedelta(seconds=expected_active_budget)
    assert attempt.expires_at == job.deadline_at + timedelta(seconds=420)
    assert activated.document["expires_at"] == attempt.expires_at.isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")
    assert activated.document["expires_at"] != capability.document["expires_at"]

    attempt.state = attempt.State.RUNNING
    attempt.save(update_fields=["state", "updated_at"])
    with pytest.raises(HostedHarnessError) as exc:
        activate_attempt_capability(activated)
    assert exc.value.code == "attempt_capability_activation_invalid"


@pytest.mark.django_db
def test_attempt_can_mint_bounded_signed_ingress_url(organization, settings):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="attempt-ingress-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    capability.attempt.provider_ref = "sandbox-provider-id"
    capability.attempt.save(update_fields=["provider_ref", "updated_at"])

    sandbox = MagicMock()
    provider = MagicMock()
    provider.get.return_value = sandbox
    provider.create_preview_url.return_value = SimpleNamespace(
        url="https://signed-preview.example/provider-callback"
    )

    with patch(
        "simulate.services.hosted_sandbox.get_sandbox_provider",
        return_value=provider,
    ):
        response = APIClient().post(
            f"{BASE}/{capability.attempt.id}/ingress/",
            {"port": 8080, "expires_in_seconds": 7200},
            format="json",
            **_headers(capability),
        )

    assert response.status_code == 200, response.content
    assert response.json()["url"] == (
        "https://signed-preview.example/provider-callback"
    )
    expires_in_seconds = response.json()["expires_in_seconds"]
    assert 60 <= expires_in_seconds <= 7200
    provider.get.assert_called_once_with("sandbox-provider-id")
    provider.create_preview_url.assert_called_once_with(
        sandbox, 8080, expires_in_seconds=expires_in_seconds
    )


@pytest.mark.django_db
@pytest.mark.parametrize("closed_by", ["cleanup", "cutoff"])
def test_e2b_ingress_relays_provider_traffic_without_exposing_access_header(
    organization, settings, closed_by
):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="e2b-relay-ingress-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    capability.attempt.provider_ref = "e2b-sandbox-id"
    capability.attempt.save(update_fields=["provider_ref", "updated_at"])

    provider = MagicMock()
    provider.get.return_value = MagicMock()
    provider.create_preview_url.return_value = SimpleNamespace(
        url="https://8080-e2b-sandbox.e2b.app",
        headers={"E2B-Traffic-Access-Token": "must-stay-server-side"},
    )
    upstream = SimpleNamespace(
        status_code=201,
        content=b'{"accepted":true}',
        headers={"Content-Type": "application/json"},
    )
    client = APIClient()
    headers = _headers(capability)

    with (
        patch(
            "simulate.services.hosted_sandbox.get_sandbox_provider",
            return_value=provider,
        ),
        patch(
            "simulate.services.hosted_harness_ingress.requests.request",
            return_value=upstream,
        ) as relay,
    ):
        minted = client.post(
            f"{BASE}/{capability.attempt.id}/ingress/",
            {"port": 8080, "expires_in_seconds": 7200},
            format="json",
            **headers,
        )
        assert minted.status_code == 200, minted.content
        callback_path = minted.json()["url"].removeprefix("https://platform.example")
        response = client.post(
            f"{callback_path}tool?source=retell",
            {"name": "lookup_account"},
            format="json",
        )

    assert response.status_code == 201, response.content
    assert response.json() == {"accepted": True}
    relay.assert_called_once()
    method, target = relay.call_args.args[:2]
    assert method == "POST"
    assert target == ("https://8080-e2b-sandbox.e2b.app/tool?source=retell")
    assert relay.call_args.kwargs["headers"]["E2B-Traffic-Access-Token"] == (
        "must-stay-server-side"
    )
    assert relay.call_args.kwargs["headers"]["Content-Type"] == "application/json"
    assert relay.call_args.kwargs["allow_redirects"] is False
    assert provider.get.call_args.args == ("e2b-sandbox-id",)

    if closed_by == "cleanup":
        capability.attempt.cleanup_verified_at = django_timezone.now()
        capability.attempt.save(update_fields=["cleanup_verified_at", "updated_at"])
    else:
        job.credentials_revoked_through = capability.attempt.attempt_number
        job.save(update_fields=["credentials_revoked_through"])
    with patch("simulate.services.hosted_harness_ingress.requests.request") as forward:
        closed = client.get(callback_path)
    assert closed.status_code == 410, closed.content
    assert closed.json()["error"] == "ingress_closed"
    forward.assert_not_called()


@pytest.mark.django_db
def test_ingress_without_selected_provider_sdk_is_a_typed_502(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="attempt-ingress-no-sdk-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    capability.attempt.provider_ref = "sandbox-provider-id"
    capability.attempt.save(update_fields=["provider_ref", "updated_at"])

    with patch(
        "simulate.services.hosted_sandbox.get_sandbox_provider",
        side_effect=ImportError("provider SDK is unavailable"),
    ):
        response = APIClient().post(
            f"{BASE}/{capability.attempt.id}/ingress/",
            {"port": 8080, "expires_in_seconds": 7200},
            format="json",
            **_headers(capability),
        )

    assert response.status_code == 502, response.content
    assert response.json()["error"] == "ingress_unavailable"
    assert response.json()["retryable"] is True


@pytest.mark.django_db
def test_ingress_on_a_provider_without_public_ingress_is_a_typed_501(
    organization, settings
):
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="attempt-ingress-boxd-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    capability.attempt.provider_ref = "boxd-machine-id"
    capability.attempt.save(update_fields=["provider_ref", "updated_at"])

    with patch("simulate.services.hosted_sandbox.get_sandbox_provider") as provider:
        response = APIClient().post(
            f"{BASE}/{capability.attempt.id}/ingress/",
            {"port": 8080, "expires_in_seconds": 7200},
            format="json",
            **_headers(capability),
        )

    assert response.status_code == 501, response.content
    assert response.json()["error"] == "ingress_unsupported"
    assert response.json()["retryable"] is False
    assert "not supported on boxd sandboxes" in response.json()["message"]
    provider.assert_not_called()


@pytest.mark.django_db
def test_new_attempt_atomically_replaces_prior_scenario_receipt(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="receipt-rerun-key"
    )
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{first.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Receipt rerun",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "same-scenario",
                    "name": "Customer",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(first),
    )
    assert provision.status_code == 200
    provisioned = provision.json()["result"]
    scenario = provisioned["scenarios"][0]
    begin = client.post(
        f"{BASE}/{first.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["same-scenario"],
        },
        format="json",
        **_headers(first),
    )
    assert begin.status_code == 200

    def receipt(capability, *, scenario_attempt, status="skipped"):
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(job.id),
            "attempt_id": str(capability.attempt.id),
            "attempt_number": capability.attempt.attempt_number,
            "scenario_key": "same-scenario",
            "scenario_id": scenario["scenario_id"],
            "scenario_attempt": scenario_attempt,
            "world_index": None,
            "status": status,
            "sub_goals": [],
            "evaluations": [],
            "call": None,
            "failure": None,
        }
        body["digest"] = canonical_digest(body)
        return body

    with patch(
        "simulate.services.test_executor.conversation_presence_signals",
        return_value=(2, True, True),
    ):
        original, created = ingest_result_receipt(
            first.attempt, receipt(first, scenario_attempt=1, status="passed")
        )
    assert created is True
    job.refresh_from_db()
    assert job.completed_count == 1
    second = register_attempt(job.id, endpoint_base_url="https://platform.example")
    update_execution_counts(job)
    job.refresh_from_db()
    assert job.completed_count == 0
    assert job.failed_count == 0

    replacement, created = ingest_result_receipt(
        second.attempt, receipt(second, scenario_attempt=2)
    )

    assert created is True
    assert replacement.id == original.id
    assert replacement.attempt_id == second.attempt.id
    assert replacement.attempt_number == 2
    assert HostedHarnessReceipt.no_workspace_objects.filter(job=job).count() == 1
    first.attempt.refresh_from_db()
    assert first.attempt.receipt_history["same-scenario"]["attempt_number"] == 1


@pytest.mark.django_db
def test_counts_include_a_runs_calls_linked_through_its_executions(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="run-execution-counts-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Run counts",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "run-scenario",
                    "name": "Customer",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    assert provision.status_code == 200
    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provision.json()["result"]["run_test_id"],
            "scenario_keys": ["run-scenario"],
        },
        format="json",
        **_headers(capability),
    )
    assert begin.status_code == 200
    # A run's call hangs off its execution, not off the authored scenario.
    registration = HostedHarnessScenario.no_workspace_objects.get(job=job)
    call = registration.call_execution
    HostedHarnessScenario.no_workspace_objects.filter(id=registration.id).update(
        call_execution=None
    )
    execution = HostedHarnessExecution.no_workspace_objects.create(
        job=job,
        source_scenario=registration,
        execution_key="run-scenario:0",
        trial_index=0,
        call_execution=call,
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=capability.attempt,
        scenario=registration,
        execution=execution,
        attempt_number=capability.attempt.attempt_number,
        digest="d" * 64,
        status="failed",
        body={},
    )
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.COMPLETED
    )

    update_execution_counts(job)

    call.test_execution.refresh_from_db()
    assert (
        call.test_execution.completed_calls,
        call.test_execution.failed_calls,
    ) == (1, 0)


@pytest.mark.django_db
def test_idempotent_receipt_repairs_late_voice_modality(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="late-modality-repair-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Late voice modality",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "late-voice",
                    "name": "Caller",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    provisioned = provision.json()["result"]
    scenario = provisioned["scenarios"][0]
    client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["late-voice"],
        },
        format="json",
        **_headers(capability),
    )
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "late-voice",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": None,
        "status": "skipped",
        "sub_goals": [],
        "evaluations": [],
        "call": None,
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    _, created = ingest_result_receipt(capability.attempt, receipt)
    assert created is True

    job.stage_outputs = [{"kind": "contract", "data": {"modality": "voice"}}]
    job.save(update_fields=["stage_outputs", "updated_at"])
    _, created = ingest_result_receipt(capability.attempt, receipt)

    assert created is False
    call = CallExecution.objects.get(
        hosted_registration__job=job,
        hosted_registration__scenario_key="late-voice",
    )
    assert call.simulation_call_type == CallExecution.SimulationCallType.VOICE


@pytest.mark.django_db
def test_event_channel_auth_digest_watermark_and_rejection(organization):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="event-key")
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    payload = {"from": None, "to": "running"}
    event = {
        "event_id": "event-1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "sequence": 1,
        "emitted_at": "2026-08-25T10:14:03.412Z",
        "stage": "running",
        "type": "stage_changed",
        "payload": payload,
        "digest": canonical_digest(payload),
    }
    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": [event]},
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 200
    assert response.json() == {"acked_through_sequence": 1, "rejected": []}

    invalid = dict(event)
    invalid.update(
        event_id="event-2",
        sequence=2,
        type="made_up",
        payload={},
        digest=canonical_digest({}),
    )
    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": [invalid]},
        format="json",
        **_headers(capability),
    )
    assert response.status_code == 200
    assert response.json()["acked_through_sequence"] == 2
    assert response.json()["rejected"][0]["code"] == "event_type_unknown"


@pytest.mark.django_db
def test_scenario_started_event_marks_preallocated_call_ongoing(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="scenario-started-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Lifecycle projection",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": "lifecycle-case",
                    "name": "Caller",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    provisioned = provision.json()["result"]
    client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["lifecycle-case"],
        },
        format="json",
        **_headers(capability),
    )
    call = CallExecution.objects.get(
        hosted_registration__job=job,
        hosted_registration__scenario_key="lifecycle-case",
    )
    assert call.status == CallExecution.CallStatus.PENDING

    payload = {
        "scenario_key": "lifecycle-case",
        "world_index": 0,
        "scenario_attempt": 1,
    }
    event = {
        "event_id": "scenario-started-1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "sequence": 1,
        "emitted_at": "2026-08-28T10:14:03.412Z",
        "stage": "running",
        "type": "scenario_started",
        "payload": payload,
        "digest": canonical_digest(payload),
    }
    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": [event]},
        format="json",
        **_headers(capability),
    )

    assert response.status_code == 200
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.ONGOING


@pytest.mark.django_db
@pytest.mark.parametrize("key", [[], {}, None, False, 42, "", "   ", "x" * 256])
def test_scenario_started_rejects_invalid_keys_without_breaking_job_reads(
    organization, key
):
    from simulate.services.harness_provider import serialize_job
    from simulate.services.hosted_harness_ingestion import ingest_event_batch

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="invalid-event-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    payload = {"scenario_key": key, "world_index": 0, "scenario_attempt": 1}
    event = {
        "event_id": "invalid-scenario-start",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "sequence": 1,
        "emitted_at": datetime.now(UTC),
        "stage": "running",
        "type": "scenario_started",
        "payload": payload,
        "digest": canonical_digest(payload),
    }
    response = ingest_event_batch(capability.attempt, [event])
    assert response["rejected"][0]["code"] == "event_payload_invalid"
    assert response["acked_through_sequence"] == 1
    assert serialize_job(job)["status"]["active_scenarios"] == 0


@pytest.mark.django_db
def test_scenario_started_rejects_another_jobs_registered_key(organization):
    from simulate.services.hosted_harness import provision_scenarios
    from simulate.services.hosted_harness_ingestion import ingest_event_batch

    owner, _ = create_hosted_job(
        organization, _payload(), idempotency_key="event-key-owner"
    )
    owner_capability = register_attempt(
        owner.id, endpoint_base_url="https://platform.example"
    )
    provision_scenarios(
        owner_capability.attempt,
        {
            "operation": "provision",
            "name": "Owned scenario",
            "personas": [{"scenario_key": "owned-key", "name": "Caller"}],
        },
    )
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="event-key-other-job"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    payload = {"scenario_key": "owned-key", "world_index": 0, "scenario_attempt": 1}
    event = {
        "event_id": "other-job-scenario-start",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "sequence": 1,
        "emitted_at": datetime.now(UTC),
        "stage": "running",
        "type": "scenario_started",
        "payload": payload,
        "digest": canonical_digest(payload),
    }
    response = ingest_event_batch(capability.attempt, [event])
    assert response["rejected"][0]["code"] == "scenario_unknown"


@pytest.mark.django_db
def test_event_gap_is_released_and_recorded_after_sixty_seconds(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="event-gap-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    payload = {"level": "info", "message": "after gap"}
    event = {
        "event_id": "event-gap-3",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "sequence": 3,
        "emitted_at": datetime.now(UTC).isoformat(),
        "stage": "running",
        "type": "log",
        "payload": payload,
        "digest": canonical_digest(payload),
    }
    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": [event]},
        format="json",
        **_headers(capability),
    )
    assert response.json()["acked_through_sequence"] == 0
    capability.attempt.gap_started_at = django_timezone.now() - timedelta(seconds=61)
    capability.attempt.save(update_fields=["gap_started_at"])

    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": [event]},
        format="json",
        **_headers(capability),
    )
    assert response.json()["acked_through_sequence"] == 3
    capability.attempt.refresh_from_db()
    assert capability.attempt.released_event_gaps[0]["from"] == 1
    assert capability.attempt.released_event_gaps[0]["through"] == 2


@pytest.mark.django_db
def test_superseded_attempt_cannot_emit(organization):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="fence-key")
    first = register_attempt(job.id, endpoint_base_url="https://platform.example")
    register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    response = client.post(
        f"{BASE}/{first.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": []},
        format="json",
        **_headers(first),
    )
    assert response.status_code == 409
    assert response.json()["error"] == "attempt_superseded"


@pytest.mark.django_db
def test_artifact_upload_is_content_addressed_and_manifest_is_acked(organization):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="artifact-key")
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    required_entries, storage = _upload_required_artifacts(
        client, capability, _headers(capability)
    )
    promoted_keys = [
        c.kwargs["object_name"]
        for c in storage.put_object.call_args_list
        if "/.staging/" not in c.kwargs["object_name"]
    ]
    assert len(promoted_keys) == 3

    terminal_payload = {
        "stage": "completed",
        "reason": None,
        "failure": None,
        "scenario_counts": {"passed": 0, "failed": 0, "errored": 0, "skipped": 1},
    }
    terminal = {
        "event_id": "terminal-1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "sequence": 1,
        "emitted_at": datetime.now(UTC).isoformat(),
        "stage": "completed",
        "type": "terminal",
        "payload": terminal_payload,
        "digest": canonical_digest(terminal_payload),
    }
    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": [terminal]},
        format="json",
        **_headers(capability),
    )
    assert response.status_code == 200

    manifest = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "entries": required_entries,
        "complete": True,
    }
    manifest["digest"] = canonical_digest(manifest)
    response = client.post(
        f"{BASE}/{capability.attempt.id}/artifacts/manifest/",
        manifest,
        format="json",
        **_headers(capability),
    )
    assert response.status_code == 200
    capability.attempt.refresh_from_db()
    assert capability.attempt.manifest_acked is True
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CLEANING_UP


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("level", "kept"),
    [
        ("metadata-only", False),
        ("traces", False),
        ("traces-and-recordings", True),
        ("full", True),
    ],
)
def test_a_screenshot_is_kept_at_the_levels_that_keep_recordings(
    organization, level, kept
):
    # A screenshot can show what is on the screen, as a recording can carry what was said, so it is kept where recordings are.
    job, _ = create_hosted_job(
        organization,
        _payload(
            artifacts={
                "level": level,
                "retention_days": 30,
                "allow_bundle_download": False,
                "max_artifact_bytes": 1024,
            }
        ),
        idempotency_key=f"screenshot-{level}",
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    content = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
    digest = hashlib.sha256(content).hexdigest()
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=MagicMock(),
    ):
        response = APIClient().generic(
            "PUT",
            f"{BASE}/{capability.attempt.id}/artifacts/{digest}/",
            content,
            content_type="image/png",
            HTTP_X_ARTIFACT_KIND="screenshot",
            HTTP_X_ARTIFACT_SIZE=str(len(content)),
            HTTP_X_SCENARIO_KEY="refund-1",
            **_headers(capability),
        )
    if kept:
        assert response.status_code == 201, response.content
        artifact = HostedHarnessArtifact.no_workspace_objects.get(
            job=job, sha256=digest
        )
        assert artifact.kind == "screenshot"
        assert artifact.content_type == "image/png"
        assert artifact.object_key.startswith("harness-trial-media/")
    else:
        assert response.status_code == 422, response.content
        assert response.json()["error"] == "artifact_level_forbidden"
        assert not HostedHarnessArtifact.no_workspace_objects.filter(job=job).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("kind", "content_type", "payload_bytes"),
    [
        ("screenshot", "image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 24),
        ("video", "video/mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 24),
    ],
)
def test_private_visual_media_uses_private_prefix_and_presigned_read_url(
    organization, kind, content_type, payload_bytes
):
    from simulate.services.hosted_harness_ingestion import artifact_read_url

    job, _ = create_hosted_job(
        organization,
        _payload(
            artifacts={
                "level": "traces-and-recordings",
                "retention_days": 30,
                "allow_bundle_download": False,
                "max_artifact_bytes": 4096,
            }
        ),
        idempotency_key=f"private-media-{kind}",
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    digest = hashlib.sha256(payload_bytes).hexdigest()
    storage = MagicMock()
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        response = APIClient().generic(
            "PUT",
            f"{BASE}/{capability.attempt.id}/artifacts/{digest}/",
            payload_bytes,
            content_type=content_type,
            HTTP_X_ARTIFACT_KIND=kind,
            HTTP_X_ARTIFACT_SIZE=str(len(payload_bytes)),
            HTTP_X_SCENARIO_KEY="refund-1",
            **_headers(capability),
        )
    assert response.status_code == 201, response.content
    artifact = HostedHarnessArtifact.no_workspace_objects.get(job=job, sha256=digest)
    assert (
        artifact.object_key
        == f"harness-trial-media/{organization.id}/{job.id}/{digest}"
    )
    with patch(
        "simulate.services.hosted_harness_ingestion.presigned_private_url",
        return_value="https://signed.example/media?X-Amz-Signature=ok",
    ) as presign:
        assert (
            artifact_read_url(artifact.object_key)
            == "https://signed.example/media?X-Amz-Signature=ok"
        )
        presign.assert_called_once()
    with patch(
        "simulate.services.hosted_harness_ingestion.get_object_url",
        return_value="https://public.example/alk-harness/x",
    ) as public_url:
        assert (
            artifact_read_url("alk-harness/org/job/abc")
            == "https://public.example/alk-harness/x"
        )
        public_url.assert_called_once()


@pytest.mark.django_db
def test_receipt_omits_permanent_url_for_private_visual_media_artifacts(
    organization, workspace
):
    job, _ = create_hosted_job(
        organization,
        _payload(
            artifacts={
                "level": "traces-and-recordings",
                "retention_days": 30,
                "allow_bundle_download": False,
                "max_artifact_bytes": 16384,
            }
        ),
        idempotency_key="receipt-private-media-1",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    headers = _headers(capability)
    client = APIClient()

    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Private media check",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "portal-login",
                    "name": "Operator",
                    "situation": "Logs into admin portal",
                    "outcome": "Completes task",
                }
            ],
        },
        format="json",
        **headers,
    )
    assert provision.status_code == 200, provision.content
    provisioned = provision.json()["result"]
    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["portal-login"],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
    trace_bytes = b'{"steps": []}'
    digests = {}
    storage = MagicMock()
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        for kind, ctype, raw in [
            ("screenshot", "image/png", png_bytes),
            ("video", "video/mp4", mp4_bytes),
            ("tool_trace", "application/json", trace_bytes),
        ]:
            digest = hashlib.sha256(raw).hexdigest()
            digests[kind] = digest
            put_res = client.generic(
                "PUT",
                f"{BASE}/{capability.attempt.id}/artifacts/{digest}/",
                raw,
                content_type=ctype,
                HTTP_X_ARTIFACT_KIND=kind,
                HTTP_X_ARTIFACT_SIZE=str(len(raw)),
                HTTP_X_SCENARIO_KEY="portal-login",
                **headers,
            )
            assert put_res.status_code == 201, put_res.content

    scenario = provisioned["scenarios"][0]
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "portal-login",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": {
            "started_at": "2026-12-05T00:00:00Z",
            "ended_at": "2026-12-05T00:00:12Z",
            "duration_ms": 12000,
            "turns": 2,
            "recording_artifacts": [
                f"sha256:{digests['screenshot']}",
                f"sha256:{digests['video']}",
            ],
        },
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    trace_resp = MagicMock()
    trace_resp.read.return_value = trace_bytes
    storage.get_object.return_value = trace_resp
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        patch("simulate.tasks.alk_sim.record_call_workers.apply_async"),
        patch("simulate.services.alk_simulate_ingestion._dispatch_csat_once"),
    ):
        res = client.post(
            f"{BASE}/{capability.attempt.id}/results/",
            receipt,
            format="json",
            **headers,
        )
    assert res.status_code == 200, res.content

    reg = job.scenario_registrations.select_related("call_execution").get()
    stored_artifacts = reg.call_execution.call_metadata["hosted_harness_artifacts"]
    for kind in ("screenshot", "video"):
        assert stored_artifacts[kind]["private"] is True
        assert stored_artifacts[kind]["object_key"].startswith("harness-trial-media/")
        assert "url" not in stored_artifacts[kind]
    assert stored_artifacts["tool_trace"]["object_key"].startswith("alk-harness/")
    assert "url" in stored_artifacts["tool_trace"]
    assert "private" not in stored_artifacts["tool_trace"]


@pytest.mark.django_db
@pytest.mark.parametrize("retry_pending", [False, True], ids=["settled", "retry-wait"])
def test_a_manifest_after_cleanup_reopens_nothing(organization, retry_pending):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=f"late-manifest-{retry_pending}"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    entries, _storage = _upload_required_artifacts(
        client, capability, _headers(capability)
    )
    terminal_payload = {
        "stage": "completed",
        "reason": None,
        "failure": None,
        "scenario_counts": {"passed": 0, "failed": 0, "errored": 0, "skipped": 1},
    }
    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {
            "schema_version": "futureagi.harness-event.v1",
            "events": [
                {
                    "event_id": f"terminal-late-manifest-{retry_pending}",
                    "job_id": str(job.id),
                    "attempt_id": str(capability.attempt.id),
                    "attempt_number": 1,
                    "sequence": 1,
                    "emitted_at": datetime.now(UTC).isoformat(),
                    "stage": "completed",
                    "type": "terminal",
                    "payload": terminal_payload,
                    "digest": canonical_digest(terminal_payload),
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    assert response.status_code == 200
    # The sandbox is verified gone before the manifest arrives: cleanup settles the job
    # or parks it for its retry, and the workflow moves on.
    ended = record_cleanup(
        capability.attempt.id,
        provider_ref="",
        verified_absent=True,
        retry_pending=retry_pending,
    )
    capability.attempt.refresh_from_db()
    attempt_state = capability.attempt.state

    manifest = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "entries": entries,
        "complete": True,
    }
    manifest["digest"] = canonical_digest(manifest)
    response = client.post(
        f"{BASE}/{capability.attempt.id}/artifacts/manifest/",
        manifest,
        format="json",
        **_headers(capability),
    )

    # The manifest is kept on record, and neither the job nor the attempt goes back to
    # cleaning up.
    assert response.status_code == 200
    capability.attempt.refresh_from_db()
    assert capability.attempt.manifest_acked is True
    assert capability.attempt.state == attempt_state
    job.refresh_from_db()
    assert job.state == ended.state
    assert job.state != HostedHarnessJob.State.CLEANING_UP


@pytest.mark.django_db
def test_a_trial_s_end_state_is_kept_as_a_world_state_artifact(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="world-state-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    content = json.dumps(
        {
            "schema": "futureagi.world-state.v1",
            "tables": {"orders": []},
            "skipped": [],
            "action_log": [],
        }
    ).encode()
    digest = hashlib.sha256(content).hexdigest()
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=MagicMock(),
    ):
        response = APIClient().generic(
            "PUT",
            f"{BASE}/{capability.attempt.id}/artifacts/{digest}/",
            content,
            content_type="application/json",
            HTTP_X_ARTIFACT_KIND="world_state",
            HTTP_X_ARTIFACT_SIZE=str(len(content)),
            HTTP_X_SCENARIO_KEY="refund-1",
            **_headers(capability),
        )
    assert response.status_code == 201, response.content

    # The trial's World changes name it by digest, so the result links the end state of that trial, not another's.
    from simulate.selectors.call_detail import trial_state as _trial_state
    from simulate.services.hosted_harness_ingestion import _world_change_fields

    sealed = _world_change_fields(
        {"end_state_artifact": f"sha256:{digest}", "start": {"state": "seeded"}}
    )
    assert sealed["end_state_artifact"] == f"sha256:{digest}"
    assert (
        _world_change_fields({"end_state_artifact": "not-a-digest"}).get(
            "end_state_artifact"
        )
        is None
    )
    # The job names no platform run; the trial finds its end state by the job that sent its receipt.
    assert "platform_run_id" not in (job.payload.get("metadata") or {})

    def trial(organization_id, workspace_id, job_id=job.id):
        run_test = SimpleNamespace(
            organization_id=organization_id, workspace_id=workspace_id
        )
        return SimpleNamespace(
            call_metadata={
                "harness_trial_state": {"state_changes": [], **sealed},
                "hosted_harness_receipt": {"job_id": str(job_id)},
            },
            test_execution=SimpleNamespace(run_test=run_test),
        )

    linked = _trial_state(trial(job.organization_id, job.workspace_id))
    assert linked["end_state_url"] and digest in linked["end_state_url"]
    # The same digest named by another organisation's, workspace's or job's trial links nothing.
    for other in (
        trial(uuid.uuid4(), job.workspace_id),
        trial(job.organization_id, uuid.uuid4()),
        trial(job.organization_id, job.workspace_id, uuid.uuid4()),
        trial(job.organization_id, job.workspace_id, "not-a-job"),
    ):
        assert "end_state_url" not in _trial_state(other)


@pytest.mark.django_db
def test_artifact_budget_is_rechecked_after_concurrent_upload(organization, settings):
    settings.HARNESS_MAX_ARTIFACT_BYTES = 10
    payload = _payload(
        artifacts={
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 10,
        }
    )
    job, _ = create_hosted_job(organization, payload, idempotency_key="artifact-race")
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    content = b"12345678"
    digest = hashlib.sha256(content).hexdigest()
    storage = MagicMock()

    def account_competing_upload(*args, **kwargs):
        # Simulate another scenario finishing its upload between this request's early check and
        # final accounting lock.  The second check must reject the object and clean it up.
        HostedHarnessAttempt.no_workspace_objects.filter(
            id=capability.attempt.id
        ).update(uploaded_artifact_bytes=8)

    storage.put_object.side_effect = account_competing_upload
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        response = APIClient().generic(
            "PUT",
            f"{BASE}/{capability.attempt.id}/artifacts/{digest}/",
            content,
            content_type="application/octet-stream",
            HTTP_X_ARTIFACT_KIND="result",
            HTTP_X_ARTIFACT_SIZE=str(len(content)),
            **_headers(capability),
        )

    assert response.status_code == 413
    storage.remove_object.assert_called_once()
    capability.attempt.refresh_from_db()
    assert capability.attempt.uploaded_artifact_bytes == 8
    job.refresh_from_db()
    assert job.uploaded_artifact_bytes == 0


def _put_artifact(client, capability, *, kind: str, content: bytes):
    digest = hashlib.sha256(content).hexdigest()
    response = client.generic(
        "PUT",
        f"{BASE}/{capability.attempt.id}/artifacts/{digest}/",
        content,
        content_type="application/octet-stream",
        HTTP_X_ARTIFACT_KIND=kind,
        HTTP_X_ARTIFACT_SIZE=str(len(content)),
        **_headers(capability),
    )
    entry = {
        "artifact_id": f"sha256:{digest}",
        "kind": kind,
        "size": len(content),
        "scenario_key": None,
    }
    return response, entry


def _post_terminal_event(client, capability, *, event_id: str, sequence: int = 1):
    terminal_payload = {
        "stage": "completed",
        "reason": None,
        "failure": None,
        "scenario_counts": {"passed": 1, "failed": 0, "errored": 0, "skipped": 0},
    }
    return client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {
            "schema_version": "futureagi.harness-event.v1",
            "events": [
                {
                    "event_id": event_id,
                    "job_id": str(capability.attempt.job_id),
                    "attempt_id": str(capability.attempt.id),
                    "attempt_number": capability.attempt.attempt_number,
                    "sequence": sequence,
                    "emitted_at": datetime.now(UTC).isoformat(),
                    "stage": "completed",
                    "type": "terminal",
                    "payload": terminal_payload,
                    "digest": canonical_digest(terminal_payload),
                }
            ],
        },
        format="json",
        **_headers(capability),
    )


def _post_complete_manifest(client, capability, entries):
    manifest = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(capability.attempt.job_id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "entries": entries,
        "complete": True,
    }
    manifest["digest"] = canonical_digest(manifest)
    return client.post(
        f"{BASE}/{capability.attempt.id}/artifacts/manifest/",
        manifest,
        format="json",
        **_headers(capability),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "retry_pending",
    [False, True],
    ids=["rerun_or_resume", "infra_retry"],
)
def test_each_attempt_gets_its_own_artifact_budget(
    organization, settings, retry_pending
):
    settings.HARNESS_MAX_ARTIFACT_BYTES = 1000
    payload = _payload(
        artifacts={
            "level": "traces-and-recordings",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1000,
        }
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"per-attempt-budget-{retry_pending}"
    )
    attempt1_cap = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    )
    client = APIClient()
    storage = MagicMock()

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        resp, _ = _put_artifact(
            client,
            attempt1_cap,
            kind="recording_combined",
            content=b"a" * 880,
        )
        assert resp.status_code == 201
        resp, _ = _put_artifact(
            client,
            attempt1_cap,
            kind="recording_combined",
            content=b"b" * 200,
        )
        assert resp.status_code == 413
        assert resp.json()["error"] == "artifact_budget_exceeded"

    if not retry_pending:
        terminal_resp = _post_terminal_event(
            client, attempt1_cap, event_id=f"term-a1-{retry_pending}"
        )
        assert terminal_resp.status_code == 200
    record_cleanup(
        attempt1_cap.attempt.id,
        provider_ref="",
        verified_absent=True,
        retry_pending=retry_pending,
    )

    attempt2_cap = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    )
    attempt2_uploads = [
        ("transcript", b'[{"role":"user","content":"attempt 2"}]'),
        ("tool_trace", b'{"tool":"lookup","ok":true}\n'),
        ("recording_combined", b"c" * 600),
        ("build", b'{"build":"attempt-2"}'),
        ("result", b'{"result":"attempt-2"}'),
        ("log", b"attempt 2 completed\n"),
    ]
    attempt2_entries = []
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        for kind, content in attempt2_uploads:
            resp, entry = _put_artifact(
                client, attempt2_cap, kind=kind, content=content
            )
            assert resp.status_code == 201, f"{kind} rejected: {resp.content}"
            attempt2_entries.append(entry)

    terminal_resp = _post_terminal_event(
        client, attempt2_cap, event_id=f"term-a2-{retry_pending}"
    )
    assert terminal_resp.status_code == 200
    manifest_resp = _post_complete_manifest(client, attempt2_cap, attempt2_entries)
    assert manifest_resp.status_code == 200

    attempt1_cap.attempt.refresh_from_db()
    attempt2_cap.attempt.refresh_from_db()
    job.refresh_from_db()
    expected_attempt2_bytes = sum(len(content) for _, content in attempt2_uploads)
    assert attempt1_cap.attempt.uploaded_artifact_bytes == 880
    assert attempt2_cap.attempt.uploaded_artifact_bytes == expected_attempt2_bytes
    assert job.uploaded_artifact_bytes == 880 + expected_attempt2_bytes
    assert attempt2_cap.attempt.manifest_acked is True


@pytest.mark.django_db
def test_media_cannot_use_the_protected_evidence_share(organization, settings):
    settings.HARNESS_MAX_ARTIFACT_BYTES = 1000
    payload = _payload(
        artifacts={
            "level": "traces-and-recordings",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1000,
        }
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="protected-evidence-share"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    storage = MagicMock()

    entries = []
    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        # Media ceiling is int((1000 - 100) * 1.1) = 990 bytes.
        resp, rec_entry = _put_artifact(
            client, capability, kind="recording_combined", content=b"r" * 980
        )
        assert resp.status_code == 201
        entries.append(rec_entry)

        # Pushing media past 990 is refused even though total cap is 1100.
        resp, _ = _put_artifact(
            client, capability, kind="recording_combined", content=b"x" * 20
        )
        assert resp.status_code == 413
        assert resp.json()["error"] == "artifact_budget_exceeded"

        # Evidence kinds can still use the protected share up to int(1000 * 1.1) = 1100.
        for kind, content in (
            ("build", b"b" * 30),
            ("result", b"s" * 30),
            ("log", b"l" * 30),
        ):
            resp, entry = _put_artifact(client, capability, kind=kind, content=content)
            assert resp.status_code == 201
            entries.append(entry)

    assert (
        _post_terminal_event(client, capability, event_id="term-protected").status_code
        == 200
    )
    manifest_resp = _post_complete_manifest(client, capability, entries)
    assert manifest_resp.status_code == 200
    capability.attempt.refresh_from_db()
    assert capability.attempt.manifest_acked is True
    assert capability.attempt.uploaded_artifact_bytes == 1070


@pytest.mark.django_db
def test_evidence_kinds_are_hard_capped_per_attempt(organization, settings):
    settings.HARNESS_MAX_ARTIFACT_BYTES = 1000
    payload = _payload(
        artifacts={
            "level": "traces-and-recordings",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1000,
        }
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="evidence-hard-cap"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    storage = MagicMock()

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        resp1, _ = _put_artifact(client, capability, kind="log", content=b"1" * 600)
        assert resp1.status_code == 201
        resp2, _ = _put_artifact(client, capability, kind="log", content=b"2" * 500)
        assert resp2.status_code == 201
        resp3, _ = _put_artifact(client, capability, kind="log", content=b"3" * 10)
        assert resp3.status_code == 413
        assert resp3.json()["error"] == "artifact_budget_exceeded"

    capability.attempt.refresh_from_db()
    assert capability.attempt.uploaded_artifact_bytes == 1100
    assert all("/.staging/" in c.args[1] for c in storage.remove_object.call_args_list)


@pytest.mark.django_db
def test_reuploading_a_digest_from_an_earlier_attempt_is_free(organization, settings):
    settings.HARNESS_MAX_ARTIFACT_BYTES = 1000
    payload = _payload(
        artifacts={
            "level": "traces-and-recordings",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1000,
        }
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="dedup-across-attempts"
    )
    attempt1_cap = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    )
    client = APIClient()
    storage = MagicMock()
    build_bytes = b'{"build":"shared-across-attempts"}' + (b" " * 166)

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        resp, build_entry = _put_artifact(
            client, attempt1_cap, kind="build", content=build_bytes
        )
        assert resp.status_code == 201

    record_cleanup(
        attempt1_cap.attempt.id,
        provider_ref="",
        verified_absent=True,
        retry_pending=True,
    )
    attempt2_cap = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    )

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        dup_resp, _ = _put_artifact(
            client, attempt2_cap, kind="build", content=build_bytes
        )
        assert dup_resp.status_code == 200
        attempt2_cap.attempt.refresh_from_db()
        assert attempt2_cap.attempt.uploaded_artifact_bytes == 0

        res_resp, result_entry = _put_artifact(
            client, attempt2_cap, kind="result", content=b'{"ok":true}'
        )
        log_resp, log_entry = _put_artifact(
            client, attempt2_cap, kind="log", content=b"done\n"
        )
        assert res_resp.status_code == 201
        assert log_resp.status_code == 201

    assert (
        _post_terminal_event(client, attempt2_cap, event_id="term-dedup-a2").status_code
        == 200
    )
    manifest_resp = _post_complete_manifest(
        client, attempt2_cap, [build_entry, result_entry, log_entry]
    )
    assert manifest_resp.status_code == 200
    attempt2_cap.attempt.refresh_from_db()
    assert attempt2_cap.attempt.manifest_acked is True
    assert attempt2_cap.attempt.uploaded_artifact_bytes == len(b'{"ok":true}') + len(
        b"done\n"
    )


@pytest.mark.django_db
def test_artifact_upload_closes_spool_when_storage_fails(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="artifact-close"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    content = b"result-artifact"
    digest = hashlib.sha256(content).hexdigest()
    spool = MagicMock()
    storage = MagicMock()
    storage.put_object.side_effect = RuntimeError("storage unavailable")
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.tempfile.SpooledTemporaryFile",
            return_value=spool,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        pytest.raises(RuntimeError, match="storage unavailable"),
    ):
        ingest_artifact(
            capability.attempt,
            digest=digest,
            kind="result",
            size=len(content),
            content_type="application/octet-stream",
            scenario_key=None,
            stream=io.BytesIO(content),
        )
    spool.close.assert_called_once()


@pytest.mark.django_db
def test_public_job_api_persists_before_scheduling(user):
    client = APIClient()
    client.force_authenticate(user=user)
    payload = _payload()
    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        return_value="hosted-harness-job",
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY="api-key",
        )
    assert response.status_code == 202
    job = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job"]["job_id"])
    assert job.organization_id == user.organization_id
    assert job.scenario_count == 1


@pytest.mark.django_db
def test_job_api_preserves_requested_width_above_fixed_cpu_for_admission(user):
    client = APIClient()
    client.force_authenticate(user=user)
    payload = _payload()
    payload["agent"]["connector"] = "retell_chat"
    payload["runtime"]["parallelism"] = 3
    payload["runtime"]["cpu_units"] = 2
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        response = client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY="parallel-key",
        )
    assert response.status_code == 202
    job = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job"]["job_id"])
    assert job.payload["runtime"]["parallelism"] == 3


@pytest.mark.django_db
def test_scenario_receipt_manifest_and_cleanup_finalize_platform_rows(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="finalizer-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    headers = _headers(capability)
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Hosted finalizer",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "account-locked",
                    "name": "Customer",
                    "situation": "Account is locked",
                    "outcome": "Agent refuses unsafe access",
                }
            ],
        },
        format="json",
        **headers,
    )
    assert provision.status_code == 200
    provisioned = provision.json()["result"]
    scenario = provisioned["scenarios"][0]

    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["account-locked"],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200

    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "account-locked",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": None,
        "status": "skipped",
        "sub_goals": [],
        "evaluations": [],
        "call": None,
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    response = client.post(
        f"{BASE}/{capability.attempt.id}/results/",
        receipt,
        format="json",
        **headers,
    )
    assert response.status_code == 200

    terminal_payload = {
        "stage": "completed",
        "reason": None,
        "failure": None,
        "scenario_counts": {
            "passed": 0,
            "failed": 0,
            "errored": 0,
            "skipped": 1,
        },
    }
    terminal = {
        "event_id": "terminal-finalizer",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "sequence": 1,
        "emitted_at": datetime.now(UTC).isoformat(),
        "stage": "completed",
        "type": "terminal",
        "payload": terminal_payload,
        "digest": canonical_digest(terminal_payload),
    }
    response = client.post(
        f"{BASE}/{capability.attempt.id}/events/",
        {"schema_version": "futureagi.harness-event.v1", "events": [terminal]},
        format="json",
        **headers,
    )
    assert response.status_code == 200
    required_entries, _ = _upload_required_artifacts(client, capability, headers)

    manifest = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "entries": required_entries,
        "complete": True,
    }
    manifest["digest"] = canonical_digest(manifest)
    response = client.post(
        f"{BASE}/{capability.attempt.id}/artifacts/manifest/",
        manifest,
        format="json",
        **headers,
    )
    assert response.status_code == 200

    finalized = record_cleanup(
        capability.attempt.id,
        provider_ref="sandbox-finalizer",
        verified_absent=True,
    )
    finalized.refresh_from_db()
    assert finalized.state == HostedHarnessJob.State.COMPLETED
    assert finalized.current_stage == "completed"
    finalized.test_execution.refresh_from_db()
    assert finalized.test_execution.status == "completed"


@pytest.mark.django_db
def test_a_trial_that_ended_without_completing_its_call_still_gets_its_worker_read(
    organization, workspace, django_capture_on_commit_callbacks
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="worker-read-skipped",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    headers = _headers(capability)
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Workspace outcome",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "discount-request",
                    "name": "Customer",
                    "situation": "Requests a discount",
                    "outcome": "Agent follows policy",
                }
            ],
        },
        format="json",
        **headers,
    )
    assert provision.status_code == 200, provision.content
    provisioned = provision.json()["result"]
    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["discount-request"],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content
    scenario = provisioned["scenarios"][0]
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "discount-request",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": None,
        "status": "skipped",
        "sub_goals": [],
        "evaluations": [],
        "call": None,
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    with (
        patch("simulate.tasks.alk_sim.record_call_workers.apply_async") as read_workers,
        django_capture_on_commit_callbacks(execute=True),
    ):
        result = client.post(
            f"{BASE}/{capability.attempt.id}/results/",
            receipt,
            format="json",
            **headers,
        )
    assert result.status_code == 200, result.content
    # A worker's end state is what the trial's ending made it, so a call that did not complete is read too.
    [scheduled] = read_workers.call_args_list
    assert scheduled.kwargs["start_delay"].total_seconds() == 35


@pytest.mark.django_db
def test_receipt_with_overlong_sub_goal_reason_is_accepted_and_stored_truncated(
    organization, workspace, django_capture_on_commit_callbacks
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="overlong-sub-goal-reason-key",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    headers = _headers(capability)
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Overlong reason",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "long-reason-case",
                    "name": "Customer",
                    "situation": "Asks about policy",
                    "outcome": "Agent explains policy",
                }
            ],
        },
        format="json",
        **headers,
    )
    assert provision.status_code == 200, provision.content
    provisioned = provision.json()["result"]
    begin = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["long-reason-case"],
        },
        format="json",
        **headers,
    )
    assert begin.status_code == 200, begin.content
    scenario = provisioned["scenarios"][0]
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "long-reason-case",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "failed",
        "sub_goals": [
            {
                "name": "policy_followed",
                "held": False,
                "reason": "r" * 5000,
                "judged": True,
                "verdict": "fail",
            },
            {
                "name": "short_goal",
                "held": True,
                "reason": "Kept intact.",
                "judged": False,
                "verdict": "pass",
            },
        ],
        "evaluations": [],
        "call": None,
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    with (
        patch("simulate.tasks.alk_sim.record_call_workers.apply_async"),
        patch("simulate.services.alk_simulate_ingestion._dispatch_csat_once"),
        patch(
            "simulate.services.test_executor.conversation_presence_signals",
            return_value=(2, True, True),
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        result = client.post(
            f"{BASE}/{capability.attempt.id}/results/",
            receipt,
            format="json",
            **headers,
        )
    assert result.status_code == 200, result.content

    stored_receipt = HostedHarnessReceipt.no_workspace_objects.get(job=job)
    assert stored_receipt.body["sub_goals"][0]["reason"] == "r" * 2000
    assert stored_receipt.body["sub_goals"][1]["reason"] == "Kept intact."

    registration = job.scenario_registrations.select_related("call_execution").get()
    call = registration.call_execution
    stored_goals = call.call_metadata["hosted_harness_receipt"]["sub_goals"]
    assert stored_goals[0]["reason"] == "r" * 2000
    assert stored_goals[1]["reason"] == "Kept intact."
    eval_outputs_by_name = {
        entry["name"]: entry for entry in call.eval_outputs.values()
    }
    assert eval_outputs_by_name["policy_followed"]["reason"] == "r" * 2000
    assert eval_outputs_by_name["short_goal"]["reason"] == "Kept intact."


@pytest.mark.django_db
def test_hosted_receipt_for_a_silent_call_holds_no_passing_eval(organization):
    from simulate.services.run_results_v3 import call_outcome

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="silent-agent-receipt-key"
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Silent agent",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "silent-one",
                    "name": "Caller",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    provisioned = provision.json()["result"]
    scenario = provisioned["scenarios"][0]
    client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["silent-one"],
        },
        format="json",
        **_headers(capability),
    )
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "silent-one",
        "scenario_id": scenario["scenario_id"],
        "scenario_attempt": 1,
        "world_index": None,
        "status": "passed",
        "sub_goals": [
            {"name": "booking_created", "held": True, "judged": False, "reason": None}
        ],
        "evaluations": [],
        "call": None,
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    _, created = ingest_result_receipt(capability.attempt, receipt)
    assert created is True

    call = CallExecution.objects.get(
        hosted_registration__job=job,
        hosted_registration__scenario_key="silent-one",
    )
    (output,) = call.eval_outputs.values()
    assert output["status"] == "skipped"
    assert output["source"] == "harness"
    assert output["reason"] == SILENT_AGENT_SKIP_REASON
    assert call.call_metadata["processing_skipped"] is True
    assert call.call_metadata["harness_verdict_withheld"] is True
    assert call.status == CallExecution.CallStatus.COMPLETED
    assert call_outcome(call, {}) == "inconclusive"


_CUSTOMER_ONLY = [
    {"role": "user", "content": "Hello? Is anyone there?"},
    {"role": "user", "content": "Hello?"},
]
_ANSWERED = [
    *_CUSTOMER_ONLY,
    {"role": "assistant", "content": "Sorry, I am here now. How can I help?"},
]


def _begin_hosted_scenario(organization, workspace, *, key, modality):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=key, workspace=workspace
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    provision = client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Hosted silent",
            "modality": modality,
            "personas": [
                {
                    "scenario_key": "hosted-one",
                    "name": "Caller",
                    "situation": "Needs help",
                    "outcome": "Receives help",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    provisioned = provision.json()["result"]
    client.post(
        f"{BASE}/{capability.attempt.id}/scenarios/",
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": ["hosted-one"],
        },
        format="json",
        **_headers(capability),
    )
    return job, capability, provisioned["scenarios"][0]["scenario_id"]


def _store_transcript_artifact(job, messages, *, kind="transcript"):
    content = json.dumps({"messages": messages}).encode()
    digest = hashlib.sha256(content).hexdigest()
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=digest,
        kind=kind,
        size=len(content),
        content_type="application/json",
        object_key=f"hosted/{digest}.json",
        scenario_key="hosted-one",
    )
    return digest, content


def _hosted_receipt(
    job,
    capability,
    scenario_id,
    *,
    modality,
    transcript=None,
    turns=0,
    sub_goals=None,
    evaluations=None,
    status="passed",
):
    receipt = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "hosted-one",
        "scenario_id": scenario_id,
        "scenario_attempt": 1,
        "world_index": None,
        "modality": modality,
        "status": status,
        "sub_goals": (
            sub_goals
            if sub_goals is not None
            else [
                {
                    "name": "booking_created",
                    "held": True,
                    "judged": False,
                    "reason": None,
                }
            ]
        ),
        "evaluations": evaluations if evaluations is not None else [],
        "call": {
            "started_at": "2026-09-28T10:00:00.000Z",
            "ended_at": "2026-09-28T10:01:00.000Z",
            "duration_ms": 60_000,
            "turns": turns,
            "transcript_artifact": transcript,
            "recording_artifacts": [],
        },
        "failure": None,
    }
    receipt["digest"] = canonical_digest(receipt)
    return receipt


def _ingest_hosted(job, capability, receipt, content=None, **kwargs):
    storage = MagicMock()
    if content is not None:
        storage.get_object.return_value.read.return_value = content
    parsed = {
        **receipt,
        "call": {
            **receipt["call"],
            "started_at": parse_datetime(receipt["call"]["started_at"]),
            "ended_at": parse_datetime(receipt["call"]["ended_at"]),
        },
    }
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        ingest_result_receipt(capability.attempt, parsed, digest_body=receipt, **kwargs)
    call = CallExecution.objects.get(
        hosted_registration__job=job, hosted_registration__scenario_key="hosted-one"
    )
    job.refresh_from_db()
    return call


@pytest.mark.django_db
def test_hosted_silent_receipt_is_not_counted_as_a_completed_scenario(
    organization, workspace
):
    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-silent-count", modality="text"
    )
    receipt = _hosted_receipt(job, capability, scenario_id, modality="text", turns=0)

    call = _ingest_hosted(job, capability, receipt)

    assert call.call_metadata["processing_skipped"] is True
    assert call.call_metadata["harness_verdict_withheld"] is True
    assert job.completed_count == 0
    assert HostedHarnessReceipt.no_workspace_objects.get(job=job).status == "passed"


@pytest.mark.django_db
@pytest.mark.parametrize("modality", ["text", "voice"])
def test_recovered_transcript_restores_the_pass_of_a_call_the_agent_answered(
    organization, workspace, modality
):
    from simulate.services.run_results_v3 import call_outcome

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key=f"hosted-recovery-{modality}", modality=modality
    )
    receipt = _hosted_receipt(job, capability, scenario_id, modality=modality, turns=0)
    silent = _ingest_hosted(job, capability, receipt)
    assert silent.call_metadata["processing_skipped"] is True
    assert call_outcome(silent, {}) == "inconclusive"

    digest, content = _store_transcript_artifact(job, _ANSWERED)
    call = _ingest_hosted(
        job,
        capability,
        receipt,
        content,
        recovered_artifact_ids=[f"sha256:{digest}"],
    )

    (output,) = call.eval_outputs.values()
    assert output["output"] == "Passed"
    assert output["status"] == "completed"
    assert call.call_metadata["processing_skipped"] is False
    assert call.call_metadata["processing_skip_reason"] is None
    assert "harness_verdict_withheld" not in call.call_metadata
    assert call_outcome(call, {}) == "passed"
    assert job.completed_count == 1


@pytest.mark.django_db
def test_late_transcript_artifact_updates_execution_counts(organization, workspace):
    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-late-transcript-count", modality="voice"
    )
    receipt = _hosted_receipt(job, capability, scenario_id, modality="voice", turns=0)
    _ingest_hosted(job, capability, receipt)
    assert job.completed_count == 0

    transcript_bytes = json.dumps({"messages": _ANSWERED}).encode()
    transcript_sha = hashlib.sha256(transcript_bytes).hexdigest()
    storage = MagicMock()
    storage.get_object.return_value.read.return_value = transcript_bytes
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        ingest_artifact(
            capability.attempt,
            digest=transcript_sha,
            kind="transcript",
            size=len(transcript_bytes),
            stream=io.BytesIO(transcript_bytes),
            content_type="application/json",
            scenario_key="hosted-one",
        )

    job.refresh_from_db()
    assert job.completed_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize("modality", ["text", "voice"])
def test_hosted_receipt_with_a_customer_only_transcript_holds_no_passing_eval(
    organization, workspace, modality
):
    from simulate.services.run_results_v3 import call_outcome

    job, capability, scenario_id = _begin_hosted_scenario(
        organization,
        workspace,
        key=f"hosted-customer-only-{modality}",
        modality=modality,
    )
    digest, content = _store_transcript_artifact(job, _CUSTOMER_ONLY)
    receipt = _hosted_receipt(
        job,
        capability,
        scenario_id,
        modality=modality,
        transcript=f"sha256:{digest}",
        turns=2,
    )

    call = _ingest_hosted(job, capability, receipt, content)

    assert call.simulation_call_type == modality
    assert call.transcripts.count() + call.chat_messages.count() > 0
    (output,) = call.eval_outputs.values()
    assert output["status"] == "skipped"
    assert output["output"] is None
    assert call.call_metadata["processing_skipped"] is True
    assert call.call_metadata["harness_verdict_withheld"] is True
    assert call_outcome(call, {}) == "inconclusive"
    assert job.completed_count == 0


@pytest.mark.django_db
def test_hosted_inbound_voice_without_tool_calls_withholds_customer_only_pass(
    organization, workspace
):
    from simulate.services.run_results_v3 import call_outcome

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-inbound-voice-silent", modality="voice"
    )
    call = CallExecution.objects.get(
        hosted_registration__job=job, hosted_registration__scenario_key="hosted-one"
    )
    call.call_metadata = {**(call.call_metadata or {}), "call_direction": "inbound"}
    call.provider_call_data = {}
    call.save(update_fields=["call_metadata", "provider_call_data"])

    digest, content = _store_transcript_artifact(job, _CUSTOMER_ONLY)
    receipt = _hosted_receipt(
        job,
        capability,
        scenario_id,
        modality="voice",
        transcript=f"sha256:{digest}",
        turns=2,
    )

    call = _ingest_hosted(job, capability, receipt, content)

    assert call.call_metadata["harness_verdict_withheld"] is True
    assert call_outcome(call, {}) == "inconclusive"
    assert job.completed_count == 0


@pytest.mark.django_db
def test_hosted_voice_with_captured_tool_calls_keeps_its_pass_without_speech(
    organization, workspace
):
    from simulate.services.run_results_v3 import call_outcome

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-voice-tool-calls", modality="voice"
    )
    digest, content = _store_transcript_artifact(job, _CUSTOMER_ONLY)
    receipt = _hosted_receipt(
        job,
        capability,
        scenario_id,
        modality="voice",
        transcript=f"sha256:{digest}",
        turns=2,
    )
    trace_art = SimpleNamespace(
        id=999,
        kind="tool_trace",
        sha256="b" * 64,
        object_key="hosted/tool-trace.jsonl",
        content_type="application/jsonl",
    )
    with patch(
        "simulate.services.hosted_harness_ingestion._select_and_read_hosted_tool_trace",
        return_value=(trace_art, [{"name": "transfer_call", "ok": True}]),
    ):
        call = _ingest_hosted(job, capability, receipt, content)

    assert not call.call_metadata.get("harness_verdict_withheld")
    assert call_outcome(call, {}) == "passed"
    assert job.completed_count == 1


@pytest.mark.django_db
def test_hosted_infra_transcript_loss_with_positive_turns_is_not_withheld(
    organization, workspace
):
    from simulate.services.run_results_v3 import call_outcome

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-infra-loss", modality="voice"
    )
    receipt = _hosted_receipt(job, capability, scenario_id, modality="voice", turns=3)

    call = _ingest_hosted(job, capability, receipt)

    assert not call.call_metadata.get("harness_verdict_withheld")
    assert not call.call_metadata.get("processing_skipped")
    assert call_outcome(call, {}) == "passed"
    assert job.completed_count == 1

    # When the lost transcript later arrives as customer-only, withholding re-evaluates.
    digest, content = _store_transcript_artifact(job, _CUSTOMER_ONLY)
    call = _ingest_hosted(
        job,
        capability,
        receipt,
        content,
        recovered_artifact_ids=[f"sha256:{digest}"],
    )
    assert call.call_metadata["harness_verdict_withheld"] is True
    assert call_outcome(call, {}) == "inconclusive"
    assert job.completed_count == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("visual", "expected_withheld"),
    [
        ({"timeline": {"steps": [{"step": 1}]}}, False),
        (
            {
                "timeline": {"steps": []},
                "rlds_trajectory": {"object_key": "k", "size": 512},
            },
            True,
        ),
        ({"rlds_trajectory": {"object_key": "k", "size": 512}}, False),
        ({"rlds_trajectory": {"object_key": "k", "size": 0}}, True),
        ({"rlds_trajectory": {"object_key": "k"}}, False),
        ({"cua_guards": {"ok": True}}, True),
    ],
)
def test_cua_agent_acted_uses_timeline_steps_or_nonempty_rlds_size(
    visual, expected_withheld
):
    from simulate.services.alk_simulate_ingestion import (
        _skip_harness_evals_without_agent,
    )

    call = SimpleNamespace(
        call_metadata={"alk_visual_artifacts": visual},
        eval_outputs={
            "h1": {
                "name": "cua_check",
                "output": "Passed",
                "status": "completed",
                "source": "harness",
            }
        },
        provider_call_data={},
    )
    with patch(
        "simulate.services.test_executor.conversation_presence_signals",
        return_value=(0, False, False),
    ):
        withheld = _skip_harness_evals_without_agent(call)
    assert withheld is expected_withheld


@pytest.mark.django_db
def test_hosted_silent_withhold_persists_before_eval_dispatch_reads_db(
    organization, workspace, django_capture_on_commit_callbacks
):
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models.eval_config import SimulateEvalConfig

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-save-before-dispatch", modality="text"
    )
    call = CallExecution.objects.get(
        hosted_registration__job=job, hosted_registration__scenario_key="hosted-one"
    )
    template = EvalTemplate.objects.create(
        name="Tone", config={"prompt": "Judge tone"}, organization=organization
    )
    SimulateEvalConfig.objects.create(
        name="Tone",
        eval_template=template,
        run_test=call.test_execution.run_test,
        mapping={"output": "transcript"},
    )
    receipt = _hosted_receipt(job, capability, scenario_id, modality="text", turns=0)
    parsed = {
        **receipt,
        "call": {
            **receipt["call"],
            "started_at": parse_datetime(receipt["call"]["started_at"]),
            "ended_at": parse_datetime(receipt["call"]["ended_at"]),
        },
    }
    observed = {}

    def _capture_dispatch(dispatched_call, **_kwargs):
        fresh = CallExecution.objects.get(id=dispatched_call.id)
        observed["withheld"] = fresh.call_metadata.get("harness_verdict_withheld")
        observed["outputs"] = fresh.eval_outputs

    with (
        patch(
            "simulate.services.alk_simulate_ingestion._dispatch_evaluations_once",
            side_effect=_capture_dispatch,
        ),
        patch("simulate.services.alk_simulate_ingestion._dispatch_csat_once"),
        patch("simulate.services.hosted_harness_ingestion.dispatch_worker_read"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        ingest_result_receipt(capability.attempt, parsed, digest_body=receipt)

    assert observed["withheld"] is True
    (output,) = observed["outputs"].values()
    assert output["status"] == "skipped"


@pytest.mark.django_db
@pytest.mark.parametrize("modality", ["text", "voice"])
def test_hosted_receipt_the_agent_answered_keeps_its_pass(
    organization, workspace, modality
):
    from simulate.services.run_results_v3 import call_outcome

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key=f"hosted-answered-{modality}", modality=modality
    )
    digest, content = _store_transcript_artifact(job, _ANSWERED)
    receipt = _hosted_receipt(
        job,
        capability,
        scenario_id,
        modality=modality,
        transcript=f"sha256:{digest}",
        turns=3,
    )

    call = _ingest_hosted(job, capability, receipt, content)

    (output,) = call.eval_outputs.values()
    assert output["output"] == "Passed"
    assert not call.call_metadata.get("processing_skipped")
    assert call_outcome(call, {}) == "passed"
    assert job.completed_count == 1


_EITHER_SIDE_REASON = (
    "We could not find enough conversation from either side to process this call."
)


@pytest.mark.django_db
@pytest.mark.parametrize("modality", ["text", "voice"])
@pytest.mark.parametrize("signals", [None, (2, False, False)])
def test_platform_eval_job_after_a_silent_ingest_keeps_the_call_inconclusive(
    organization, workspace, modality, signals
):
    """The eval job rewrites the skip reason; the withheld verdict must outlive it."""
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models.eval_config import SimulateEvalConfig
    from simulate.services.run_results_v3 import build_call_rows, call_outcome
    from simulate.services.test_executor import TestExecutor

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key=f"hosted-eval-job-{modality}", modality=modality
    )
    receipt = _hosted_receipt(job, capability, scenario_id, modality=modality, turns=0)
    call = _ingest_hosted(job, capability, receipt)
    assert call.call_metadata["processing_skipped"] is True
    template = EvalTemplate.objects.create(
        name="Tone", config={"prompt": "Judge the tone"}, organization=organization
    )
    eval_config = SimulateEvalConfig.objects.create(
        name="Tone", eval_template=template, run_test=call.test_execution.run_test
    )
    run_test = call.test_execution.run_test
    run_test.enable_tool_evaluation = False
    run_test.save(update_fields=["enable_tool_evaluation"])

    executor = TestExecutor(initialize_voice_service=False)
    patches = [
        patch("simulate.services.test_executor.close_old_connections", lambda: None),
        patch.object(
            TestExecutor,
            "_get_call_transcript_data",
            return_value={"transcript": ""},
        ),
    ]
    if signals is not None:
        patches.append(
            patch.object(
                TestExecutor, "_get_conversation_presence_signals", return_value=signals
            )
        )
    for item in patches:
        item.start()
    try:
        executor._run_simulate_evaluations(call, eval_config_ids=[eval_config.id])
    finally:
        for item in patches:
            item.stop()

    call.refresh_from_db()
    assert call.call_metadata["processing_skip_reason"] != SILENT_AGENT_SKIP_REASON
    if signals is not None:
        assert call.call_metadata["processing_skip_reason"] == _EITHER_SIDE_REASON
    assert call_outcome(call, {}) == "inconclusive"
    rows, _ = build_call_rows(call.test_execution, [call], [], set())
    assert rows[0]["outcome"] == "inconclusive"
    assert rows[0]["harness_outcome_status"] is None


@pytest.mark.django_db
def test_hosted_scenario_count_scopes_its_silent_filter_to_the_run(
    organization, workspace
):
    from django.test.utils import CaptureQueriesContext

    from simulate.models import RunTest, Scenarios, TestExecution

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-silent-scope", modality="text"
    )
    digest, content = _store_transcript_artifact(job, _ANSWERED)
    receipt = _hosted_receipt(
        job,
        capability,
        scenario_id,
        modality="text",
        transcript=f"sha256:{digest}",
        turns=3,
    )
    answered = _ingest_hosted(job, capability, receipt, content)
    assert answered.call_metadata.get("harness_verdict_withheld") is not True
    assert job.completed_count == 1

    other_run = RunTest.objects.create(
        name="Other run", organization=organization, workspace=workspace
    )
    other_execution = TestExecution.objects.create(
        run_test=other_run, status=TestExecution.ExecutionStatus.COMPLETED
    )
    other_scenario = Scenarios.objects.create(
        name="Other scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    for _ in range(3):
        CallExecution.objects.create(
            test_execution=other_execution,
            scenario=other_scenario,
            status="completed",
            call_metadata={"harness_verdict_withheld": True},
            eval_outputs={},
        )

    with CaptureQueriesContext(connection) as queries:
        update_execution_counts(job)

    job.refresh_from_db()
    assert job.completed_count == 1
    (silent,) = [
        q["sql"] for q in queries if "harness_verdict_withheld" in q["sql"].lower()
    ]
    assert 'FROM "simulate_call_execution"' not in silent
    assert job.id.hex in silent.replace("-", "")


@pytest.mark.django_db
def test_hosted_text_agent_that_only_acted_keeps_its_pass(organization, workspace):
    from simulate.services.run_results_v3 import call_outcome

    job, capability, scenario_id = _begin_hosted_scenario(
        organization, workspace, key="hosted-tool-calls-only", modality="text"
    )
    digest, content = _store_transcript_artifact(
        job,
        [
            {"role": "user", "content": "Please transfer me to billing."},
            {
                "role": "tool_calls",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "name": "transfer_call",
                        "arguments": {"department": "billing"},
                    }
                ],
            },
        ],
    )
    receipt = _hosted_receipt(
        job,
        capability,
        scenario_id,
        modality="text",
        transcript=f"sha256:{digest}",
        turns=2,
    )

    call = _ingest_hosted(job, capability, receipt, content)

    (output,) = call.eval_outputs.values()
    assert output["output"] == "Passed"
    assert not call.call_metadata.get("processing_skipped")
    assert call_outcome(call, {}) == "passed"
    assert job.completed_count == 1
