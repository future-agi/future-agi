"""Regression tests for HTTP reason column twin resolution and source-rename reuse."""

from types import SimpleNamespace

import pytest

from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.views.eval_runner import EvaluationRunner

pytestmark = pytest.mark.django_db


@pytest.fixture
def http_reason_world(user, workspace):
    org = user.organization
    base_dataset = Dataset.no_workspace_objects.create(
        name="HTTP base dataset",
        organization=org,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    snapshot_dataset = Dataset.no_workspace_objects.create(
        name="HTTP snapshot dataset",
        organization=org,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    row_1 = Row.no_workspace_objects.create(dataset=snapshot_dataset, order=0)
    row_2 = Row.no_workspace_objects.create(dataset=snapshot_dataset, order=1)
    experiment = ExperimentsTable.objects.create(
        name="HTTP experiment",
        dataset=base_dataset,
        snapshot_dataset=snapshot_dataset,
        user=user,
    )
    source = ExperimentDatasetTable.objects.create(
        name="Endpoint A",
        experiment=experiment,
        legacy_prompt_config={"target_type": "http", "order": 0},
    )
    experiment.experiments_datasets.add(source)
    output_col = Column.no_workspace_objects.create(
        name="Endpoint A",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(source.pk),
        dataset=snapshot_dataset,
    )
    source.columns.add(output_col)

    template = EvalTemplate.no_workspace_objects.create(
        name="http-accuracy",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        criteria="Check {{output}}",
        model="gpt-4o-mini",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Check {{output}}",
            "required_keys": ["output"],
            "model": "gpt-4o-mini",
        },
        visible_ui=True,
        output_type_normalized="pass_fail",
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="accuracy",
        template=template,
        dataset=snapshot_dataset,
        organization=org,
        workspace=workspace,
        user=user,
        model="gpt-4o-mini",
        source_id=str(experiment.pk),
        config={"mapping": {"output": "output"}, "reason_column": True},
    )
    experiment.user_eval_template_ids.add(metric)

    score_col = Column.no_workspace_objects.create(
        name=f"{metric.name}-{output_col.name}",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id=f"{source.pk}-{output_col.pk}-sourceid-{metric.pk}",
        dataset=snapshot_dataset,
    )
    canonical_reason = Column.no_workspace_objects.create(
        name=f"{metric.name}-{output_col.name}-reason",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{score_col.pk}-sourceid-{metric.pk}",
        dataset=snapshot_dataset,
    )
    source.columns.add(score_col, canonical_reason)

    evaluator = EvaluationRunner(
        metric.pk,
        experiment_dataset=source,
        column=output_col,
        format_output=True,
    )
    evaluator.user_eval_metric = metric

    return SimpleNamespace(
        base_dataset=base_dataset,
        snapshot_dataset=snapshot_dataset,
        rows=(row_1, row_2),
        experiment=experiment,
        source=source,
        output_col=output_col,
        template=template,
        metric=metric,
        score_col=score_col,
        canonical=canonical_reason,
        evaluator=evaluator,
    )


def _create_twin(world, **overrides):
    values = {
        "name": f"{world.metric.name}-{world.score_col.name}-reason",
        "data_type": DataTypeChoices.TEXT.value,
        "dataset": world.snapshot_dataset,
        "source": SourceChoices.EVALUATION_REASON.value,
        "source_id": f"{world.score_col.pk}-sourceid-{world.metric.pk}",
    }
    values.update(overrides)
    return Column.no_workspace_objects.create(**values)


def _create_cell(world, column, *, row=None, **payload):
    cell = Cell.no_workspace_objects.create(
        dataset=world.snapshot_dataset,
        row=row if row is not None else world.rows[0],
        column=column,
        value=None,
        value_infos=None,
        feedback_info=None,
        column_metadata=None,
    )
    if payload:
        Cell.no_workspace_objects.filter(pk=cell.pk).update(**payload)
    return cell


def _identity_columns(world):
    return list(
        Column.no_workspace_objects.filter(
            dataset=world.snapshot_dataset,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=world.canonical.source_id,
            deleted=False,
        ).order_by("pk")
    )


def _snapshot_records(world):
    datasets = [world.base_dataset.pk, world.snapshot_dataset.pk]
    return {
        "columns": list(
            Column.all_objects.filter(dataset_id__in=datasets).order_by("pk").values()
        ),
        "cells": list(
            Cell.all_objects.filter(column__dataset_id__in=datasets)
            .order_by("pk")
            .values()
        ),
    }


def _invoke_edit(auth_client, world):
    return auth_client.post(
        f"/model-hub/develops/{world.base_dataset.pk}/edit_and_run_user_eval/{world.metric.pk}/",
        {
            "name": world.metric.name,
            "template_id": str(world.template.pk),
            "experiment_id": str(world.experiment.pk),
            "run": False,
            "model": "gpt-4o-mini",
            "config": {"mapping": {"output": "output"}, "reason_column": True},
        },
        format="json",
    )


def _assert_diagnostic(message, columns):
    assert "HTTP reason" in message
    for column in columns:
        assert str(column.pk) in message
        assert column.name in message
    assert "preserv" in message.lower()
    assert "reconcil" in message.lower()
    assert "export" in message.lower()
    assert "retry" in message.lower()


@pytest.mark.parametrize("door", ["worker", "edit"])
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(None, id="no-cells"),
        pytest.param({}, id="null-cell"),
        pytest.param({"value": ""}, id="empty-value-cell"),
        pytest.param(
            {
                "value": None,
                "value_infos": [],
                "feedback_info": {},
                "column_metadata": {},
            },
            id="null-empty-containers",
        ),
        pytest.param(
            {
                "value": "",
                "value_infos": "",
                "feedback_info": "",
                "column_metadata": "",
            },
            id="empty-metadata-strings",
        ),
        pytest.param(
            {
                "value": "preserved deleted value",
                "feedback_info": {"note": "keep"},
                "deleted": True,
            },
            id="deleted-populated-cell",
        ),
    ],
)
def test_empty_historical_twin_is_ignored_without_mutation(
    auth_client, http_reason_world, door, payload
):
    world = http_reason_world
    twin = _create_twin(world)
    _create_cell(world, world.canonical, value="preserved canonical reason")
    if payload is not None:
        _create_cell(world, twin, **payload)
    before = _snapshot_records(world)

    if door == "worker":
        result = world.evaluator._create_reason_column(
            world.snapshot_dataset, "", parent_column=world.score_col
        )
        assert result.pk == world.canonical.pk
    else:
        response = _invoke_edit(auth_client, world)
        assert response.status_code == 200, response.content

    assert _snapshot_records(world) == before
    assert {c.pk for c in _identity_columns(world)} == {world.canonical.pk, twin.pk}


