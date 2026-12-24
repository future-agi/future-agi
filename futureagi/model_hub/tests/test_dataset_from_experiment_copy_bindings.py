"""A dataset created from an experiment gets its own prompt and eval bindings."""

from __future__ import annotations

import pytest
from rest_framework import status

from model_hub.models.choices import (
    DatasetSourceChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.run_prompt import RunPrompter

pytestmark = pytest.mark.django_db

VIEW_MODULE = "model_hub.views.datasets.create.dataset_from_experiment"


@pytest.fixture(autouse=True)
def usage_allowed(monkeypatch):
    class _FakeLogEntry:
        status = None

        def save(self):
            return None

    monkeypatch.setattr(
        f"{VIEW_MODULE}.log_and_deduct_cost_for_resource_request",
        lambda **kwargs: _FakeLogEntry(),
    )
    monkeypatch.setattr(f"{VIEW_MODULE}.dataset_add_refusal", lambda entry: None)
    monkeypatch.setattr(f"{VIEW_MODULE}.get_recommendations", lambda dataset: {})


def _dataset(name, organization, workspace, user, **fields):
    return Dataset.no_workspace_objects.create(
        name=name, organization=organization, workspace=workspace, user=user, **fields
    )


def _column(dataset, name, source, source_id=None):
    return Column.no_workspace_objects.create(
        dataset=dataset,
        name=name,
        data_type="text",
        source=source.value,
        source_id=source_id,
    )


def _experiment_dataset(name, dataset, snapshot, base_column, output_column, user):
    experiment = ExperimentsTable.no_workspace_objects.create(
        name=f"{name} experiment",
        dataset=dataset,
        snapshot_dataset=snapshot,
        column=base_column,
        status=StatusType.COMPLETED.value,
        prompt_config=[],
        user=user,
    )
    experiment_dataset = ExperimentDatasetTable.no_workspace_objects.create(
        name=f"{name} table",
        experiment=experiment,
        status=StatusType.COMPLETED.value,
    )
    experiment_dataset.columns.add(output_column)
    experiment.experiments_datasets.add(experiment_dataset)
    return experiment_dataset


def _create_dataset(auth_client, experiment_dataset, name, organization):
    response = auth_client.post(
        f"/model-hub/develops/{experiment_dataset.id}/create-dataset/",
        {"name": name, "model_type": "GenerativeLLM"},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    dataset = Dataset.no_workspace_objects.get(name=name, organization=organization)
    columns = Column.no_workspace_objects.filter(dataset=dataset)
    return dataset, {column.name: column for column in columns}


def test_snapshot_prompt_column_is_copied_with_its_prompt(
    auth_client, organization, workspace, user
):
    """A snapshot column names its original column, whose prompt is copied and
    pointed at the new dataset's own input column."""
    source = _dataset("Prompt Copy Source", organization, workspace, user)
    snapshot = _dataset(
        "Prompt Copy Snapshot",
        organization,
        workspace,
        user,
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    source_input = _column(source, "input", SourceChoices.EXPERIMENT)
    source_messages = [{"role": "user", "content": f"Read {{{{{source_input.id}}}}}"}]
    source_prompt = RunPrompter.no_workspace_objects.create(
        dataset=source,
        model="gpt-4o",
        name="Copied Prompt",
        organization=organization,
        workspace=workspace,
        messages=source_messages,
    )
    source_output = _column(
        source, "prompt_out", SourceChoices.RUN_PROMPT, str(source_prompt.id)
    )
    _column(snapshot, "input", SourceChoices.EXPERIMENT, str(source_input.id))
    snapshot_output = _column(
        snapshot, "prompt_out", SourceChoices.RUN_PROMPT, str(source_output.id)
    )
    experiment_dataset = _experiment_dataset(
        "Prompt Copy", source, snapshot, snapshot_output, snapshot_output, user
    )

    dataset, columns = _create_dataset(
        auth_client, experiment_dataset, "Copied Prompt Dataset", organization
    )

    assert set(columns) == {"input", "prompt_out"}
    copied = RunPrompter.no_workspace_objects.get(id=columns["prompt_out"].source_id)
    assert copied.id != source_prompt.id
    assert copied.dataset_id == dataset.id
    assert copied.organization_id == organization.id
    assert copied.workspace_id == workspace.id
    assert copied.messages == [
        {"role": "user", "content": f"Read {{{{{columns['input'].id}}}}}"}
    ]
    source_prompt.refresh_from_db()
    assert source_prompt.messages == source_messages


def test_workspace_eval_binding_is_copied_with_its_mapping(
    auth_client, organization, workspace, user
):
    """The copy gets its own binding, in its workspace and mapped to its column."""
    source = _dataset("Eval Copy Source", organization, workspace, user)
    source_input = _column(source, "input", SourceChoices.EXPERIMENT)
    template = EvalTemplate.no_workspace_objects.create(
        name="eval-copy-template",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
    )
    source_metric = UserEvalMetric.no_workspace_objects.create(
        name="eval-copy-binding",
        dataset=source,
        template=template,
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"output": str(source_input.id)}, "config": {}},
    )
    eval_column = _column(
        source, "eval_out", SourceChoices.EVALUATION, str(source_metric.id)
    )
    experiment_dataset = _experiment_dataset(
        "Eval Copy", source, source, source_input, eval_column, user
    )

    dataset, columns = _create_dataset(
        auth_client, experiment_dataset, "Copied Eval Dataset", organization
    )

    assert set(columns) == {"input", "eval_out"}
    copied = UserEvalMetric.no_workspace_objects.get(id=columns["eval_out"].source_id)
    assert copied.id != source_metric.id
    assert copied.dataset_id == dataset.id
    assert copied.workspace_id == workspace.id
    assert copied.template_id == template.id
    assert copied.config["mapping"] == {"output": str(columns["input"].id)}
    source_metric.refresh_from_db()
    assert source_metric.config["mapping"] == {"output": str(source_input.id)}


@pytest.fixture
def scored_variant(organization, workspace, user):
    """Build a run variant: its answer column and one scored evaluation."""

    def build(mapping, config=None):
        source = _dataset("Variant Source", organization, workspace, user)
        snapshot = _dataset(
            "Variant Snapshot",
            organization,
            workspace,
            user,
            source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
        )
        input_column = _column(snapshot, "input", SourceChoices.OTHERS)
        answer = _column(snapshot, "answer", SourceChoices.EXPERIMENT)
        experiment_dataset = _experiment_dataset(
            "Variant", source, snapshot, input_column, answer, user
        )
        experiment = experiment_dataset.experiment

        def stored(value):
            if isinstance(value, list):
                return [stored(item) for item in value]
            return value.replace("<input>", str(input_column.id))

        template = EvalTemplate.no_workspace_objects.create(
            name="variant-template",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
        )
        metric = UserEvalMetric.no_workspace_objects.create(
            name="variant-binding",
            dataset=snapshot,
            template=template,
            organization=organization,
            workspace=workspace,
            user=user,
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            config={
                "mapping": {key: stored(value) for key, value in mapping.items()},
                "config": {key: stored(value) for key, value in (config or {}).items()},
            },
        )
        experiment.user_eval_template_ids.add(metric)
        score = _column(
            snapshot,
            "score",
            SourceChoices.EXPERIMENT_EVALUATION,
            f"{experiment_dataset.id}-{answer.id}-sourceid-{metric.id}",
        )
        experiment_dataset.columns.add(score)
        row = Row.no_workspace_objects.create(dataset=snapshot, order=0)
        for column, value in (
            (input_column, "question"),
            (answer, "reply"),
            (score, "Passed"),
        ):
            Cell.no_workspace_objects.create(
                dataset=snapshot, column=column, row=row, value=value
            )
        return experiment_dataset, metric

    return build


def _values(dataset):
    cells = Cell.no_workspace_objects.filter(dataset=dataset).select_related("column")
    return {cell.column.name: cell.value for cell in cells}


@pytest.mark.parametrize(
    ("mapping", "copied_mapping"),
    [
        ({"output": "output"}, {"output": "<answer>"}),
        ({"output": "Output", "note": ""}, {"output": "<answer>", "note": ""}),
        ({"text": "<input>.field"}, {"text": "<input>.field"}),
        ({"text": "<input>[0]"}, {"text": "<input>[0]"}),
        ({"parts": ["output", "<input>"]}, {"parts": ["<answer>", "<input>"]}),
    ],
)
def test_variant_eval_reads_the_columns_of_the_copy(
    auth_client, organization, scored_variant, mapping, copied_mapping
):
    experiment_dataset, metric = scored_variant(mapping)

    dataset, columns = _create_dataset(
        auth_client, experiment_dataset, "Variant Dataset", organization
    )

    assert _values(dataset) == {
        "input": "question",
        "answer": "reply",
        "score": "Passed",
    }
    copied = UserEvalMetric.no_workspace_objects.get(id=columns["score"].source_id)
    assert copied.id != metric.id
    assert copied.dataset_id == dataset.id

    def expected(value):
        if isinstance(value, list):
            return [expected(item) for item in value]
        for name in ("input", "answer"):
            value = value.replace(f"<{name}>", str(columns[name].id))
        return value

    assert copied.config["mapping"] == {
        key: expected(value) for key, value in copied_mapping.items()
    }
    # Else the evaluation job scores the source experiment again.
    assert copied.status == StatusType.COMPLETED.value
    assert copied.source_id == ""


def test_variant_eval_inputs_read_the_columns_of_the_copy(
    auth_client, organization, scored_variant
):
    experiment_dataset, _metric = scored_variant({}, {"input": ["{{<input>}}"]})

    _dataset_copy, columns = _create_dataset(
        auth_client, experiment_dataset, "Variant Inputs Dataset", organization
    )

    copied = UserEvalMetric.no_workspace_objects.get(id=columns["score"].source_id)
    assert copied.config["config"]["input"] == [f"{{{{{columns['input'].id}}}}}"]


@pytest.mark.parametrize("removed", [False, True])
def test_variant_scores_are_kept_when_the_eval_cannot_be_copied(
    auth_client, organization, scored_variant, removed
):
    """An evaluation of the prompt text, or one removed since the run."""
    experiment_dataset, metric = scored_variant(
        {"output": "output" if removed else "prompt_chain"}
    )
    if removed:
        metric.delete()

    dataset, columns = _create_dataset(
        auth_client, experiment_dataset, "Variant Scores Dataset", organization
    )

    values = _values(dataset)
    assert values["answer"] == "reply"
    assert values["score"] == "Passed"
    assert columns["score"].source_id is None
    assert not UserEvalMetric.no_workspace_objects.filter(
        dataset=dataset, deleted=False
    ).exists()
    table = auth_client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")
    assert table.status_code == status.HTTP_200_OK, table.content
    names = {column["name"] for column in table.json()["result"]["column_config"]}
    assert "score" in names
