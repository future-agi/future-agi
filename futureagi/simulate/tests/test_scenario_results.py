"""A scenario's result over all of its trials reads the same on every surface."""

from __future__ import annotations

import csv
import io
import json
import uuid
from typing import Any
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import override_settings

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HostedHarnessJob,
    TestExecution,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_reliability_v3 import (
    HOSTED_INFRA_ERROR_OUTCOME,
    majority_passed,
    scenario_result,
    scenario_scores,
    scenario_trials,
    trial_cause,
)
from simulate.tests.test_harness_compare_runs import (
    BASE,
    CALLS,
    _grade,
    _key_calls,
    build_environment,
)

KEYS = [f"t-cmp-{number:04d}" for number in range(4)]
# Per run, per scenario: each trial's outcome. Run B leaves the last scenario out.
GRADES = (
    {KEYS[0]: "ppp", KEYS[1]: "ppe", KEYS[2]: "fff", KEYS[3]: "eee"},
    {KEYS[0]: "ppp", KEYS[1]: "ppp", KEYS[2]: "fpf"},
)
OUTCOMES = {"p": "passed", "f": "failed", "e": "error"}
RELIABILITY = "/simulate/v3/test-executions/{}/reliability/"


@pytest.fixture(autouse=True)
def _empty_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def graded(workspace):
    environment = build_environment(
        workspace, runs=2, scenarios=4, trials=3, edited=(), skipped=((1, 3),)
    )
    runs = list(
        TestExecution.objects.filter(run_test_id=environment.run_test_id).order_by(
            "created_at"
        )
    )
    for run, grades in zip(runs, GRADES, strict=True):
        for key, letters in grades.items():
            calls = _key_calls(run, key)
            for call, letter in zip(calls, letters, strict=True):
                _grade([call], OUTCOMES[letter])
    # The first failed trial of run A's failed scenario names its cause.
    first = _key_calls(runs[0], KEYS[2])[0]
    first.call_metadata["hosted_harness_receipt"]["failure"] = {
        "domain": "agent",
        "code": "tool_error",
    }
    first.save(update_fields=["call_metadata"])
    cache.clear()
    return environment, runs


def _get(client, url: str, **params: Any) -> dict[str, Any]:
    encoded = {
        key: json.dumps(value) if key == "filters" else value
        for key, value in params.items()
    }
    response = client.get(url, encoded)
    assert response.status_code == 200, response.content[:1000]
    return response.json()


def _scenarios(client, run, **params: Any) -> dict[str, Any]:
    return _get(client, CALLS.format(run.id), rows="scenarios", **params)


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        (["passed", "passed", "passed"], "passed"),
        (["passed", "failed", "passed"], "flaky"),
        (["failed", "failed"], "failed"),
        (["failed", "error"], "failed"),
        (["error", "no_score"], "failed"),
        ([HOSTED_INFRA_ERROR_OUTCOME, "no_score"], "not_scored"),
        ([], "not_scored"),
        # An errored, unscored or not comparable trial next to passes is not a pass.
        (["passed", "passed", "error"], "flaky"),
        (["passed", "no_score"], "flaky"),
        (["passed", "not_comparable"], "flaky"),
        (["passed", None], "flaky"),
        # One trial, as every run before trials: never flaky.
        (["passed"], "passed"),
        (["failed"], "failed"),
        (["error"], "failed"),
        ([HOSTED_INFRA_ERROR_OUTCOME], "not_scored"),
        (["inconclusive"], "not_scored"),
        (["cancelled"], "not_scored"),
        (["no_score"], "not_scored"),
        # A trial still queued or in progress leaves the scenario running.
        (["passed", "in_progress"], "running"),
        (["failed", "queued"], "running"),
        (["queued"], "running"),
    ],
)
def test_scenario_result(outcomes, expected):
    assert scenario_result(outcomes) == expected


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        # Most of three: two passes decide it, one lucky pass never does.
        (["passed", "failed", "passed"], True),
        (["failed", "passed", "failed"], False),
        (["passed", "passed", None], True),
        (["failed", "failed", "passed"], False),
        # An undecided trial that could still tip it leaves the scenario undecided.
        (["passed", "failed", None], None),
        (["passed", None, None], None),
        (["failed", "error", "no_score"], None),
        # An even count needs a strict majority.
        (["passed", "failed"], False),
        (["passed", "passed", "failed", "failed"], False),
        (["passed", "passed", "passed", "failed"], True),
        # One trial reads as it always has.
        (["passed"], True),
        (["failed"], False),
        ([None], None),
        ([], None),
    ],
)
def test_majority_passed(outcomes, expected):
    assert majority_passed(outcomes) is expected


def test_a_call_without_a_trial_index_is_trial_one_in_start_order():
    trials = scenario_trials(
        [("b", None, "passed"), ("c", 2, "failed"), ("a", "1", "failed")]
    )
    assert [(t["trial_index"], t["call_execution_id"]) for t in trials] == [
        (1, "b"),
        (1, "a"),
        (2, "c"),
    ]


