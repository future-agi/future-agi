"""Sub-goal results that are neither a pass nor a fail: how they are received, stored and counted."""

import pytest

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import CallExecution, Scenarios, SimulateEvalConfig, TestExecution
from simulate.models.run_test import RunTest
from simulate.serializers.hosted_harness import HarnessSubGoalSerializer
from simulate.services.hosted_harness_ingestion import (
    _receipt_evaluation_coverage,
    _receipt_evaluations,
    receipt_outcome_status,
    sub_goal_result,
)

_GOALS = [
    {
        "name": "done",
        "held": True,
        "reason": "done",
        "judged": False,
        "verdict": "pass",
    },
    {
        "name": "noticed",
        "held": True,
        "reason": "Not applicable: x",
        "judged": True,
        "verdict": "not_applicable",
    },
    {
        "name": "heard",
        "held": None,
        "reason": "Inconclusive: y",
        "judged": True,
        "verdict": "inconclusive",
    },
    {"name": "pending", "held": None, "reason": None, "judged": True},
]


def test_a_sub_goal_s_verdict_is_accepted_and_an_unknown_one_refused():
    assert HarnessSubGoalSerializer(data=_GOALS[1]).is_valid()
    assert (
        HarnessSubGoalSerializer(data={**_GOALS[1], "verdict": "maybe"}).is_valid()
        is False
    )
    assert HarnessSubGoalSerializer(data=_GOALS[3]).is_valid()


def test_sub_goal_serializer_accepts_non_positive_cited_turn_and_truncates_reason():
    for cited_turn in (0, -1, 1, 5, None):
        serializer = HarnessSubGoalSerializer(
            data={**_GOALS[0], "cited_turn": cited_turn}
        )
        assert serializer.is_valid(), serializer.errors

    at_limit = HarnessSubGoalSerializer(data={**_GOALS[0], "reason": "r" * 2000})
    assert at_limit.is_valid(), at_limit.errors
    assert at_limit.validated_data["reason"] == "r" * 2000

    over_limit = HarnessSubGoalSerializer(data={**_GOALS[0], "reason": "r" * 5000})
    assert over_limit.is_valid(), over_limit.errors
    assert over_limit.validated_data["reason"] == "r" * 2000

    padded_over_limit = HarnessSubGoalSerializer(
        data={**_GOALS[0], "reason": "a" * 1995 + " " * 10 + "b" * 100}
    )
    assert padded_over_limit.is_valid(), padded_over_limit.errors
    assert padded_over_limit.validated_data["reason"] == "a" * 1995


@pytest.mark.parametrize(
    "goal, result",
    [
        ({"held": True}, "pass"),
        ({"held": False}, "fail"),
        ({"held": None}, None),
        ({"held": "yes"}, None),
        ({"held": True, "verdict": "not_applicable"}, "not_applicable"),
        ({"held": None, "verdict": "inconclusive"}, "inconclusive"),
    ],
)
def test_a_receipt_from_before_verdicts_still_reads_from_held(goal, result):
    assert sub_goal_result(goal) == result


def test_not_applicable_and_inconclusive_are_published_with_their_reason_and_counted_as_decided():
    body = {"sub_goals": _GOALS, "evaluations": []}
    assert [
        (one["name"], one.get("result"), one["passed"])
        for one in _receipt_evaluations(body)
    ] == [
        ("done", None, True),
        ("noticed", "not_applicable", None),
        ("heard", "inconclusive", None),
    ]
    assert _receipt_evaluation_coverage(body) == {
        "expected": 4,
        "executed": 3,
        "failed": 1,
        "unmeasured": 0,
        "complete": False,
    }


def test_a_call_where_every_sub_goal_was_not_applicable_has_no_score():
    assert (
        receipt_outcome_status(
            {"status": "passed", "sub_goals": [_GOALS[1], _GOALS[1]]}
        )
        == "no_score"
    )
    assert (
        receipt_outcome_status({"status": "passed", "sub_goals": _GOALS[:2]})
        == "passed"
    )
    assert receipt_outcome_status({"status": "skipped", "sub_goals": []}) == "skipped"
    # An evaluation that decided the call is a pass or fail of its own.
    assert (
        receipt_outcome_status(
            {
                "status": "passed",
                "sub_goals": [_GOALS[1]],
                "evaluations": [{"kind": "code", "name": "e", "passed": True}],
            }
        )
        == "passed"
    )


def test_a_call_checked_only_on_its_workers_has_no_score():
    failed_worker = {
        **_GOALS[0],
        "held": False,
        "verdict": "fail",
        "subject": "worker:refunds",
    }
    passed_worker = {**_GOALS[0], "subject": "worker:refunds"}
    # Every check is about a worker: the task itself was never measured.
    for worker in (failed_worker, passed_worker):
        body = {"status": "passed", "sub_goals": [worker]}
        assert receipt_outcome_status(body) == "no_score"
    # A task check beside the worker's still decides the call.
    body = {"status": "passed", "sub_goals": [_GOALS[0], failed_worker]}
    assert receipt_outcome_status(body) == "passed"
    # A harness failure stays a failure; a decided evaluation still scores the call.
    body = {"status": "failed", "sub_goals": [failed_worker]}
    assert receipt_outcome_status(body) == "failed"
    assert (
        receipt_outcome_status(
            {
                "status": "passed",
                "sub_goals": [failed_worker],
                "evaluations": [{"kind": "code", "name": "e", "passed": True}],
            }
        )
        == "passed"
    )


