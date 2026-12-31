"""Appending synthetic rows adds rows and changes nothing that is already there."""

from datetime import timedelta
from types import SimpleNamespace

import pandas as pd
import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tasks import develop_dataset as tasks

pytestmark = pytest.mark.django_db

VIEWS = "model_hub.views.datasets.add_rows.synthetic"


class _UsageEntry:
    def __init__(self, entry_status):
        self.status = entry_status

    def save(self):
        return None


@pytest.fixture
def allowed(monkeypatch):
    """The plan allows synthetic data; the charged row counts are recorded."""
    charged = []
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-openai-key")
    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )

    def charge(*args, **kwargs):
        charged.append(kwargs["config"]["total_rows"])
        return _UsageEntry("success")

    monkeypatch.setattr(f"{VIEWS}.log_and_deduct_cost_for_resource_request", charge)
    return charged


@pytest.fixture
def queued(monkeypatch):
    jobs = []
    monkeypatch.setattr(f"{VIEWS}.generate_new_rows.delay", lambda *a: jobs.append(a))
    return jobs


@pytest.fixture
def grid(organization, workspace, user):
    """Three rows; a generated column, a hand-made one and a finished evaluation."""
    config = {
        "num_rows": 10,
        "columns": [{"name": "question", "data_type": "text"}],
        "dataset": {"name": "Support questions"},
    }
    dataset = Dataset.objects.create(
        name="Support questions",
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config=config,
    )
    sources = {
        "question": SourceChoices.OTHERS.value,
        "notes": SourceChoices.OTHERS.value,
        "Tone": SourceChoices.EVALUATION.value,
    }
    columns = {
        name: Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=source,
        )
        for name, source in sources.items()
    }
    dataset.column_order = [str(column.id) for column in columns.values()]
    dataset.save(update_fields=["column_order"])
    for order in range(3):
        row = Row.objects.create(dataset=dataset, order=order)
        for name, column in columns.items():
            Cell.objects.create(
                dataset=dataset, column=column, row=row, value=f"{name} {order}"
            )
    return SimpleNamespace(dataset=dataset, columns=columns)


def _payload(num_rows=10, columns=("question",), **extra):
    return {
        "num_rows": num_rows,
        "columns": [
            {
                "name": name,
                "data_type": "text",
                "description": "A question",
                "property": {"min_length": 5},
            }
            for name in columns
        ],
        "dataset": {
            "name": "Support questions",
            "description": "Questions",
            "objective": "",
            "patterns": "",
        },
        **extra,
    }


def _append(client, dataset, payload):
    return client.post(
        f"/model-hub/develops/{dataset.id}/add_synthetic_data/", payload, format="json"
    )


def _stored(dataset, row_ids=None):
    """Every stored field that an append must leave as it is."""
    dataset.refresh_from_db()
    rows = Row.no_workspace_objects.filter(dataset=dataset)
    cells = Cell.no_workspace_objects.filter(dataset=dataset)
    if row_ids is not None:
        rows, cells = rows.filter(id__in=row_ids), cells.filter(row_id__in=row_ids)
    return {
        "config": dataset.synthetic_dataset_config,
        "order": dataset.column_order,
        "columns": sorted(
            Column.no_workspace_objects.filter(dataset=dataset).values_list(
                "id", "name", "data_type", "source", "status", "deleted"
            )
        ),
        "rows": sorted(rows.values_list("id", "order", "deleted", "metadata")),
        "cells": sorted(
            cells.values_list("id", "row_id", "column_id", "value", "status", "deleted")
        ),
    }


def _run(job, monkeypatch, frame=None, error=None):
    """Run the queued job with a generator that answers ``frame`` or raises."""
    seen = {}

    class Agent:
        def __init__(self, **kwargs):
            pass

        def generate_and_validate(self, payload):
            seen.update(payload)
            if error is not None:
                raise error
            return frame

    monkeypatch.setattr(tasks, "SyntheticDataAgent", Agent)
    run = tasks.generate_new_rows._original_func
    if error is not None:
        with pytest.raises(type(error)):
            run(*job)
    else:
        run(*job)
    return seen