@pytest.mark.django_db
def test_the_run_header_counts_scenarios_by_result_with_their_trials(
    auth_client, graded
):
    _, (run_a, _) = graded
    body = _get(auth_client, RELIABILITY.format(run_a.id))

    assert (
        body["scenarios"],
        body["consistent_pass"],
        body["flaky"],
        body["scenarios_failed"],
        body["not_scored"],
    ) == (4, 1, 1, 1, 1)
    assert body["scenario_pass_rate"] == pytest.approx(33.33)
    rows = {row["scenario_key"]: row for row in body["rows"]}
    assert {key: rows[key]["verdict"] for key in KEYS} == {
        KEYS[0]: "passed",
        KEYS[1]: "flaky",
        KEYS[2]: "failed",
        KEYS[3]: "not_scored",
    }
    flaky = rows[KEYS[1]]["trials"]
    assert [one["trial_index"] for one in flaky] == [1, 2, 3]
    assert [one["outcome"] for one in flaky] == ["passed", "passed", "error"]
    assert [one["call_execution_id"] for one in flaky] == [
        str(call.id) for call in _key_calls(run_a, KEYS[1])
    ]
    assert "call_ids" not in rows[KEYS[1]]


@pytest.mark.django_db
def test_scenario_rows_hold_every_trial_and_a_result_over_the_whole_run(
    auth_client, graded
):
    _, (run_a, _) = graded
    body = _scenarios(auth_client, run_a)

    assert (body["rows"], body["count"], len(body["scenarios"])) == ("scenarios", 4, 4)
    assert body["result_counts"] == {
        "passed": 1,
        "flaky": 1,
        "failed": 1,
        "running": 0,
        "not_scored": 1,
    }
    assert len(body["results"]) == 12
    first = body["scenarios"][0]
    assert [row["id"] for row in body["results"][:3]] == [
        trial["call_execution_id"] for trial in first["trials"]
    ]
    # A scenario's cause is its first failed trial's, as Compare reads it.
    causes = {one["scenario_key"]: one["cause"] for one in body["scenarios"]}
    assert causes[KEYS[2]] == "Tool error"
    assert causes[KEYS[0]] is None

    # A filter picks the scenarios any trial matches; each still shows all its trials.
    errored = _scenarios(auth_client, run_a, filters={"status": ["error"]})
    shown = {one["scenario_key"]: one for one in errored["scenarios"]}
    assert set(shown) == {KEYS[1], KEYS[3]}
    assert shown[KEYS[1]]["result"] == "flaky"
    assert (shown[KEYS[1]]["trials_passed"], shown[KEYS[1]]["trials_total"]) == (2, 3)
    assert len(errored["results"]) == 6


@pytest.mark.django_db
def test_the_result_filter_applies_after_the_rollup_and_leaves_its_counts(
    auth_client, graded
):
    _, (run_a, _) = graded
    body = _scenarios(auth_client, run_a, filters={"result": ["flaky"]})
    assert [one["scenario_key"] for one in body["scenarios"]] == [KEYS[1]]
    assert body["count"] == 1
    assert body["result_counts"] == {
        "passed": 1,
        "flaky": 1,
        "failed": 1,
        "running": 0,
        "not_scored": 1,
    }

    both = _scenarios(
        auth_client, run_a, filters={"result": ["flaky"], "status": ["error"]}
    )
    assert both["count"] == 1
    assert both["result_counts"] == {
        "passed": 0,
        "flaky": 1,
        "failed": 0,
        "running": 0,
        "not_scored": 1,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("ordering", "expected"),
    [
        ("result", [KEYS[2], KEYS[1], KEYS[3], KEYS[0]]),
        ("-result", [KEYS[0], KEYS[3], KEYS[1], KEYS[2]]),
        ("trials_passed", [KEYS[2], KEYS[3], KEYS[1], KEYS[0]]),
        ("-trials_passed", [KEYS[0], KEYS[1], KEYS[2], KEYS[3]]),
        ("scenario", KEYS),
    ],
)
def test_scenario_rows_sort(auth_client, graded, ordering, expected):
    _, (run_a, _) = graded
    body = _scenarios(auth_client, run_a, ordering=ordering)
    assert [one["scenario_key"] for one in body["scenarios"]] == expected


@pytest.mark.django_db
def test_scenario_pages_hold_whole_scenarios(auth_client, graded):
    _, (run_a, _) = graded
    first = _scenarios(auth_client, run_a, ordering="scenario", page_size=3)
    second = _scenarios(auth_client, run_a, ordering="scenario", page_size=3, page=2)

    assert (first["count"], first["total_pages"]) == (4, 2)
    assert [one["scenario_key"] for one in second["scenarios"]] == [KEYS[3]]
    assert len(first["results"]) == 9
    assert len(second["results"]) == 3
    capped = _scenarios(auth_client, run_a, page_size=500)
    assert capped["page_size"] == 50


