from types import SimpleNamespace
from unittest.mock import MagicMock

from structlog.testing import capture_logs

from model_hub.models.choices import CellStatus
from model_hub.views import eval_runner as runner_module
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON


def test_eval_runner_logs_row_and_metric_ids_and_writes_readable_reason_cell(
    monkeypatch,
):
    monkeypatch.setattr(
        runner_module, "read_evaluation_column_types", lambda *_a, **_kw: {}
    )
    runner = object.__new__(runner_module.EvaluationRunner)
    runner.dataset = SimpleNamespace(id=10)
    runner.user_eval_metric = SimpleNamespace(
        id=99,
        name="clarity",
        config={"config": {}, "reason_column": True},
    )
    runner.experiment_dataset = None
    runner.optimize = None
    runner.update_config_list_values = MagicMock(return_value={})
    runner._handle_api_call = MagicMock(return_value=None)
    runner._run_evaluation = MagicMock(
        side_effect=RuntimeError("provider internal secret payload")
    )
    runner._handle_api_call_status = MagicMock()
    reason_col = SimpleNamespace(id=501)
    runner._create_reason_column = MagicMock(return_value=reason_col)
    runner._create_reason_cell = MagicMock()

    row = SimpleNamespace(id=777, dataset_id=10)
    with capture_logs() as logs:
        response, status, value = runner._process_eval_result(row, {})

    assert status == value == CellStatus.ERROR.value
    assert response == {"reason": EVALUATION_FAILED_REASON}

    [failed] = [e for e in logs if e.get("event") == "Error in evaluation of row"]
    assert failed["row_id"] == 777
    assert failed["metric_id"] == 99
    assert failed["error_type"] == "RuntimeError"

    runner._create_reason_cell.assert_called_once_with(
        runner.dataset,
        reason_col,
        row,
        {"reason": EVALUATION_FAILED_REASON},
        EVALUATION_FAILED_REASON,
        CellStatus.ERROR.value,
    )
