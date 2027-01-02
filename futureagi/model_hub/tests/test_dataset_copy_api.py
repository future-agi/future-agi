from copy import deepcopy
from unittest.mock import Mock

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.services import dataset_service
from model_hub.services.dataset_config_copy import copy_dataset_config
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.row_activity_writes import RowActivityQuerySet


class _SuccessfulResourceCallLog:
    status = "created"

    def save(self):
        return None


@pytest.fixture
def dataset_factory(organization, workspace):
    def create_dataset(name, *, target_workspace=workspace):
        dataset = Dataset.objects.create(
            name=name,
            organization=organization,
            workspace=target_workspace,
        )
        input_column = Column.objects.create(
            name="input",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        output_column = Column.objects.create(
            name="output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        dataset.column_order = [str(input_column.id), str(output_column.id)]
        dataset.column_config = {
            str(input_column.id): {"is_visible": True},
            str(output_column.id): {"is_visible": True},
        }
        dataset.save()
        return dataset, input_column, output_column

    return create_dataset


def add_row(dataset, values, order=0):
    row = Row.objects.create(dataset=dataset, order=order)
    for column, value in values.items():
        Cell.objects.create(
            dataset=dataset,
            column=column,
            row=row,
            value=value,
        )
    return row


@pytest.mark.django_db
def test_duplicate_rows_rejects_other_workspace_dataset(
    auth_client, organization, user, dataset_factory
):
    other_workspace = Workspace.objects.create(
        name="Other Dataset Copy Workspace",
        organization=organization,
        created_by=user,
    )
    dataset, input_column, _output_column = dataset_factory(
        "Other workspace duplicate source",
        target_workspace=other_workspace,
    )
    row = add_row(dataset, {input_column: "outside"}, order=0)

    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate-rows/",
        {"row_ids": [str(row.id)], "num_copies": 1},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 1


@pytest.mark.django_db
def test_duplicate_rows_rejects_rows_outside_target_dataset(
    auth_client, dataset_factory
):
    dataset, input_column, _output_column = dataset_factory("Duplicate target")
    other_dataset, other_input_column, _other_output = dataset_factory(
        "Duplicate outside row"
    )
    add_row(dataset, {input_column: "inside"}, order=0)
    other_row = add_row(other_dataset, {other_input_column: "outside"}, order=0)

    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate-rows/",
        {"row_ids": [str(other_row.id)], "num_copies": 1},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 1


@pytest.mark.django_db
def test_merge_appends_rows_after_target_dataset_order(auth_client, dataset_factory):
    source_dataset, source_input, source_output = dataset_factory("Merge source")
    target_dataset, target_input, target_output = dataset_factory("Merge target")
    source_row = add_row(
        source_dataset,
        {source_input: "source input", source_output: "source output"},
        order=0,
    )
    add_row(target_dataset, {target_input: "target 10", target_output: "target"}, 10)
    add_row(target_dataset, {target_input: "target 0", target_output: "target"}, 0)

    response = auth_client.post(
        f"/model-hub/datasets/{source_dataset.id}/merge/",
        {
            "target_dataset_id": str(target_dataset.id),
            "row_ids": [str(source_row.id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["rows_added"] == 1
    copied_row = (
        Row.objects.filter(dataset=target_dataset, deleted=False)
        .order_by("-order")
        .first()
    )
    assert copied_row.order == 11
    copied_input = Cell.objects.get(row=copied_row, column=target_input)
    assert copied_input.value == "source input"


@pytest.mark.django_db
def test_add_rows_from_existing_rejects_columns_outside_source_or_target(
    auth_client, dataset_factory
):
    source_dataset, source_input, _source_output = dataset_factory(
        "Existing rows source"
    )
    target_dataset, target_input, _target_output = dataset_factory(
        "Existing rows target"
    )
    outside_dataset, outside_input, _outside_output = dataset_factory(
        "Existing rows outside"
    )
    add_row(source_dataset, {source_input: "source"}, order=0)

    bad_source_response = auth_client.post(
        f"/model-hub/develops/{target_dataset.id}/add_rows_from_existing_dataset/",
        {
            "source_dataset_id": str(source_dataset.id),
            "column_mapping": {
                str(outside_input.id): str(target_input.id),
            },
        },
        format="json",
    )
    bad_target_response = auth_client.post(
        f"/model-hub/develops/{target_dataset.id}/add_rows_from_existing_dataset/",
        {
            "source_dataset_id": str(source_dataset.id),
            "column_mapping": {
                str(source_input.id): str(outside_input.id),
            },
        },
        format="json",
    )

    assert bad_source_response.status_code == status.HTTP_400_BAD_REQUEST
    assert bad_target_response.status_code == status.HTTP_400_BAD_REQUEST
    assert Row.objects.filter(dataset=target_dataset, deleted=False).count() == 0


@pytest.mark.django_db
def test_add_rows_from_existing_rejects_other_workspace_source(
    auth_client, organization, user, dataset_factory
):
    other_workspace = Workspace.objects.create(
        name="Other Existing Rows Workspace",
        organization=organization,
        created_by=user,
    )
    source_dataset, source_input, _source_output = dataset_factory(
        "Other workspace existing source",
        target_workspace=other_workspace,
    )
    target_dataset, target_input, _target_output = dataset_factory(
        "Existing rows target"
    )
    add_row(source_dataset, {source_input: "outside"}, order=0)

    response = auth_client.post(
        f"/model-hub/develops/{target_dataset.id}/add_rows_from_existing_dataset/",
        {
            "source_dataset_id": str(source_dataset.id),
            "column_mapping": {
                str(source_input.id): str(target_input.id),
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert Row.objects.filter(dataset=target_dataset, deleted=False).count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("num_rows", "expected_values"),
    [
        (2, ["row 0", "row 1"]),
        (10, ["row 0", "row 1", "row 2"]),
        (None, ["row 0", "row 1", "row 2"]),
    ],
)
def test_add_rows_from_existing_imports_first_num_rows_by_order(
    auth_client, dataset_factory, monkeypatch, num_rows, expected_values
):
    source_dataset, source_input, _source_output = dataset_factory(
        "Existing rows limit source"
    )
    target_dataset, target_input, _target_output = dataset_factory(
        "Existing rows limit target"
    )
    # Created out of order so the import has to follow ``order``.
    add_row(source_dataset, {source_input: "row 2"}, order=2)
    add_row(source_dataset, {source_input: "row 0"}, order=0)
    add_row(source_dataset, {source_input: "row 1"}, order=1)
    add_row(target_dataset, {target_input: "already here"}, order=0)
    usage_calls = []

    def record_usage(*args, **kwargs):
        usage_calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        "model_hub.views.datasets.add_rows.existing_dataset."
        "log_and_deduct_cost_for_resource_request",
        record_usage,
    )
    payload = {
        "source_dataset_id": str(source_dataset.id),
        "column_mapping": {str(source_input.id): str(target_input.id)},
    }
    if num_rows is not None:
        payload["num_rows"] = num_rows

    response = auth_client.post(
        f"/model-hub/develops/{target_dataset.id}/add_rows_from_existing_dataset/",
        payload,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["rows_added"] == len(expected_values)
    assert [kwargs["config"] for _args, kwargs in usage_calls] == [
        {"total_rows": len(expected_values) + 1}
    ]
    imported_rows = Row.objects.filter(
        dataset=target_dataset, deleted=False, order__gt=0
    ).order_by("order")
    assert [
        Cell.objects.get(row=row, column=target_input).value for row in imported_rows
    ] == expected_values


@pytest.mark.django_db
@pytest.mark.parametrize("select_all", [True, False])
def test_merge_keeps_the_row_order_of_the_source(
    auth_client, dataset_factory, select_all
):
    source_dataset, source_input, _source_output = dataset_factory("Ordered source")
    target_dataset, target_input, _target_output = dataset_factory("Ordered target")
    rows = {
        value: add_row(source_dataset, {source_input: value}, order=order)
        for value, order in [("second", 1), ("first", 0), ("third", 2)]
    }
    add_row(target_dataset, {target_input: "existing"}, order=0)
    selection = (
        {"selected_all_rows": True}
        if select_all
        else {"row_ids": [str(rows[value].id) for value in ("third", "first")]}
    )

    response = auth_client.post(
        f"/model-hub/datasets/{source_dataset.id}/merge/",
        {"target_dataset_id": str(target_dataset.id), **selection},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    merged = ["first", "second", "third"] if select_all else ["first", "third"]
    assert list(
        Cell.objects.filter(column=target_input)
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == ["existing", *merged]


@pytest.mark.django_db
@pytest.mark.parametrize("select_all", [True, False])
def test_duplicate_rows_keeps_the_row_order(auth_client, dataset_factory, select_all):
    dataset, input_column, _output_column = dataset_factory("Ordered duplicate")
    rows = {
        value: add_row(dataset, {input_column: value}, order=order)
        for value, order in [("second", 1), ("first", 0), ("third", 2)]
    }
    selection = (
        {"selected_all_rows": True}
        if select_all
        else {"row_ids": [str(rows[value].id) for value in ("third", "first")]}
    )

    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate-rows/",
        {"num_copies": 2, **selection},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    copied = ["first", "second", "third"] if select_all else ["first", "third"]
    assert list(
        Cell.objects.filter(column=input_column)
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == ["first", "second", "third", *(v for v in copied for _ in range(2))]


@pytest.mark.django_db
def test_merge_copies_only_the_rows_the_source_had_when_it_started(
    auth_client, dataset_factory, monkeypatch
):
    source_dataset, source_input, _source_output = dataset_factory("Growing source")
    target_dataset, target_input, _target_output = dataset_factory("Growing target")
    add_row(source_dataset, {source_input: "first"}, order=0)
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    )
    bulk_create = RowActivityQuerySet.bulk_create

    def add_a_source_row_first(self, *args, **kwargs):
        if self.model is Row:
            add_row(source_dataset, {source_input: "later"}, order=1)
        return bulk_create(self, *args, **kwargs)

    monkeypatch.setattr(RowActivityQuerySet, "bulk_create", add_a_source_row_first)

    response = auth_client.post(
        f"/model-hub/datasets/{source_dataset.id}/merge/",
        {"target_dataset_id": str(target_dataset.id), "selected_all_rows": True},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert list(
        Cell.objects.filter(column=target_input).values_list("value", flat=True)
    ) == ["first"]


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["copy", "merge", "duplicate"])
def test_an_append_that_fails_part_way_adds_no_rows(
    auth_client, dataset_factory, monkeypatch, action
):
    source_dataset, source_input, _source_output = dataset_factory("Failed copy source")
    target_dataset, target_input, _target_output = dataset_factory("Failed copy target")
    add_row(source_dataset, {source_input: "source"}, order=0)
    add_row(target_dataset, {target_input: "kept"}, order=0)
    for module in ("datasets.add_rows.existing_dataset", "develop_dataset"):
        monkeypatch.setattr(
            f"model_hub.views.{module}.log_and_deduct_cost_for_resource_request", None
        )
    path, payload = {
        "copy": (
            f"develops/{target_dataset.id}/add_rows_from_existing_dataset",
            {
                "source_dataset_id": str(source_dataset.id),
                "column_mapping": {str(source_input.id): str(target_input.id)},
            },
        ),
        "merge": (
            f"datasets/{source_dataset.id}/merge",
            {"target_dataset_id": str(target_dataset.id), "selected_all_rows": True},
        ),
        "duplicate": (
            f"datasets/{target_dataset.id}/duplicate-rows",
            {"selected_all_rows": True},
        ),
    }[action]
    bulk_create = RowActivityQuerySet.bulk_create

    def fail_on_cells(self, *args, **kwargs):
        if self.model is Cell:
            raise RuntimeError("cells could not be saved")
        return bulk_create(self, *args, **kwargs)

    monkeypatch.setattr(RowActivityQuerySet, "bulk_create", fail_on_cells)

    response = auth_client.post(f"/model-hub/{path}/", payload, format="json")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert Row.objects.filter(dataset=target_dataset).count() == 1


@pytest.mark.django_db
def test_add_rows_from_existing_rejects_num_rows_below_one(
    auth_client, dataset_factory
):
    source_dataset, source_input, _source_output = dataset_factory(
        "Existing rows zero source"
    )
    target_dataset, target_input, _target_output = dataset_factory(
        "Existing rows zero target"
    )
    add_row(source_dataset, {source_input: "source"}, order=0)

    response = auth_client.post(
        f"/model-hub/develops/{target_dataset.id}/add_rows_from_existing_dataset/",
        {
            "source_dataset_id": str(source_dataset.id),
            "column_mapping": {str(source_input.id): str(target_input.id)},
            "num_rows": 0,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert Row.objects.filter(dataset=target_dataset, deleted=False).count() == 0


@pytest.mark.django_db
def test_duplicate_dataset_rejects_other_workspace_before_usage_charge(
    auth_client, organization, user, dataset_factory, monkeypatch
):
    other_workspace = Workspace.objects.create(
        name="Other Duplicate Dataset Workspace",
        organization=organization,
        created_by=user,
    )
    dataset, input_column, _output_column = dataset_factory(
        "Other workspace duplicate dataset",
        target_workspace=other_workspace,
    )
    add_row(dataset, {input_column: "outside"}, order=0)
    usage_calls = []

    def record_usage(*args, **kwargs):
        usage_calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        record_usage,
    )

    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate/",
        {"name": "Should not be created", "row_ids": []},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert usage_calls == []


@pytest.mark.django_db
def test_duplicate_dataset_rejects_rows_outside_source_before_usage_or_creation(
    auth_client, organization, dataset_factory, monkeypatch
):
    source_dataset, input_column, _output_column = dataset_factory(
        "Duplicate dataset source"
    )
    outside_dataset, outside_input, _outside_output = dataset_factory(
        "Duplicate dataset outside"
    )
    add_row(source_dataset, {input_column: "inside"}, order=0)
    outside_row = add_row(outside_dataset, {outside_input: "outside"}, order=0)
    usage_calls = []

    def record_usage(*args, **kwargs):
        usage_calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        record_usage,
    )

    response = auth_client.post(
        f"/model-hub/datasets/{source_dataset.id}/duplicate/",
        {
            "name": "Should not duplicate outside rows",
            "row_ids": [str(outside_row.id)],
            "selected_all_rows": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert usage_calls == []
    assert not Dataset.objects.filter(
        name="Should not duplicate outside rows",
        organization=organization,
        deleted=False,
    ).exists()


@pytest.mark.django_db
def test_clone_dataset_rejects_other_workspace_before_usage_charge(
    auth_client, organization, user, dataset_factory, monkeypatch
):
    other_workspace = Workspace.objects.create(
        name="Other Clone Dataset Workspace",
        organization=organization,
        created_by=user,
    )
    dataset, input_column, _output_column = dataset_factory(
        "Other workspace clone dataset",
        target_workspace=other_workspace,
    )
    add_row(dataset, {input_column: "outside"}, order=0)
    usage_calls = []

    def record_usage(*args, **kwargs):
        usage_calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        record_usage,
    )

    response = auth_client.post(
        f"/model-hub/develops/clone-dataset/{dataset.id}/",
        {"new_dataset_name": "Should not be cloned"},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert usage_calls == []


@pytest.mark.django_db
def test_add_as_new_rejects_other_workspace_before_usage_charge(
    auth_client, organization, user, dataset_factory, monkeypatch
):
    other_workspace = Workspace.objects.create(
        name="Other Add As New Workspace",
        organization=organization,
        created_by=user,
    )
    dataset, input_column, _output_column = dataset_factory(
        "Other workspace add as new",
        target_workspace=other_workspace,
    )
    add_row(dataset, {input_column: "outside"}, order=0)
    usage_calls = []

    def record_usage(*args, **kwargs):
        usage_calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        record_usage,
    )

    response = auth_client.post(
        "/model-hub/develops/add-as-new/",
        {
            "dataset_id": str(dataset.id),
            "name": "Should not be created",
            "columns": {str(input_column.id): "input copy"},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert usage_calls == []


@pytest.mark.django_db
def test_add_as_new_rejects_duplicate_name_before_usage_charge(
    auth_client, organization, dataset_factory, monkeypatch
):
    dataset, input_column, _output_column = dataset_factory("Add as new duplicate name")
    add_row(dataset, {input_column: "source"}, order=0)
    usage_calls = []

    def record_usage(*args, **kwargs):
        usage_calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        record_usage,
    )

    response = auth_client.post(
        "/model-hub/develops/add-as-new/",
        {
            "dataset_id": str(dataset.id),
            "name": dataset.name,
            "columns": {str(input_column.id): "input copy"},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert usage_calls == []
    assert (
        Dataset.objects.filter(
            name=dataset.name,
            organization=organization,
            deleted=False,
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_add_as_new_rejects_columns_outside_source_before_usage_or_creation(
    auth_client, organization, dataset_factory, monkeypatch
):
    source_dataset, input_column, _output_column = dataset_factory("Add as new source")
    outside_dataset, outside_input, _outside_output = dataset_factory(
        "Add as new outside"
    )
    add_row(source_dataset, {input_column: "inside"}, order=0)
    add_row(outside_dataset, {outside_input: "outside"}, order=0)
    usage_calls = []

    def record_usage(*args, **kwargs):
        usage_calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        record_usage,
    )

    response = auth_client.post(
        "/model-hub/develops/add-as-new/",
        {
            "dataset_id": str(source_dataset.id),
            "name": "Should not add as new",
            "columns": {str(outside_input.id): "outside copy"},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert usage_calls == []
    assert not Dataset.objects.filter(
        name="Should not add as new",
        organization=organization,
        deleted=False,
    ).exists()


@pytest.fixture
def recommended(monkeypatch):
    """The datasets a model was asked about; no model answers in this test."""
    names = []
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.get_recommendations",
        lambda dataset: names.append(dataset.name),
    )
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        lambda *args, **kwargs: _SuccessfulResourceCallLog(),
    )
    return names


def _left_behind(name):
    return Dataset.all_objects.filter(name=name).exists()


def _experiment_run(dataset, answer_column, base_column):
    experiment = ExperimentsTable.no_workspace_objects.create(
        name=f"{dataset.name} experiment",
        dataset=dataset,
        column=base_column,
        status=StatusType.COMPLETED.value,
        prompt_config=[],
    )
    run = ExperimentDatasetTable.no_workspace_objects.create(
        name="Plain bot", experiment=experiment, status=StatusType.COMPLETED.value
    )
    run.columns.add(answer_column)
    experiment.experiments_datasets.add(run)
    return run


def _add_as_new(auth_client, source, column, name):
    return auth_client.post(
        "/model-hub/develops/add-as-new/",
        {
            "dataset_id": str(source.id),
            "name": name,
            "columns": {str(column.id): "answer"},
        },
        format="json",
    )


def _mark_importing(dataset, monkeypatch):
    dataset.dataset_config = {
        "file_processing_status": "creating_cells",
        "file_processing_attempt_id": "current",
    }
    dataset.save(update_fields=["dataset_config"])

    def unexpected_copy(*args, **kwargs):
        pytest.fail("Refuse the import before validation, usage or writes")

    monkeypatch.setattr(
        "model_hub.validators.dataset_validators.validate_dataset_name_unique",
        unexpected_copy,
    )
    for name in (
        "merged_rows_refusal",
        "log_and_deduct_cost_for_resource_request",
        "lock_dataset_for_append",
    ):
        monkeypatch.setattr(f"model_hub.views.develop_dataset.{name}", unexpected_copy)


def _assert_import_conflict(response):
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "dataset_processing"
    assert response.json()["message"] == (
        "Dataset import is still processing. Try again after it completes."
    )
    assert response["Retry-After"] == "2"


@pytest.mark.django_db
@pytest.mark.parametrize("source_kind", ["dataset", "experiment", "snapshot"])
def test_add_as_new_refuses_import_before_creating_a_copy(
    auth_client, dataset_factory, recommended, monkeypatch, source_kind
):
    dataset, question, answer = dataset_factory("Import source")
    add_row(dataset, {answer: "partial"})
    source = dataset
    if source_kind == "experiment":
        source = _experiment_run(dataset, answer, question)
    elif source_kind == "snapshot":
        original, base, _ = dataset_factory("Original")
        source = _experiment_run(original, answer, base)
        source.experiment.snapshot_dataset = dataset
        source.experiment.save(update_fields=["snapshot_dataset"])
    _mark_importing(dataset, monkeypatch)

    response = _add_as_new(auth_client, source, answer, "New copy")

    _assert_import_conflict(response)
    assert not _left_behind("New copy")
    assert recommended == []


@pytest.mark.django_db
@pytest.mark.parametrize("importing", ["source", "target"])
def test_merge_refuses_import_before_appending_rows(
    auth_client, dataset_factory, monkeypatch, importing
):
    source, question, _ = dataset_factory("Merge source")
    target, existing, _ = dataset_factory("Merge target")
    add_row(source, {question: "partial"})
    original = add_row(target, {existing: "keep"})
    _mark_importing(source if importing == "source" else target, monkeypatch)

    response = auth_client.post(
        f"/model-hub/datasets/{source.id}/merge/",
        {"target_dataset_id": str(target.id), "selected_all_rows": True},
        format="json",
    )

    _assert_import_conflict(response)
    assert Row.objects.get(dataset=target) == original
    assert Cell.objects.get(dataset=target).value == "keep"


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["add-as-new", "merge"])
@pytest.mark.parametrize("completed", [False, True], ids=["idle", "completed"])
def test_ready_datasets_copy_the_saved_cells(
    auth_client, dataset_factory, recommended, operation, completed
):
    source, question, _ = dataset_factory("Ready source")
    row = add_row(source, {question: "saved"})
    if completed:
        source.dataset_config = {
            "file_processing_status": "completed",
            "file_processing_attempt_id": "finished",
        }
        source.save(update_fields=["dataset_config"])

    if operation == "add-as-new":
        response = _add_as_new(auth_client, source, question, "Ready copy")
        assert response.status_code == status.HTTP_200_OK, response.content
        copied_id = response.json()["result"]["dataset_id"]
    else:
        target, _, _ = dataset_factory("Ready target")
        target.dataset_config = source.dataset_config
        target.save(update_fields=["dataset_config"])
        response = auth_client.post(
            f"/model-hub/datasets/{source.id}/merge/",
            {"target_dataset_id": str(target.id), "row_ids": [str(row.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["rows_added"] == 1
        copied_id = target.id

    assert Cell.objects.get(dataset_id=copied_id).value == "saved"


@pytest.mark.django_db
def test_a_run_that_cannot_be_copied_leaves_no_dataset_behind(
    auth_client, dataset_factory, recommended
):
    """Experiments made today have no base column, and the copy needs one."""
    dataset, _input_column, answer = dataset_factory("Endpoint comparison")
    add_row(dataset, {answer: "Hello"})
    run = _experiment_run(dataset, answer, base_column=None)

    response = _add_as_new(auth_client, run, answer, "Copy of a run")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert not _left_behind("Copy of a run")
    assert recommended == []


@pytest.mark.django_db
def test_a_run_of_an_older_experiment_still_copies(
    auth_client, dataset_factory, recommended
):
    dataset, input_column, answer = dataset_factory("Prompt comparison")
    add_row(dataset, {answer: "Hello"})
    run = _experiment_run(dataset, answer, base_column=input_column)

    response = _add_as_new(auth_client, run, answer, "Copy of an older run")

    assert response.status_code == status.HTTP_200_OK, response.content
    copied = Cell.objects.get(dataset_id=response.json()["result"]["dataset_id"])
    assert (copied.column.name, copied.value) == ("answer", "Hello")
    assert recommended == ["Copy of an older run"]


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["add-as-new", "clone-dataset"])
def test_a_copy_that_fails_on_a_later_row_leaves_nothing_behind(
    auth_client, dataset_factory, recommended, monkeypatch, route
):
    dataset, input_column, _output_column = dataset_factory("Copied source")
    add_row(dataset, {input_column: "first"}, order=0)
    add_row(dataset, {input_column: "second"}, order=1)

    def copy(name):
        path, body = {
            "add-as-new": (
                "add-as-new/",
                {
                    "dataset_id": str(dataset.id),
                    "name": name,
                    "columns": {str(input_column.id): "question"},
                },
            ),
            "clone-dataset": (
                f"clone-dataset/{dataset.id}/",
                {"new_dataset_name": name},
            ),
        }[route]
        return auth_client.post(f"/model-hub/develops/{path}", body, format="json")

    whole = copy("Whole copy")
    assert whole.status_code == status.HTTP_200_OK, whole.content
    values = Cell.objects.filter(dataset_id=whole.json()["result"]["dataset_id"])
    assert set(values.values_list("value", flat=True)) == {"first", "second"}

    write_cells = RowActivityQuerySet.bulk_create
    written = []

    def fail_on_the_second_row(self, *args, **kwargs):
        written.append(True)
        if len(written) == 2:
            raise RuntimeError("The database is gone")
        return write_cells(self, *args, **kwargs)

    monkeypatch.setattr(RowActivityQuerySet, "bulk_create", fail_on_the_second_row)
    failed = copy("Half a copy")

    assert failed.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert len(written) == 2
    assert not _left_behind("Half a copy")


def test_copy_dataset_config_resets_only_top_level_import_and_media_keys():
    source = {
        "schema": {"fields": ["file_processing_status"]},
        "settings": {"file_processing_status": "custom"},
        "file_processing": True,
        "other_file_processing_error": "keep",
        "file_media_dispatch_status": "failed",
        "file_media_dispatch_attempts": 3,
        "file_media_dispatch_last_error_class": "TimeoutError",
        "file_media_dispatch_future_key": True,
        "file_processing_status": "failed",
        "file_processing_attempt_id": "attempt",
        "file_processing_workflow_id": "workflow",
        "file_processing_error": "old error",
        "file_processing_queued_at": "queued",
        "file_processing_started_at": "started",
        "file_processing_completed_at": "completed",
        "file_processing_failed_at": "failed",
        "file_processing_rows_written": 8,
        "file_processing_future_key": {"value": "temporary"},
    }
    before = deepcopy(source)
    copied = copy_dataset_config(source)
    assert copied == {
        "schema": {"fields": ["file_processing_status"]},
        "settings": {"file_processing_status": "custom"},
        "file_processing": True,
        "other_file_processing_error": "keep",
        "file_processing_status": "completed",
    }
    copied["schema"]["fields"].append("answer")
    assert source == before


def test_copy_recognizes_import_metadata_even_without_a_status():
    assert copy_dataset_config({"file_processing_rows_written": 0}) == {
        "file_processing_status": "completed"
    }


def test_nested_import_keys_and_media_alone_do_not_mark_a_file_import():
    settings = {
        "file_processing_error": "custom",
        "file_media_dispatch_status": "custom",
    }
    config = {"settings": settings, "file_media_dispatch_status": "pending"}
    copied = copy_dataset_config(config)
    assert copied == {"settings": settings}
    assert copied["settings"] is not settings


@pytest.mark.parametrize("config", [None, [], "old value", 42])
def test_copy_dataset_config_handles_non_objects(config):
    assert copy_dataset_config(config) == {}


def _completed_file_settings() -> dict[str, object]:
    return {
        "dataset_source_local": True,
        "original_filename": "questions.csv",
        "file_url": "uploads/questions.csv",
        "synthetic_generation_error": "previous failure",
        "environment": {"labels": ["test"]},
        "file_processing_status": "completed",
    }


@pytest.fixture
def imported_source(dataset_factory):
    source, question, answer = dataset_factory("Imported source")
    add_row(source, {question: "hello"})
    source.dataset_config = {
        **_completed_file_settings(),
        "file_processing_attempt_id": "finished",
        "file_processing_workflow_id": "old workflow",
        "file_processing_rows_written": 1,
        "file_processing_error": "old error",
        "file_processing_completed_at": "yesterday",
        "file_media_dispatch_status": "failed",
        "file_media_dispatch_attempts": 3,
        "file_media_dispatch_last_error_class": "TimeoutError",
    }
    source.save(update_fields=["dataset_config"])
    return source, question, answer


def _assert_copy_settings(source, copied_id, before, expected):
    copied = Dataset.no_workspace_objects.get(pk=copied_id)
    assert copied.dataset_config == expected
    row = Row.no_workspace_objects.get(dataset=copied)
    assert Cell.no_workspace_objects.get(dataset=copied, row=row).value == "hello"
    assert source.dataset_config == before
    source.refresh_from_db()
    assert source.dataset_config == before


@pytest.mark.django_db
def test_clone_leaves_source_unchanged_and_recommends_for_copy(
    auth_client, imported_source, recommended
):
    source, _, _ = imported_source
    before = deepcopy(source.dataset_config)
    response = auth_client.post(
        f"/model-hub/develops/clone-dataset/{source.id}/",
        {"new_dataset_name": "Cloned questions"},
        format="json",
    )
    assert response.status_code == 200, response.content
    assert recommended == ["Cloned questions"]
    copied_id = response.json()["result"]["dataset_id"]
    _assert_copy_settings(source, copied_id, before, _completed_file_settings())

    progress = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{copied_id}/"
    )
    assert progress.status_code == status.HTTP_200_OK, progress.content
    result = progress.json()["result"]
    assert result["processing_status"] == "completed"
    assert result["is_completed"] is True
    assert result["is_processing"] is False
    assert result["error_message"] is None
    assert result["media_dispatch_status"] is None
    assert result["media_processing_message"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "recommendations, error_type",
    [
        ({"recommended_evals": None}, "TypeError"),
        ({"recommended_evals": []}, "RuntimeError"),
    ],
)
def test_clone_returns_the_saved_copy_when_recommendations_fail(
    auth_client, imported_source, monkeypatch, recommendations, error_type
):
    source, _, _ = imported_source
    before = deepcopy(source.dataset_config)
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        lambda *args, **kwargs: _SuccessfulResourceCallLog(),
    )
    recommender = Mock()
    recommender.return_value.recommend_evals.return_value = recommendations
    monkeypatch.setattr("model_hub.views.utils.utils.EvalRecommender", recommender)
    monkeypatch.setattr(
        "model_hub.views.utils.utils.save_from_job",
        Mock(side_effect=RuntimeError("private failure detail")),
    )
    logger = Mock()
    monkeypatch.setattr("model_hub.views.develop_dataset.logger", logger)

    response = _copy_via_api(auth_client, source, "clone")

    assert response.status_code == status.HTTP_200_OK, response.content
    copied = Dataset.no_workspace_objects.get(
        workspace=source.workspace, name="API clone"
    )
    assert response.json()["result"]["dataset_id"] == str(copied.id)
    _assert_copy_settings(source, copied.id, before, _completed_file_settings())
    recommender.assert_called_once_with(dataset_id=copied.id)
    logger.warning.assert_called_once_with(
        "dataset_clone_recommendations_failed",
        dataset_id=str(copied.id),
        error_type=error_type,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config, expected_calls",
    [
        (None, ["Legacy clone"]),
        (["legacy"], ["Legacy clone"]),
        ({}, ["Legacy clone"]),
        ({"eval_recommendations": None}, ["Legacy clone"]),
        ({"eval_recommendations": []}, []),
        ({"eval_recommendations": ["existing"]}, []),
    ],
)
def test_clone_recommends_only_for_missing_or_null_recommendations(
    auth_client, dataset_factory, recommended, config, expected_calls
):
    source, _, _ = dataset_factory("Legacy source")
    source.dataset_config = config
    source.save(update_fields=["dataset_config"])
    response = auth_client.post(
        f"/model-hub/develops/clone-dataset/{source.id}/",
        {"new_dataset_name": "Legacy clone"},
        format="json",
    )
    assert response.status_code == 200, response.content
    copied = Dataset.objects.get(pk=response.json()["result"]["dataset_id"])
    assert copied.dataset_config == (config if isinstance(config, dict) else {})
    assert recommended == expected_calls
    source.refresh_from_db()
    assert source.dataset_config == config


@pytest.mark.django_db
@pytest.mark.parametrize("from_file", [True, False])
def test_snapshot_copies_settings_without_import_history(imported_source, from_file):
    source, question, answer = imported_source
    expected = _completed_file_settings()
    if not from_file:
        expected = {"environment": {"labels": ["test"]}}
        source.dataset_config = {**expected, "file_media_dispatch_status": "failed"}
        source.save(update_fields=["dataset_config"])
    before = deepcopy(source.dataset_config)
    run = _experiment_run(source, answer, question)
    snapshot, _, _ = create_dataset_snapshot(source, run.experiment)
    snapshot.dataset_config["environment"]["labels"].append("snapshot")
    _assert_copy_settings(source, snapshot.id, before, expected)


def _copy_via_api(client, source, operation):
    if operation == "clone":
        return client.post(
            f"/model-hub/develops/clone-dataset/{source.id}/",
            {"new_dataset_name": "API clone"},
            format="json",
        )
    return client.post(
        f"/model-hub/datasets/{source.id}/duplicate/",
        {"name": "API duplicate", "selected_all_rows": True},
        format="json",
    )


def _copy_via_service(source, user, operation):
    if operation == "clone":
        return dataset_service.clone_dataset(
            source_dataset_id=source.id,
            new_name="Service clone",
            organization=source.organization,
            workspace=source.workspace,
            user=user,
        )
    return dataset_service.duplicate_dataset(
        dataset_id=source.id,
        name="Service duplicate",
        row_ids=[],
        organization=source.organization,
        workspace=source.workspace,
        user=user,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["clone", "duplicate"])
@pytest.mark.parametrize(
    "state, tracking",
    [
        pytest.param(
            "queued",
            {"file_processing_workflow_id": "queued-workflow"},
            id="queued-workflow-only",
        ),
        ("queued", {"file_processing_attempt_id": "current"}),
        ("processing", {"file_processing_attempt_id": "current"}),
        ("creating_cells", {"file_processing_attempt_id": "current"}),
        ("retrying", {"file_processing_attempt_id": "current"}),
    ],
)
def test_copy_refuses_active_import_before_usage_name_check_or_creation(
    auth_client,
    dataset_factory,
    user,
    recommended,
    monkeypatch,
    operation,
    state,
    tracking,
):
    source, _, _ = dataset_factory("Pending import")
    source.dataset_config = {"file_processing_status": state, **tracking}
    source.save(update_fields=["dataset_config"])
    before = deepcopy(source.dataset_config)
    monkeypatch.setattr(
        "model_hub.services.file_import_state._describe_import_workflow_status",
        lambda workflow_id: "running",
    )

    def unexpected_copy(*args, **kwargs):
        pytest.fail("Refuse the import before quota, name checks or creation")

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        unexpected_copy,
    )
    monkeypatch.setattr(dataset_service, "_check_resource_limit", unexpected_copy)
    monkeypatch.setattr(
        "model_hub.validators.dataset_validators.validate_dataset_name_unique",
        unexpected_copy,
    )
    monkeypatch.setattr(Dataset.objects, "create", unexpected_copy)

    response = _copy_via_api(auth_client, source, operation)
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "dataset_processing"
    assert response["Retry-After"] == "2"

    error = _copy_via_service(source, user, operation)
    assert isinstance(error, dataset_service.ServiceError)
    assert error.code == "CONFLICT"
    assert error.message == response.json()["message"]
    assert not _left_behind(f"API {operation}")
    assert not _left_behind(f"Service {operation}")
    assert recommended == []
    source.refresh_from_db()
    assert source.dataset_config == before


@pytest.fixture(params=["api", "service"])
def successful_copy(request, auth_client, user, recommended, monkeypatch):
    monkeypatch.setattr(dataset_service, "_check_resource_limit", lambda *a, **kw: True)

    def copy(source, operation):
        if request.param == "service":
            result = _copy_via_service(source, user, operation)
            assert not isinstance(result, dataset_service.ServiceError), result
            return result["dataset_id"]

        response = _copy_via_api(auth_client, source, operation)
        assert response.status_code == status.HTTP_200_OK, response.content
        key = "dataset_id" if operation == "clone" else "new_dataset_id"
        return response.json()["result"][key]

    return copy


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["clone", "duplicate"])
@pytest.mark.parametrize(
    "state, tracking",
    [
        ("failed", {"file_processing_attempt_id": "last-attempt"}),
        ("failed", {"file_processing_workflow_id": "failed-workflow"}),
        ("completed", {"file_processing_attempt_id": "finished"}),
        ("completed", {"file_processing_workflow_id": "finished-workflow"}),
        ("queued", {}),
        ("processing", {}),
        ("creating_cells", {}),
        ("retrying", {}),
        ("failed", {}),
        (
            "failed",
            {"file_processing_attempt_id": " ", "file_processing_workflow_id": 1},
        ),
        (
            "queued",
            {"file_processing_attempt_id": 1, "file_processing_workflow_id": " "},
        ),
    ],
)
def test_copy_accepts_failed_completed_and_untracked_imports(
    imported_source, successful_copy, monkeypatch, operation, state, tracking
):
    source, _, _ = imported_source
    config = source.dataset_config
    del config["file_processing_attempt_id"]
    del config["file_processing_workflow_id"]
    config["file_processing_status"] = state
    config.update(tracking)
    source.save(update_fields=["dataset_config"])
    before = deepcopy(config)

    def unexpected_refusal(*args, **kwargs):
        pytest.fail("Only active tracked imports need a readiness check")

    monkeypatch.setattr(
        "model_hub.views.utils.dataset_readiness.dataset_import_refusal",
        unexpected_refusal,
    )
    copied_id = successful_copy(source, operation)
    expected = {} if operation == "duplicate" else _completed_file_settings()
    _assert_copy_settings(source, copied_id, before, expected)


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["clone", "duplicate"])
def test_copy_without_an_import_does_not_gain_a_status(
    dataset_factory, successful_copy, operation
):
    source, question, _ = dataset_factory("Plain source")
    add_row(source, {question: "hello"})
    settings = {"environment": {"labels": ["test"]}}
    source.dataset_config = {**settings, "file_media_dispatch_status": "failed"}
    source.save(update_fields=["dataset_config"])
    before = deepcopy(source.dataset_config)

    copied_id = successful_copy(source, operation)

    expected = {} if operation == "duplicate" else settings
    _assert_copy_settings(source, copied_id, before, expected)


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["clone", "duplicate"])
def test_copy_proceeds_when_a_queued_workflow_has_terminated(
    organization, workspace, successful_copy, monkeypatch, operation
):
    source = Dataset.objects.create(
        name="Stopped upload",
        organization=organization,
        workspace=workspace,
        dataset_config={
            "original_filename": "questions.csv",
            "file_processing_status": "queued",
            "file_processing_workflow_id": "stopped-workflow",
        },
    )
    monkeypatch.setattr(
        "model_hub.services.file_import_state._describe_import_workflow_status",
        lambda workflow_id: "terminated",
    )
    copied_id = successful_copy(source, operation)
    source.refresh_from_db()
    assert isinstance(source.dataset_config, dict)
    assert source.dataset_config["file_processing_status"] == "failed"
    copied = Dataset.no_workspace_objects.get(pk=copied_id)
    if operation == "duplicate":
        assert copied.dataset_config == {}
    else:
        assert copied.dataset_config == {
            "original_filename": "questions.csv",
            "file_processing_status": "completed",
        }