@pytest.mark.django_db
def test_scenario_groups_count_results(auth_client, graded):
    _, (run_a, _) = graded
    body = _scenarios(auth_client, run_a, group_by="status")
    groups = {group["key"]: group for group in body["groups"]}
    # A scenario counts under every status one of its trials had.
    assert groups["error"]["result_counts"] == {
        "passed": 0,
        "flaky": 1,
        "failed": 0,
        "running": 0,
        "not_scored": 1,
    }
    assert sorted(groups["error"]["scenario_keys"]) == [KEYS[1], KEYS[3]]
    assert groups["passed"]["result_counts"]["flaky"] == 1

    actors = _scenarios(auth_client, run_a, group_by="actor")
    [group] = actors["groups"]
    assert group["key"] == "none"
    assert group["result_counts"] == {
        "passed": 1,
        "flaky": 1,
        "failed": 1,
        "running": 0,
        "not_scored": 1,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "params",
    [
        {"filters": json.dumps({"result": ["flaky"]})},
        {"ordering": "result"},
        {"group_by": "actor"},
        {"rows": "scenarios", "filters": json.dumps({"result": ["unknown"]})},
    ],
)
def test_scenario_only_params_need_scenario_rows(auth_client, graded, params):
    _, (run_a, _) = graded
    response = auth_client.get(CALLS.format(run_a.id), params)
    assert response.status_code == 400, response.content[:500]


def _listed(client, run, page: int) -> dict[str, Any]:
    body = _get(
        client, f"/simulate/run-tests/{run.run_test_id}/executions/", limit=1, page=page
    )
    [row] = body["results"]
    return row


@pytest.mark.django_db
def test_the_runs_list_compares_with_the_previous_run_across_pages(auth_client, graded):
    _, (run_a, run_b) = graded
    newest, oldest = _listed(auth_client, run_b, 1), _listed(auth_client, run_b, 2)

    assert newest["id"] == str(run_b.id)
    assert (
        newest["scenarios_passed"],
        newest["scenarios_flaky"],
        newest["scenarios_failed"],
        newest["scenarios_not_scored"],
    ) == (2, 1, 0, 0)
    assert newest["scenario_pass_rate"] == pytest.approx(66.67)
    assert newest["previous_run_id"] == str(run_a.id)
    assert newest["delta_scenario_pass_rate"] == pytest.approx(33.34)
    assert newest["delta_trial_pass_rate"] == pytest.approx(77.78 - 62.5)
    assert newest["delta_flaky"] == 0
    assert oldest["previous_run_id"] is None
    assert oldest["delta_scenario_pass_rate"] is None


@pytest.mark.django_db
def test_every_surface_counts_the_same_scenarios(auth_client, graded):
    environment, (run_a, _) = graded
    from simulate.services.harness_environment import run_summaries

    header = _get(auth_client, RELIABILITY.format(run_a.id))
    rows = _scenarios(auth_client, run_a)["result_counts"]
    listed = _listed(auth_client, run_a, 2)
    summary = run_summaries([TestExecution.objects.get(id=run_a.id)])[run_a.id]

    counted = (rows["passed"], rows["flaky"], rows["failed"], rows["not_scored"])
    assert counted == (
        header["consistent_pass"],
        header["flaky"],
        header["scenarios_failed"],
        header["not_scored"],
    )
    for one in (listed, summary):
        assert counted == (
            one["scenarios_passed"],
            one["scenarios_flaky"],
            one["scenarios_failed"],
            one["scenarios_not_scored"],
        )
    assert header["scenario_pass_rate"] == listed["scenario_pass_rate"]


@pytest.mark.django_db
def test_compare_shows_each_run_s_scenario_result_and_its_cause(auth_client, graded):
    environment, (run_a, run_b) = graded
    body = _get(
        auth_client,
        f"{BASE}/{environment.id}/compare-runs/",
        runs=f"{run_a.id},{run_b.id}",
        page_size=50,
    )
    results = {row["scenario_key"]: row["results"] for row in body["rows"]}
    assert results[KEYS[2]][str(run_a.id)] == {
        "result": "failed",
        "trials_passed": 0,
        "trials_scored": 3,
        "trials_run": 3,
        "cause": "Tool error",
    }
    assert results[KEYS[2]][str(run_b.id)]["result"] == "flaky"
    assert results[KEYS[0]][str(run_b.id)]["cause"] is None
    assert results[KEYS[3]][str(run_b.id)] == {
        "result": "not_run",
        "trials_passed": 0,
        "trials_scored": 0,
        "trials_run": 0,
        "cause": None,
    }
    # Each run's chip counts its whole run's scenarios, as the runs list does.
    counts = {
        run["execution"]["id"]: (
            run["scenario_pass_rate"],
            run["scenario_result_counts"],
        )
        for run in body["runs"]
    }
    assert counts[str(run_a.id)] == (
        pytest.approx(33.33),
        {
            "passed": 1,
            "flaky": 1,
            "failed": 1,
            "running": 0,
            "not_scored": 1,
            "scored": 3,
        },
    )
    assert counts[str(run_b.id)] == (
        pytest.approx(66.67),
        {
            "passed": 2,
            "flaky": 1,
            "failed": 0,
            "running": 0,
            "not_scored": 0,
            "scored": 3,
        },
    )