@pytest.mark.django_db
def test_a_pass_rate_leaves_out_what_was_neither_a_pass_nor_a_fail(
    auth_client, organization, workspace
):
    run_test = RunTest.objects.create(
        name="Sub-goal run", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    scenario = Scenarios.objects.create(
        name="Sub-goal scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    config = SimulateEvalConfig.objects.create(
        name="noticed",
        run_test=run_test,
        eval_template=EvalTemplate.objects.create(
            name="noticed", organization=organization, config={"output": "Pass/Fail"}
        ),
    )
    for value in ("Passed", "Failed", "Passed", "Not applicable", "Inconclusive"):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            eval_outputs={
                str(config.id): {
                    "status": "completed",
                    "output": value,
                    "output_type": "Pass/Fail",
                }
            },
        )

    response = auth_client.get(
        f"/simulate/run-tests/{run_test.id}/eval-summary/",
        {"execution_id": str(execution.id)},
    )

    assert response.status_code == 200
    (template,) = response.json()["result"]
    (stats,) = template["result"]
    assert stats["total_cells"] == 3
    assert stats["output"] == {
        "pass": 66.67,
        "fail": 33.33,
        "pass_count": 2,
        "fail_count": 1,
        "not_applicable_count": 1,
        "inconclusive_count": 1,
    }


@pytest.mark.parametrize(
    "status, goals, outcome",
    [
        # No pass or fail at all: every zero-denominator mix reads no score.
        ("passed", [_GOALS[1]], "no_score"),
        ("passed", [_GOALS[2], _GOALS[2]], "no_score"),
        ("passed", [_GOALS[1], _GOALS[2]], "no_score"),
        # A call with a pass keeps its own status.
        ("passed", [_GOALS[0], _GOALS[2]], "passed"),
        ("failed", [{**_GOALS[0], "held": False, "verdict": "fail"}], "failed"),
        # An execution error stays an error, never no score.
        ("errored", [_GOALS[1]], "errored"),
        # A receipt from before verdicts whose only sub-goal was undecided keeps its status.
        ("passed", [{"name": "x", "held": None, "judged": True}], "passed"),
    ],
)
def test_a_call_with_no_pass_or_fail_has_no_score_and_an_error_stays_an_error(
    status, goals, outcome
):
    assert receipt_outcome_status({"status": status, "sub_goals": goals}) == outcome


def test_an_agent_fix_check_leaves_out_a_sub_goal_that_did_not_apply():
    from simulate.selectors.agent_fix import judged_sub_goals

    receipt = {
        "sub_goals": [
            {"name": "skipped", "held": True, "verdict": "not_applicable"},
            {"name": "unsure", "held": None, "verdict": "inconclusive"},
            {"name": "kept", "held": True, "verdict": "pass"},
        ]
    }
    assert judged_sub_goals(receipt) == {"kept": True}
    assert judged_sub_goals({**receipt, "failure": {"domain": "agent"}}) == {
        "kept": True
    }


# Run 4's shape: a manager approves through the world, the agent never applies the discount. The case's proof could
# only assume its steps, so it excused both checks; the trial's receipt failed one of them.
_RUN4_PROOF = {
    "format": 2,
    "kept_as_written": True,
    "excused": ["crm_deal_lookup", "crm_discount_applied"],
}
_RUN4_RECEIPT = {
    "scenario_key": "live-manager-negotiates-discount",
    "status": "failed",
    "sub_goals": [
        {
            "name": "crm_deal_lookup",
            "held": True,
            "reason": "",
            "judged": False,
            "verdict": "pass",
        },
        {
            "name": "crm_discount_applied",
            "held": False,
            "reason": "not applied",
            "judged": False,
            "verdict": "fail",
        },
    ],
    "evaluations": [],
}


def _proofs_on_the_run_s_versions(monkeypatch, proofs, *, calls_seen=True):
    from types import SimpleNamespace

    from simulate.services import hosted_harness_ingestion as ingestion

    # Whether the pair's readiness says a run sees the agent's tool calls (read from the database otherwise).
    monkeypatch.setattr(ingestion, "calls_seen", lambda *a, **k: calls_seen)

    rows = SimpleNamespace(
        values_list=lambda *a, **k: SimpleNamespace(first=lambda: proofs)
    )
    manager = SimpleNamespace(filter=lambda **pair: rows)
    monkeypatch.setattr(
        ingestion.HarnessSuiteValidation, "no_workspace_objects", manager
    )
    return SimpleNamespace(
        suite_version_id="s", environment_version_id="e", agent_version_id="a"
    )


