"""Verify synthetic dataset regeneration soft-deletes prior structure cleanly."""

from types import SimpleNamespace

import pandas as pd
import pytest
from rest_framework import status

from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tasks.develop_dataset import create_synthetic_dataset


def _synthetic_payload(name, num_rows=10, columns=None, regenerate=True):
    return {
        "num_rows": num_rows,
        "columns": columns
        or [
            {
                "name": "answer",
                "data_type": "text",
                "description": "Answer",
                "property": "answer",
            }
        ],
        "dataset": {
            "name": name,
            "description": "Dataset",
            "objective": "Generate rows",
            "patterns": "",
        },
        "regenerate": regenerate,
    }


def _allow_entitlements(monkeypatch):
    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )


@pytest.mark.django_db
def test_regenerate_soft_deletes_prior_columns_rows_and_cells(
    auth_client, organization, workspace, user, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-openai-key")
    _allow_entitlements(monkeypatch)
    dataset = Dataset.objects.create(
        name="Regen Soft Delete Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config=_synthetic_payload(
            "Regen Soft Delete Dataset", num_rows=10, regenerate=False
        ),
    )
    old_col = Column.objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    old_row = Row.objects.create(dataset=dataset, order=0)
    old_cell = Cell.objects.create(
        dataset=dataset,
        column=old_col,
        row=old_row,
        value="previous-value",
        status=CellStatus.PASS.value,
    )
    dataset.column_order = [str(old_col.id)]
    dataset.column_config = {str(old_col.id): {"is_visible": True, "is_frozen": None}}
    dataset.save(update_fields=["column_order", "column_config"])

    monkeypatch.setattr(
        "model_hub.views.datasets.create.synthetic.SyntheticTaskManager.operation_regenerate_key",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "model_hub.views.datasets.create.synthetic.SyntheticTaskManager.start_task",
        lambda *args, **kwargs: "req-uuid-1",
    )
    queued = []
    monkeypatch.setattr(
        "model_hub.views.datasets.create.synthetic.create_synthetic_dataset.delay",
        lambda *args, **kwargs: queued.append(kwargs),
    )

    response = auth_client.put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        _synthetic_payload("Regen Soft Delete Dataset", num_rows=10, regenerate=True),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(queued) == 1

    old_col.refresh_from_db()
    old_row.refresh_from_db()
    old_cell.refresh_from_db()
    assert old_col.deleted is True
    assert old_col.deleted_at is not None
    assert old_row.deleted is True
    assert old_row.deleted_at is not None
    assert old_cell.deleted is True
    assert old_cell.deleted_at is not None
    assert old_cell.value == "previous-value"

    active_cols = list(Column.objects.filter(dataset=dataset, deleted=False))
    active_rows = list(Row.objects.filter(dataset=dataset, deleted=False))
    active_cells = list(Cell.objects.filter(dataset=dataset, deleted=False))
    assert len(active_cols) == 1
    assert active_cols[0].id != old_col.id
    assert len(active_rows) == 10
    assert all(r.id != old_row.id for r in active_rows)
    assert len(active_cells) == 10
    assert all(c.id != old_cell.id for c in active_cells)


@pytest.mark.django_db
def test_create_synthetic_dataset_populates_only_active_records_after_soft_delete(
    organization, workspace, user, monkeypatch
):
    dataset = Dataset.objects.create(
        name="Populates Active After Regen",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    deleted_col = Column.objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        deleted=True,
    )
    deleted_row = Row.objects.create(dataset=dataset, order=0, deleted=True)
    deleted_cell = Cell.objects.create(
        dataset=dataset,
        column=deleted_col,
        row=deleted_row,
        value="stale-value",
        status=CellStatus.PASS.value,
        deleted=True,
    )

    active_col = Column.objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        deleted=False,
    )
    active_rows = [
        Row.objects.create(dataset=dataset, order=i, deleted=False) for i in range(2)
    ]
    active_cells = [
        Cell.objects.create(
            dataset=dataset,
            column=active_col,
            row=row,
            value=None,
            status=CellStatus.RUNNING.value,
            deleted=False,
        )
        for row in active_rows
    ]

    class _FakeAgent:
        def __init__(self, **kwargs):
            pass

        def generate_and_validate(self, payload):
            return pd.DataFrame({"answer": ["fresh-0", "fresh-1"]})

        def should_continue(self):
            return True

        def update_current_creation(self, pct):
            pass

    class _FakeRecommender:
        def __init__(self, **kwargs):
            pass

        def recommend_evals(self):
            return {"recommended_evals": []}

    monkeypatch.setattr(
        "model_hub.tasks.develop_dataset.SyntheticDataAgent", _FakeAgent
    )
    monkeypatch.setattr(
        "model_hub.tasks.develop_dataset.EvalRecommender", _FakeRecommender
    )

    class _FakeTaskManager:
        def start_task(self, *args, **kwargs):
            return "req-uuid-2"

        def operation_regenerate_key(self, *args, **kwargs):
            return None

        def __getattr__(self, _name):
            return lambda *args, **kwargs: None

    monkeypatch.setattr(
        "model_hub.tasks.develop_dataset.SyntheticTaskManager", _FakeTaskManager
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )

    payload = _synthetic_payload("Populates Active After Regen", num_rows=2)
    run_task = getattr(
        create_synthetic_dataset, "__wrapped__", create_synthetic_dataset
    )
    run_task(
        validated_data=payload,
        dataset_id=dataset.id,
        organization_id=organization.id,
        creating_synthetic_dataset=False,
        request_uuid="req-uuid-2",
    )

    deleted_cell.refresh_from_db()
    assert deleted_cell.value == "stale-value"
    assert deleted_cell.deleted is True

    for idx, cell in enumerate(active_cells):
        cell.refresh_from_db()
        assert cell.value == f"fresh-{idx}"
        assert cell.status == CellStatus.PASS.value