@pytest.mark.django_db
def test_compare_rows_are_scenarios_and_filter_by_any_run_s_result(auth_client, graded):
    environment, (run_a, run_b) = graded
    url = f"{BASE}/{environment.id}/compare-runs/"
    runs = f"{run_a.id},{run_b.id}"
    body = _get(auth_client, url, runs=runs, page_size=50)

    assert body["count"] == 4
    assert {row["row_id"] for row in body["rows"]} == set(KEYS)
    row = next(row for row in body["rows"] if row["scenario_key"] == KEYS[1])
    assert [trial["trial_index"] for trial in row["trials"]] == [1, 2, 3]
    assert [
        call["id"] for trial in row["trials"] for call in trial["calls"][str(run_a.id)]
    ] == [str(call.id) for call in _key_calls(run_a, KEYS[1])]
    # A scenario counts under each result one of its runs has.
    counts = {
        "all": 4,
        "passed": 2,
        "flaky": 2,
        "failed": 1,
        "running": 0,
        "not_scored": 1,
    }
    assert body["scenario_status_counts"] == counts

    flaky = _get(
        auth_client,
        url,
        runs=runs,
        page_size=50,
        filters={"scenario_result": ["flaky"]},
    )
    assert {row["scenario_key"] for row in flaky["rows"]} == {KEYS[1], KEYS[2]}
    assert flaky["count"] == 2
    assert flaky["scenario_status_counts"] == counts

    refused = auth_client.get(
        url, {"runs": runs, "filters": json.dumps({"scenario_result": ["bogus"]})}
    )
    assert refused.status_code == 400


@pytest.mark.django_db
def test_a_scenario_with_an_unfinished_trial_is_running(auth_client, graded):
    _, (run_a, _) = graded
    call = _key_calls(run_a, KEYS[0])[1]
    call.status = "ongoing"
    call.save(update_fields=["status"])
    TestExecution.objects.filter(id=run_a.id).update(
        status=TestExecution.ExecutionStatus.RUNNING
    )
    cache.clear()

    rows = _scenarios(auth_client, run_a)
    shown = {one["scenario_key"]: one["result"] for one in rows["scenarios"]}
    assert shown[KEYS[0]] == "running"
    assert (rows["result_counts"]["running"], rows["result_counts"]["passed"]) == (
        1,
        0,
    )
    header = _get(auth_client, RELIABILITY.format(run_a.id))
    assert (header["scenarios_running"], header["consistent_pass"]) == (1, 0)
    # A running scenario is not scored yet, so the pass rate leaves it out.
    assert header["scenario_pass_rate"] == 0


@pytest.mark.django_db
def test_the_run_plan_counts_calls_against_the_cap(auth_client, graded):
    environment, _ = graded
    plan = {
        "versions": {
            "agent": None,
            "environment": None,
            "suite": None,
            "split": None,
            "locked_version": None,
        },
        "warnings": [],
        "bundle_cached": None,
        "blocked_tools": [],
        "runnable": True,
        "blocked_code": None,
        "held_back": 0,
    }
    with (
        mock.patch(
            "simulate.services.harness_versioning.run_warnings.preview_run",
            return_value=plan,
        ),
        override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=1000),
    ):
        body = _get(
            auth_client,
            f"{BASE}/{environment.id}/run-plan/",
            scenario_keys=",".join(KEYS[:2]),
            trials=3,
        )
    assert (body["trials"], body["calls"], body["max_executions"]) == (3, 6, 1000)


def _rerun(client, environment, **body: Any):
    captured: dict[str, Any] = {}

    def create(*args, **kwargs):
        captured.update(kwargs)
        raise HostedHarnessError("captured", "captured", status_code=409)

    with (
        mock.patch(
            "simulate.services.hosted_harness.create_selected_harness_run",
            side_effect=create,
        ),
        mock.patch("simulate.services.harness_usage.require_harness_call_usage"),
    ):
        response = client.post(
            f"{BASE}/{environment.id}/run/",
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="rerun-1",
        )
    return response, captured


