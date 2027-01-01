"""Ensure synthetic config updates preserve hand-added and non-synthetic columns."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.django_db

VIEWS = "model_hub.views.datasets.create.synthetic"


def _col_spec(name: str, description: str = "Column description") -> dict:
    return {
        "name": name,
        "data_type": "text",
        "description": description,
        "property": name,
    }


def _config_payload(
    name: str,
    *,
    columns: list[dict],
    num_rows: int = 10,
    description: str = "Synthetic dataset",
    regenerate: bool = False,
) -> dict:
    return {
        "num_rows": num_rows,
        "columns": columns,
        "dataset": {
            "name": name,
            "description": description,
            "objective": "Generate rows",
            "patterns": "",
        },
        "regenerate": regenerate,
    }


class _AllowUsage:
    status = "success"

    def save(self):
        return None


def _stub_synthetic_runtime(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-openai-key")
    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )
    monkeypatch.setattr(
        f"{VIEWS}.SyntheticTaskManager.operation_regenerate_key",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        f"{VIEWS}.log_and_deduct_cost_for_resource_request",
        lambda *args, **kwargs: _AllowUsage(),
    )
    queued_columns = []
    queued_rows = []
    monkeypatch.setattr(
        f"{VIEWS}.generate_new_columns.delay",
        lambda *args, **kwargs: queued_columns.append((args, kwargs)),
    )
    monkeypatch.setattr(
        f"{VIEWS}.generate_new_rows.delay",
        lambda *args, **kwargs: queued_rows.append((args, kwargs)),
    )
    return queued_columns, queued_rows


def _seed_synthetic_dataset(organization, workspace, user, *, name="Keep Hand Cols"):
    initial_columns = [_col_spec("question"), _col_spec("answer")]
    dataset = Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config=_config_payload(
            name, columns=initial_columns, num_rows=10
        ),
    )
    question = Column.objects.create(
        name="question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    answer = Column.objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    hand_col = Column.objects.create(
        name="hand_notes",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    eval_col = Column.objects.create(
        name="tone_eval",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
    )
    dynamic_col = Column.objects.create(
        name="sentiment_cls",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.CLASSIFICATION.value,
    )
    experiment_col = Column.objects.create(
        name="exp_output",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
    )

    all_cols = [question, answer, hand_col, eval_col, dynamic_col, experiment_col]
    dataset.column_order = [str(col.id) for col in all_cols]
    dataset.column_config = {
        str(col.id): {"is_visible": True, "is_frozen": None} for col in all_cols
    }
    dataset.save(update_fields=["column_order", "column_config"])

    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(10)]
    for i, row in enumerate(rows):
        for col in all_cols:
            Cell.objects.create(
                dataset=dataset,
                column=col,
                row=row,
                value=f"{col.name}-{i}",
                status=CellStatus.PASS.value,
            )

    return SimpleNamespace(
        dataset=dataset,
        question=question,
        answer=answer,
        hand_col=hand_col,
        eval_col=eval_col,
        dynamic_col=dynamic_col,
        experiment_col=experiment_col,
        rows=rows,
    )


def test_update_synthetic_config_preserves_hand_added_and_non_synthetic_columns(
    auth_client, organization, workspace, user, monkeypatch
):
    queued_columns, queued_rows = _stub_synthetic_runtime(monkeypatch)
    fx = _seed_synthetic_dataset(organization, workspace, user)

    payload = _config_payload(
        fx.dataset.name,
        columns=[_col_spec("question"), _col_spec("answer")],
        num_rows=10,
        description="Updated description",
    )
    response = auth_client.put(
        f"/model-hub/develops/{fx.dataset.id}/update-synthetic-config/",
        payload,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert queued_columns == []
    assert queued_rows == []

    for preserved in (
        fx.question,
        fx.answer,
        fx.hand_col,
        fx.eval_col,
        fx.dynamic_col,
        fx.experiment_col,
    ):
        preserved.refresh_from_db()
        assert preserved.deleted is False
        assert preserved.deleted_at is None
        assert list(
            Cell.objects.filter(column=preserved, deleted=False)
            .order_by("row__order")
            .values_list("value", flat=True)
        ) == [f"{preserved.name}-{i}" for i in range(10)]

    fx.dataset.refresh_from_db()
    for preserved in (fx.hand_col, fx.eval_col, fx.dynamic_col, fx.experiment_col):
        assert str(preserved.id) in fx.dataset.column_order
        assert str(preserved.id) in fx.dataset.column_config


def test_update_synthetic_config_removes_only_omitted_synthetic_column(
    auth_client, organization, workspace, user, monkeypatch
):
    _stub_synthetic_runtime(monkeypatch)
    fx = _seed_synthetic_dataset(
        organization, workspace, user, name="Remove Synthetic Only"
    )

    # Drop "answer" from synthetic config while keeping "question".
    payload = _config_payload(
        fx.dataset.name,
        columns=[_col_spec("question")],
        num_rows=10,
    )
    response = auth_client.put(
        f"/model-hub/develops/{fx.dataset.id}/update-synthetic-config/",
        payload,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK

    # Removed synthetic column and its cells are soft-deleted.
    fx.answer.refresh_from_db()
    assert fx.answer.deleted is True
    assert fx.answer.deleted_at is not None
    assert not Cell.objects.filter(column=fx.answer, deleted=False).exists()

    # Hand-added and non-synthetic columns plus all their cells remain intact.
    for preserved in (
        fx.question,
        fx.hand_col,
        fx.eval_col,
        fx.dynamic_col,
        fx.experiment_col,
    ):
        preserved.refresh_from_db()
        assert preserved.deleted is False
        assert list(
            Cell.objects.filter(column=preserved, deleted=False)
            .order_by("row__order")
            .values_list("value", flat=True)
        ) == [f"{preserved.name}-{i}" for i in range(10)]

    fx.dataset.refresh_from_db()
    assert str(fx.answer.id) not in fx.dataset.column_order
    assert str(fx.answer.id) not in fx.dataset.column_config
    assert str(fx.hand_col.id) in fx.dataset.column_order
    assert str(fx.hand_col.id) in fx.dataset.column_config


def test_update_synthetic_config_adding_column_and_rows_keeps_hand_column_intact(
    auth_client, organization, workspace, user, monkeypatch
):
    queued_columns, queued_rows = _stub_synthetic_runtime(monkeypatch)
    fx = _seed_synthetic_dataset(
        organization, workspace, user, name="Add Synthetic Col And Rows"
    )

    payload = _config_payload(
        fx.dataset.name,
        columns=[_col_spec("question"), _col_spec("answer"), _col_spec("category")],
        num_rows=12,
    )
    response = auth_client.put(
        f"/model-hub/develops/{fx.dataset.id}/update-synthetic-config/",
        payload,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert len(queued_columns) == 1
    assert len(queued_rows) == 1

    # Hand-added column and evaluation column survive with all original cells.
    fx.hand_col.refresh_from_db()
    fx.eval_col.refresh_from_db()
    assert fx.hand_col.deleted is False
    assert fx.eval_col.deleted is False

    existing_hand_values = list(
        Cell.objects.filter(column=fx.hand_col, row__order__lt=10, deleted=False)
        .order_by("row__order")
        .values_list("value", "status")
    )
    assert existing_hand_values == [
        (f"hand_notes-{i}", CellStatus.PASS.value) for i in range(10)
    ]

    # New rows leave hand-added and eval cells PASS/blank, not stuck RUNNING.
    new_hand_cells = list(
        Cell.objects.filter(column=fx.hand_col, row__order__gte=10, deleted=False)
        .order_by("row__order")
        .values_list("value", "status")
    )
    assert new_hand_cells == [
        ("", CellStatus.PASS.value),
        ("", CellStatus.PASS.value),
    ]
    new_eval_cells = list(
        Cell.objects.filter(column=fx.eval_col, row__order__gte=10, deleted=False)
        .order_by("row__order")
        .values_list("value", "status")
    )
    assert new_eval_cells == [
        ("", CellStatus.PASS.value),
        ("", CellStatus.PASS.value),
    ]

    # Synthetic generated columns get RUNNING cells on the new rows.
    new_question_cells = list(
        Cell.objects.filter(column=fx.question, row__order__gte=10, deleted=False)
        .order_by("row__order")
        .values_list("value", "status")
    )
    assert new_question_cells == [
        (None, CellStatus.RUNNING.value),
        (None, CellStatus.RUNNING.value),
    ]

    # Experiment column does not receive synthetic cells on newly added rows.
    assert not Cell.objects.filter(
        column=fx.experiment_col, row__order__gte=10, deleted=False
    ).exists()

    # Newly added synthetic column exists and hand column remains in column_order.
    category = Column.objects.get(dataset=fx.dataset, name="category", deleted=False)
    assert category.status == StatusType.RUNNING.value
    fx.dataset.refresh_from_db()
    assert str(fx.hand_col.id) in fx.dataset.column_order
    assert str(category.id) in fx.dataset.column_order


def test_update_synthetic_config_never_deletes_non_others_or_legacy_unlisted_columns(
    auth_client, organization, workspace, user, monkeypatch
):
    _stub_synthetic_runtime(monkeypatch)
    dataset = Dataset.objects.create(
        name="Legacy And Same Name Eval",
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config={
            "num_rows": 10,
            "columns": [_col_spec("question"), _col_spec("shared_name")],
            "dataset": {"name": "Legacy And Same Name Eval"},
        },
    )
    question = Column.objects.create(
        name="question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    # Non-OTHERS column whose name matches a removed synthetic config entry.
    eval_same_name = Column.objects.create(
        name="shared_name",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
    )
    dataset.column_order = [str(question.id), str(eval_same_name.id)]
    dataset.column_config = {
        str(question.id): {"is_visible": True, "is_frozen": None},
        str(eval_same_name.id): {"is_visible": True, "is_frozen": None},
    }
    dataset.save(update_fields=["column_order", "column_config"])
    for i in range(10):
        row = Row.objects.create(dataset=dataset, order=i)
        Cell.objects.create(dataset=dataset, column=question, row=row, value=f"q-{i}")
        Cell.objects.create(
            dataset=dataset, column=eval_same_name, row=row, value=f"score-{i}"
        )

    payload = _config_payload(
        dataset.name,
        columns=[_col_spec("question")],
        num_rows=10,
    )
    response = auth_client.put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        payload,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    eval_same_name.refresh_from_db()
    assert eval_same_name.deleted is False
    assert Cell.objects.filter(column=eval_same_name, deleted=False).count() == 10

    # Legacy synthetic_dataset_config missing "columns" fails safe and preserves
    # all existing columns instead of soft-deleting them.
    legacy_dataset = Dataset.objects.create(
        name="Legacy Missing Columns Key",
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config={
            "num_rows": 10,
            "dataset": {"name": "Legacy Missing Columns Key"},
        },
    )
    legacy_hand = Column.objects.create(
        name="legacy_hand_col",
        dataset=legacy_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    legacy_dataset.column_order = [str(legacy_hand.id)]
    legacy_dataset.column_config = {
        str(legacy_hand.id): {"is_visible": True, "is_frozen": None}
    }
    legacy_dataset.save(update_fields=["column_order", "column_config"])
    for i in range(10):
        row = Row.objects.create(dataset=legacy_dataset, order=i)
        Cell.objects.create(
            dataset=legacy_dataset, column=legacy_hand, row=row, value=f"keep-{i}"
        )

    legacy_resp = auth_client.put(
        f"/model-hub/develops/{legacy_dataset.id}/update-synthetic-config/",
        _config_payload(
            legacy_dataset.name, columns=[_col_spec("question")], num_rows=10
        ),
        format="json",
    )
    assert legacy_resp.status_code == status.HTTP_200_OK
    legacy_hand.refresh_from_db()
    assert legacy_hand.deleted is False
    assert list(
        Cell.objects.filter(column=legacy_hand, deleted=False)
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == [f"keep-{i}" for i in range(10)]