def test_a_check_the_case_s_proof_never_verified_does_not_fail_the_agent(monkeypatch):
    from simulate.models import CallExecution
    from simulate.selectors.agent_fix import judged_sub_goals
    from simulate.services.hosted_harness_ingestion import (
        UNVERIFIED_KEY,
        graded_call_receipt,
        graded_receipt,
        unverified_checks,
    )
    from simulate.services.run_results_v3 import call_outcome, receipt_sub_goals

    job = _proofs_on_the_run_s_versions(
        monkeypatch, {"live_manager_negotiates_discount": _RUN4_PROOF}
    )
    unverified = unverified_checks(job, _RUN4_RECEIPT["scenario_key"])
    assert unverified == ["crm_deal_lookup", "crm_discount_applied"]

    graded = graded_receipt(_RUN4_RECEIPT, unverified)

    assert receipt_outcome_status(graded) == "no_score"
    # Neither check its proof excused counts, the one that held included.
    assert _receipt_evaluations(graded) == []
    assert _receipt_evaluation_coverage(graded)["unmeasured"] == 2
    assert _receipt_evaluation_coverage(graded)["complete"] is True
    # The sealed receipt is never rewritten.
    assert _RUN4_RECEIPT["status"] == "failed"
    metadata = {
        "hosted_harness_receipt": _RUN4_RECEIPT,
        UNVERIFIED_KEY: unverified,
        "harness_outcome_status": receipt_outcome_status(graded),
    }
    applied = next(
        one
        for one in receipt_sub_goals(metadata)
        if one["name"] == "crm_discount_applied"
    )
    assert (applied["passed"], applied["result"]) == (None, "unmeasured")
    assert "never verified" in applied["reason"]
    call = CallExecution(
        status=CallExecution.CallStatus.COMPLETED, call_metadata=metadata
    )
    # The run lists it with no score, outside the pass rate, never Failed.
    assert call_outcome(call, {}) == "no_score"
    # Fix my agent takes neither for a pass or a failure of the agent's.
    assert judged_sub_goals(graded_call_receipt(metadata)) == {
        "crm_deal_lookup": None,
        "crm_discount_applied": None,
    }


def test_a_verified_check_s_failure_still_fails_the_agent(monkeypatch):
    from simulate.services.hosted_harness_ingestion import (
        graded_receipt,
        unverified_checks,
    )

    proof = {**_RUN4_PROOF, "excused": ["crm_deal_lookup"]}
    job = _proofs_on_the_run_s_versions(
        monkeypatch, {"live-manager-negotiates-discount": proof}
    )
    # Both failed: the lookup its proof never verified, the discount it did.
    both = {
        **_RUN4_RECEIPT,
        "sub_goals": [
            {**one, "held": False, "verdict": "fail"}
            for one in _RUN4_RECEIPT["sub_goals"]
        ],
    }

    graded = graded_receipt(both, unverified_checks(job, both["scenario_key"]))

    assert receipt_outcome_status(graded) == "failed"
    assert [(one["name"], one["passed"]) for one in _receipt_evaluations(graded)] == [
        ("crm_discount_applied", False)
    ]


def test_a_trial_that_ended_on_its_own_failure_stays_failed_though_its_check_was_unverified(
    monkeypatch,
):
    from simulate.services.hosted_harness_ingestion import (
        graded_receipt,
        unverified_checks,
    )

    job = _proofs_on_the_run_s_versions(
        monkeypatch, {"live-manager-negotiates-discount": _RUN4_PROOF}
    )
    # The world applied a write twice: a failure of the agent's, whatever the checks say.
    twice = {
        **_RUN4_RECEIPT,
        "failure": {"domain": "agent", "code": "duplicate_commit"},
    }

    graded = graded_receipt(twice, unverified_checks(job, twice["scenario_key"]))

    assert receipt_outcome_status(graded) == "failed"
    # The unverified checks themselves still read unmeasured.
    assert _receipt_evaluations(graded) == []


def test_without_a_proof_or_with_the_agent_s_own_one_the_checks_read_as_the_receipt_says(
    monkeypatch,
):
    from simulate.services.harness_versioning.versions import OTHER_AGENTS
    from simulate.services.hosted_harness_ingestion import (
        graded_receipt,
        unverified_checks,
    )

    job = _proofs_on_the_run_s_versions(monkeypatch, {})
    assert (
        graded_receipt(
            _RUN4_RECEIPT, unverified_checks(job, _RUN4_RECEIPT["scenario_key"])
        )
        is _RUN4_RECEIPT
    )
    # Proved with the run's own agent version: that proof verified both checks.
    proved = {
        **_RUN4_PROOF,
        OTHER_AGENTS: {"a": {"format": 2, "proved": True, "excused": []}},
    }
    job = _proofs_on_the_run_s_versions(
        monkeypatch, {"live-manager-negotiates-discount": proved}
    )
    assert unverified_checks(job, _RUN4_RECEIPT["scenario_key"]) == []


