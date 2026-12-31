"""Evaluation writes that must be refused with a 400 and leave nothing behind."""

import uuid
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, OwnerChoices, StatusType
from model_hub.models.develop_dataset import Dataset, KnowledgeBaseFile
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentsTable

pytestmark = pytest.mark.django_db

WEIGHTS_KEY = "composite_weight_overrides"


@pytest.fixture
def template(organization, workspace):
    def create(name, **fields):
        return EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            **fields,
        )

    return create


@pytest.fixture
def children(template):
    return [
        str(template(f"refusal-child-{name}", config={"output": "score"}).id)
        for name in ("a", "b")
    ]


@pytest.fixture
def composite(template, children):
    parent = template("refusal-composite", template_type="composite", config={})
    for order, child_id in enumerate(children):
        CompositeEvalChild.objects.create(
            parent=parent, child_id=child_id, order=order, weight=1.0
        )
    return parent


@pytest.fixture
def dataset(organization, workspace):
    return Dataset.objects.create(
        name="Refusals",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
    )


@pytest.fixture
def add_experiment_eval(auth_client, dataset):
    experiment = ExperimentsTable.objects.create(
        name="Refusals", dataset=dataset, status=StatusType.COMPLETED.value
    )

    def add(eval_template, **fields):
        with patch("model_hub.views.experiments.ExperimentRunner"):
            return auth_client.post(
                f"/model-hub/experiments/{experiment.id}/add-eval/",
                {
                    "name": "refusal-eval",
                    "template_id": str(eval_template.id),
                    "config": {"mapping": {"output": "output_column"}},
                    **fields,
                },
                format="json",
            )

    return add


@pytest.fixture
def knowledge_bases(organization, workspace, user):
    other_org = Organization.objects.create(name="Refusals Other Org")

    def other_workspace(name, org, is_default):
        return Workspace.objects.create(
            name=name,
            organization=org,
            is_default=is_default,
            is_active=True,
            created_by=user,
        )

    def create(name, org, ws):
        return KnowledgeBaseFile.no_workspace_objects.create(
            name=name, organization=org, workspace=ws, created_by="Test User"
        ).id

    foreign_ws = other_workspace("Refusals Foreign", other_org, True)
    sibling_ws = other_workspace("Refusals Sibling", organization, False)
    return {
        "own": create("Refusals own", organization, workspace),
        "foreign organization": create("Refusals foreign", other_org, foreign_ws),
        "sibling workspace": create("Refusals sibling", organization, sibling_ws),
        "unknown": uuid.uuid4(),
    }


@pytest.mark.parametrize("save_as_template", [False, True])
@pytest.mark.parametrize(
    "kind", ["foreign organization", "sibling workspace", "unknown"]
)
def test_experiment_add_eval_refuses_a_knowledge_base_out_of_scope(
    add_experiment_eval, knowledge_bases, template, kind, save_as_template
):
    single = template("refusal-single", criteria="Rate {{output}}", model="gpt-4")
    response = add_experiment_eval(
        single, kb_id=str(knowledge_bases[kind]), save_as_template=save_as_template
    )
    assert response.status_code == 400, response.data
    assert "Knowledge base not found" in str(response.data)
    assert not UserEvalMetric.objects.filter(name="refusal-eval").exists()
    assert not EvalTemplate.no_workspace_objects.filter(name="refusal-eval").exists()


def test_experiment_add_eval_keeps_its_own_knowledge_base(
    add_experiment_eval, knowledge_bases, template
):
    single = template("refusal-single", criteria="Rate {{output}}", model="gpt-4")
    response = add_experiment_eval(single, kb_id=str(knowledge_bases["own"]))
    assert response.status_code == 200, response.data
    metric = UserEvalMetric.objects.get(name="refusal-eval")
    assert metric.kb_id == knowledge_bases["own"]