@pytest.mark.django_db
def test_a_rerun_of_the_flaky_scenarios_keeps_the_source_run_s_pins(
    auth_client, graded
):
    environment, (run_a, _) = graded
    source = HostedHarnessJob.no_workspace_objects.get(test_execution=run_a)

    response, captured = _rerun(
        auth_client, environment, source_run_id=str(run_a.id), only="flaky"
    )
    assert response.status_code == 409, response.content[:500]
    assert captured["scenario_keys"] == [KEYS[1]]
    assert captured["rerun_of"] == source
    assert captured["trials"] == 3

    # Explicit picks still win.
    _, explicit = _rerun(
        auth_client,
        environment,
        source_run_id=str(source.run_id),
        only="failed",
        scenario_ids=[KEYS[0]],
        trials=2,
    )
    assert (explicit["scenario_keys"], explicit["trials"]) == ([KEYS[0]], 2)
    assert explicit["rerun_of"] == source


@pytest.mark.django_db
def test_a_rerun_needs_a_source_run_with_such_scenarios(auth_client, graded):
    environment, (run_a, run_b) = graded
    response, captured = _rerun(auth_client, environment, only="flaky")
    assert response.status_code == 400
    response, captured = _rerun(
        auth_client, environment, source_run_id=str(run_b.id), only="failed"
    )
    assert response.status_code == 400
    assert b"rerun_selection_empty" in response.content
    assert not captured
    other = build_environment(
        environment.workspace, runs=1, scenarios=1, trials=1, prefix="t-other"
    )
    response, _ = _rerun(
        auth_client,
        environment,
        source_run_id=str(TestExecution.objects.get(run_test_id=other.run_test_id).id),
        only="flaky",
    )
    assert response.status_code == 404
    assert b"source_run_not_found" in response.content


# What the run page, runs list, compare and export read of a scenario's trials.
EXPORT = "/simulate/v3/test-executions/{}/export/"
SCENARIO_FIELDS = ("scenario_result", "trials_passed", "trials_scored", "trials_total")


def _eval(eval_id: str = "e1", **fields: Any) -> dict[str, Any]:
    return {
        "id": eval_id,
        "name": eval_id.upper(),
        "type": "",
        "value": None,
        "score": None,
        "passed": None,
        "status": "succeeded",
        "required": False,
        **fields,
    }


def _rows(*evaluations: list[dict[str, Any]], csats=(), statuses=()) -> list:
    return [
        {
            "evaluations": one,
            "csat": csats[index] if index < len(csats) else None,
            "csat_status": statuses[index] if index < len(statuses) else "succeeded",
        }
        for index, one in enumerate(evaluations)
    ]


def _only(rows: list[dict[str, Any]]) -> dict[str, Any]:
    [evaluation] = scenario_scores(rows)["evaluations"]
    return evaluation


def test_a_pass_fail_eval_counts_the_trials_that_passed_and_failed():
    evaluation = _only(
        _rows(
            [_eval(passed=True, score=1.0, value="Passed", required=True)],
            [_eval(passed=False, score=0.0, value="Failed")],
            [_eval(passed=True, score=1.0, value="Passed")],
        )
    )
    assert evaluation == {
        "id": "e1",
        "name": "E1",
        "type": "",
        "required": True,
        "passed": 2,
        "failed": 1,
        "scored": 3,
        "total": 3,
        "score_mean": pytest.approx(0.6667),
        "status": "succeeded",
        "reason": "",
        "subject_kind": "task",
        "values": {},
    }


def test_scenario_eval_picks_first_failing_reason_then_scored_then_unscored():
    failed_wins = _only(
        _rows(
            [_eval(passed=True, score=1.0, reason="Passed in trial 1.")],
            [_eval(passed=False, score=0.0, reason="Missed due date in trial 2.")],
            [_eval(passed=False, score=0.0, reason="Missed due date in trial 3.")],
        )
    )
    assert failed_wins["reason"] == "Missed due date in trial 2."

    passed_fallback = _only(
        _rows(
            [_eval(passed=True, score=1.0, reason="")],
            [_eval(passed=True, score=1.0, reason="Confirmed date in trial 2.")],
        )
    )
    assert passed_fallback["reason"] == "Confirmed date in trial 2."

    unscored_fallback = _only(
        _rows(
            [_eval(status="skipped", reason="No transcript available.")],
            [_eval(status="skipped", reason="")],
        )
    )
    assert unscored_fallback["reason"] == "No transcript available."

    truncated = _only(_rows([_eval(passed=False, score=0.0, reason="z" * 650)]))
    assert len(truncated["reason"]) == 500
    assert truncated["reason"] == "z" * 500


def test_scenario_eval_preserves_worker_subject_kind_and_worker_id():
    worker_eval = _only(
        _rows(
            [
                _eval(
                    id="worker-ro",
                    name="read_only",
                    passed=False,
                    score=0.0,
                    subject_kind="worker",
                    subject="worker:order_lookup",
                    worker_id="order_lookup",
                )
            ],
            [
                _eval(
                    id="worker-ro",
                    name="read_only",
                    passed=True,
                    score=1.0,
                    subject_kind="worker",
                    subject="worker:order_lookup",
                    worker_id="order_lookup",
                )
            ],
        )
    )
    assert worker_eval["subject_kind"] == "worker"
    assert worker_eval["subject"] == "worker:order_lookup"
    assert worker_eval["worker_id"] == "order_lookup"

    task_eval = _only(_rows([_eval(id="task-ro", name="read_only", passed=True)]))
    assert task_eval["subject_kind"] == "task"
    assert "subject" not in task_eval
    assert "worker_id" not in task_eval


