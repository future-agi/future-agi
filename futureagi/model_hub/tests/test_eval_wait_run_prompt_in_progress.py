"""Unit tests for deferring dataset evaluations while a dependent run_prompt is in progress."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.tasks import user_evaluation

pytestmark = pytest.mark.unit


def _column(col_id, *, source=SourceChoices.RUN_PROMPT.value, source_id="rp-1"):
    return SimpleNamespace(id=col_id, source=source, source_id=source_id)


def _mock_queryset(exists_value: bool):
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.exists.return_value = exists_value
    return qs


def test_non_prompt_columns_do_not_query_run_prompter_or_cells(monkeypatch):
    rp_filter = MagicMock()
    cell_filter = MagicMock()
    monkeypatch.setattr(user_evaluation.RunPrompter.objects, "filter", rp_filter)
    monkeypatch.setattr(user_evaluation.Cell.objects, "filter", cell_filter)

    cols = [_column("c1", source=SourceChoices.OTHERS.value, source_id=None)]
    assert user_evaluation._has_in_progress_run_prompt_dependency("ds-1", cols) is False
    rp_filter.assert_not_called()
    cell_filter.assert_not_called()


@pytest.mark.parametrize(
    "status",
    [
        StatusType.NOT_STARTED.value,
        StatusType.QUEUED.value,
        StatusType.RUNNING.value,
        StatusType.PROCESSING.value,
        StatusType.EDITING.value,
        StatusType.PARTIAL_RUN.value,
    ],
)
def test_in_progress_run_prompt_statuses_are_covered(status):
    assert status in user_evaluation._IN_PROGRESS_RUN_PROMPT_STATUSES


def test_batches_multiple_prompt_columns_into_single_run_prompter_query(monkeypatch):
    rp_qs = _mock_queryset(True)
    rp_filter = MagicMock(return_value=rp_qs)
    cell_filter = MagicMock()
    monkeypatch.setattr(user_evaluation.RunPrompter.objects, "filter", rp_filter)
    monkeypatch.setattr(user_evaluation.Cell.objects, "filter", cell_filter)

    cols = [
        _column("c1", source_id="rp-1"),
        _column("c2", source_id="rp-2"),
    ]
    assert user_evaluation._has_in_progress_run_prompt_dependency("ds-1", cols) is True
    rp_filter.assert_called_once_with(
        id__in=["rp-1", "rp-2"],
        status__in=user_evaluation._IN_PROGRESS_RUN_PROMPT_STATUSES,
    )
    cell_filter.assert_not_called()


def test_detects_running_prompt_cells_for_completed_run_prompter(monkeypatch):
    rp_qs = _mock_queryset(False)
    cell_qs = _mock_queryset(True)
    rp_filter = MagicMock(return_value=rp_qs)
    cell_filter = MagicMock(return_value=cell_qs)
    monkeypatch.setattr(user_evaluation.RunPrompter.objects, "filter", rp_filter)
    monkeypatch.setattr(user_evaluation.Cell.objects, "filter", cell_filter)

    cols = [_column("c1", source_id="rp-1")]
    assert (
        user_evaluation._has_in_progress_run_prompt_dependency(
            "ds-1", cols, row_ids=["r1", "r2"]
        )
        is True
    )
    cell_filter.assert_called_once_with(
        dataset="ds-1",
        column_id__in=["c1"],
        status=CellStatus.RUNNING.value,
        deleted=False,
    )
    cell_qs.filter.assert_called_once_with(row_id__in=["r1", "r2"])


def test_returns_false_when_prompts_and_cells_are_settled(monkeypatch):
    monkeypatch.setattr(
        user_evaluation.RunPrompter.objects,
        "filter",
        MagicMock(return_value=_mock_queryset(False)),
    )
    monkeypatch.setattr(
        user_evaluation.Cell.objects,
        "filter",
        MagicMock(return_value=_mock_queryset(False)),
    )

    cols = [_column("c1", source_id="rp-1")]
    assert user_evaluation._has_in_progress_run_prompt_dependency("ds-1", cols) is False