@pytest.mark.parametrize(
    ("reads", "unverified", "passed", "failed"),
    [
        # Reads the agent's calls alone: the run recorded them, so it is graded as the run graded it, either way.
        (["tool_calls"], [], "passed", "failed"),
        # Reads the world, alone or beside the calls: nothing showed the agent's own tools change the world the run
        # reads, so it stays unverified and the trial has no score.
        (["world_state"], ["crm_discount_applied"], "no_score", "no_score"),
        (
            ["tool_calls", "world_state"],
            ["crm_discount_applied"],
            "no_score",
            "no_score",
        ),
        # The proof does not say what it reads.
        (None, ["crm_discount_applied"], "no_score", "no_score"),
    ],
)
def test_an_excused_check_is_graded_from_the_run_only_when_it_reads_the_agent_s_calls_alone(
    monkeypatch, reads, unverified, passed, failed
):
    from simulate.services.hosted_harness_ingestion import (
        graded_receipt,
        unverified_checks,
    )

    # An agent that runs its tools in its own process: the proof could only assume them, and excused both checks.
    proof = {
        **_RUN4_PROOF,
        "assumed": ["crm_lookup", "crm_update"],
        "evidence": {
            "crm_deal_lookup": ["tool_calls"],
            **({"crm_discount_applied": reads} if reads else {}),
        },
    }
    job = _proofs_on_the_run_s_versions(
        monkeypatch, {"live-manager-negotiates-discount": proof}
    )

    found = unverified_checks(job, _RUN4_RECEIPT["scenario_key"])

    assert found == unverified
    held = {
        **_RUN4_RECEIPT,
        "status": "passed",
        "sub_goals": [
            {**one, "held": True, "verdict": "pass"}
            for one in _RUN4_RECEIPT["sub_goals"]
        ],
    }
    graded = graded_receipt(held, found)
    assert receipt_outcome_status(graded) == passed
    # The lookup reads the calls alone, so it counts in every case; the other only when it does too.
    assert [one["name"] for one in _receipt_evaluations(graded)] == [
        "crm_deal_lookup",
        *(["crm_discount_applied"] if not unverified else []),
    ]
    # The run failed `crm_discount_applied`: the agent's failure only where the run could grade it.
    assert receipt_outcome_status(graded_receipt(_RUN4_RECEIPT, found)) == failed


def test_epoch_reads_the_same_unverified_checks_as_the_run(monkeypatch):
    from simulate.services.hosted_harness_ingestion import (
        unverified_checks,
        unverified_checks_for_run,
        unverified_checks_for_versions,
    )

    key = _RUN4_RECEIPT["scenario_key"]
    proof = {**_RUN4_PROOF, "evidence": {"crm_deal_lookup": ["tool_calls"]}}
    job = _proofs_on_the_run_s_versions(monkeypatch, {key: proof})

    # The run grades the calls-only check, and Epoch's readers agree with it.
    assert unverified_checks(job, key) == ["crm_discount_applied"]
    assert unverified_checks_for_run(job, [key]) == {key: ["crm_discount_applied"]}
    assert unverified_checks_for_versions(
        job.suite_version_id, job.environment_version_id, [key]
    ) == {key: ["crm_discount_applied"]}


def test_a_calls_only_check_stays_unverified_when_the_run_cannot_see_the_calls(
    monkeypatch,
):
    from simulate.services.hosted_harness_ingestion import unverified_checks

    key = _RUN4_RECEIPT["scenario_key"]
    proof = {**_RUN4_PROOF, "evidence": {"crm_deal_lookup": ["tool_calls"]}}
    # The pair's readiness says the agent does not give the harness its tool calls.
    job = _proofs_on_the_run_s_versions(monkeypatch, {key: proof}, calls_seen=False)

    assert unverified_checks(job, key) == _RUN4_PROOF["excused"]


_CALLS_KEY = "refund_for_a_delivered_order"
# `order_lookup` reads the agent's calls alone; `refund_recorded` reads the world, so no run's calls verify it.
_CALLS_PROOF = {
    "format": 2,
    "proved": False,
    "excused": ["order_lookup", "refund_recorded"],
    "evidence": {"order_lookup": ["tool_calls"], "refund_recorded": ["world_state"]},
}


def _a_run_whose_readiness_does_not_see_tool_calls(monkeypatch):
    """A run's job on a pair whose `tool_routing` readiness reads Blocked or Unavailable, with `_CALLS_PROOF`."""
    from types import SimpleNamespace

    from simulate.models import HarnessEnvironmentVersion, HarnessSuiteVersion
    from simulate.services import harness_scenario_lifecycle
    from simulate.services import hosted_harness_ingestion as ingestion

    monkeypatch.setattr(
        ingestion,
        "case_proofs_for_versions",
        lambda *a, **k: {_CALLS_KEY: _CALLS_PROOF},
    )
    version = SimpleNamespace(id="v", job=None)
    monkeypatch.setattr(
        HarnessEnvironmentVersion.no_workspace_objects,
        "select_related",
        lambda *a: SimpleNamespace(
            filter=lambda **k: SimpleNamespace(first=lambda: version)
        ),
    )
    monkeypatch.setattr(
        HarnessSuiteVersion.no_workspace_objects,
        "filter",
        lambda **k: SimpleNamespace(first=lambda: version),
    )
    monkeypatch.setattr(
        harness_scenario_lifecycle, "uncaptured", lambda *a, **k: {"tool_calls"}
    )
    return SimpleNamespace(
        id="job-1",
        suite_version_id="s",
        environment_version_id="e",
        agent_version_id="a",
        run_test_id=None,
    )


