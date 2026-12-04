"""What the run page, runs list, compare and export read of a scenario's trials."""

from __future__ import annotations

import csv
import io
from typing import Any

import pytest
from django.core.cache import cache

from simulate.models import AgentDefinition, AgentVersion, TestExecution
from simulate.services.run_reliability_v3 import (
    scenario_result,
    scenario_scores,
    trial_cause,
)
from simulate.tests.test_harness_compare_runs import BASE, CALLS, _key_calls
from simulate.tests.test_scenario_results import (  # noqa: F401
    KEYS,
    RELIABILITY,
    _empty_cache,
    _get,
    _listed,
    _scenarios,
    graded,
)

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
        "values": {},
    }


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

    assert (row["csat"], row["csat_scored"], row["csat_status"]) == (7.0, 2, "succeeded")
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
    for key, group in everything.items():
        assert group["matched_result_counts"] == group["result_counts"]
        assert group["total"] == sum(group["result_counts"].values())


@pytest.mark.django_db
def test_group_counts_follow_another_filter_too(auth_client, graded):
    _, (run_a, _) = graded
    body = _scenarios(auth_client, run_a, group_by="status", filters={"status": ["error"]})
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
    import uuid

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
    exported = [row for row in _export(auth_client, run_a) if row["scenario"] == KEYS[0]]
    assert {row["scenario_result"] for row in exported} == {"flaky"}
    if status == TestExecution.ExecutionStatus.COMPLETED:
        # Compare takes only completed runs.
        compared = _compare(auth_client, environment, [run_a, run_b])
        row = next(one for one in compared["rows"] if one["scenario_key"] == KEYS[0])
        assert row["results"][str(run_a.id)]["result"] == "flaky"
        [line] = [one for one in compared["runs"] if one["execution"]["id"] == str(run_a.id)]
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
    exported = [row for row in _export(auth_client, run_a) if row["scenario"] == KEYS[0]]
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
        **{key: value for key, value in body.items()},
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
