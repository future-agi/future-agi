"""Tests ensuring RerunOperationView rejects plain and mismatched columns."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.django_db


def _build_dataset_with_columns(
    organization, workspace, user, *, target_source, target_metadata=None
):
    dataset = Dataset.no_workspace_objects.create(
        name=f"rerun-guard-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    source_column = Column.objects.create(
        name="source_input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
    )
    target_column = Column.objects.create(
        name="target_col",
        data_type=DataTypeChoices.TEXT.value,
        source=target_source,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
        metadata={} if target_metadata is None else target_metadata,
    )
    dataset.column_order = [str(source_column.id), str(target_column.id)]
    dataset.column_config = {
        str(source_column.id): {"is_visible": True, "is_frozen": None},
        str(target_column.id): {"is_visible": True, "is_frozen": None},
    }
    dataset.save(update_fields=["column_order", "column_config"])

    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(2)]
    for i, row in enumerate(rows):
        Cell.objects.create(
            dataset=dataset,
            column=source_column,
            row=row,
            value=f'{{"answer": "src-{i}"}}',
            status=CellStatus.PASS.value,
        )
        Cell.objects.create(
            dataset=dataset,
            column=target_column,
            row=row,
            value=f"user-value-{i}",
            value_infos={"kept": i},
            status=CellStatus.PASS.value,
        )
    return dataset, source_column, target_column, rows


def _operation_config(operation_type: str, source_column_id: str) -> dict:
    if operation_type == "classify":
        return {
            "column_id": source_column_id,
            "labels": ["positive", "negative"],
            "language_model_id": "gpt-4o",
        }
    if operation_type == "extract_entities":
        return {
            "column_id": source_column_id,
            "instruction": "Extract names",
            "language_model_id": "gpt-4o",
        }
    if operation_type == "extract_json":
        return {"column_id": source_column_id, "json_key": "answer"}
    if operation_type == "execute_code":
        return {"code": "def run(row): return 'overwritten'"}
    if operation_type == "conditional":
        return {
            "config": [
                {
                    "branch_type": "else",
                    "condition": "",
                    "branch_node_config": {
                        "type": "extract_json",
                        "config": {
                            "column_id": source_column_id,
                            "json_key": "answer",
                        },
                    },
                }
            ]
        }
    if operation_type == "vector_db":
        return {
            "column_id": source_column_id,
            "sub_type": "pinecone",
            "index_name": "idx",
            "embedding_config": {"type": "huggingface", "model": "owner/model"},
        }
    if operation_type == "api_call":
        return {
            "url": "https://example.com/api",
            "method": "GET",
            "output_type": "string",
        }
    raise AssertionError(f"Unhandled operation_type: {operation_type}")


_OPERATION_TASKS = [
    ("classify", "model_hub.views.dynamic_columns.classify_column_async.delay"),
    ("extract_entities", "model_hub.views.dynamic_columns.extract_async.delay"),
    ("extract_json", "model_hub.views.dynamic_columns.extract_json_async.delay"),
    ("execute_code", "model_hub.views.dynamic_columns.execute_python_code_async.delay"),
    ("conditional", "model_hub.views.dynamic_columns.conditional_column_async.delay"),
    ("vector_db", "model_hub.views.dynamic_columns.add_vector_db_column_async.delay"),
    ("api_call", "model_hub.views.dynamic_columns.add_api_column_async.delay"),
]


@pytest.mark.parametrize(("operation_type", "task_path"), _OPERATION_TASKS)
def test_rerun_operation_rejects_plain_user_column_without_overwriting_cells(
    auth_client, organization, workspace, user, operation_type, task_path
):
    _, source_column, plain_column, _ = _build_dataset_with_columns(
        organization, workspace, user, target_source=SourceChoices.OTHERS.value
    )
    url = reverse("rerun-operation", kwargs={"column_id": str(plain_column.id)})
    payload = {
        "operation_type": operation_type,
        "config": _operation_config(operation_type, str(source_column.id)),
    }

    with (
        override_settings(
            CUSTOM_CODE_COLUMNS_ENABLED=True,
            CUSTOM_CODE_EVALS_PAUSED=False,
        ),
        patch(task_path) as mock_task,
    ):
        response = auth_client.post(url, data=payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "not created by a dynamic operation" in str(response.data).lower()
    mock_task.assert_not_called()

    plain_column.refresh_from_db()
    assert plain_column.source == SourceChoices.OTHERS.value
    assert plain_column.metadata == {}
    assert plain_column.status == StatusType.COMPLETED.value
    assert list(
        Cell.objects.filter(column=plain_column, deleted=False)
        .order_by("row__order")
        .values_list("value", "value_infos", "status")
    ) == [
        ("user-value-0", {"kept": 0}, CellStatus.PASS.value),
        ("user-value-1", {"kept": 1}, CellStatus.PASS.value),
    ]


@pytest.mark.parametrize(
    "non_op_source",
    [
        SourceChoices.EVALUATION.value,
        SourceChoices.EVALUATION_REASON.value,
        SourceChoices.RUN_PROMPT.value,
        SourceChoices.ANNOTATION_LABEL.value,
        SourceChoices.EXPERIMENT.value,
    ],
)
def test_rerun_operation_rejects_non_operation_column_sources(
    auth_client, organization, workspace, user, non_op_source
):
    _, source_column, column, _ = _build_dataset_with_columns(
        organization, workspace, user, target_source=non_op_source
    )
    url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})
    payload = {
        "operation_type": "extract_json",
        "config": _operation_config("extract_json", str(source_column.id)),
    }

    with patch("model_hub.views.dynamic_columns.extract_json_async.delay") as task:
        response = auth_client.post(url, data=payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "not created by a dynamic operation" in str(response.data).lower()
    task.assert_not_called()

    column.refresh_from_db()
    assert column.metadata == {}
    assert column.status == StatusType.COMPLETED.value
    assert list(
        Cell.objects.filter(column=column, deleted=False)
        .order_by("row__order")
        .values_list("value", "status")
    ) == [
        ("user-value-0", CellStatus.PASS.value),
        ("user-value-1", CellStatus.PASS.value),
    ]


@pytest.mark.parametrize(
    ("column_source", "requested_operation", "task_path"),
    [
        (
            SourceChoices.CLASSIFICATION.value,
            "extract_json",
            "model_hub.views.dynamic_columns.extract_json_async.delay",
        ),
        (
            SourceChoices.EXTRACTED_JSON.value,
            "api_call",
            "model_hub.views.dynamic_columns.add_api_column_async.delay",
        ),
    ],
)
def test_rerun_operation_rejects_mismatched_dynamic_operation_type(
    auth_client,
    organization,
    workspace,
    user,
    column_source,
    requested_operation,
    task_path,
):
    original_metadata = {"existing": "config"}
    _, source_column, column, _ = _build_dataset_with_columns(
        organization,
        workspace,
        user,
        target_source=column_source,
        target_metadata=original_metadata,
    )
    url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})
    payload = {
        "operation_type": requested_operation,
        "config": _operation_config(requested_operation, str(source_column.id)),
    }

    with patch(task_path) as mock_task:
        response = auth_client.post(url, data=payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert requested_operation in str(response.data)
    assert column_source in str(response.data)
    mock_task.assert_not_called()

    column.refresh_from_db()
    assert column.metadata == original_metadata
    assert column.status == StatusType.COMPLETED.value
    assert list(
        Cell.objects.filter(column=column, deleted=False)
        .order_by("row__order")
        .values_list("value", "status")
    ) == [
        ("user-value-0", CellStatus.PASS.value),
        ("user-value-1", CellStatus.PASS.value),
    ]


def test_rerun_operation_rejects_plain_column_for_failed_scope_and_selected_rows(
    auth_client, organization, workspace, user
):
    _, source_column, plain_column, rows = _build_dataset_with_columns(
        organization, workspace, user, target_source=SourceChoices.OTHERS.value
    )
    url = reverse("rerun-operation", kwargs={"column_id": str(plain_column.id)})
    base_config = _operation_config("extract_json", str(source_column.id))

    with patch("model_hub.views.dynamic_columns.extract_json_async.delay") as task:
        failed_resp = auth_client.post(
            url,
            data={
                "operation_type": "extract_json",
                "scope": "failed",
                "config": base_config,
            },
            format="json",
        )
        selected_resp = auth_client.post(
            url,
            data={
                "operation_type": "extract_json",
                "row_ids": [str(rows[0].id)],
                "config": base_config,
            },
            format="json",
        )

    assert failed_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert selected_resp.status_code == status.HTTP_400_BAD_REQUEST
    task.assert_not_called()
    plain_column.refresh_from_db()
    assert plain_column.metadata == {}
    assert list(
        Cell.objects.filter(column=plain_column, deleted=False)
        .order_by("row__order")
        .values_list("value", "status")
    ) == [
        ("user-value-0", CellStatus.PASS.value),
        ("user-value-1", CellStatus.PASS.value),
    ]


def test_rerun_operation_allows_column_matching_its_operation_source(
    auth_client, organization, workspace, user
):
    _, source_column, op_column, _ = _build_dataset_with_columns(
        organization,
        workspace,
        user,
        target_source=SourceChoices.EXTRACTED_JSON.value,
        target_metadata={},
    )
    op_column.metadata = {
        "column_id": str(source_column.id),
        "json_key": "answer",
        "concurrency": 5,
    }
    op_column.save(update_fields=["metadata"])

    url = reverse("rerun-operation", kwargs={"column_id": str(op_column.id)})
    with patch("model_hub.views.dynamic_columns.extract_json_async.delay") as task:
        response = auth_client.post(
            url, data={"operation_type": "extract_json"}, format="json"
        )

    assert response.status_code == status.HTTP_200_OK
    task.assert_called_once()
