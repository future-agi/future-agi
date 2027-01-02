import json
import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.api_key import SecretModel
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.utils.api_column_request import SECRET_NOT_FOUND_MESSAGE
from model_hub.views.dynamic_columns import (
    ConditionalColumnView,
    add_vector_db_column_async,
)


def _create_dataset(user, workspace, name="Dynamic dataset"):
    dataset = Dataset.no_workspace_objects.create(
        name=name,
        organization=user.organization,
        workspace=workspace,
        user=user,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
    )
    source_column = Column.objects.create(
        name="source_text",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    dataset.column_order = [str(source_column.id)]
    dataset.column_config = {
        str(source_column.id): {"is_visible": True, "is_frozen": None}
    }
    dataset.save(update_fields=["column_order", "column_config"])
    row = Row.objects.create(dataset=dataset, order=1)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=source_column,
        value='{"name": "alpha"}',
    )
    return dataset, source_column, row


def _default_workspace(user):
    ws = Workspace.objects.filter(
        organization=user.organization, is_default=True
    ).first()
    if ws is not None:
        return ws
    return Workspace.objects.create(
        name=f"Default Workspace {uuid.uuid4()}",
        organization=user.organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )


def _create_other_workspace(user):
    return Workspace.objects.create(
        name=f"Sibling Workspace {uuid.uuid4()}",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _create_generated_column(dataset, row, name, source, metadata):
    column = Column.objects.create(
        name=name,
        data_type=DataTypeChoices.TEXT.value,
        source=source,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
        metadata=metadata,
    )
    cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=column,
        value="existing-value",
        value_infos=json.dumps({"kept": True}),
        status=CellStatus.PASS.value,
    )
    return column, cell


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("operation_type", "source_choice", "base_metadata", "extra_config", "task_path"),
    [
        (
            "classify",
            SourceChoices.CLASSIFICATION.value,
            {"labels": ["a", "b"], "language_model_id": "gpt-4o"},
            {"labels": ["a", "b"]},
            "model_hub.views.dynamic_columns.classify_column_async.delay",
        ),
        (
            "extract_entities",
            SourceChoices.EXTRACTED_ENTITIES.value,
            {"instruction": "extract names", "language_model_id": "gpt-4"},
            {"instruction": "extract names"},
            "model_hub.views.dynamic_columns.extract_async.delay",
        ),
        (
            "extract_json",
            SourceChoices.EXTRACTED_JSON.value,
            {"json_key": "name"},
            {"json_key": "name"},
            "model_hub.views.dynamic_columns.extract_json_async.delay",
        ),
        (
            "vector_db",
            SourceChoices.VECTOR_DB.value,
            {
                "sub_type": "pinecone",
                "index_name": "idx",
                "embedding_config": {"type": "huggingface", "model": "owner/model"},
            },
            {},
            "model_hub.views.dynamic_columns.add_vector_db_column_async.delay",
        ),
    ],
)
def test_rerun_rejects_foreign_source_column_before_mutating_state(
    auth_client,
    user,
    operation_type,
    source_choice,
    base_metadata,
    extra_config,
    task_path,
):
    workspace = _default_workspace(user)
    dataset, source_column, row = _create_dataset(user, workspace, name="Primary")
    other_workspace = _create_other_workspace(user)
    _, foreign_column, _ = _create_dataset(user, other_workspace, name="Other")

    metadata = {"column_id": str(source_column.id), **base_metadata}
    if operation_type == "vector_db":
        own_secret = SecretModel.no_workspace_objects.create(
            name="Own Pinecone Key",
            key="own-secret-val",
            organization=user.organization,
            workspace=workspace,
        )
        metadata["api_key"] = str(own_secret.id)

    generated_column, cell = _create_generated_column(
        dataset, row, f"gen_{operation_type}", source_choice, metadata
    )
    original_metadata = dict(generated_column.metadata)

    with patch(task_path) as mock_task:
        response = auth_client.post(
            reverse("rerun-operation", kwargs={"column_id": str(generated_column.id)}),
            data={
                "operation_type": operation_type,
                "config": {"column_id": str(foreign_column.id), **extra_config},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    mock_task.assert_not_called()
    generated_column.refresh_from_db()
    cell.refresh_from_db()
    assert generated_column.metadata == original_metadata
    assert generated_column.status == StatusType.COMPLETED.value
    assert cell.value == "existing-value"
    assert cell.status == CellStatus.PASS.value


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["all", "failed"])
def test_rerun_leaves_cells_of_deleted_rows_as_they_are(auth_client, user, scope):
    """No job finishes the cell of a deleted row, so it must not turn Running."""
    dataset, source_column, row = _create_dataset(user, _default_workspace(user))
    generated_column, cell = _create_generated_column(
        dataset,
        row,
        "json_col",
        SourceChoices.EXTRACTED_JSON.value,
        {"column_id": str(source_column.id), "json_key": "name"},
    )
    deleted_row = Row.objects.create(dataset=dataset, order=2)
    deleted_row_cell = Cell.objects.create(
        dataset=dataset,
        row=deleted_row,
        column=generated_column,
        value="old-value",
        status=CellStatus.ERROR.value,
    )
    Cell.objects.filter(id=cell.id).update(status=CellStatus.ERROR.value)
    # As Save version does it: the row is deleted, its cells stay live.
    deleted_row.delete()

    with patch("model_hub.views.dynamic_columns.extract_json_async.delay") as mock_task:
        response = auth_client.post(
            reverse("rerun-operation", kwargs={"column_id": str(generated_column.id)}),
            data={"operation_type": "extract_json", "scope": scope},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    mock_task.assert_called_once()
    assert mock_task.call_args.kwargs.get("row_ids") == (
        [str(row.id)] if scope == "failed" else None
    )
    cell.refresh_from_db()
    assert cell.status == CellStatus.RUNNING.value
    deleted_row_cell.refresh_from_db()
    assert deleted_row_cell.status == CellStatus.ERROR.value
    assert deleted_row_cell.value == "old-value"


@pytest.mark.django_db
def test_rerun_rejects_deleted_source_column_before_mutating_state(auth_client, user):
    workspace = _default_workspace(user)
    dataset, source_column, row = _create_dataset(user, workspace, name="Primary")
    deleted_column = Column.objects.create(
        name="deleted_source",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
        deleted=True,
    )
    generated_column, cell = _create_generated_column(
        dataset,
        row,
        "json_col",
        SourceChoices.EXTRACTED_JSON.value,
        {"column_id": str(source_column.id), "json_key": "name"},
    )
    original_metadata = dict(generated_column.metadata)

    with patch("model_hub.views.dynamic_columns.extract_json_async.delay") as mock_task:
        response = auth_client.post(
            reverse("rerun-operation", kwargs={"column_id": str(generated_column.id)}),
            data={
                "operation_type": "extract_json",
                "config": {"column_id": str(deleted_column.id), "json_key": "name"},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    mock_task.assert_not_called()
    generated_column.refresh_from_db()
    cell.refresh_from_db()
    assert generated_column.metadata == original_metadata
    assert generated_column.status == StatusType.COMPLETED.value
    assert cell.value == "existing-value"
    assert cell.status == CellStatus.PASS.value


@pytest.mark.django_db
def test_rerun_vector_db_rejects_foreign_api_key_without_mutating(auth_client, user):
    workspace = _default_workspace(user)
    dataset, source_column, row = _create_dataset(user, workspace)
    own_secret = SecretModel.no_workspace_objects.create(
        name="Own Pinecone Key",
        key="own-secret-val",
        organization=user.organization,
        workspace=workspace,
    )
    other_workspace = _create_other_workspace(user)
    other_secret = SecretModel.no_workspace_objects.create(
        name="Other Workspace Key",
        key="other-secret-val",
        organization=user.organization,
        workspace=other_workspace,
    )
    generated_column, cell = _create_generated_column(
        dataset,
        row,
        "retrieval_col",
        SourceChoices.VECTOR_DB.value,
        {
            "column_id": str(source_column.id),
            "sub_type": "pinecone",
            "index_name": "idx",
            "api_key": str(own_secret.id),
            "embedding_config": {"type": "huggingface", "model": "owner/model"},
        },
    )
    original_metadata = dict(generated_column.metadata)

    with patch(
        "model_hub.views.dynamic_columns.add_vector_db_column_async.delay"
    ) as mock_task:
        response = auth_client.post(
            reverse("rerun-operation", kwargs={"column_id": str(generated_column.id)}),
            data={
                "operation_type": "vector_db",
                "config": {"api_key": str(other_secret.id)},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    mock_task.assert_not_called()
    generated_column.refresh_from_db()
    cell.refresh_from_db()
    assert generated_column.metadata == original_metadata
    assert generated_column.status == StatusType.COMPLETED.value
    assert cell.value == "existing-value"
    assert cell.status == CellStatus.PASS.value


@pytest.mark.django_db
def test_rerun_vector_db_revalidates_stored_secret_when_omitted_in_payload(
    auth_client, user
):
    workspace = _default_workspace(user)
    dataset, source_column, row = _create_dataset(user, workspace)
    other_workspace = _create_other_workspace(user)
    other_secret = SecretModel.no_workspace_objects.create(
        name="Other Workspace Key",
        key="other-secret-val",
        organization=user.organization,
        workspace=other_workspace,
    )
    generated_column, cell = _create_generated_column(
        dataset,
        row,
        "retrieval_col_stale_secret",
        SourceChoices.VECTOR_DB.value,
        {
            "column_id": str(source_column.id),
            "sub_type": "pinecone",
            "index_name": "idx",
            "api_key": str(other_secret.id),
            "embedding_config": {"type": "huggingface", "model": "owner/model"},
        },
    )
    original_metadata = dict(generated_column.metadata)

    with patch(
        "model_hub.views.dynamic_columns.add_vector_db_column_async.delay"
    ) as mock_task:
        response = auth_client.post(
            reverse("rerun-operation", kwargs={"column_id": str(generated_column.id)}),
            data={"operation_type": "vector_db", "config": {}},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    mock_task.assert_not_called()
    generated_column.refresh_from_db()
    cell.refresh_from_db()
    assert generated_column.metadata == original_metadata
    assert generated_column.status == StatusType.COMPLETED.value
    assert cell.value == "existing-value"
    assert cell.status == CellStatus.PASS.value


@pytest.mark.django_db
def test_conditional_create_and_rerun_reject_foreign_branch_source_column(
    auth_client, user
):
    workspace = _default_workspace(user)
    dataset, source_column, row = _create_dataset(user, workspace, name="Primary")
    other_workspace = _create_other_workspace(user)
    _, foreign_column, _ = _create_dataset(user, other_workspace, name="Other")

    foreign_branch_config = [
        {
            "condition": "True",
            "branch_node_config": {
                "type": "column_value",
                "config": {"column_id": str(foreign_column.id)},
            },
        }
    ]

    with patch(
        "model_hub.views.dynamic_columns.conditional_column_async.delay"
    ) as mock_task:
        create_response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/conditional-column/",
            data={
                "new_column_name": "cond_foreign",
                "config": foreign_branch_config,
            },
            format="json",
        )

    assert create_response.status_code == status.HTTP_404_NOT_FOUND
    mock_task.assert_not_called()
    assert not Column.objects.filter(dataset=dataset, name="cond_foreign").exists()

    valid_branch_config = [
        {
            "condition": "True",
            "branch_node_config": {
                "type": "column_value",
                "config": {"column_id": str(source_column.id)},
            },
        }
    ]
    cond_col, cell = _create_generated_column(
        dataset,
        row,
        "cond_valid",
        SourceChoices.CONDITIONAL.value,
        {"config": valid_branch_config, "concurrency": 5},
    )
    original_metadata = dict(cond_col.metadata)

    with patch(
        "model_hub.views.dynamic_columns.conditional_column_async.delay"
    ) as mock_task:
        rerun_response = auth_client.post(
            reverse("rerun-operation", kwargs={"column_id": str(cond_col.id)}),
            data={
                "operation_type": "conditional",
                "config": {"config": foreign_branch_config},
            },
            format="json",
        )

    assert rerun_response.status_code == status.HTTP_404_NOT_FOUND
    mock_task.assert_not_called()
    cond_col.refresh_from_db()
    cell.refresh_from_db()
    assert cond_col.metadata == original_metadata
    assert cond_col.status == StatusType.COMPLETED.value
    assert cell.value == "existing-value"
    assert cell.status == CellStatus.PASS.value


@pytest.mark.django_db
def test_conditional_process_branch_refuses_foreign_source_column(user):
    workspace = _default_workspace(user)
    dataset, _, row = _create_dataset(user, workspace, name="Primary")
    other_workspace = _create_other_workspace(user)
    _, foreign_column, _ = _create_dataset(user, other_workspace, name="Other")

    view = ConditionalColumnView()
    value, info = view._process_branch(
        row,
        {
            "branch_node_config": {
                "type": "column_value",
                "config": {"column_id": str(foreign_column.id)},
            }
        },
        org_id=user.organization.id,
    )

    assert value is None
    assert isinstance(info, dict) and "reason" in info


@pytest.mark.django_db
def test_add_vector_db_column_async_marks_cells_error_on_revoked_secret_or_missing_column(
    user,
):
    workspace = _default_workspace(user)
    dataset, source_column, row = _create_dataset(user, workspace, name="Primary")
    other_workspace = _create_other_workspace(user)
    other_secret = SecretModel.no_workspace_objects.create(
        name="Other Workspace Key",
        key="other-secret-val",
        organization=user.organization,
        workspace=other_workspace,
    )
    dest_column = Column.objects.create(
        name="retrieval_async",
        data_type=DataTypeChoices.ARRAY.value,
        source=SourceChoices.VECTOR_DB.value,
        dataset=dataset,
        status=StatusType.RUNNING.value,
    )
    existing_cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=dest_column,
        value=None,
        status=CellStatus.RUNNING.value,
    )

    with patch(
        "model_hub.views.dynamic_columns.AddVectorDBColumnView._query_vector_db"
    ) as mock_query:
        add_vector_db_column_async._original_func(
            {
                "sub_type": "pinecone",
                "index_name": "idx",
                "api_key": str(other_secret.id),
                "embedding_config": {"type": "huggingface", "model": "owner/model"},
            },
            dataset.id,
            1,
            source_column.id,
            user.organization.id,
            dest_column.id,
            workspace.id,
            is_rerun=True,
        )

    mock_query.assert_not_called()
    existing_cell.refresh_from_db()
    dest_column.refresh_from_db()
    assert existing_cell.status == CellStatus.ERROR.value
    assert json.loads(existing_cell.value_infos) == {"reason": SECRET_NOT_FOUND_MESSAGE}
    assert dest_column.status == StatusType.FAILED.value

    # Missing/foreign input column marks cells ERROR instead of leaving RUNNING.
    _, foreign_column, _ = _create_dataset(user, other_workspace, name="Other")
    existing_cell.status = CellStatus.RUNNING.value
    existing_cell.save(update_fields=["status"])
    dest_column.status = StatusType.RUNNING.value
    dest_column.save(update_fields=["status"])

    with patch(
        "model_hub.views.dynamic_columns.AddVectorDBColumnView._query_vector_db"
    ) as mock_query:
        add_vector_db_column_async._original_func(
            {
                "sub_type": "pinecone",
                "index_name": "idx",
                "embedding_config": {"type": "huggingface", "model": "owner/model"},
            },
            dataset.id,
            1,
            foreign_column.id,
            user.organization.id,
            dest_column.id,
            workspace.id,
            is_rerun=True,
        )

    mock_query.assert_not_called()
    existing_cell.refresh_from_db()
    dest_column.refresh_from_db()
    assert existing_cell.status == CellStatus.ERROR.value
    assert "reason" in json.loads(existing_cell.value_infos)
    assert dest_column.status == StatusType.FAILED.value
