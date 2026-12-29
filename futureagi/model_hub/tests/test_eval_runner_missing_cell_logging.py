"""Unit tests ensuring missing input cells log below ERROR in EvaluationRunner."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.views.eval_runner import EvaluationRunner


@pytest.mark.unit
def test_get_input_token_count_missing_cell_logs_warning_not_error(caplog):
    col_id = str(uuid.uuid4())
    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.experiment_dataset = False
    runner.optimize = False
    runner.replace_column_id = None
    runner.user_eval_metric = SimpleNamespace(
        config={"mapping": {"input": col_id}, "config": {}}
    )
    row = SimpleNamespace(dataset_id=uuid.uuid4())

    empty_qs = MagicMock()
    empty_qs.select_related.return_value = []

    with (
        patch("model_hub.views.eval_runner.Cell.objects.filter", return_value=empty_qs),
        patch(
            "model_hub.views.eval_runner.count_tiktoken_tokens", return_value=0
        ) as mock_count,
        caplog.at_level(logging.WARNING, logger="model_hub.views.eval_runner"),
    ):
        tokens = runner._get_input_token_count(
            row,
            mappings={"input": col_id},
            config={"mapping": {"input": col_id}, "config": {}},
        )

    assert tokens == 0
    mock_count.assert_called_once()
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records == []
    warning_messages = [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    assert any(
        f"unable to retrieve cell value for column id : {col_id}" in msg
        for msg in warning_messages
    )


@pytest.mark.unit
def test_get_input_token_count_present_cell_logs_no_warnings(caplog):
    col_id = str(uuid.uuid4())
    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.experiment_dataset = False
    runner.optimize = False
    runner.replace_column_id = None
    runner.user_eval_metric = SimpleNamespace(
        config={"mapping": {"input": col_id}, "config": {}}
    )
    row = SimpleNamespace(dataset_id=uuid.uuid4())
    cell = SimpleNamespace(
        column_id=col_id,
        status="success",
        value="hello world",
        column=SimpleNamespace(data_type="text"),
    )

    qs = MagicMock()
    qs.select_related.return_value = [cell]

    with (
        patch("model_hub.views.eval_runner.Cell.objects.filter", return_value=qs),
        patch(
            "model_hub.views.eval_runner.count_tiktoken_tokens", return_value=2
        ) as mock_count,
        caplog.at_level(logging.WARNING, logger="model_hub.views.eval_runner"),
    ):
        tokens = runner._get_input_token_count(
            row,
            mappings={"input": col_id},
            config={"mapping": {"input": col_id}, "config": {}},
        )

    assert tokens == 2
    mock_count.assert_called_once()
    assert caplog.records == []