def test_append_adds_rows_and_leaves_every_existing_row_and_column(
    auth_client, grid, allowed, queued, monkeypatch
):
    old_rows = list(Row.objects.filter(dataset=grid.dataset).values_list("id", flat=1))
    before = _stored(grid.dataset, old_rows)
    stored = Dataset.objects.filter(pk=grid.dataset.pk)
    long_ago = timezone.now() - timedelta(days=2)
    stored.update(updated_at=long_ago)

    response = _append(auth_client, grid.dataset, _payload())

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"] == "Data Generation Started"
    # The dataset list shows when the rows were added.
    assert stored.get().updated_at > long_ago + timedelta(days=1)
    # The three rows it has and the ten new ones: the limit is per dataset.
    assert allowed == [13]
    assert len(queued) == 1
    # While it runs, only the column that is being filled is running.
    assert dict(
        Column.objects.filter(dataset=grid.dataset).values_list("name", "status")
    ) == {
        "question": StatusType.RUNNING.value,
        "notes": StatusType.COMPLETED.value,
        "Tone": StatusType.COMPLETED.value,
    }

    seen = _run(
        queued[0],
        monkeypatch,
        frame=pd.DataFrame({"question": [f"new {i}" for i in range(10)]}),
    )

    assert _stored(grid.dataset, old_rows) == before
    new_rows = list(
        Row.objects.filter(dataset=grid.dataset, deleted=False)
        .exclude(id__in=old_rows)
        .order_by("order")
    )
    assert [row.order for row in new_rows] == list(range(3, 13))
    assert list(
        Cell.objects.filter(row__in=new_rows, column=grid.columns["question"])
        .order_by("row__order")
        .values_list("value", "status")
    ) == [(f"new {i}", CellStatus.PASS.value) for i in range(10)]
    # A new row is blank in the columns that nothing generates.
    assert set(
        Cell.objects.filter(row__in=new_rows)
        .exclude(column=grid.columns["question"])
        .values_list("value", "status")
    ) == {("", CellStatus.PASS.value)}
    # The rules of the form reach the generator, as when a dataset is created.
    assert seen["constraints"][0]["property"] == {"min_length": 5}


def test_append_after_one_row_continues_its_order(
    auth_client, grid, allowed, queued, monkeypatch
):
    Row.objects.filter(dataset=grid.dataset, order__gt=0).update(deleted=True)

    response = _append(auth_client, grid.dataset, _payload())

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert list(
        Row.objects.filter(dataset=grid.dataset, deleted=False)
        .order_by("order")
        .values_list("order", flat=True)
    ) == list(range(11))


def test_a_failed_generation_shows_in_the_new_rows_only(
    auth_client, grid, allowed, queued, monkeypatch
):
    old_rows = list(Row.objects.filter(dataset=grid.dataset).values_list("id", flat=1))
    before = _stored(grid.dataset, old_rows)
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200

    _run(queued[0], monkeypatch, error=RuntimeError("provider key sk-123 refused"))

    assert _stored(grid.dataset, old_rows) == before
    failed = Cell.objects.filter(
        dataset=grid.dataset, column=grid.columns["question"]
    ).exclude(row_id__in=old_rows)
    assert set(failed.values_list("status", flat=True)) == {CellStatus.ERROR.value}
    assert failed.first().value_infos == {
        "reason": tasks.SYNTHETIC_GENERIC_FAILURE_MESSAGE
    }


@pytest.mark.parametrize("final", [False, True])
def test_a_failure_shows_only_when_no_try_is_left(
    auth_client, grid, allowed, queued, monkeypatch, final
):
    """A second try fills the same rows, so an error shown before it is false."""
    monkeypatch.setattr(
        "model_hub.tasks.annotation_export._temporal_will_retry", lambda: True
    )
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200
    error = RuntimeError("provider busy")
    # What the job raises when the generator is not installed is never retried.
    error.non_retryable = final

    _run(queued[0], monkeypatch, error=error)

    question = grid.columns["question"]
    question.refresh_from_db()
    new_cells = Cell.objects.filter(column=question, row__order__gte=3)
    assert set(new_cells.values_list("status", flat=True)) == {
        CellStatus.ERROR.value if final else CellStatus.RUNNING.value
    }
    assert question.status == (
        StatusType.COMPLETED.value if final else StatusType.RUNNING.value
    )

    if not final:
        _run(
            queued[0],
            monkeypatch,
            frame=pd.DataFrame({"question": [f"new {i}" for i in range(10)]}),
        )
        assert set(new_cells.values_list("status", flat=True)) == {
            CellStatus.PASS.value
        }


