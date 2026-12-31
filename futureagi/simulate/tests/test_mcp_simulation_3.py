"""Runs, designs and scenario edits as an agent calls them over MCP.

The answers stay small and complete, the web app's answers do not change, and every
example in ``guide/simulation_3.yaml`` goes through its real view.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
import yaml
from django.core.cache import cache
from django.utils import timezone

from accounts.models.workspace import Workspace
from mcp_server import api_executor as executor_module
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    CallTranscript,
    HostedHarnessScenario,
    Scenarios,
    SimulateEvalConfig,
)
from simulate.serializers.call_workers_v3 import TrialRoutesQuerySerializer
from simulate.serializers.compare_runs import HarnessCompareRunsQuerySerializer
from simulate.serializers.harness_environment import HarnessReviewDecisionsSerializer
from simulate.services.agent_run_answers import compact_comparison, compact_run
from simulate.services.harness_scenarios import index_scenarios
from simulate.tests.test_agent_overview_api import (
    _agent,
    _environment,
    _execution,
    _job,
)
from simulate.tests.test_harness_design_edits import (  # noqa: F401 - fixtures
    _ask as _ask_for_approval,
)
from simulate.tests.test_harness_design_edits import (
    design,  # noqa: F401
    scheduled,  # noqa: F401
)
from simulate.tests.test_harness_design_review import (  # noqa: F401 - fixtures
    stored_contracts,
    waiting,
)
from simulate.tests.test_harness_scenario_amend import _job as _authored

pytestmark = pytest.mark.django_db

GUIDE = Path(executor_module.__file__).parent / "catalog/guide/simulation_3.yaml"
SCENARIOS = 20
TRIALS = 3
DETAILS = (
    "The caller ordered a blender that arrived with a cracked jar. They want their money"
    " back, not a replacement, and they mention that they called twice before. "
) * 3
REASON = (
    "The agent offered a replacement twice before it looked the order up, and it never"
    " told the caller that a refund takes five working days. "
) * 2


def _ask(user, workspace, name, **arguments):
    return executor.execute_sync(
        registry.get(name),
        arguments,
        MCPRequestContext(user, user.organization, workspace),
    )


def _size(value):
    return len(json.dumps(value, default=str, ensure_ascii=False).encode())


@pytest.fixture
def run(organization, workspace):
    """A finished run of 20 scenarios with 3 trials, each graded by six checks of its
    scenario and three evals, all with reasons."""
    cache.clear()
    environment = _environment(_agent(organization, workspace, "Support"), 1)
    execution = _execution(
        environment.run_test,
        10,
        started_at=timezone.now(),
        completed_at=timezone.now(),
        total_scenarios=SCENARIOS,
        total_calls=SCENARIOS * TRIALS,
        completed_calls=SCENARIOS * TRIALS,
        execution_metadata={
            "selected_scenario_keys": [f"refund-late-{n}" for n in range(SCENARIOS)]
        },
    )
    job = _job(
        environment.run_test, minutes=10, environment=environment, execution=execution
    )
    evals = [
        str(
            SimulateEvalConfig.objects.create(
                name=name,
                run_test=environment.run_test,
                eval_template=EvalTemplate.objects.create(
                    name=name,
                    organization=organization,
                    output_type_normalized="percentage",
                    pass_threshold=0.5,
                ),
            ).id
        )
        for name in ("task_completion", "tone", "no_invented_facts")
    ]
    started = timezone.now() - timedelta(hours=1)
    for number in range(SCENARIOS):
        key = f"refund-late-{number}"
        scenario = Scenarios.objects.create(
            name=f"Refund for a late order {number}",
            description=DETAILS,
            source="seed",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
        )
        for trial in range(1, TRIALS + 1):
            passed = (number + trial) % 4 != 0
            call = CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                started_at=started + timedelta(seconds=number * 10 + trial),
                completed_at=started + timedelta(seconds=number * 10 + trial + 90),
                duration_seconds=90,
                conversation_metrics_data={"total_tokens": 4200, "turn_count": 12},
                call_metadata={
                    "harness_scenario_key": key,
                    "harness_trial_index": trial,
                    "harness_outcome_status": "passed" if passed else "failed",
                    "goal": "Refund a damaged order",
                    "situation": DETAILS,
                    "outcome": "The refund is created and the caller knows when it comes.",
                    "persona": {
                        "name": "Dana",
                        "age_group": "40-50",
                        "personality": "Impatient and direct",
                        "communication_style": "Short sentences",
                    },
                    "hosted_harness_receipt": {
                        "scenario_key": key,
                        "status": "passed" if passed else "failed",
                        "sub_goals": [
                            {
                                "name": f"check_{index}_the_agent_does_this",
                                "verdict": "pass" if passed or index > 1 else "fail",
                                "reason": REASON,
                                "evidence": ["transcript", "tool_calls"],
                            }
                            for index in range(6)
                        ],
                    },
                },
                eval_outputs={
                    one: {
                        "status": "completed",
                        "output": 0.9 if passed else 0.2,
                        "reason": REASON,
                    }
                    for one in evals
                },
            )
            HostedHarnessScenario.objects.create(
                job=job,
                scenario_key=f"{key}#{trial}",
                call_execution=call,
                instruction=DETAILS,
            )
    return execution


RUN_READS = (
    "list_run_calls",
    "get_run_analytics",
    "get_run_reliability",
)


def test_a_page_of_calls_fits_and_says_why_each_call_failed(
    auth_client, user, workspace, run
):
    web = auth_client.get(f"/simulate/v3/test-executions/{run.id}/calls/").json()
    answer = _ask(user, workspace, "list_run_calls", test_execution_id=str(run.id))

    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 40 * 1024
    assert len(answer["results"]) == answer["page_size"] == 20
    assert (answer["count"], answer["total_pages"]) == (60, 3)
    assert answer["execution"]["status"] == "completed"
    assert answer["summary"]["pass_rate"] == web["summary"]["pass_rate"] == 75
    assert answer["status_counts"] == web["status_counts"]
    whole = {one["id"]: one for one in web["results"]}
    for call in answer["results"]:
        same = whole[call["id"]]
        for name in ("scenario", "outcome", "source_scenario_key", "trial_index"):
            assert call[name] == same[name]
        failed = call["outcome"] == "failed"
        checks = [one["display_name"] for one in call.get("sub_goal_results", [])]
        assert checks == [
            one["display_name"]
            for one in same["sub_goal_results"]
            if one["verdict"] != "passed"
        ]
        assert bool(checks) is failed
        assert [one["name"] for one in call["evaluations"]] == [
            one["name"] for one in same["evaluations"]
        ]
        assert all(("reason" in one) is failed for one in call["evaluations"])
    assert {one["outcome"] for one in answer["results"]} == {"passed", "failed"}
    assert not {"facets", "level_labels", "evaluation_columns"} & set(answer)
    # The run page draws the whole answer.
    assert _size(web) > 200 * 1024
    assert (web["page_size"], len(web["results"])) == (50, 50)
    assert {"facets", "level_labels", "evaluation_columns"} <= set(web)
    assert all(len(one["sub_goals"]) == 6 for one in web["results"])
    assert len(web["execution"]["selected_scenario_keys"]) == SCENARIOS


def test_a_page_size_an_agent_asks_for_is_kept(user, workspace, run):
    answer = _ask(
        user, workspace, "list_run_calls", test_execution_id=str(run.id), page_size=3
    )

    assert (answer["page_size"], len(answer["results"])) == (3, 3)


def test_an_empty_page_of_calls_still_has_its_list(user, workspace, run):
    answer = _ask(
        user,
        workspace,
        "list_run_calls",
        test_execution_id=str(run.id),
        search="no call says this",
    )

    assert (answer["count"], answer["results"]) == (0, [])


def test_scenarios_name_every_trial_without_the_calls_themselves(
    auth_client, user, workspace, run
):
    answer = _ask(
        user,
        workspace,
        "list_run_calls",
        test_execution_id=str(run.id),
        rows="scenarios",
    )
    web = auth_client.get(
        f"/simulate/v3/test-executions/{run.id}/calls/", {"rows": "scenarios"}
    ).json()

    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 40 * 1024
    assert "results" not in answer
    assert len(web["results"]) == SCENARIOS * TRIALS
    trials = {one["scenario_key"]: one["trials"] for one in web["scenarios"]}
    assert {one["scenario_key"]: one["trials"] for one in answer["scenarios"]} == trials
    assert {one["result"] for one in answer["scenarios"]} == {"passed", "flaky"}


def test_the_scores_of_a_group_name_their_evaluation(auth_client, user, workspace, run):
    second = _execution(run.run_test, 20)
    environment = run.run_test.hosted_harness_jobs.get(environment=None)
    calls = auth_client.get(
        f"/simulate/v3/test-executions/{run.id}/calls/", {"group_by": "status"}
    ).json()
    compared = auth_client.get(
        f"/simulate/api/harness-environments/{environment.id}/compare-runs/",
        {"runs": f"{second.id},{run.id}", "group_by": "status"},
    ).json()

    answer = _ask(
        user,
        workspace,
        "list_run_calls",
        test_execution_id=str(run.id),
        group_by="status",
    )

    assert "_mcp" not in answer
    for web, short in ((calls, answer), (compared, compact_comparison(compared))):
        text = json.dumps(short["groups"], default=str)
        assert web["groups"] and web["evaluation_columns"]
        assert not [one for one in web["evaluation_columns"] if one["id"] in text]
        for name in ("task_completion", "tone", "no_invented_facts"):
            assert name in text
    whole = {one["key"]: one["aggregates"]["evaluations"] for one in calls["groups"]}
    ids = {one["name"]: one["id"] for one in calls["evaluation_columns"]}
    for group in answer["groups"]:
        for one in group["aggregates"]["evaluations"]:
            same = whole[group["key"]][ids[one["name"]]]
            assert (one["scored"], one["score_sum"]) == (
                same["scored"],
                same["score_sum"],
            )


def test_reliability_points_at_the_trials_that_did_not_pass(
    auth_client, user, workspace, run
):
    url = f"/simulate/v3/test-executions/{run.id}/reliability/"
    web = auth_client.get(url).json()
    answer = _ask(user, workspace, "get_run_reliability", test_execution_id=str(run.id))
    why = _ask(
        user,
        workspace,
        "get_run_reliability",
        test_execution_id=str(run.id),
        failing_only=True,
        include="failure_context",
    )

    assert _size(answer) * 2 < _size(web)
    assert len(answer["rows"]) == len(web["rows"]) == SCENARIOS
    for row, same in zip(answer["rows"], web["rows"], strict=True):
        assert (row["scenario_key"], row["pass_rate"]) == (
            same["scenario_key"],
            same["pass_rate"],
        )
        assert row.get("trials", []) == [
            one for one in same["trials"] if one["outcome"] != "passed"
        ]
    assert all(len(row["trials"]) == TRIALS for row in web["rows"])
    context = why["rows"][0]["failure_context"]
    assert [one["name"] for one in context["failed_checks"]] == [
        "check_0_the_agent_does_this",
        "check_1_the_agent_does_this",
    ]
    assert context["sample_call_id"] == why["rows"][0]["trials"][0]["call_execution_id"]


def test_analytics_are_totals_and_not_the_points_of_a_chart(
    auth_client, user, workspace, run
):
    web = auth_client.get(f"/simulate/v3/test-executions/{run.id}/analytics/").json()
    answer = _ask(user, workspace, "get_run_analytics", test_execution_id=str(run.id))

    assert _size(web) > 50 * 1024
    assert _size(answer) < 16 * 1024
    assert answer["summary"]["duration"] == web["summary"]["duration"]
    assert answer["summary"]["pass_rate"] == 75
    assert answer["failure_breakdown"] == web["failure_breakdown"]
    assert answer["evaluations"] == web["evaluations"]
    assert len(answer["dashboard"]["slowest_tasks"]) == len(
        web["dashboard"]["slowest_tasks"]
    )
    assert len(answer["scenario_risk"]) == SCENARIOS
    assert "rows" not in answer["reliability"]
    assert len(web["reliability"]["rows"]) == SCENARIOS
    assert len(web["dashboard"]["latency_percentiles"]) == 101


def test_a_run_that_failed_does_not_read_as_a_success(
    auth_client, user, workspace, run
):
    """``success_rate`` counts the calls that ended: 100 for a run with failed trials."""
    for minutes in range(20, 29):
        _execution(
            run.run_test,
            minutes,
            execution_metadata={
                "selected_scenario_keys": [f"refund-late-{n}" for n in range(300)]
            },
        )
    web = auth_client.get(f"/simulate/run-tests/{run.run_test_id}/executions/").json()
    answer = _ask(
        user, workspace, "list_environment_runs", run_test_id=str(run.run_test_id)
    )

    assert _size(web) > 50 * 1024
    assert _size(answer) < 16 * 1024
    assert len(answer["results"]) == 10
    row, same = answer["results"][-1], web["results"][-1]
    assert row["id"] == same["id"] == str(run.id)
    assert same["success_rate"] == 100
    assert "success_rate" not in row
    assert "scenario_keys" not in row
    assert row["scenario_pass_rate"] == same["scenario_pass_rate"] == 25
    assert row["trial_pass_rate"] == 75
    assert row["selected_scenarios"] == SCENARIOS


def test_a_run_without_graded_calls_has_no_verdict(auth_client, user, workspace, run):
    """Such a run counts each completed call as passed; its scenarios all failed."""
    ungraded = _execution(run.run_test, 30, total_calls=2, completed_calls=2)
    for trial in (1, 2):
        CallExecution.objects.create(
            test_execution=ungraded,
            scenario=CallExecution.objects.filter(test_execution=run).first().scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={
                "harness_scenario_key": "k",
                "harness_trial_index": trial,
                "harness_outcome_status": "failed",
            },
        )
    web = auth_client.get(f"/simulate/run-tests/{run.run_test_id}/executions/").json()
    answer = _ask(
        user, workspace, "list_environment_runs", run_test_id=str(run.run_test_id)
    )

    same, row = web["results"][0], answer["results"][0]
    assert row["id"] == same["id"] == str(ungraded.id)
    assert (same["outcome_status"], same["pass_rate"]) == ("passed", 100)
    assert row["scenario_pass_rate"] == 0
    for one in answer["results"]:
        assert not {"outcome_status", "pass_rate", "scored"} & set(one)


def test_a_graded_run_keeps_its_verdict():
    row = {
        "outcome_passed": 1,
        "outcome_status": "failed",
        "pass_rate": 50,
        "scored": 2,
    }

    assert compact_run(row) == row


def test_a_comparison_says_which_scenarios_moved_and_names_the_failed_calls(
    auth_client, run
):
    second = _execution(run.run_test, 20)
    environment = run.run_test.hosted_harness_jobs.get(environment=None)
    web = auth_client.get(
        f"/simulate/api/harness-environments/{environment.id}/compare-runs/",
        {"runs": f"{second.id},{run.id}"},
    ).json()

    answer = compact_comparison(web)

    assert _size(web) > 300 * 1024
    assert _size(answer) < 20 * 1024
    assert answer["baseline_execution_id"] == str(second.id)
    assert [one["execution"]["id"] for one in answer["runs"]] == [
        str(second.id),
        str(run.id),
    ]
    assert answer["runs"][1]["scenario_pass_rate"] == 25
    assert len(answer["rows"]) == len(web["rows"]) == SCENARIOS
    for row, same in zip(answer["rows"], web["rows"], strict=True):
        result = row["results"][str(run.id)]
        assert row["movement"] == same["movement"]
        assert result["result"] == same["results"][str(run.id)]["result"]
        failed = [
            call["id"]
            for trial in same["trials"]
            for call in trial["calls"][str(run.id)]
            if call["outcome"] == "failed"
        ]
        assert [
            call["id"]
            for trial in row.get("trials", [])
            for call in trial["calls"][str(run.id)]
        ] == failed
        assert len(failed) == TRIALS - result["trials_passed"]


def test_a_long_call_fits_with_its_transcript_and_its_tool_results(
    auth_client, user, workspace, run
):
    call = CallExecution.objects.filter(
        test_execution=run, call_metadata__harness_outcome_status="failed"
    ).first()
    call.simulation_call_type = CallExecution.SimulationCallType.VOICE
    call.provider_call_data = {
        "harness": {
            "tool_calls": [
                {
                    "id": f"tool-{number}",
                    "name": "get_order",
                    "arguments": {"order_id": f"A-{number}"},
                    "result": "x" * 1500,
                    "ok": True,
                }
                for number in range(12)
            ]
        }
    }
    call.save(update_fields=["simulation_call_type", "provider_call_data"])
    for number in range(80):
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=("assistant", "user")[number % 2],
            content=f"turn {number}: {DETAILS[:180]}",
            start_time_ms=number * 1000,
            end_time_ms=number * 1000 + 900,
        )

    web = auth_client.get(f"/simulate/v3/call-executions/{call.id}/").json()
    answer = _ask(user, workspace, "get_call_execution", call_execution_id=str(call.id))

    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(web) > 64 * 1024
    assert _size(answer) < 54 * 1024
    assert [turn["content"] for turn in answer["transcript"]] == [
        turn["content"] for turn in web["transcript"]
    ]
    assert answer["transcript"][1] == {
        "speaker_role": "user",
        "speaker_name": "",
        "actor_id": None,
        "content": f"turn 1: {DETAILS[:180]}",
        "start_time_seconds": 1.0,
        "end_time_seconds": 1.9,
    }
    assert answer["function_calls"] == web["function_calls"]
    # The scores and checks are there once, with their reasons whole.
    assert answer["evaluations"] == web["evaluations"]
    assert answer["sub_goal_results"] == web["sub_goal_results"]
    assert not {"eval_outputs", "eval_metrics", "sub_goals"} & set(answer)
    assert {"eval_outputs", "eval_metrics", "sub_goals"} <= set(web)


def test_a_call_has_whole_reasons_and_what_the_error_localizer_found(
    user, organization, workspace, run
):
    call = CallExecution.objects.filter(
        test_execution=run, call_metadata__harness_outcome_status="failed"
    ).first()
    reason = "The agent never looked the order up. " * 40 + "END"
    check = call.call_metadata["hosted_harness_receipt"]["sub_goals"][0]
    check["reason"] = reason
    evaluated = next(iter(call.eval_outputs))
    call.eval_outputs[str(uuid4())] = {
        "source": "harness",
        "name": check["name"],
        "status": "completed",
        "output": 0,
        "output_type": "score",
        "reason": reason,
    }
    call.save(update_fields=["call_metadata", "eval_outputs"])
    config = SimulateEvalConfig.objects.get(id=evaluated)
    config.error_localizer = True
    config.save(update_fields=["error_localizer"])
    ErrorLocalizerTask.objects.create(
        eval_template=config.eval_template,
        source="simulate",
        source_id=call.id,
        status="completed",
        error_analysis={"transcript": [{"reason": "turn 3 invents a date"}]},
        metadata={"eval_config_id": evaluated, "call_execution_id": str(call.id)},
        organization=organization,
        workspace=workspace,
    )

    answer = _ask(user, workspace, "get_call_execution", call_execution_id=str(call.id))

    shown = {one["name"]: one["reason"] for one in answer["sub_goal_results"]}
    assert shown[check["name"]] == reason
    [row] = [one for one in answer["evaluations"] if one["id"] == evaluated]
    assert "turn 3 invents a date" in json.dumps(row["error_analysis"])


def test_a_run_of_another_workspace_is_not_found(user, organization, run):
    other = Workspace.objects.create(
        name="Other", organization=organization, created_by=user
    )
    call = CallExecution.objects.filter(test_execution=run).first()
    asked = [
        *((name, {"test_execution_id": str(run.id)}) for name in RUN_READS),
        ("list_environment_runs", {"run_test_id": str(run.run_test_id)}),
        ("get_call_execution", {"call_execution_id": str(call.id)}),
    ]
    for name, arguments in asked:
        with pytest.raises(APIExecutionError) as refused:
            _ask(user, other, name, **arguments)
        assert refused.value.status_code == 404, name


# The examples of the guide, read from the file itself.


def _guide(tool, field):
    return yaml.safe_load(GUIDE.read_text())[tool]["params"][field]


def _json_examples(text):
    """Every JSON object or list written out in ``text``."""
    found, at = [], 0
    while (start := re.search(r"[\[{]", text[at:])) is not None:
        at += start.start()
        value, length = json.JSONDecoder().raw_decode(text[at:])
        found.append(value)
        at += length
    return found


def _filter_keys(text):
    return re.findall(r"[a-z_]+", re.search(r"(?:Keys:|Also) (.+)", text)[1])


def test_the_filters_of_the_guide_narrow_a_run(user, workspace, run):
    text = _guide("list_run_calls", "filters")
    (example,) = _json_examples(text)
    answer = _ask(
        user,
        workspace,
        "list_run_calls",
        test_execution_id=str(run.id),
        filters=json.dumps(example),
    )

    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 40 * 1024
    assert answer["count"] == 15
    assert {one["outcome"] for one in answer["results"]} == {"failed"}
    statuses = re.search(r"status \(([^)]+)\)", text)[1].split(", ")
    keys = _filter_keys(re.sub(r" \([^)]+\)", "", text))
    assert keys == [
        "status",
        "goal",
        "sub_goal",
        "scenario",
        "situation",
        "persona",
        "age",
        "attack",
        "task",
        "actor",
    ]
    for filters in ({"status": statuses}, *({key: ["passed"]} for key in keys)):
        _ask(
            user,
            workspace,
            "list_run_calls",
            test_execution_id=str(run.id),
            filters=json.dumps(filters),
        )


def test_the_filters_of_the_guide_narrow_a_comparison(user, workspace, run):
    (example,) = _json_examples(text := _guide("compare_environment_runs", "filters"))
    second = _execution(run.run_test, 20)
    runs = f"{second.id},{run.id}"
    environment = run.run_test.hosted_harness_jobs.get(environment=None)

    answer = _ask(
        user,
        workspace,
        "compare_environment_runs",
        id=str(environment.id),
        runs=runs,
        filters=json.dumps(example),
    )

    assert answer["baseline_execution_id"] == str(second.id)
    assert answer["scenario_status_counts"]["flaky"] == 15
    for key in _filter_keys(text):
        query = HarnessCompareRunsQuerySerializer(
            data={"runs": runs, "filters": json.dumps({key: ["passed"]})}
        )
        assert query.is_valid(), (key, query.errors)


def test_the_two_trials_of_the_guide_are_accepted():
    pair = re.search(r'"([\d,]+)"', _guide("get_run_trial_routes", "compare"))[1]
    query = TrialRoutesQuerySerializer(data={"scenario_key": "k", "compare": pair})

    assert query.is_valid(), query.errors
    assert query.validated_data["compare"] == (3, 1)


def test_the_decisions_of_the_guide_are_accepted():
    (revisions,) = _json_examples(
        _guide("decide_environment_draft_changes", "expected_revisions")
    )
    decisions = _json_examples(_guide("decide_environment_draft_changes", "decisions"))

    assert len(decisions) == 3
    for one in decisions:
        body = HarnessReviewDecisionsSerializer(
            data={"expected_revisions": revisions, "decisions": one}
        )
        assert body.is_valid(), (one, body.errors)


@pytest.fixture
def suite(user, workspace):
    """An environment with 15 authored scenarios and no saved versions."""
    scenarios = [
        {
            "scenario_key": f"refund-late-{number}" if number > 1 else "refund-late",
            "name": f"Refund for a late order {number}",
            "tests": "The agent refunds a late order.",
            "persona": {"name": "Dana"},
        }
        for number in range(1, 16)
    ]
    environment = _authored(user, workspace, scenarios)
    index_scenarios(environment, scenarios)
    return environment


def test_the_scenario_edits_of_the_guide_are_applied(user, workspace, suite):
    examples = _json_examples(_guide("amend_environment_scenarios", "changes"))
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ),
    ):
        answers = [
            _ask(
                user,
                workspace,
                "amend_environment_scenarios",
                id=str(suite.id),
                changes=changes,
            )
            for changes in examples
        ]

    assert [
        [(one["scenario"], one["outcome"]) for one in answer["receipts"]]
        for answer in answers
    ] == [
        [("Refund for a late order 1", "applied")],
        [(f"Refund for a late order {n}", "applied") for n in range(12, 16)],
        [("Refund for a late order 4", "applied")],
    ]


def test_the_tag_examples_of_the_guide_are_applied(user, workspace, suite):
    guide = {
        field: _json_examples(_guide("change_environment_scenario_tags", field))[0]
        for field in ("scenario_keys", "add")
    }
    added = _ask(
        user,
        workspace,
        "change_environment_scenario_tags",
        environment_id=str(suite.id),
        **guide,
    )
    tags, cleared = _json_examples(_guide("set_scenario_tags", "tags"))
    replaced = _ask(
        user,
        workspace,
        "set_scenario_tags",
        environment_id=str(suite.id),
        scenario_key="refund-late",
        tags=tags,
    )
    listed = _ask(
        user, workspace, "list_environment_scenario_tags", environment_id=str(suite.id)
    )

    assert added["scenarios"] == [{"scenario_key": "refund-late", "tags": ["smoke"]}]
    assert replaced["tags"] == tags == ["smoke", "refund"]
    assert sorted(listed["tags"]) == sorted(tags)
    assert cleared == []


def test_a_design_is_read_changed_and_approved_as_the_guide_says(
    user,
    workspace,
    waiting,  # noqa: F811
    stored_contracts,  # noqa: F811
    settings,
):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    environment = {"environment_id": str(waiting.id)}
    review = _ask(user, workspace, "get_environment_design_review", id=str(waiting.id))
    assert review["status"] == "awaiting_approval"
    impact = _ask(
        user,
        workspace,
        "get_environment_design_impact",
        kind="tool",
        id="notify",
        **environment,
    )
    assert impact
    removed = _ask(
        user,
        workspace,
        "edit_environment_design",
        op="remove",
        kind="tool",
        id="notify",
        **environment,
    )
    added = _ask(
        user,
        workspace,
        "edit_environment_design",
        op="add",
        kind="rule",
        text="Never promise a delivery date.",
        **environment,
    )
    undone = _ask(
        user,
        workspace,
        "undo_environment_design_edit",
        id=str(waiting.id),
        edit_id=removed["edits"][0]["edit_id"],
    )
    assert [one["op"] for one in added["edits"]] == ["remove", "add"]
    assert [one["op"] for one in undone["edits"]] == ["add"]

    with pytest.raises(APIExecutionError, match="changed"):
        _ask(
            user,
            workspace,
            "approve_environment_design",
            id=str(waiting.id),
            revision=review["revision"],
        )
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        approved = _ask(
            user,
            workspace,
            "approve_environment_design",
            id=str(waiting.id),
            revision=undone["revision"],
        )
    assert approved["status"] == "approved"


def test_a_chat_design_is_read_changed_and_approved_as_the_guide_says(
    user,
    workspace,
    design,  # noqa: F811
    scheduled,  # noqa: F811
):
    _ask_for_approval(design)
    environment = {"id": str(design.id)}
    build = _ask(user, workspace, "get_environment_build", **environment)
    proposal = build["conversation"]["blocking_input"]["design_proposal"]
    edits = _ask(user, workspace, "get_scratch_design_edits", **environment)
    assert edits["max_rule_chars"] == 2000
    _ask(
        user,
        workspace,
        "get_scratch_design_impact",
        section="tools",
        index=0,
        **environment,
    )
    changed = _ask(
        user,
        workspace,
        "edit_scratch_design",
        op="edit",
        section="rules",
        index=0,
        text="Refunds over 200 go to a person.",
        **environment,
    )
    assert proposal["rules"]
    undone = _ask(
        user,
        workspace,
        "undo_scratch_design_edit",
        edit_id=changed["edits"][0]["edit_id"],
        **environment,
    )
    assert undone["edits"] == []
    approved = _ask(
        user,
        workspace,
        "approve_scratch_design",
        revision=undone["revision"],
        **environment,
    )
    assert approved["status"] == "approved"


def test_a_comparison_fits_through_the_executor(user, workspace, run):
    second = _execution(run.run_test, 20)
    environment = run.run_test.hosted_harness_jobs.get(environment=None)
    answer = _ask(
        user,
        workspace,
        "compare_environment_runs",
        id=str(environment.id),
        runs=f"{second.id},{run.id}",
    )
    assert "_mcp" not in answer
    assert len(answer["rows"]) == SCENARIOS
    assert _size(answer) < 20 * 1024