def test_a_numeric_eval_with_a_threshold_reads_its_verdicts_and_mean():
    evaluation = _only(
        _rows([_eval(passed=True, score=0.9)], [_eval(passed=True, score=0.7)])
    )
    assert (evaluation["passed"], evaluation["failed"], evaluation["scored"]) == (
        2,
        0,
        2,
    )
    assert evaluation["score_mean"] == pytest.approx(0.8)


def test_a_numeric_eval_without_a_threshold_has_no_verdict():
    evaluation = _only(_rows([_eval(score=0.2)], [_eval(score=0.4)]))
    assert (evaluation["passed"], evaluation["failed"], evaluation["scored"]) == (
        0,
        0,
        2,
    )
    assert evaluation["score_mean"] == pytest.approx(0.3)
    assert evaluation["values"] == {}


def test_a_choice_eval_tallies_its_choices():
    evaluation = _only(
        _rows(
            [_eval(value={"choices": ["yes"]})],
            [_eval(value={"choices": ["no"]})],
            [_eval(value={"choice": "yes"})],
        )
    )
    assert evaluation["values"] == {"yes": 2, "no": 1}
    assert (evaluation["passed"], evaluation["failed"], evaluation["scored"]) == (
        0,
        0,
        3,
    )


def test_an_eval_is_pending_while_any_trial_s_is():
    evaluation = _only(
        _rows(
            [_eval(passed=True, score=1.0)],
            [_eval(status="pending")],
            [_eval(status="skipped")],
        )
    )
    assert evaluation["status"] == "pending"
    assert (evaluation["passed"], evaluation["scored"], evaluation["total"]) == (
        1,
        1,
        3,
    )
    unscored = _only(_rows([_eval(status="skipped")], [_eval(status="timed_out")]))
    assert (unscored["status"], unscored["scored"]) == ("skipped", 0)


def test_csat_is_the_mean_of_the_scored_trials_and_pending_while_any_is():
    scores = scenario_scores(
        _rows([], [], [], csats=(8, None, 6), statuses=("succeeded", "pending"))
    )
    assert (scores["csat"], scores["csat_status"], scores["csat_scored"]) == (
        7.0,
        "pending",
        2,
    )
    none = scenario_scores(_rows([], [], statuses=("skipped", "skipped")))
    assert (none["csat"], none["csat_status"], none["csat_scored"]) == (
        None,
        "skipped",
        0,
    )


def test_a_cause_reads_in_words():
    assert trial_cause({"failure_code": "tool_error"}) == "Tool error"
    assert (
        trial_cause({"failure_code": "tool_error", "outcome_reason": "Stopped"})
        == "Stopped"
    )
    assert trial_cause({}) is None


@pytest.mark.parametrize(
    ("outcomes", "ended", "expected"),
    [
        (["passed", "in_progress"], False, "running"),
        (["passed", "in_progress"], True, "flaky"),
        (["failed", "queued"], True, "failed"),
        (["queued", "queued"], True, "not_scored"),
        (["passed", "passed"], True, "passed"),
    ],
)
def test_a_trial_that_never_finished_in_an_ended_run_is_not_scored(
    outcomes, ended, expected
):
    assert scenario_result(outcomes, ended=ended) == expected


def _scenario_rows(client, run, **params: Any) -> dict[str, dict[str, Any]]:
    body = _scenarios(client, run, page_size=50, **params)
    return {one["scenario_key"]: one for one in body["scenarios"]}


def _set_csat(call, csat: float | None) -> None:
    call.conversation_metrics_data = {"csat_score": csat} if csat is not None else {}
    call.call_metadata = {**call.call_metadata, "csat_status": "completed"}
    call.save(update_fields=["conversation_metrics_data", "call_metadata"])


@pytest.mark.django_db
def test_a_scenario_row_reads_csat_and_evals_over_all_its_trials(auth_client, graded):
    _, (run_a, _) = graded
    # KEYS[1] passed, passed, errored.
    for call, csat in zip(_key_calls(run_a, KEYS[1]), (8, 6, None), strict=True):
        _set_csat(call, csat)
    cache.clear()
    row = _scenario_rows(auth_client, run_a)[KEYS[1]]

    assert (row["csat"], row["csat_scored"], row["csat_status"]) == (
        7.0,
        2,
        "succeeded",
    )
    evaluations = {one["name"]: one for one in row["evaluations"]}
    policy = evaluations["Policy"]
    # The errored trial's harness check failed: the scenario's check fails.
    assert (policy["passed"], policy["failed"], policy["total"]) == (2, 1, 3)
    helpfulness = evaluations["Helpfulness"]
    assert helpfulness["total"] == 3
    assert helpfulness["passed"] == 2
    assert helpfulness["values"] == {}
    # Not trial 1's: its own CSAT is 8 and its checks all passed.
    first = next(
        one
        for one in _scenarios(auth_client, run_a, page_size=50)["results"]
        if one["id"] == row["trials"][0]["call_execution_id"]
    )
    assert first["csat"] == 8
    assert all(one["passed"] for one in first["evaluations"])


