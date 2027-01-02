from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.models import CallExecution
from simulate.services import alk_simulate_ingestion, hosted_harness_ingestion

# A run job pinned to no suite and environment version: no proof to read.
_UNPINNED_JOB = SimpleNamespace(suite_version_id=None, environment_version_id=None)


@pytest.fixture
def projected_call(monkeypatch):
    monkeypatch.setattr(
        hosted_harness_ingestion,
        "_resolve_scenario_modality",
        lambda *_: CallExecution.SimulationCallType.TEXT,
    )
    monkeypatch.setattr(
        hosted_harness_ingestion,
        "_select_and_read_hosted_tool_trace",
        lambda *args, **kwargs: (None, None),
    )
    artifacts = MagicMock()
    artifacts.order_by.return_value.last.return_value = None
    monkeypatch.setattr(
        hosted_harness_ingestion.HostedHarnessArtifact.no_workspace_objects,
        "filter",
        lambda **_: artifacts,
    )
    monkeypatch.setattr(
        alk_simulate_ingestion, "_apply_harness_evaluation_outputs", lambda _: None
    )
    # The stand-in call has no transcript tables to count agent messages in.
    monkeypatch.setattr(
        alk_simulate_ingestion, "_skip_harness_evals_without_agent", lambda _: False
    )
    monkeypatch.setattr(
        hosted_harness_ingestion.transaction, "on_commit", lambda *_, **__: None
    )
    return SimpleNamespace(
        call_metadata={},
        conversation_metrics_data={},
        ended_reason="old-reason",
        completed_at=None,
        agent_version=None,
        test_execution=SimpleNamespace(
            run_test_id=None, agent_version=None, agent_definition=None
        ),
        id="call-id",
        save=MagicMock(),
    )


def apply_receipt(call, *, stop_reason=None, provider_reason=None, no_call=False):
    call_data = (
        None
        if no_call
        else {
            "started_at": "2026-09-30T10:00:00Z",
            "ended_at": "2026-09-30T10:01:00Z",
            "duration_ms": 60000,
        }
    )
    if call_data is not None:
        if stop_reason is not None:
            call_data["stop_reason"] = stop_reason
        if provider_reason is not None:
            call_data["target_metrics"] = {"provider_end_reason": provider_reason}
    body = {
        "digest": str((stop_reason, provider_reason, no_call)),
        "status": "skipped" if no_call else "passed",
        "call": call_data,
    }
    hosted_harness_ingestion._apply_receipt_to_call(
        SimpleNamespace(call_execution=call, job=_UNPINNED_JOB, scenario_key="s"),
        body,
    )
    return body


@pytest.mark.parametrize(
    ("stop_reason", "provider_reason"),
    [
        ("simulator_end_call", "customer-ended-call"),
        ("customer-ended-call", "customer-ended-call"),
        ("target_disconnected", "customer-ended-call"),
        ("provider_media_lost", "user_hangup"),
        (None, "customer-ended-call"),
    ],
)
def test_provider_end_reason_cannot_replace_harness_stop_reason(
    projected_call, stop_reason, provider_reason
):
    body = apply_receipt(
        projected_call, stop_reason=stop_reason, provider_reason=provider_reason
    )

    assert projected_call.ended_reason == (stop_reason or "")
    assert projected_call.call_metadata["provider_end_reason"] == provider_reason
    assert projected_call.call_metadata["hosted_harness_receipt"] == body
    assert (
        projected_call.call_metadata["hosted_harness_receipt"]["call"][
            "target_metrics"
        ]["provider_end_reason"]
        == provider_reason
    )
    assert "ended_reason" in projected_call.save.call_args.kwargs["update_fields"]


@pytest.mark.parametrize("no_call", [False, True])
def test_replacement_receipt_clears_prior_provider_and_harness_end_reason(
    projected_call, no_call
):
    apply_receipt(
        projected_call,
        stop_reason="simulator_end_call",
        provider_reason="customer-ended-call",
    )
    projected_call.call_metadata["ttfw_ms"] = 1500
    projected_call.call_metadata["media_connected_offset_ms"] = 12000
    body = apply_receipt(projected_call, no_call=no_call)

    assert projected_call.ended_reason == ""
    assert "provider_end_reason" not in projected_call.call_metadata
    assert "ttfw_ms" not in projected_call.call_metadata
    assert "media_connected_offset_ms" not in projected_call.call_metadata
    assert projected_call.call_metadata["hosted_harness_receipt"] == body
    receipt_call = projected_call.call_metadata["hosted_harness_receipt"]["call"]
    assert receipt_call is None or "target_metrics" not in receipt_call


def _apply_ungraded_receipt(call, failure):
    hosted_harness_ingestion._apply_receipt_to_call(
        SimpleNamespace(call_execution=call, job=_UNPINNED_JOB, scenario_key="s"),
        {
            "digest": "ungraded",
            "status": "errored" if failure else "failed",
            "call": None,
            "sub_goals": [{"name": "booked_at_most_once", "held": None}],
            "failure": failure,
        },
    )
    return call.call_metadata["harness_grading_error"]


