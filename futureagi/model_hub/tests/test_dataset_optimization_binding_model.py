import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from tfc.temporal.dataset_optimization.activities import (
    _prepare_dataset_execution_data,
)

EXPECTED_EVAL_KEYS = {
    "eval_template_id",
    "eval_template_name",
    "description",
    "criteria",
    "template_config",
    "config",
    "mapping",
    "model",
    "binding_model",
    "eval_type_id",
    "output_type",
    "required_keys",
    "output_type_normalized",
    "choice_scores",
    "pass_threshold",
    "eval_config_id",
    "eval_name",
}


@pytest.fixture
def organization(db):
    return Organization.objects.create(name="Dataset Opt Binding Model Org")


@pytest.fixture
def user(db, organization):
    return User.objects.create_user(
        email="dataset-opt-binding@example.com",
        password="testpassword123",
        name="Dataset Opt Binding User",
        organization=organization,
    )


@pytest.fixture
def workspace(db, organization, user):
    return Workspace.objects.create(
        name="Default Workspace",
        organization=organization,
        is_default=True,
        created_by=user,
    )


@pytest.fixture
def dataset_with_row(db, organization, workspace):
    dataset = Dataset.objects.create(
        name="Dataset Opt Binding Model Dataset",
        organization=organization,
        workspace=workspace,
    )
    column = Column.objects.create(
        name="Prompt Output",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        column=column,
        row=row,
        value="sample output",
        status=CellStatus.PASS.value,
    )
    return dataset, column


@pytest.fixture
def eval_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="dataset-opt-binding-template",
        organization=organization,
        workspace=workspace,
        description="Template description",
        criteria="Evaluate {{output}}",
        model="model-a",
        config={"eval_type_id": "llm", "output": "binary"},
    )


def _create_metric(organization, workspace, dataset, eval_template, *, model):
    return UserEvalMetric.no_workspace_objects.create(
        name="Dataset Binding Eval",
        organization=organization,
        workspace=workspace,
        template=eval_template,
        dataset=dataset,
        model=model,
        config={"config": {"rule": "strict"}, "mapping": {"output": "output"}},
    )


@pytest.mark.django_db
@pytest.mark.parametrize("binding_model", [None, ""])
def test_binding_without_model_keeps_empty_binding_model_and_template_model(
    organization, workspace, dataset_with_row, eval_template, binding_model
):
    dataset, column = dataset_with_row
    metric = _create_metric(
        organization, workspace, dataset, eval_template, model=binding_model
    )

    execution_data = _prepare_dataset_execution_data(
        column, dataset, [metric], "Answer {{Prompt Output}}"
    )

    assert len(execution_data["call_executions"]) == 1
    eval_configs = execution_data["call_executions"][0]["evaluations"]
    assert len(eval_configs) == 1
    eval_entry = eval_configs[0]
    assert "binding_model" in eval_entry
    assert eval_entry["binding_model"] == binding_model
    assert eval_entry["model"] == "model-a"


@pytest.mark.django_db
def test_binding_with_model_sets_both_binding_model_and_model(
    organization, workspace, dataset_with_row, eval_template
):
    dataset, column = dataset_with_row
    metric = _create_metric(
        organization, workspace, dataset, eval_template, model="model-m"
    )

    execution_data = _prepare_dataset_execution_data(
        column, dataset, [metric], "Answer {{Prompt Output}}"
    )

    eval_entry = execution_data["call_executions"][0]["evaluations"][0]
    assert eval_entry["binding_model"] == "model-m"
    assert eval_entry["model"] == "model-m"


@pytest.mark.django_db
def test_archived_rows_are_not_optimized_on(dataset_with_row):
    dataset, column = dataset_with_row
    live = Row.objects.get(dataset=dataset)
    archived = Row.objects.create(
        dataset=dataset, order=1, metadata={"status": "archived"}
    )
    Cell.objects.create(dataset=dataset, column=column, row=archived, value="bad")

    execution_data = _prepare_dataset_execution_data(
        column, dataset, [], "Answer {{Prompt Output}}"
    )

    (call,) = execution_data["call_executions"]
    assert call["call_execution_id"] == str(live.id)


@pytest.mark.django_db
def test_evaluation_dict_adds_only_binding_model_key(
    organization, workspace, dataset_with_row, eval_template
):
    dataset, column = dataset_with_row
    metric = _create_metric(
        organization, workspace, dataset, eval_template, model="model-m"
    )

    execution_data = _prepare_dataset_execution_data(
        column, dataset, [metric], "Answer {{Prompt Output}}"
    )

    eval_entry = execution_data["call_executions"][0]["evaluations"][0]
    assert set(eval_entry.keys()) == EXPECTED_EVAL_KEYS
    assert eval_entry["eval_template_id"] == str(eval_template.id)
    assert eval_entry["eval_template_name"] == eval_template.name
    assert eval_entry["eval_config_id"] == str(metric.id)
    assert eval_entry["eval_name"] == "Dataset Binding Eval"
    assert eval_entry["config"] == {"rule": "strict"}
    assert eval_entry["mapping"] == {"output": "output"}