POPULATED_PAYLOADS = [
    pytest.param({"value": "saved reason"}, id="nonempty-value"),
    pytest.param({"value": " "}, id="whitespace-value"),
    pytest.param({"value": "0"}, id="zero-text-value"),
    pytest.param({"value": "false"}, id="false-text-value"),
    pytest.param({"feedback_info": {"note": "keep"}}, id="feedback-object"),
    pytest.param({"value_infos": ["keep"]}, id="value-infos-list"),
    pytest.param({"column_metadata": False}, id="metadata-false"),
    pytest.param({"column_metadata": 0}, id="metadata-zero"),
    pytest.param({"value_infos": "{}"}, id="serialized-object"),
]


@pytest.mark.parametrize("door", ["worker", "edit"])
@pytest.mark.parametrize("payload", POPULATED_PAYLOADS)
def test_populated_historical_twin_refuses_without_mutation(
    auth_client, http_reason_world, door, payload
):
    world = http_reason_world
    twin = _create_twin(world)
    _create_cell(world, twin)  # Earlier empty row must not mask populated row.
    _create_cell(world, twin, row=world.rows[1], **payload)
    columns = _identity_columns(world)
    before = _snapshot_records(world)

    if door == "worker":
        with pytest.raises(ValueError) as exc_info:
            world.evaluator._create_reason_column(
                world.snapshot_dataset, "", parent_column=world.score_col
            )
        message = str(exc_info.value)
    else:
        response = _invoke_edit(auth_client, world)
        assert response.status_code == 400, response.content
        message = response.content.decode()

    _assert_diagnostic(message, columns)
    assert _snapshot_records(world) == before