@pytest.mark.parametrize("grounded", [True, False])
def test_the_generator_gets_one_source_of_examples(
    auth_client, grid, allowed, queued, monkeypatch, grounded
):
    """Given both, the generator plans from the rows, then fails on the documents."""
    # As a column that an import added: the older rows have no cell in it.
    Column.objects.create(
        dataset=grid.dataset,
        name="output",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200
    documents = {"knowledge_base": {"table_name": "t", "kb_id": "k", "doc_ids": ["d"]}}
    monkeypatch.setattr(
        tasks, "_knowledge_base_payload", lambda *args: documents if grounded else {}
    )

    seen = _run(
        queued[0],
        monkeypatch,
        frame=pd.DataFrame({"question": [f"new {i}" for i in range(10)]}),
    )

    assert ("knowledge_base" in seen) is grounded
    assert ("reference_data" in seen) is not grounded
    if not grounded:
        # The generator's first step, which refuses columns of unequal length.
        examples = pd.DataFrame(seen["reference_data"])
        assert sorted(examples["question"]) == [f"question {i}" for i in range(3)]
        assert list(examples["output"]) == [None] * 3
        assert [text[-1] for text in examples["notes"]] == [
            text[-1] for text in examples["question"]
        ]


@pytest.mark.parametrize("old_rows", ["deleted", "blank"])
def test_rows_without_a_value_are_no_examples(
    auth_client, grid, allowed, queued, monkeypatch, old_rows
):
    """The generator then plans from the description, as for a new dataset."""
    if old_rows == "deleted":
        Row.objects.filter(dataset=grid.dataset).update(deleted=True)
    else:
        Cell.objects.filter(dataset=grid.dataset).update(value="")
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200

    seen = _run(
        queued[0],
        monkeypatch,
        frame=pd.DataFrame({"question": [f"new {i}" for i in range(10)]}),
    )

    assert "reference_data" not in seen
    assert seen["batch_size"] == 10


def test_a_large_dataset_sends_a_sample_of_its_rows(
    auth_client, grid, allowed, queued, monkeypatch
):
    monkeypatch.setattr(tasks, "MAX_EXAMPLE_ROWS", 2)
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200

    seen = _run(
        queued[0],
        monkeypatch,
        frame=pd.DataFrame({"question": [f"new {i}" for i in range(10)]}),
    )

    assert {len(values) for values in seen["reference_data"].values()} == {2}


def test_a_new_column_gets_the_value_made_for_its_row(grid, monkeypatch):
    """Also where a row has no cell in one of the columns the generator reads."""
    rows = list(Row.objects.filter(dataset=grid.dataset))
    topic = Column.objects.create(
        dataset=grid.dataset,
        name="topic",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    for row in rows:
        Cell.objects.create(
            dataset=grid.dataset,
            column=topic,
            row=row,
            value=None,
            status=CellStatus.RUNNING.value,
        )
    Cell.objects.filter(column=grid.columns["notes"], row__order=1).delete()

    class Agent:
        def __init__(self, **kwargs):
            pass

        async def generate_column_data(self, payload):
            examples = pd.DataFrame(payload["reference_data"])
            assert "topic" not in examples
            return pd.DataFrame({"topic": "about " + examples["question"]})

    monkeypatch.setattr(tasks, "SyntheticDataAgent", Agent)
    tasks.generate_new_columns._original_func(
        dataset_id=str(grid.dataset.id),
        row_ids=[str(row.id) for row in sorted(rows, key=lambda row: row.order)],
        validated_data=_payload(),
        new_columns_required_info=[{"name": "topic", "data_type": "text"}],
        new_column_db_model_ids=[str(topic.id)],
        gen_columns=[],
        max_order=3,
    )

    assert dict(
        Cell.objects.filter(column=topic).values_list("row__order", "value")
    ) == {order: f"about question {order}" for order in range(3)}


def test_a_saved_view_grant_cannot_append(
    auth_client, grid, allowed, queued, monkeypatch
):
    from model_hub.models.dataset_share import DatasetAccessRecord
    from tfc.constants.levels import Level

    monkeypatch.setattr(
        "model_hub.services.dataset_share.get_effective_workspace_level",
        lambda *args: Level.MEMBER,
    )
    # A person always keeps full access to a dataset of their own.
    Dataset.objects.filter(pk=grid.dataset.pk).update(user=None)
    record = DatasetAccessRecord.objects.create(
        dataset=grid.dataset, workspace_level="view"
    )
    before = _stored(grid.dataset)

    refused = _append(auth_client, grid.dataset, _payload())

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    assert "You need edit access" in refused.json()["result"]
    assert _stored(grid.dataset) == before
    assert allowed == []
    assert queued == []

    record.workspace_level = "edit"
    record.save(update_fields=["workspace_level"])
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200
    assert len(queued) == 1


def test_a_job_that_cannot_start_leaves_no_rows(
    auth_client, grid, allowed, monkeypatch
):
    def refuse(*args):
        raise ConnectionError("broker down")

    monkeypatch.setattr(f"{VIEWS}.generate_new_rows.delay", refuse)

    response = _append(auth_client, grid.dataset, _payload())

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert Row.objects.filter(dataset=grid.dataset, deleted=False).count() == 3
    assert set(
        Column.objects.filter(dataset=grid.dataset).values_list("status", flat=True)
    ) == {StatusType.COMPLETED.value}


@pytest.mark.parametrize(
    "payload",
    [
        _payload(columns=("question", "a renamed column")),
        _payload(columns=("question", "question")),
        _payload(num_rows=9),
        # The update route's flag: this route never replaces.
        _payload(regenerate=True),
    ],
)
def test_append_refuses_before_any_change(
    auth_client, grid, allowed, queued, monkeypatch, payload
):
    before = _stored(grid.dataset)

    response = _append(auth_client, grid.dataset, payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert _stored(grid.dataset) == before
    assert allowed == []
    assert queued == []


@pytest.mark.parametrize("state", ["running", "failed task", "failed dataset"])
def test_append_waits_for_a_full_generation(
    auth_client, grid, allowed, queued, monkeypatch, state
):
    """The grid shows no rows then, so added ones would stay out of sight."""
    task = {
        "running": {"status": "running", "progress": 40.0},
        "failed task": {"status": "failed", "progress": 100.0},
        "failed dataset": None,
    }[state]
    monkeypatch.setattr(
        f"{VIEWS}.SyntheticTaskManager.get_task_info", lambda *args: task
    )
    if state == "failed dataset":
        grid.dataset.status = StatusType.FAILED.value
        grid.dataset.save(update_fields=["status"])
    before = _stored(grid.dataset)

    response = _append(auth_client, grid.dataset, _payload())

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert ("still being generated" in response.json()["result"]) is (
        state == "running"
    )
    assert _stored(grid.dataset) == before
    assert allowed == []
    assert queued == []


def test_append_follows_a_finished_generation(
    auth_client, grid, allowed, queued, monkeypatch
):
    monkeypatch.setattr(
        f"{VIEWS}.SyntheticTaskManager.get_task_info",
        lambda *args: {"status": "completed", "progress": 100.0},
    )
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200
    assert len(queued) == 1


@pytest.mark.parametrize("refusal", ["feature", "usage", "rows"])
def test_append_refuses_what_the_plan_does_not_allow(
    auth_client, grid, allowed, queued, monkeypatch, refusal
):
    before = _stored(grid.dataset)
    if refusal == "feature":
        monkeypatch.setattr(
            "ee.usage.services.entitlements.Entitlements.check_feature",
            lambda *a, **k: SimpleNamespace(allowed=False, reason="Upgrade first"),
        )
    elif refusal == "usage":
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *a, **k: SimpleNamespace(
                allowed=False,
                reason="Credits used up",
                error_code="CREDITS",
                dimension=None,
                current_usage=1,
                limit=1,
                upgrade_cta=None,
            ),
        )
    else:
        monkeypatch.setattr(
            f"{VIEWS}.log_and_deduct_cost_for_resource_request",
            lambda *a, **k: None,
        )

    response = _append(auth_client, grid.dataset, _payload())

    assert response.status_code in (402, 403), response.json()
    assert _stored(grid.dataset) == before
    assert queued == []


def test_append_generates_the_datasets_own_column_type(
    auth_client, grid, allowed, queued, monkeypatch
):
    Column.objects.filter(pk=grid.columns["question"].pk).update(
        data_type=DataTypeChoices.JSON.value
    )
    assert _append(auth_client, grid.dataset, _payload()).status_code == 200

    seen = _run(
        queued[0],
        monkeypatch,
        frame=pd.DataFrame({"question": [{"text": f"é {i}"} for i in range(10)]}),
    )

    assert seen["schema"] == {"question": {"type": "json"}}
    values = Cell.objects.filter(
        column=grid.columns["question"], row__order=3
    ).values_list("value", flat=True)
    assert list(values) == ['{"text": "é 0"}']
