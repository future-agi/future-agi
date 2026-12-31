"""Regression tests for synthetic dataset failure propagation and provider fallback."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from agentic_eval.core.utils.model_config import ModelConfigs
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DatasetStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tasks.develop_dataset import create_synthetic_dataset

pytestmark = [pytest.mark.django_db]


def _seed_running_synthetic_dataset(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name=f"synth-fail-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        synthetic_dataset_config={"num_rows": 2, "columns": []},
        dataset_config={},
    )
    col = Column.no_workspace_objects.create(
        id=uuid.uuid4(),
        name="prompt",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
        status=StatusType.RUNNING.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.column_config = {str(col.id): {"is_visible": True, "is_frozen": None}}
    dataset.save(update_fields=["column_order", "column_config"])
    for idx in range(2):
        row = Row.no_workspace_objects.create(
            id=uuid.uuid4(), dataset=dataset, order=idx
        )
        Cell.no_workspace_objects.create(
            id=uuid.uuid4(),
            dataset=dataset,
            column=col,
            row=row,
            value=None,
            status=CellStatus.RUNNING.value,
        )
    return dataset, col


def test_create_synthetic_dataset_marks_columns_and_cells_failed_on_error(
    auth_client, organization, workspace, user
):
    """When create_synthetic_dataset fails (e.g. missing Vertex credentials),
    columns and cells transition out of RUNNING and get-dataset-table surfaces
    Failed status and the error message."""
    dataset, col = _seed_running_synthetic_dataset(organization, workspace, user)
    validated_data = {
        "dataset": {
            "name": dataset.name,
            "description": "Test synthetic dataset",
            "objective": "Test failure propagation",
            "patterns": [],
        },
        "columns": [
            {"name": "prompt", "data_type": "text", "description": "User prompt"}
        ],
        "num_rows": 10,
    }

    with patch(
        "model_hub.tasks.develop_dataset.SyntheticDataAgent",
        side_effect=ValueError(
            "GOOGLE_APPLICATION_CREDENTIALS environment variable must be set"
        ),
    ):
        with pytest.raises(ValueError, match="GOOGLE_APPLICATION_CREDENTIALS"):
            create_synthetic_dataset._original_func(
                validated_data=validated_data,
                dataset_id=dataset.id,
                organization_id=organization.id,
                creating_synthetic_dataset=True,
                request_uuid=str(uuid.uuid4()),
            )

    col.refresh_from_db()
    assert col.status == StatusType.FAILED.value
    cells = list(Cell.no_workspace_objects.filter(dataset=dataset, deleted=False))
    assert len(cells) == 2
    for cell in cells:
        assert cell.status == CellStatus.ERROR.value
        assert "GOOGLE_APPLICATION_CREDENTIALS" in (cell.value_infos or {}).get(
            "reason", ""
        )

    dataset.refresh_from_db()
    assert "GOOGLE_APPLICATION_CREDENTIALS" in (dataset.dataset_config or {}).get(
        "synthetic_generation_error", ""
    )

    resp = auth_client.get(
        f"/model-hub/develops/{dataset.id}/get-dataset-table/",
        {"current_page_index": 0, "page_size": 30},
    )
    assert resp.status_code == 200, resp.content
    meta = resp.json()["result"]["metadata"]
    assert meta["status"]["dataset_status"] == DatasetStatus.FAILED.value
    assert any(
        "GOOGLE_APPLICATION_CREDENTIALS" in msg for msg in meta["error_messages"]
    )


def test_create_synthetic_dataset_failure_skips_soft_deleted_columns_and_cells(
    organization, workspace, user
):
    """The failure handler only marks live columns and cells as failed; a
    soft-deleted RUNNING column and cell keep their status."""
    dataset, col = _seed_running_synthetic_dataset(organization, workspace, user)
    deleted_col = Column.no_workspace_objects.create(
        id=uuid.uuid4(),
        name="removed",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
        status=StatusType.RUNNING.value,
        deleted=True,
    )
    row = Row.no_workspace_objects.filter(dataset=dataset).first()
    deleted_cell = Cell.no_workspace_objects.create(
        id=uuid.uuid4(),
        dataset=dataset,
        column=deleted_col,
        row=row,
        value=None,
        status=CellStatus.RUNNING.value,
        deleted=True,
    )

    with patch(
        "model_hub.tasks.develop_dataset.SyntheticDataAgent",
        side_effect=ValueError("synthetic agent unavailable"),
    ):
        with pytest.raises(ValueError, match="synthetic agent unavailable"):
            create_synthetic_dataset._original_func(
                validated_data={
                    "dataset": {
                        "name": dataset.name,
                        "description": "Soft-delete scope",
                        "objective": "Failure handler skips deleted rows",
                        "patterns": [],
                    },
                    "columns": [
                        {"name": "prompt", "data_type": "text", "description": "p"}
                    ],
                    "num_rows": 10,
                },
                dataset_id=dataset.id,
                organization_id=organization.id,
                creating_synthetic_dataset=True,
                request_uuid=str(uuid.uuid4()),
            )

    col.refresh_from_db()
    assert col.status == StatusType.FAILED.value
    deleted_col.refresh_from_db()
    assert deleted_col.status == StatusType.RUNNING.value
    deleted_cell.refresh_from_db()
    assert deleted_cell.status == CellStatus.RUNNING.value


def test_create_synthetic_dataset_view_does_not_swallow_dispatch_failure(
    auth_client, organization, workspace, user, monkeypatch
):
    """If task dispatch raises, the create endpoint returns 500 and marks the
    dataset's running columns and cells as failed instead of returning 200."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-openai-key")
    payload = {
        "dataset": {
            "name": f"synth-dispatch-fail-{uuid.uuid4().hex[:8]}",
            "description": "Dispatch failure test",
            "objective": "Verify error response",
            "patterns": "general",
        },
        "columns": [
            {
                "name": "col_a",
                "data_type": "text",
                "description": "A text column",
                "property": "general",
            }
        ],
        "num_rows": 10,
    }

    with patch(
        "model_hub.views.datasets.create.synthetic.create_synthetic_dataset.delay",
        side_effect=RuntimeError("temporal dispatch unavailable"),
    ):
        resp = auth_client.post(
            "/model-hub/develops/create-synthetic-dataset/",
            payload,
            format="json",
        )

    assert resp.status_code == 500, resp.content
    dataset = Dataset.no_workspace_objects.get(name=payload["dataset"]["name"])
    assert (
        Column.no_workspace_objects.filter(
            dataset=dataset, status=StatusType.RUNNING.value
        ).count()
        == 0
    )
    assert (
        Column.no_workspace_objects.filter(
            dataset=dataset, status=StatusType.FAILED.value
        ).count()
        == 1
    )
    assert (
        Cell.no_workspace_objects.filter(
            dataset=dataset, status=CellStatus.ERROR.value
        ).count()
        == 10
    )