@pytest.mark.parametrize("door", ["worker", "edit"])
@pytest.mark.parametrize(
    "ambiguity",
    [
        "third-match",
        "duplicate-canonical",
        "wrong-twin-name",
        "wrong-twin-type",
    ],
)
def test_ambiguous_http_reason_identity_refuses(
    auth_client, http_reason_world, door, ambiguity
):
    world = http_reason_world
    twin = _create_twin(world)
    if ambiguity == "third-match":
        _create_twin(world)
    elif ambiguity == "duplicate-canonical":
        Column.no_workspace_objects.filter(pk=twin.pk).update(name=world.canonical.name)
    elif ambiguity == "wrong-twin-name":
        Column.no_workspace_objects.filter(pk=twin.pk).update(name=f"{twin.name}-other")
    else:
        Column.no_workspace_objects.filter(pk=twin.pk).update(
            data_type=DataTypeChoices.JSON.value
        )
    columns = _identity_columns(world)
    before = _snapshot_records(world)

    if door == "worker":
        with pytest.raises(ValueError) as exc_info:
            world.evaluator._create_reason_column(
                world.snapshot_dataset, "", parent_column=world.score_col
            )
        message = str(exc_info.value)
    else:
        response = _invoke_edit(auth_client, world)
        assert response.status_code == 400, response.content
        message = response.content.decode()

    _assert_diagnostic(message, columns)
    assert _snapshot_records(world) == before


def test_single_http_reason_reuses_column_after_source_rename(http_reason_world):
    world = http_reason_world
    world.evaluator.column.name = "Renamed endpoint"
    result = world.evaluator._create_reason_column(
        world.snapshot_dataset, "", parent_column=world.score_col
    )
    assert result.pk == world.canonical.pk
    result.refresh_from_db()
    assert result.name == f"{world.metric.name}-Renamed endpoint-reason"
    assert len(_identity_columns(world)) == 1


def test_resolve_http_reason_twins_routes_reads_to_primary(
    http_reason_world, monkeypatch
):
    from model_hub.services.http_reason_columns import resolve_http_reason_twins
    from tfc import routers

    world = http_reason_world
    twin = _create_twin(world)
    _create_cell(world, twin, value="primary-only populated reason")
    routing = routers.ReadReplicaRouter(opt_in=["Column", "Cell"])
    monkeypatch.setattr(routers, "_replica_configured", lambda: True)
    reads = []
    orig_col_filter = Column.objects.filter
    orig_cell_filter = Cell.objects.filter

    def routed_columns(*args, **kwargs):
        reads.append(("Column", routing.db_for_read(Column)))
        return orig_col_filter(*args, **kwargs)

    def routed_cells(*args, **kwargs):
        reads.append(("Cell", routing.db_for_read(Cell)))
        return orig_cell_filter(*args, **kwargs)

    monkeypatch.setattr(Column.objects, "filter", routed_columns)
    monkeypatch.setattr(Cell.objects, "filter", routed_cells)

    with pytest.raises(ValueError):
        resolve_http_reason_twins(
            {
                "dataset": world.snapshot_dataset,
                "source": SourceChoices.EVALUATION_REASON.value,
                "source_id": world.canonical.source_id,
            },
            canonical_name=world.canonical.name,
            historical_name=twin.name,
        )

    assert ("Column", "default") in reads
    assert ("Cell", "default") in reads
    assert all(selected == "default" for _, selected in reads)
