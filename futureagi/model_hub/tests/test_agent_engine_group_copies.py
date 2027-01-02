"""Rows that are added to copied results are graded like the copies.

Experiments are made, graded, carried over and turned into a dataset by the endpoints,
the runner and the recorder of the product. Only the model's replies and the billing
calls are scripted.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from model_hub.models.agent_engine import AgentEngineGroup
from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import ExperimentRunItem, ExperimentsTable
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.native_run_recording import (
    finish_native_run,
    record_attempt,
    start_attempt,
)
from model_hub.tests.test_agent_engine_groups import (  # noqa: F401 -- fixtures
    AGENT,
    ask,
    engine,
    script_the_judge,
)
from model_hub.tests.test_carry_over_create import (  # noqa: F401 -- fixtures
    _add_row,
    _carried_create,
    _create,
    _metric,
    _prompt,
    _runs,
    _settings,
    dataset,
)
from model_hub.views.eval_runner import NativeEvaluationRunner

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(params=["judge", "tree"])
def evaluator(request, auth_client, organization, workspace):
    """An agent judge with a saved version, as an experiment pins it, or a decision
    tree that asks this judge."""
    config = {
        **AGENT,
        "custom_eval": True,
        "required_keys": ["text"],
        "rule_prompt": "Is this answer polite? {{text}}",
        "model": "turing_large",
    }
    tenant = {"organization": organization, "workspace": workspace}
    template = EvalTemplate.no_workspace_objects.create(
        name="polite",
        owner="user",
        eval_type="agent",
        model="turing_large",
        config=config,
        output_type_normalized="pass_fail",
        **tenant,
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        config_snapshot=config,
        model="turing_large",
        output_type_normalized="pass_fail",
        **tenant,
    )
    if request.param == "judge":
        return template
    dag = {
        "schema": "fi-dag-v1",
        "root": "ask",
        "output_type": "pass_fail",
        "nodes": [
            {
                "id": "ask",
                "kind": "eval",
                "template_id": str(template.id),
                "answers": [
                    {"label": "Pass", "next": "good"},
                    {"label": "Fail", "next": "bad"},
                ],
            },
            {"id": "good", "kind": "leaf", "label": "Good", "score": 1},
            {"id": "bad", "kind": "leaf", "label": "Bad", "score": 0},
        ],
    }
    made = auth_client.post(
        "/model-hub/eval-templates/create-dag/",
        {"name": "tree", "dag": dag},
        format="json",
    )
    assert made.status_code == 200, made.data
    return EvalTemplate.no_workspace_objects.get(id=made.data["result"]["id"])


@pytest.fixture
def lab(
    auth_client,
    monkeypatch,
    dataset,  # noqa: F811
    prompt_version,
    evaluator,
):
    """Experiments on one dataset, each graded row by row by the real judge."""
    script_the_judge(monkeypatch)

    def settings():
        metric = _metric(evaluator, dataset)
        if evaluator.eval_type == "dag":
            metric["config"]["mapping"]["output"] = metric["config"]["mapping"]["text"]
        return _settings(dataset, [_prompt(prompt_version)], [metric])

    def made(response):
        assert response.status_code == 200, response.data
        experiment_id = response.data["result"]["experiment_id"]
        return ExperimentsTable.objects.get(id=experiment_id)

    def carry(source):
        response, _ = _carried_create(auth_client, source, settings())
        experiment = made(response)
        assert response.data["result"]["carry_over"]["carried"] == 3
        return experiment

    def grade(experiment, rows=None):
        """Grade the rows that have no result yet, or the first ``rows`` of them."""
        [run] = _runs(experiment)
        binding = NativeRunBinding.objects.get(run=run)
        done = ExperimentRunItem.no_workspace_objects.filter(run=run)
        links = NativeExampleBinding.objects.filter(snapshot=binding.snapshot).exclude(
            version_item__example_id__in=done.values("example_id")
        )
        profiles = []
        for link in list(links.order_by("row_order"))[:rows]:
            attempt = {
                "dataset": dataset,
                "run_id": run.id,
                "snapshot_row_id": link.snapshot_row_id,
                "attempt_key": f"{run.id}-{link.id}",
            }
            start_attempt(**attempt)
            columns = [
                {
                    "source_id": str(source_id),
                    "snapshot_id": str(snapshot_id),
                    "name": "expected",
                    "data_type": "text",
                }
                for source_id, snapshot_id in binding.snapshot.column_map.items()
            ]
            score = NativeEvaluationRunner(
                dataset=dataset, run=run, binding=binding, pin=run.evaluator_versions[0]
            ).evaluate_native_row(
                link.snapshot_row_id,
                values={column["source_id"]: "Of course." for column in columns},
                columns=columns,
                output="answer",
                messages=[],
            )
            assert score["status"] == "assessed", score
            record_attempt(
                **attempt, status="completed", output="answer", score_refs=[score]
            )
            cell = Cell.objects.get(
                column__source=SourceChoices.EXPERIMENT_EVALUATION.value,
                column__source_id__endswith=f"-sourceid-{metric_of(experiment)}",
                row_id=link.snapshot_row_id,
            )
            profiles.append(profile_in(cell))
        return profiles

    def metric_of(experiment):
        [run] = _runs(experiment)
        return run.evaluator_versions[0]["metric_id"]

    def finish(experiment):
        [run] = _runs(experiment)
        finish_native_run(dataset=dataset, run_id=run.id)
        experiment.status = StatusType.COMPLETED.value
        experiment.save(update_fields=["status"])

    def first():
        response, _ = _create(auth_client, settings())
        return made(response)

    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            "model_hub.services.eval_run_admission._agents_allowed", return_value=True
        ),
    ):
        yield SimpleNamespace(
            first=first,
            carry=carry,
            grade=grade,
            finish=finish,
            metric_of=metric_of,
            more_rows=lambda count: [
                _add_row(dataset, 3 + n, input=f"q-{3 + n}", expected="a")
                for n in range(count)
            ],
        )


def profile_in(cell):
    """The grading that the run record of a stored result names; None for legacy."""
    metadata = json.loads(cell.value_infos)["metadata"]
    metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
    return metadata.get("agent_metadata", {}).get("profile")


def profile_of(metric_id):
    return AgentEngineGroup.objects.get(object_id=metric_id).profile


@pytest.mark.parametrize("switched_back", [False, True])
def test_a_new_row_of_a_carried_over_experiment_is_graded_like_the_carried_ones(
    lab,
    engine,  # noqa: F811
    switched_back,
):
    engine("python_v2")
    source = lab.first()
    assert lab.grade(source) == ["v2"] * 3
    lab.finish(source)

    lab.more_rows(1)
    if switched_back:
        engine("python")
    carried = lab.carry(source)
    metric_id = lab.metric_of(carried)
    assert metric_id != lab.metric_of(source)
    copies = Cell.objects.filter(column__source_id__endswith=f"-sourceid-{metric_id}")
    copies = copies.filter(
        column__source=SourceChoices.EXPERIMENT_EVALUATION.value, status="pass"
    )
    assert [profile_in(cell) for cell in copies] == ["v2"] * 3  # the record survives

    engine("python_v2")
    assert lab.grade(carried) == ["v2"]
    assert profile_of(metric_id) == "v2"


def test_a_carried_over_experiment_with_old_results_stays_legacy(lab, engine):  # noqa: F811
    source = lab.first()
    assert lab.grade(source) == [None] * 3
    lab.finish(source)
    lab.more_rows(1)
    engine("python_v2")
    carried = lab.carry(source)
    assert lab.grade(carried) == [None]
    assert profile_of(lab.metric_of(carried)) == "legacy"


def test_one_row_graded_while_the_organization_was_switched_back_decides(lab, engine):  # noqa: F811
    """Its rows are mixed already. The next ones are legacy, like every group that has
    a result without a v2 record."""
    engine("python_v2")
    source = lab.first()
    lab.grade(source)
    lab.finish(source)
    lab.more_rows(2)
    carried = lab.carry(source)

    engine("python")
    assert lab.grade(carried, rows=1) == [None]
    engine("python_v2")
    assert lab.grade(carried) == [None]
    assert profile_of(lab.metric_of(carried)) == "legacy"


@pytest.mark.parametrize(
    ("name", "profile"), [("python_v2", "v2"), ("python", "legacy")]
)
def test_a_dataset_made_from_an_experiment_goes_on_with_its_grading(
    lab,
    engine,  # noqa: F811
    auth_client,
    organization,
    name,
    profile,
):
    engine(name)
    source = lab.first()
    lab.grade(source)
    lab.finish(source)
    [run] = _runs(source)
    response = auth_client.post(
        f"/model-hub/develops/{run.native_binding.variant_id}/create-dataset/",
        {"name": "from the experiment", "model_type": "GenerativeLLM"},
        format="json",
    )
    assert response.status_code == 200, response.content

    made = Dataset.no_workspace_objects.get(name="from the experiment")
    assert Row.objects.filter(dataset=made).count() == 3
    [column] = Column.no_workspace_objects.filter(
        dataset=made, source=SourceChoices.EVALUATION.value
    )
    copies = Cell.objects.filter(column=column, status="pass")
    expected = None if profile == "legacy" else profile
    assert [profile_in(cell) for cell in copies] == [expected] * 3

    engine("python_v2")
    assert ask("eval_column", column.source_id, organization).profile == profile
