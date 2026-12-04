"""A scenario's result over all of its trials reads the same on every surface."""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import override_settings

from simulate.models import HostedHarnessJob, TestExecution
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_reliability_v3 import scenario_result, scenario_trials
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
        (["error", "no_score"], "not_scored"),
        ([], "not_scored"),
        # An errored, unscored or not comparable trial next to passes is not a pass.
        (["passed", "passed", "error"], "flaky"),
        (["passed", "no_score"], "flaky"),
        (["passed", "not_comparable"], "flaky"),
        (["passed", None], "flaky"),
        # One trial, as every run before trials: never flaky.
        (["passed"], "passed"),
        (["failed"], "failed"),
        (["error"], "not_scored"),
        # A trial still queued or in progress leaves the scenario running.
        (["passed", "in_progress"], "running"),
        (["failed", "queued"], "running"),
        (["queued"], "running"),
    ],
)
def test_scenario_result(outcomes, expected):
    assert scenario_result(outcomes) == expected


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
def test_a_scenario_s_recent_runs(auth_client, graded):
    environment, (run_a, run_b) = graded
    url = f"{BASE}/{environment.id}/scenarios/{KEYS[1]}/runs/"
    body = _get(auth_client, url)

    assert [one["run_id"] for one in body["runs"]] == [str(run_b.id), str(run_a.id)]
    assert [one["result"] for one in body["runs"]] == ["passed", "flaky"]
    assert body["recent"] == {
        "runs": 2,
        "passed": 1,
        "flaky": 1,
        "failed": 0,
        "running": 0,
        "not_scored": 0,
    }
    older = body["runs"][1]
    assert (older["trials_passed"], older["trials_scored"]) == (2, 2)
    assert [one["outcome"] for one in older["trials"]] == ["passed", "passed", "error"]
    assert older["name"]
    assert len(_get(auth_client, url, limit=1)["runs"]) == 1
    # Run B left this scenario out.
    missing = _get(auth_client, f"{BASE}/{environment.id}/scenarios/{KEYS[3]}/runs/")
    assert [one["run_id"] for one in missing["runs"]] == [str(run_a.id)]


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