def test_resolve_default_sda_model_config_provider_fallback(monkeypatch):
    """SyntheticDataAgent falls back to OpenAI or Anthropic when Vertex AI
    credentials are not configured."""
    from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (
        DEFAULT_SDA_MODEL_CONFIG,
        _resolve_default_sda_model_config,
    )

    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert _resolve_default_sda_model_config() == DEFAULT_SDA_MODEL_CONFIG

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert _resolve_default_sda_model_config() == ModelConfigs.OPENAI_GPT_5_1

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert _resolve_default_sda_model_config() == ModelConfigs.CLAUDE_3_5_SONNET

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/creds.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "my-project")
    assert _resolve_default_sda_model_config() == DEFAULT_SDA_MODEL_CONFIG


def test_regenerate_clears_stale_synthetic_generation_error_and_prevents_old_run_clobber(
    auth_client, organization, workspace, user, monkeypatch
):
    """Regenerating a failed synthetic dataset clears stale failure state and
    prevents a superseded run from overwriting the new run's dataset_config."""
    from model_hub.utils.synthetic_task_manager import SyntheticTaskManager

    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-openai-key")
    dataset, _ = _seed_running_synthetic_dataset(organization, workspace, user)
    dataset.dataset_config = {
        "synthetic_generation_status": "failed",
        "synthetic_generation_error": "Previous run failed",
    }
    dataset.save(update_fields=["dataset_config"])

    old_request_uuid = SyntheticTaskManager().start_task(str(dataset.id))
    payload = {
        "dataset": {
            "name": dataset.name,
            "description": "Retry synthetic dataset",
            "objective": "Verify stale error is cleared",
            "patterns": "general",
        },
        "columns": [
            {
                "name": "prompt",
                "data_type": "text",
                "description": "User prompt",
                "property": "general",
            }
        ],
        "num_rows": 10,
        "regenerate": True,
    }

    with patch(
        "model_hub.views.datasets.create.synthetic.create_synthetic_dataset.apply_async"
    ) as start_mock:
        resp = auth_client.put(
            f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
            payload,
            format="json",
        )

    assert resp.status_code == 200, resp.content
    assert start_mock.call_count == 1
    dataset.refresh_from_db()
    assert "synthetic_generation_error" not in (dataset.dataset_config or {})
    assert "synthetic_generation_status" not in (dataset.dataset_config or {})

    # A superseded run failing late must not overwrite the newer run's clean state.
    with patch(
        "model_hub.tasks.develop_dataset.SyntheticDataAgent",
        side_effect=ValueError("Late failure from replaced run"),
    ):
        with pytest.raises(ValueError, match="Late failure from replaced run"):
            create_synthetic_dataset._original_func(
                validated_data=payload,
                dataset_id=dataset.id,
                organization_id=organization.id,
                creating_synthetic_dataset=True,
                request_uuid=old_request_uuid,
            )

    dataset.refresh_from_db()
    assert "synthetic_generation_error" not in (dataset.dataset_config or {})
    assert "synthetic_generation_status" not in (dataset.dataset_config or {})