@pytest.mark.parametrize(
    ("code", "ending"),
    [
        ("target_agent_stalled", "The agent stopped responding during the trial."),
        ("agent_exited_before_ready", "The agent stopped before it was ready."),
        ("new_engine_code", "The trial ended before grading could finish."),
        ({"reason": "stalled"}, "The trial ended before grading could finish."),
        (["agent_exited_before_ready"], "The trial ended before grading could finish."),
        (None, "The trial ended before grading could finish."),
    ],
)
def test_ungraded_trial_explains_its_ending(projected_call, code, ending):
    failure = {"message": "internal engine diagnostic"}
    if code is not None:
        failure["code"] = code
    message = _apply_ungraded_receipt(projected_call, deepcopy(failure))

    assert message.endswith(ending)
    assert "grading failure" not in message
    assert failure["message"] not in message
    if code is not None:
        assert str(code) not in message
    assert projected_call.call_metadata["hosted_harness_receipt"]["failure"] == failure


def test_a_trial_that_lost_its_vapi_setup_says_so_on_the_call_and_in_its_grading_error(
    projected_call, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    from simulate.services.harness_failure_attribution import (
        public_sentence_for_code,
        receipt_failure_copy,
    )

    said = receipt_failure_copy("vapi_target_id_unavailable")
    message = _apply_ungraded_receipt(
        projected_call,
        {
            "domain": "environment",
            "code": "vapi_target_id_unavailable",
            "message": "connector is vapi but no assistant_id is configured",
        },
    )

    # Its own sentence, not the one an unknown code reads as.
    assert said and said != public_sentence_for_code("new_engine_code")
    assert projected_call.error_message == said
    assert message.endswith(said)


def test_a_completed_trial_with_missing_verdicts_is_a_grading_failure(
    projected_call,
):
    message = _apply_ungraded_receipt(projected_call, None)

    assert message.endswith("This is a grading failure, not an agent failure.")


def test_a_grading_failure_names_the_sub_goals_that_were_not_measured(projected_call):
    hosted_harness_ingestion._apply_receipt_to_call(
        SimpleNamespace(
            call_execution=projected_call, job=_UNPINNED_JOB, scenario_key="s"
        ),
        {
            "digest": "partly-measured",
            "status": "failed",
            "call": None,
            "sub_goals": [
                {"name": "said_the_fee", "verdict": "pass"},
                {"name": "heard_the_supervisor", "verdict": "unmeasured"},
                {"name": "cancelled_once", "held": None},
            ],
            "failure": None,
        },
    )
    message = projected_call.call_metadata["harness_grading_error"]
    assert "(1/3 executed, 1 not measured)" in message


def test_a_trial_s_unverified_checks_are_looked_up_by_its_case_never_by_its_execution_key(
    projected_call, monkeypatch
):
    asked = []

    def unverified(job, scenario_key, checks=None):
        asked.append(scenario_key)
        return ["applied"] if scenario_key == "live-manager-negotiates-discount" else []

    monkeypatch.setattr(hosted_harness_ingestion, "unverified_checks", unverified)
    # The receipt names the trial's own hashed execution key; the case is the execution's source scenario.
    execution = SimpleNamespace(
        call_execution=projected_call,
        job=_UNPINNED_JOB,
        execution_key="c68f6735ada85331aaf372a2245c6899",
        source_scenario=SimpleNamespace(
            scenario_key="live-manager-negotiates-discount"
        ),
    )

    hosted_harness_ingestion._apply_receipt_to_call(
        execution,
        {
            "digest": "unverified",
            "scenario_key": "c68f6735ada85331aaf372a2245c6899",
            "status": "failed",
            "call": None,
            "sub_goals": [{"name": "applied", "held": False, "verdict": "fail"}],
            "failure": None,
        },
    )

    assert asked == ["live-manager-negotiates-discount"]
    assert projected_call.call_metadata["harness_outcome_status"] == "no_score"


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (
            "KeyError: 'refund_amount'",
            "This scenario can't be graded: KeyError: 'refund_amount'. Fix the scenario's sub-goals.",
        ),
        (
            "   ",
            "This scenario can't be graded. Fix the scenario's sub-goals.",
        ),
    ],
)
def test_check_broken_receipt_normalizes_domain_to_grading_and_sets_copy(
    projected_call, detail, expected
):
    message = _apply_ungraded_receipt(
        projected_call,
        {"domain": "simulator", "code": "check_broken", "message": detail},
    )

    assert message == expected
    assert projected_call.call_metadata["harness_grading_status"] == "failed"
    assert (
        projected_call.call_metadata["hosted_harness_receipt"]["failure"]["domain"]
        == "grading"
    )


def test_evidence_missing_receipt_normalizes_domain_to_artifact_and_sets_copy(
    projected_call,
):
    message = _apply_ungraded_receipt(
        projected_call,
        {
            "domain": "simulator",
            "code": "evidence_missing",
            "message": "tool capture failed for this scenario's call",
        },
    )

    assert (
        "This trial couldn't be scored because required tool evidence wasn't captured."
        in message
    )
    assert "simulator" not in message.lower()
    assert projected_call.call_metadata["harness_grading_status"] == "failed"
    assert (
        projected_call.call_metadata["hosted_harness_receipt"]["failure"]["domain"]
        == "artifact"
    )


def test_evidence_unmeasured_receipt_normalizes_domain_to_artifact_and_sets_copy(
    projected_call, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    message = _apply_ungraded_receipt(
        projected_call,
        {
            "domain": "simulator",
            "code": "evidence_unmeasured",
            "message": "the trial's evidence could not be read",
        },
    )

    assert (
        projected_call.error_message
        == "This trial couldn't be scored because required evidence wasn't recorded."
    )
    assert "simulator" not in message.lower()
    assert projected_call.call_metadata["harness_grading_status"] == "failed"
    assert (
        projected_call.call_metadata["hosted_harness_receipt"]["failure"]["domain"]
        == "artifact"
    )