@pytest.mark.django_db
def test_the_calls_page_carries_the_run_s_unfiltered_scenario_totals(
    auth_client, graded
):
    _, (run_a, run_b) = graded
    for run in (run_a, run_b):
        listed = _listed(auth_client, run, 1 if run is run_b else 2)
        expected = {
            key: listed[key]
            for key in (
                "scenarios_passed",
                "scenarios_flaky",
                "scenarios_failed",
                "scenarios_running",
                "scenarios_not_scored",
                "scenario_pass_rate",
            )
        }
        for params in (
            {"page_size": 1},
            {"rows": "scenarios"},
            {"rows": "scenarios", "filters": {"result": ["failed"]}},
            {"rows": "scenarios", "filters": {"status": ["error"]}},
            {"search": "nothing matches this"},
        ):
            execution = _get(auth_client, CALLS.format(run.id), **params)["execution"]
            assert {key: execution[key] for key in expected} == expected, params
            assert execution["scenarios_total"] == sum(
                expected[key] for key in expected if key != "scenario_pass_rate"
            )
    assert _get(auth_client, CALLS.format(run_a.id))["execution"][
        "scenarios_total"
    ] == len(KEYS)
    # The chips' All, with no filter, is the same count.
    assert sum(_scenarios(auth_client, run_a)["result_counts"].values()) == len(KEYS)