def _ingested_trial(monkeypatch, job, *, tool_calls, looked_up, trial_index=0):
    """One trial of `_CALLS_KEY` as the run's ingestion stores it from its receipt and the tool calls it captured."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from simulate.services import alk_simulate_ingestion
    from simulate.services import hosted_harness_ingestion as ingestion

    monkeypatch.setattr(
        ingestion,
        "_resolve_scenario_modality",
        lambda *_: CallExecution.SimulationCallType.TEXT,
    )
    artifacts = MagicMock()
    artifacts.order_by.return_value.last.return_value = None
    monkeypatch.setattr(
        ingestion.HostedHarnessArtifact.no_workspace_objects,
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
    monkeypatch.setattr(ingestion.transaction, "on_commit", lambda *_, **__: None)
    monkeypatch.setattr(
        ingestion,
        "_select_and_read_hosted_tool_trace",
        lambda *a, **k: (None, tool_calls),
    )
    call = SimpleNamespace(
        call_metadata={},
        conversation_metrics_data={},
        provider_call_data={},
        eval_outputs=None,
        ended_reason=None,
        completed_at=None,
        agent_version=None,
        test_execution=SimpleNamespace(
            run_test_id=None, agent_version=None, agent_definition=None
        ),
        id=f"call-{trial_index}",
        save=MagicMock(),
    )
    trial = SimpleNamespace(
        call_execution=call,
        job=job,
        execution_key=f"trial-{trial_index}",
        trial_index=trial_index,
        source_scenario=SimpleNamespace(
            scenario_key=_CALLS_KEY, name="Refund", number=1
        ),
    )
    verdict = "pass" if looked_up else "fail"
    ingestion._apply_receipt_to_call(
        trial,
        {
            "digest": f"digest-{trial_index}",
            "scenario_key": trial.execution_key,
            "status": "passed" if looked_up else "failed",
            "call": {
                "started_at": "2026-09-30T10:00:00Z",
                "ended_at": "2026-09-30T10:01:00Z",
                "duration_ms": 60000,
            },
            "sub_goals": [
                {"name": "order_lookup", "held": looked_up, "verdict": verdict},
                {"name": "refund_recorded", "held": True, "verdict": "pass"},
            ],
            "failure": None,
        },
    )
    return trial


@pytest.mark.parametrize(
    "tool_calls, looked_up, unverified, outcome",
    [
        # The run captured the agent's calls: the check that reads only them is the agent's, pass or fail.
        ([{"name": "get_order"}], False, ["refund_recorded"], "failed"),
        ([{"name": "get_order"}], True, ["refund_recorded"], "no_score"),
        # It captured none, and readiness says it sees none: the check stays unverified.
        ([], False, ["order_lookup", "refund_recorded"], "no_score"),
    ],
)
def test_a_call_that_captured_tool_calls_grades_its_calls_only_checks_whatever_readiness_reads(
    monkeypatch, tool_calls, looked_up, unverified, outcome
):
    from simulate.services.hosted_harness_ingestion import UNVERIFIED_KEY

    job = _a_run_whose_readiness_does_not_see_tool_calls(monkeypatch)
    call = _ingested_trial(
        monkeypatch, job, tool_calls=tool_calls, looked_up=looked_up
    ).call_execution

    assert call.call_metadata[UNVERIFIED_KEY] == unverified
    assert call.call_metadata["harness_outcome_status"] == outcome


def test_the_run_page_and_epoch_agree_on_trials_that_did_and_did_not_capture_tool_calls(
    monkeypatch,
):
    from types import SimpleNamespace

    from simulate.selectors import agent_fix
    from simulate.services.hosted_harness_ingestion import UNVERIFIED_KEY

    job = _a_run_whose_readiness_does_not_see_tool_calls(monkeypatch)
    trials = [
        _ingested_trial(
            monkeypatch, job, tool_calls=[{"name": "get_refund"}], looked_up=False
        ),
        _ingested_trial(monkeypatch, job, tool_calls=[], looked_up=True, trial_index=1),
    ]
    calls = [trial.call_execution for trial in trials]
    stored = [
        (
            _CALLS_KEY,
            call.call_metadata.get(UNVERIFIED_KEY),
            call.provider_call_data["livekit"]["tool_calls"],
        )
        for call in calls
    ]
    monkeypatch.setattr(
        agent_fix.HostedHarnessExecution.no_workspace_objects,
        "filter",
        lambda *q, **k: SimpleNamespace(
            select_related=lambda *a: SimpleNamespace(order_by=lambda *b: trials),
            annotate=lambda **a: SimpleNamespace(values_list=lambda *b: stored),
        ),
    )
    monkeypatch.setattr(
        agent_fix.HarnessSuiteMember.no_workspace_objects,
        "filter",
        lambda **k: SimpleNamespace(values_list=lambda *a, **b: [_CALLS_KEY]),
    )

    scan = agent_fix.source_run_scan(job)
    (scenario,) = scan.scenarios

    # The run page: the first trial failed on the agent's own call, the second has no score.
    assert [call.call_metadata["harness_outcome_status"] for call in calls] == [
        "failed",
        "no_score",
    ]
    # Epoch reads each trial the same way, so it can target the check the run page shows failed.
    assert scenario.trial_outcomes == ["failed", None]
    assert scenario.failing_sub_goals == ["order_lookup"]
    # Its check runs stay excused only from the check no run's calls verify.
    assert scan.excused_by_key == {_CALLS_KEY: ("refund_recorded",)}
    assert agent_fix.suite_excused_sub_goals(job) == {_CALLS_KEY: ["refund_recorded"]}
    assert agent_fix.suite_excused_sub_goals(job, scan=scan) == {
        _CALLS_KEY: ["refund_recorded"]
    }

    # An Epoch started before excused checks were frozen on its request reads the run the same way.
    monkeypatch.setattr(agent_fix, "_transcripts", lambda ids, clip=None: {})
    for trial in trials:
        trial.call_execution_id = trial.call_execution.id
    request = SimpleNamespace(
        target_scenario_keys=[_CALLS_KEY],
        held_back_scenario_keys=[],
        variation_parents={},
        excused_sub_goals=None,
        failing_sub_goals=None,
    )
    (failure,) = agent_fix.source_failures(job, request)
    assert failure.sub_goals["order_lookup"] is False
    fix_run = SimpleNamespace(source_run=job, base_agent_version_id="a")
    assert agent_fix._fix_run_excused_sub_goals(
        fix_run, [_CALLS_KEY], request=request
    ) == {_CALLS_KEY: frozenset({"refund_recorded"})}


def test_an_unverified_check_that_held_never_passes_the_trial(monkeypatch):
    from simulate.services.hosted_harness_ingestion import graded_receipt

    held = {
        **_RUN4_RECEIPT,
        "status": "passed",
        "sub_goals": [
            {**one, "held": True, "verdict": "pass"}
            for one in _RUN4_RECEIPT["sub_goals"]
        ],
    }

    graded = graded_receipt(held, ["crm_discount_applied"])

    assert receipt_outcome_status(graded) == "no_score"
    assert [one["name"] for one in _receipt_evaluations(graded)] == ["crm_deal_lookup"]


def test_a_failed_evaluation_keeps_the_trial_failed_beside_an_unverified_check():
    from simulate.services.hosted_harness_ingestion import graded_receipt

    judged = {
        **_RUN4_RECEIPT,
        "evaluations": [{"name": "tone", "kind": "checkpoint", "passed": False}],
    }

    assert (
        receipt_outcome_status(graded_receipt(judged, ["crm_discount_applied"]))
        == "failed"
    )
    # One whose grading failed decides nothing.
    errored = {
        **judged,
        "evaluations": [{"name": "tone", "passed": False, "grading_error": "timeout"}],
    }
    assert (
        receipt_outcome_status(graded_receipt(errored, ["crm_discount_applied"]))
        == "no_score"
    )


def test_a_candidate_agent_version_without_its_own_proof_is_graded_by_the_case_s_proof(
    monkeypatch,
):
    from simulate.services.harness_versioning.versions import OTHER_AGENTS
    from simulate.services.hosted_harness_ingestion import unverified_checks

    # Fix my agent's check run: a candidate version that was never validated. The case's proof plays the reference,
    # not the agent, so its excused list still says which checks were never verified; the rest grade the candidate.
    proved = {
        **_RUN4_PROOF,
        "excused": ["crm_deal_lookup"],
        "agent_version_id": "default",
    }
    job = _proofs_on_the_run_s_versions(
        monkeypatch, {"live-manager-negotiates-discount": proved}
    )
    assert unverified_checks(job, _RUN4_RECEIPT["scenario_key"]) == ["crm_deal_lookup"]
    # The run's own version's entry wins where it has one.
    own = {**proved, OTHER_AGENTS: {"a": {"format": 2, "excused": []}}}
    job = _proofs_on_the_run_s_versions(
        monkeypatch, {"live-manager-negotiates-discount": own}
    )
    assert unverified_checks(job, _RUN4_RECEIPT["scenario_key"]) == []


def test_compare_and_fix_my_agent_read_an_unverified_check_as_undecided_never_a_pass():
    from simulate.selectors.agent_fix import judged_sub_goals
    from simulate.services.run_compare import trial_passed

    goals = [
        {"name": "greeted", "held": True, "verdict": "pass"},
        {"name": "applied", "held": None, "verdict": "unmeasured"},
    ]

    assert trial_passed(goals, "passed") is None
    # Even where the agent broke the conversation, an unverified check is not the agent's failure.
    broke = {"sub_goals": goals, "failure": {"domain": "agent"}}
    assert judged_sub_goals(broke) == {"greeted": True, "applied": None}


@pytest.mark.parametrize("domain", ["environment", "infrastructure", "simulator"])
def test_a_trial_that_ended_on_a_failure_of_ours_is_never_the_agent_s_failure(domain):
    from simulate.services.hosted_harness_ingestion import graded_receipt

    ours = {**_RUN4_RECEIPT, "failure": {"domain": domain, "code": "seed_failed"}}

    graded = graded_receipt(ours, ["crm_discount_applied"])

    assert receipt_outcome_status(graded) == "errored"


def test_a_double_commit_keeps_the_trial_failed_beside_an_unverified_check():
    from simulate.serializers.hosted_harness import HarnessCallSerializer
    from simulate.services.hosted_harness_ingestion import graded_receipt

    call = {
        "started_at": "2026-01-01T00:00:00.000Z",
        "ended_at": "2026-01-01T00:00:01.000Z",
        "duration_ms": 1000,
        "turns": 1,
        "duplicate_commits": 1,
    }
    # The platform keeps the field when it reads the receipt.
    read = HarnessCallSerializer(data=call)
    assert read.is_valid(), read.errors
    assert read.validated_data["duplicate_commits"] == 1
    twice = {
        **_RUN4_RECEIPT,
        "sub_goals": [
            {**one, "held": True, "verdict": "pass"}
            for one in _RUN4_RECEIPT["sub_goals"]
        ],
        "call": call,
    }

    assert (
        receipt_outcome_status(graded_receipt(twice, ["crm_discount_applied"]))
        == "failed"
    )


def test_a_trial_the_world_committed_twice_is_failed_in_compare_and_fix_my_agent_though_every_check_held():
    from simulate.selectors.agent_fix import REPEATED_WRITE, judged_sub_goals
    from simulate.services.run_compare import trial_passed

    held = [
        {"name": "looked_up", "held": True, "verdict": "pass"},
        {"name": "applied", "held": True, "verdict": "pass"},
    ]
    twice = {"status": "failed", "sub_goals": held, "call": {"duplicate_commits": 1}}

    assert trial_passed(held, "failed") is False
    assert judged_sub_goals(twice) == {
        "looked_up": True,
        "applied": True,
        REPEATED_WRITE: False,
    }
    # The same trial without the double commit passed.
    assert trial_passed(held, "passed") is True
    assert judged_sub_goals({"status": "passed", "sub_goals": held}) == {
        "looked_up": True,
        "applied": True,
    }


def test_a_verified_failure_fails_the_trial_beside_an_unverified_check():
    from simulate.services.run_compare import trial_passed

    goals = [
        {"name": "applied", "held": False, "verdict": "fail"},
        {"name": "looked_up", "held": None, "verdict": "unmeasured"},
    ]

    assert trial_passed(goals, "failed") is False
    # Nothing verified failed: undecided, never a pass.
    assert trial_passed(goals[1:], "no_score") is None


def test_a_passed_receipt_with_no_score_is_never_counted_passed_in_a_run_s_totals():
    from simulate.services.run_outcome import outcome_fields

    # As the receipt query tallies them: a passed receipt whose call has no score is already under no_score.
    receipts = {
        "by_status": {"passed": 1, "failed": 1, "no_score": 2},
        "no_score_by_status": {"no_score": 2},
    }

    fields = outcome_fields(status="completed", receipts=receipts, calls=None)

    assert (
        fields["outcome_passed"],
        fields["outcome_failed"],
        fields["outcome_no_score"],
    ) == (1, 1, 2)


def test_a_trial_that_ended_on_our_side_never_blames_the_agent_in_verify_or_fix_my_agent():
    from simulate.selectors.agent_fix import _record, judged_sub_goals
    from simulate.services.run_compare import trial_passed

    # Our simulated caller went off script; the checks ran on a conversation that was never the scenario's.
    off_script = {
        "status": "errored",
        "failure": {"domain": "simulator", "code": "caller_off_script"},
        "sub_goals": [
            {"name": "looked_up", "held": False, "verdict": "fail"},
            {"name": "applied", "held": False, "verdict": "fail"},
        ],
    }

    assert (
        trial_passed(off_script["sub_goals"], "errored", off_script["failure"]) is None
    )
    assert judged_sub_goals(off_script) == {}
    # TH-12811: still inconclusive, never counted, but Fix my agent shows what failed in it.
    record = _record("case", 1, off_script, "")
    assert record.status == "error"
    assert record.sub_goals == {"looked_up": False, "applied": False}
    assert "off script" in record.error
    # The agent broke the conversation itself: that is its failure.
    agent = {**off_script, "failure": {"domain": "agent", "code": "agent_hung_up"}}
    assert trial_passed(agent["sub_goals"], "errored", agent["failure"]) is False


def test_fix_my_agent_shows_only_the_failed_task_checks_of_an_off_script_trial():
    from simulate.selectors.agent_fix import _record

    off_script = {
        "status": "errored",
        "failure": {"domain": "simulator", "code": "caller_off_script"},
        "sub_goals": [
            {"name": "right_order", "held": False, "verdict": "fail"},
            {"name": "confirmed", "held": True, "verdict": "pass"},
            {"name": "worker_saved", "held": False, "subject": "worker:w1"},
        ],
    }
    record = _record("case", 1, off_script, "")
    assert (record.status, record.sub_goals) == ("error", {"right_order": False})

    # Any other fault of ours still shows nothing: its checks ran on a trial that never happened.
    ours = {**off_script, "failure": {"domain": "simulator", "code": "judge_undecided"}}
    assert _record("case", 1, ours, "").sub_goals == {}


def test_compare_counts_an_agent_that_stalled_as_a_failed_trial_and_our_failure_as_undecided():
    from simulate.services.run_compare import ScenarioTrials

    goals = [{"name": "replied", "held": False, "verdict": "fail"}]

    stalled = ScenarioTrials("case")
    stalled.add(
        goals,
        "errored",
        "error",
        None,
        {"domain": "agent", "code": "target_agent_stalled"},
    )
    assert (stalled.side()["passed"], stalled.side()["trials"]) == (0, 1)

    ours = ScenarioTrials("case")
    ours.add(
        goals,
        "errored",
        "error",
        None,
        {"domain": "simulator", "code": "caller_off_script"},
    )
    assert (ours.side()["trials"], ours.side()["undecided"]) == (0, 1)


def test_a_trial_the_agent_itself_errored_reads_failed_in_the_row_the_scan_and_the_pass_rate():
    from simulate.models import CallExecution
    from simulate.services.run_reliability_v3 import trial_pass_from
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_scan import _outcome

    def call(domain):
        return CallExecution(
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={
                "harness_outcome_status": "errored",
                "hosted_harness_receipt": {
                    "status": "errored",
                    "failure": {"domain": domain},
                },
            },
        )

    assert call_outcome(call("agent"), {}) == "failed"
    assert call_outcome(call("simulator"), {}) == "error"
    assert (
        _outcome("completed", "errored", None, None, None, agent_failed=True)
        == "failed"
    )
    assert _outcome("completed", "errored", None, None, None) == "error"
    # One pass and three stalls: 25%, never 100%.
    assert trial_pass_from({"passed": 1, "failed": 3}, 0)["trials_evaluated"] == 4


def test_an_unproved_scenario_masks_unverified_worker_sub_goals_as_unmeasured():
    from simulate.services.hosted_harness_ingestion import (
        UNVERIFIED_REASON,
        graded_receipt,
    )

    receipt = {
        "scenario_key": "live-manager-negotiates-discount",
        "status": "passed",
        "sub_goals": [
            {
                "name": "crm_deal_lookup",
                "held": True,
                "reason": "looked up",
                "judged": False,
                "verdict": "pass",
            },
            {
                "name": "crm_discount_applied",
                "held": True,
                "reason": "applied",
                "judged": False,
                "verdict": "pass",
            },
            {
                "name": "worker_refund_checked",
                "held": True,
                "reason": "checked",
                "judged": False,
                "verdict": "pass",
                "subject": "worker:refunds",
            },
        ],
        "evaluations": [],
    }
    unverified = [
        "crm_deal_lookup",
        "crm_discount_applied",
        "worker_refund_checked",
    ]

    graded = graded_receipt(receipt, unverified)

    assert len(graded["sub_goals"]) == 3
    assert all(goal["verdict"] == "unmeasured" for goal in graded["sub_goals"])
    assert all(goal["held"] is None for goal in graded["sub_goals"])
    assert all(goal["reason"] == UNVERIFIED_REASON for goal in graded["sub_goals"])
    assert _receipt_evaluations(graded) == []
    assert _receipt_evaluation_coverage(graded) == {
        "expected": 3,
        "executed": 0,
        "failed": 0,
        "unmeasured": 3,
        "complete": True,
    }
    assert receipt_outcome_status(graded) == "no_score"


def test_a_proved_scenario_keeps_a_passing_worker_sub_goal_as_pass():
    from simulate.services.hosted_harness_ingestion import graded_receipt

    receipt = {
        "scenario_key": "live-manager-negotiates-discount",
        "status": "passed",
        "sub_goals": [
            {
                "name": "crm_deal_lookup",
                "held": True,
                "reason": "looked up",
                "judged": False,
                "verdict": "pass",
            },
            {
                "name": "crm_discount_applied",
                "held": True,
                "reason": "applied",
                "judged": False,
                "verdict": "pass",
            },
            {
                "name": "worker_refund_checked",
                "held": True,
                "reason": "checked",
                "judged": False,
                "verdict": "pass",
                "subject": "worker:refunds",
            },
        ],
        "evaluations": [],
    }

    graded = graded_receipt(receipt, [])

    worker_goal = graded["sub_goals"][2]
    assert (worker_goal["verdict"], worker_goal["held"]) == ("pass", True)
    evals = _receipt_evaluations(graded)
    assert [(one["name"], one["passed"], one.get("subject")) for one in evals] == [
        ("crm_deal_lookup", True, None),
        ("crm_discount_applied", True, None),
        ("worker_refund_checked", True, "worker:refunds"),
    ]
    assert _receipt_evaluation_coverage(graded) == {
        "expected": 3,
        "executed": 3,
        "failed": 0,
        "unmeasured": 0,
        "complete": True,
    }


def test_an_unverified_worker_pass_keeps_a_verified_task_pass_passed():
    from simulate.services.hosted_harness_ingestion import (
        UNVERIFIED_REASON,
        graded_receipt,
    )

    receipt = {
        "scenario_key": "live-manager-negotiates-discount",
        "status": "passed",
        "sub_goals": [
            {
                "name": "crm_deal_lookup",
                "held": True,
                "reason": "looked up",
                "judged": False,
                "verdict": "pass",
            },
            {
                "name": "worker_refund_checked",
                "held": True,
                "reason": "checked",
                "judged": False,
                "verdict": "pass",
                "subject": "worker:refunds",
            },
        ],
        "evaluations": [],
    }

    graded = graded_receipt(receipt, ["worker_refund_checked"])

    assert graded["status"] == "passed"
    assert receipt_outcome_status(graded) == "passed"
    assert graded["sub_goals"][0]["verdict"] == "pass"
    worker_goal = graded["sub_goals"][1]
    assert (worker_goal["verdict"], worker_goal["held"], worker_goal["reason"]) == (
        "unmeasured",
        None,
        UNVERIFIED_REASON,
    )


def test_an_unverified_worker_fail_keeps_a_verified_task_pass_passed():
    from simulate.services.hosted_harness_ingestion import (
        UNVERIFIED_REASON,
        graded_receipt,
    )

    receipt = {
        "scenario_key": "live-manager-negotiates-discount",
        "status": "passed",
        "sub_goals": [
            {
                "name": "crm_deal_lookup",
                "held": True,
                "reason": "looked up",
                "judged": False,
                "verdict": "pass",
            },
            {
                "name": "worker_refund_checked",
                "held": False,
                "reason": "missed",
                "judged": False,
                "verdict": "fail",
                "subject": "worker:refunds",
            },
        ],
        "evaluations": [],
    }

    graded = graded_receipt(receipt, ["worker_refund_checked"])

    assert graded["status"] == "passed"
    assert receipt_outcome_status(graded) == "passed"
    assert graded["sub_goals"][0]["verdict"] == "pass"
    worker_goal = graded["sub_goals"][1]
    assert (worker_goal["verdict"], worker_goal["held"], worker_goal["reason"]) == (
        "unmeasured",
        None,
        UNVERIFIED_REASON,
    )
