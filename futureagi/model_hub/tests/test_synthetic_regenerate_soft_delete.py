"""Verify synthetic dataset regeneration soft-deletes prior structure cleanly."""

import threading
from types import SimpleNamespace

import pandas as pd
import pytest
from django.db import connections
from rest_framework import status

from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tasks.develop_dataset import (
    clear_synthetic_generation_error,
    create_synthetic_dataset,
)
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager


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
        "model_hub.views.datasets.create.synthetic.create_synthetic_dataset.apply_async",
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


@pytest.fixture
def finished_cell(db, organization, workspace, user, monkeypatch):
    """The one value of a synthetic dataset that was generated earlier."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-openai-key")
    _allow_entitlements(monkeypatch)
    name = "Generated Earlier Dataset"
    dataset = Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config=_synthetic_payload(name, regenerate=False),
    )
    column = Column.objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(column.id)]
    dataset.save(update_fields=["column_order"])
    return Cell.objects.create(
        dataset=dataset,
        column=column,
        row=Row.objects.create(dataset=dataset, order=0),
        value="earlier value",
        status=CellStatus.PASS.value,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [RuntimeError("the job queue is down"), TimeoutError("the job queue is slow")],
)
def test_regenerate_that_cannot_start_keeps_the_dataset(
    auth_client, finished_cell, monkeypatch, error
):
    cell = finished_cell
    dataset, column, row = cell.dataset, cell.column, cell.row
    config = dataset.synthetic_dataset_config
    queued = []

    def job_queue_is_down(*, kwargs, dispatch_timeout_seconds):
        # The dataset is locked meanwhile, so the wait has an end.
        assert dispatch_timeout_seconds == 10
        queued.append(kwargs)
        raise error

    monkeypatch.setattr(
        "model_hub.views.datasets.create.synthetic.create_synthetic_dataset.apply_async",
        job_queue_is_down,
    )

    response = auth_client.put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        _synthetic_payload(dataset.name),
        format="json",
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert len(queued) == 1
    active = {"dataset": dataset, "deleted": False}
    assert list(Column.objects.filter(**active)) == [column]
    assert list(Row.objects.filter(**active)) == [row]
    assert list(Cell.objects.filter(**active)) == [cell]
    cell.refresh_from_db()
    assert (cell.value, cell.status) == ("earlier value", CellStatus.PASS.value)
    dataset.refresh_from_db()
    assert dataset.column_order == [str(column.id)]
    assert dataset.synthetic_dataset_config == config

    # The page shows the rows, not a generation that never started; a job that
    # was accepted after all stops.
    manager = SyntheticTaskManager()
    assert manager.get_task_info(str(dataset.id)) is None
    assert manager.operation_regenerate_key(str(dataset.id), "get") is False
    assert manager.is_cancelled(str(dataset.id), queued[0]["request_uuid"])


@pytest.mark.django_db(transaction=True)
def test_a_job_faster_than_the_commit_waits_for_the_new_rows(
    auth_client, finished_cell, monkeypatch
):
    dataset = finished_cell.dataset
    values_seen = []
    finished_early = []
    jobs = []

    def start(*, kwargs, **_options):
        def job():
            try:
                # The first write step of create_synthetic_dataset.
                clear_synthetic_generation_error(
                    kwargs["dataset_id"], kwargs["request_uuid"]
                )
                cells = Cell.no_workspace_objects.filter(
                    dataset_id=kwargs["dataset_id"], deleted=False
                )
                values_seen.extend(cells.values_list("value", flat=True))
            finally:
                connections.close_all()

        jobs.append(threading.Thread(target=job))
        jobs[0].start()
        jobs[0].join(1)
        finished_early.append(not jobs[0].is_alive())

    monkeypatch.setattr(
        "model_hub.views.datasets.create.synthetic.create_synthetic_dataset.apply_async",
        start,
    )

    response = auth_client.put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        _synthetic_payload(dataset.name),
        format="json",
    )
    jobs[0].join(10)

    assert response.status_code == status.HTTP_200_OK
    assert finished_early == [False]
    assert values_seen == [None] * 10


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
