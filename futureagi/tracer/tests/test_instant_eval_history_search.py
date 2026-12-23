"""Instant eval History search matches any question a run asked."""

import pytest

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)

RUNS = "/tracer/instant-eval/runs/"


def _make_question_config(project, eval_template, name, question):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=eval_template,
        config={
            "instant_eval": {
                "question": question,
                "reads": "transcript",
                "unit": "traces",
            }
        },
        mapping={"transcript": "transcript"},
        filters={},
    )


@pytest.mark.django_db
def test_history_search_matches_any_question_the_run_asked(
    auth_client, observe_project, eval_template
):
    first_q = _make_question_config(
        observe_project,
        eval_template,
        "Refund check",
        "Did the user get a refund?",
    )
    second_q = _make_question_config(
        observe_project,
        eval_template,
        "Politeness check",
        "Was the agent rude?",
    )
    other_q = _make_question_config(
        observe_project,
        eval_template,
        "Latency check",
        "Was the reply on time?",
    )

    multi_run = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · Did the user get a refund?",
        filters={
            "project_id": str(observe_project.id),
            "instant_config_ids": [str(first_q.id), str(second_q.id)],
        },
        sampling_rate=100,
        spans_limit=10,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.TRACES,
    )
    multi_run.evals.add(first_q, second_q)

    other_run = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · Was the reply on time?",
        filters={
            "project_id": str(observe_project.id),
            "instant_config_ids": [str(other_q.id)],
        },
        sampling_rate=100,
        spans_limit=10,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.TRACES,
    )
    other_run.evals.add(other_q)

    project_id = str(observe_project.id)

    # Searching the 2nd question finds the multi-question run.
    res_second = auth_client.get(RUNS, {"project_id": project_id, "search": "rude"})
    assert res_second.status_code == 200
    runs_second = res_second.json()["result"]["runs"]
    assert [r["task_id"] for r in runs_second] == [str(multi_run.id)]
    assert len(runs_second[0]["questions"]) == 2

    # Case-insensitive match on the 1st question returns the run once.
    res_first = auth_client.get(RUNS, {"project_id": project_id, "search": "REFUND"})
    assert res_first.status_code == 200
    runs_first = res_first.json()["result"]["runs"]
    assert [r["task_id"] for r in runs_first] == [str(multi_run.id)]

    # Words only in the task name prefix ("Instant eval") do not match runs.
    res_prefix = auth_client.get(RUNS, {"project_id": project_id, "search": "eval"})
    assert res_prefix.status_code == 200
    assert res_prefix.json()["result"]["runs"] == []

    # A search matching both questions of the same run lists the run once.
    res_both = auth_client.get(RUNS, {"project_id": project_id, "search": "the"})
    assert res_both.status_code == 200
    runs_both = res_both.json()["result"]["runs"]
    assert len(runs_both) == 2
    assert {r["task_id"] for r in runs_both} == {str(multi_run.id), str(other_run.id)}
