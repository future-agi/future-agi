"""A built-in evaluator without a version is recorded by its definition."""

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.develop_dataset import Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun
from model_hub.services.eval_template_as_of import built_in_first_version
from model_hub.services.external_run_evaluations import process_stored_run_evaluation
from model_hub.services.recorded_evaluators import template_definition
from model_hub.tests.recorded_experiments import (
    EXACT_MATCH,
    make_dataset,
    run_code_evals_locally,
)
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
    restored_workspace_context,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def built_in(organization, workspace):
    """A seeded built-in evaluator, as a new installation has it."""
    with restored_workspace_context(workspace=None, organization=None, user=None):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"built_in_{uuid.uuid4().hex[:8]}",
            owner="system",
            eval_type="code",
            output_type_normalized="percentage",
            config={
                "eval_type_id": "CustomCodeEval",
                "code": EXACT_MATCH,
                "required_keys": ["output", "expected"],
            },
        )
    assert (template.organization_id, template.workspace_id) == (None, None)
    assert not EvalTemplateVersion.objects.filter(eval_template=template).exists()
    return template


def the_version(template):
    """Its only version, which belongs to no organization or workspace."""
    version = EvalTemplateVersion.objects.get(eval_template=template)
    assert (version.organization_id, version.workspace_id) == (None, None)
    assert version.is_default and version.config_snapshot == template.config
    return version


def assert_pins_the_definition(run, template):
    """The run names the evaluator's definition; no version row is written."""
    (pin,) = run.evaluator_versions
    saved = EvalTemplate.no_workspace_objects.get(pk=template.pk)
    assert pin["template_id"] == str(template.id)
    assert pin["definition_source"] == "template"
    assert pin["version_number"] is None
    assert pin["evaluator_version_id"] == str(template_definition(saved).id)
    assert not EvalTemplateVersion.all_objects.filter(eval_template=template).exists()


def test_the_first_experiment_with_a_built_in_evaluator_is_recorded(
    auth_client, organization, workspace, user, prompt_version, built_in
):
    dataset = make_dataset(organization, workspace, user)
    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow", return_value="wf-1"
    ):
        response = auth_client.post(
            "/model-hub/experiments/v2/",
            {
                "name": "First use",
                "dataset_id": str(dataset.id),
                "experiment_type": "llm",
                "prompt_config": [
                    {
                        "name": "variant",
                        "prompt_id": str(prompt_version.original_template_id),
                        "prompt_version": str(prompt_version.id),
                        "model": "gpt-4o-mini",
                    }
                ],
                "user_eval_metrics": [
                    {
                        "name": "Built in",
                        "template_id": str(built_in.id),
                        "config": {
                            "mapping": {
                                "output": "output",
                                "expected": dataset.column_order[1],
                            }
                        },
                    }
                ],
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    experiment_id = response.data["result"]["experiment_id"]

    detail = auth_client.get(f"/model-hub/experiments/v2/{experiment_id}/")
    assert detail.status_code == 200, detail.data
    result = detail.data["result"]
    assert result["runs_total"] == 1
    assert result["results_availability"]["reason"] is None
    run = ExperimentRun.no_workspace_objects.get(experiment_id=experiment_id)
    assert_pins_the_definition(run, built_in)


def test_an_uploaded_run_is_evaluated_by_an_unused_built_in_evaluator(
    auth_client,
    organization,
    workspace,
    user,
    built_in,
    monkeypatch,
    settings,
):
    run_code_evals_locally(monkeypatch, settings)
    dataset = make_dataset(organization, workspace, user)
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Built in",
        template=built_in,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"output": "output", "expected": dataset.column_order[1]}},
    )
    rows = Row.no_workspace_objects.filter(dataset=dataset).order_by("order")
    run_id = str(uuid.uuid4())
    created = auth_client.post(
        "/model-hub/experiment-runs/",
        {
            "run_id": run_id,
            "dataset_id": str(dataset.id),
            "expected_items": [{"example_id": str(row.id)} for row in rows],
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    uploaded = auth_client.post(
        f"/model-hub/experiment-runs/{run_id}/results/",
        {
            "items": [
                {
                    "example_id": str(row.id),
                    "receipt_key": f"row-{row.id}",
                    "status": "completed",
                    "output": output,
                }
                for row, output in zip(rows, ("a1", "wrong"), strict=True)
            ]
        },
        format="json",
    )
    assert uploaded.status_code == 200, uploaded.data
    items = uploaded.data["result"]["items"]

    response = auth_client.post(
        f"/model-hub/experiment-runs/{run_id}/evaluate/",
        {
            "run_id": str(uuid.uuid4()),
            "evaluator_metric_id": str(metric.id),
            "item_ids": [str(item["id"]) for item in items],
            "mapping": {"output": "output", "expected": "input.expected"},
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    child_id = response.data["result"]["id"]
    (pin,) = response.data["result"]["evaluator_bindings"]
    assert process_stored_run_evaluation(child_id)["status"] == "completed"
    child = ExperimentRun.no_workspace_objects.get(id=child_id)
    assert_pins_the_definition(child, built_in)
    (recorded,) = child.evaluator_versions
    assert pin["evaluator_version_id"] == recorded["evaluator_version_id"]
    assert {item.output: item.score_refs[0]["value"] for item in child.items.all()} == {
        "a1": 0.9,
        "wrong": 0.2,
    }


def test_the_request_keeps_its_workspace_after_the_version_is_saved(
    organization, workspace, built_in
):
    assert get_current_workspace() == workspace

    first = built_in_first_version(built_in)

    assert first == the_version(built_in)
    assert get_current_workspace() == workspace
    assert get_current_organization() == organization
    assert built_in_first_version(built_in) == first


def test_a_customers_own_evaluator_is_never_given_a_version(organization, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name="unversioned",
        owner="user",
        organization=organization,
        workspace=workspace,
        config={"eval_type_id": "CustomCodeEval", "code": EXACT_MATCH},
    )

    assert built_in_first_version(template) is None
    assert not EvalTemplateVersion.objects.filter(eval_template=template).exists()