BAD_WEIGHTS = {
    "boolean": lambda a, b: {a: True, b: 1},
    "negative": lambda a, b: {a: -1, b: 3},
    "all zero": lambda a, b: {a: 0, b: 0},
    "unknown child": lambda a, b: {a: 1, str(uuid.uuid4()): 1},
}


@pytest.fixture(params=BAD_WEIGHTS)
def bad_weights(request, children):
    return BAD_WEIGHTS[request.param](*children)


def test_experiment_add_eval_refuses_bad_weights(
    add_experiment_eval, composite, bad_weights
):
    response = add_experiment_eval(composite, **{WEIGHTS_KEY: bad_weights})
    assert response.status_code == 400, response.data
    assert not UserEvalMetric.objects.filter(template=composite).exists()


def test_dataset_add_eval_refuses_bad_weights(
    auth_client, dataset, composite, bad_weights
):
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_user_eval/",
        {
            "name": "refusal-eval",
            "template_id": str(composite.id),
            "config": {"mapping": {}},
            WEIGHTS_KEY: bad_weights,
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert not UserEvalMetric.objects.filter(template=composite).exists()


def test_composite_create_refuses_bad_weights(auth_client, children, bad_weights):
    response = auth_client.post(
        "/model-hub/eval-templates/create-composite/",
        {
            "name": "refusal-created",
            "child_template_ids": children,
            "child_weights": bad_weights,
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert not EvalTemplate.no_workspace_objects.filter(name="refusal-created").exists()


@pytest.mark.parametrize("replace_children", [False, True])
def test_composite_update_refuses_bad_weights(
    auth_client, composite, children, bad_weights, replace_children
):
    body = {"child_weights": bad_weights}
    if replace_children:
        body["child_template_ids"] = children
    links = CompositeEvalChild.objects.filter(parent=composite, deleted=False)
    before = sorted(links.values_list("id", "weight"))

    response = auth_client.patch(
        f"/model-hub/eval-templates/{composite.id}/composite/", body, format="json"
    )
    assert response.status_code == 400, response.data
    assert sorted(links.values_list("id", "weight")) == before


CHOICES = {"Good": 1.0, "Bad": 0.0}


@pytest.fixture
def choices_evaluator(template):
    return template(
        "refusal-choices",
        criteria="Rate {{output}}",
        model="gpt-4o-mini",
        output_type_normalized="deterministic",
        choices=list(CHOICES),
        choice_scores=CHOICES,
        config={
            "output": "choices",
            "choices": list(CHOICES),
            "choice_scores": CHOICES,
            "eval_type_id": "CustomPromptEvaluator",
        },
    )


@pytest.mark.parametrize("scores", [None, {}, {"Good": 1.0}])
def test_a_choices_evaluator_keeps_its_choices(auth_client, choices_evaluator, scores):
    url = f"/model-hub/eval-templates/{choices_evaluator.id}/update/"
    response = auth_client.put(url, {"choice_scores": scores}, format="json")
    assert response.status_code == 400, response.data
    choices_evaluator.refresh_from_db()
    assert choices_evaluator.choice_scores == CHOICES
    assert choices_evaluator.config["choice_scores"] == CHOICES

    # An edit that does not name them, or leaves Choices, still saves.
    for body in (
        {"description": "Edited"},
        {"output_type": "pass_fail", "choice_scores": None},
    ):
        response = auth_client.put(url, body, format="json")
        assert response.status_code == 200, response.data


def test_an_evaluator_cannot_become_choices_without_any(auth_client, template):
    pass_fail = template(
        "refusal-pass-fail",
        criteria="Rate {{output}}",
        model="gpt-4o-mini",
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail", "eval_type_id": "CustomPromptEvaluator"},
    )
    response = auth_client.put(
        f"/model-hub/eval-templates/{pass_fail.id}/update/",
        {"output_type": "deterministic"},
        format="json",
    )
    assert response.status_code == 400, response.data
    pass_fail.refresh_from_db()
    assert pass_fail.output_type_normalized == "pass_fail"