def _groups(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {group["key"]: group for group in body["groups"]}


@pytest.mark.django_db
@pytest.mark.parametrize("group_by", ["status", "actor", "goal"])
def test_group_counts_follow_every_filter_result_included(
    auth_client, graded, group_by
):
    _, (run_a, _) = graded
    everything = _groups(_scenarios(auth_client, run_a, group_by=group_by))
    for result in ("passed", "flaky", "failed", "not_scored"):
        body = _scenarios(
            auth_client, run_a, group_by=group_by, filters={"result": [result]}
        )
        rows = {one["scenario_key"]: one for one in body["scenarios"]}
        for key, group in _groups(body).items():
            # The header counts the group's rows: every one of them has the result.
            assert set(group["scenario_keys"]) <= set(rows)
            assert group["total"] == len(group["scenario_keys"])
            assert sum(group["matched_result_counts"].values()) == group["total"]
            assert group["matched_result_counts"][result] == group["total"]
            # The chips' counts leave the result filter out, as the top-level ones.
            assert group["result_counts"] == everything[key]["result_counts"]
    for group in everything.values():
        assert group["matched_result_counts"] == group["result_counts"]
        assert group["total"] == sum(group["result_counts"].values())


@pytest.mark.django_db
def test_group_counts_follow_another_filter_too(auth_client, graded):
    _, (run_a, _) = graded
    body = _scenarios(
        auth_client, run_a, group_by="status", filters={"status": ["error"]}
    )
    error = _groups(body)["error"]
    # KEYS[1] and KEYS[3] have an errored trial.
    assert error["total"] == 2
    assert error["matched_result_counts"] == {
        "passed": 0,
        "flaky": 1,
        "failed": 0,
        "running": 0,
        "not_scored": 1,
    }
    both = _groups(
        _scenarios(
            auth_client,
            run_a,
            group_by="status",
            filters={"status": ["error"], "result": ["flaky"]},
        )
    )["error"]
    assert (both["total"], both["scenario_keys"]) == (1, [KEYS[1]])
    assert both["result_counts"] == error["result_counts"]


def _compare(client, environment, runs, **params: Any) -> dict[str, Any]:
    return _get(
        client,
        f"{BASE}/{environment.id}/compare-runs/",
        runs=",".join(str(run.id) for run in runs),
        page_size=50,
        **params,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("recorded", [True, False])
def test_every_surface_names_the_same_agent_version(
    auth_client, graded, workspace, recorded
):
    environment, (run_a, run_b) = graded
    agent = AgentDefinition.objects.create(
        agent_name="Versioned agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=workspace.organization,
        workspace=workspace,
        languages=["en"],
    )
    first = agent.create_version(
        "First", "First", status=AgentVersion.StatusChoices.ACTIVE
    )
    agent.create_version("Second", "Second", status=AgentVersion.StatusChoices.ACTIVE)
    TestExecution.objects.filter(id__in=[run_a.id, run_b.id]).update(
        agent_definition=agent, agent_version=first if recorded else None
    )
    cache.clear()
    names = {
        run.id: _listed(auth_client, run, 1 if run is run_b else 2)["agent_version"]
        for run in (run_a, run_b)
    }
    # Recorded, it is the run's own; else the agent's latest, as the runs list read it.
    assert set(names.values()) == {"v1" if recorded else "v2"}
    compared = _compare(auth_client, environment, [run_a, run_b])
    for line in compared["runs"]:
        execution = line["execution"]
        assert execution["agent_version"] == names[_uuid(execution["id"])]
    for run in (run_a, run_b):
        page = _get(auth_client, CALLS.format(run.id), page_size=1)["execution"]
        assert page["agent_version"] == names[run.id]


def _uuid(value: str):
    return uuid.UUID(value)


def _stall(run, key: str, trial: int) -> None:
    call = _key_calls(run, key)[trial]
    call.status = "ongoing"
    call.save(update_fields=["status"])
    cache.clear()


def _export(client, run, **body: Any) -> list[dict[str, str]]:
    response = client.post(EXPORT.format(run.id), body, format="json")
    assert response.status_code == 200, response.content[:500]
    text = b"".join(response.streaming_content).decode()
    return list(csv.DictReader(io.StringIO(text)))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status",
    [
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    ],
)
def test_a_trial_that_never_finished_in_an_ended_run_is_not_scored_anywhere(
    auth_client, graded, status
):
    environment, (run_a, run_b) = graded
    # KEYS[0] passed all three trials; its second never finished.
    _stall(run_a, KEYS[0], 1)
    TestExecution.objects.filter(id=run_a.id).update(status=status)
    run_a.refresh_from_db()

    rows = _scenarios(auth_client, run_a)
    assert _scenario_rows(auth_client, run_a)[KEYS[0]]["result"] == "flaky"
    assert rows["result_counts"]["running"] == 0
    assert rows["execution"]["scenarios_running"] == 0
    header = _get(auth_client, RELIABILITY.format(run_a.id))
    assert (header["scenarios_running"], header["flaky"]) == (0, 2)
    listed = _listed(auth_client, run_a, 2)
    assert (listed["scenarios_running"], listed["scenarios_flaky"]) == (0, 2)
    exported = [
        row for row in _export(auth_client, run_a) if row["scenario"] == KEYS[0]
    ]
    assert {row["scenario_result"] for row in exported} == {"flaky"}
    if status == TestExecution.ExecutionStatus.COMPLETED:
        # Compare takes only completed runs.
        compared = _compare(auth_client, environment, [run_a, run_b])
        row = next(one for one in compared["rows"] if one["scenario_key"] == KEYS[0])
        assert row["results"][str(run_a.id)]["result"] == "flaky"
        [line] = [
            one for one in compared["runs"] if one["execution"]["id"] == str(run_a.id)
        ]
        assert line["scenario_result_counts"]["running"] == 0


@pytest.mark.django_db
def test_a_trial_still_running_in_a_live_run_keeps_its_scenario_running(
    auth_client, graded
):
    _, (run_a, _) = graded
    _stall(run_a, KEYS[0], 1)
    TestExecution.objects.filter(id=run_a.id).update(
        status=TestExecution.ExecutionStatus.RUNNING
    )
    assert _scenario_rows(auth_client, run_a)[KEYS[0]]["result"] == "running"
    exported = [
        row for row in _export(auth_client, run_a) if row["scenario"] == KEYS[0]
    ]
    assert {row["scenario_result"] for row in exported} == {"running"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"filters": {"status": ["error"]}},
        {"filters": {"status": ["passed"]}},
        {"search": "refund"},
    ],
)
def test_export_reads_each_trial_s_scenario_over_the_whole_run(
    auth_client, graded, body
):
    _, (run_a, _) = graded
    table = _scenario_rows(auth_client, run_a)
    exported = _export(auth_client, run_a, **body)
    assert exported
    header = list(exported[0])
    assert header[1:7] == ["scenario", "trial", *SCENARIO_FIELDS]
    calls = _get(
        auth_client,
        CALLS.format(run_a.id),
        page_size=500,
        **body,
    )
    # One row per matching trial, never one per scenario.
    assert sorted(row["call_id"] for row in exported) == sorted(
        one["id"] for one in calls["results"]
    )
    for row in exported:
        scenario = table[row["scenario"]]
        assert (
            row["scenario_result"],
            int(row["trials_passed"]),
            int(row["trials_scored"]),
            int(row["trials_total"]),
        ) == (
            scenario["result"],
            scenario["trials_passed"],
            scenario["trials_scored"],
            scenario["trials_total"],
        )


@pytest.mark.django_db
def test_compare_and_the_run_page_read_the_same_cause(auth_client, graded):
    environment, (run_a, run_b) = graded
    compared = _compare(auth_client, environment, [run_a, run_b])
    row = next(one for one in compared["rows"] if one["scenario_key"] == KEYS[2])
    assert row["results"][str(run_a.id)]["cause"] == "Tool error"
    assert _scenario_rows(auth_client, run_a)[KEYS[2]]["cause"] == "Tool error"
