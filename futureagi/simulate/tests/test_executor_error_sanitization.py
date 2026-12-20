"""Regression tests verifying TestExecutor never leaks raw exception text."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import structlog

from simulate.services.test_executor import (
    _CALL_EXECUTION_FAILED_ERROR,
    _SCENARIO_EXECUTION_FAILED_ERROR,
    _TEST_CANCEL_FAILED_ERROR,
    _TEST_EXECUTION_FAILED_ERROR,
    _TEST_STATUS_RETRIEVAL_ERROR,
    TestExecutor,
)

MARKER = "SENSITIVE_UPSTREAM_REPLY_MARKER_9472"


def test_execute_scenario_with_calls_sanitizes_exception_and_logs(capsys):
    executor = TestExecutor()
    scenario = SimpleNamespace(id=uuid4(), name="Scenario A", scenario_type="dataset")
    run_test = SimpleNamespace(id=uuid4())
    test_exec = SimpleNamespace(id=uuid4())

    with (
        structlog.testing.capture_logs() as logs,
        patch.object(executor, "_execute_call", side_effect=RuntimeError(MARKER)),
    ):
        result = executor._execute_scenario_with_calls(
            run_test,
            scenario,
            test_exec,
            str(uuid4()),
            [{"row_id": "1", "metadata": {}}],
        )

    captured = capsys.readouterr()
    assert result["status"] == "failed"
    assert result["error"] == _SCENARIO_EXECUTION_FAILED_ERROR
    assert MARKER not in str(result)
    assert MARKER not in captured.out
    assert MARKER not in captured.err
    assert MARKER not in str(logs)
    assert any(
        entry.get("event") == "scenario_with_calls_execution_failed"
        and entry.get("error_type") == "RuntimeError"
        for entry in logs
    )


def test_execute_test_outer_error_sanitizes_exception_and_preserves_setup_errors(
    capsys,
):
    executor = TestExecutor()
    run_test_id = str(uuid4())
    user_id = str(uuid4())

    # Unexpected exception in execute_test returns a fixed reason with zero marker leakage.
    with (
        structlog.testing.capture_logs() as logs,
        patch(
            "simulate.services.test_executor.RunTest.objects.get",
            side_effect=RuntimeError(MARKER),
        ),
    ):
        result = executor.execute_test(run_test_id, user_id, [str(uuid4())])

    captured = capsys.readouterr()
    assert result["success"] is False
    assert result["error"] == _TEST_EXECUTION_FAILED_ERROR
    assert MARKER not in str(result)
    assert MARKER not in captured.out
    assert MARKER not in captured.err
    assert MARKER not in str(logs)

    # Setup errors keep their user-facing guidance intact.
    unready_run = MagicMock()
    with (
        patch(
            "simulate.services.test_executor.RunTest.objects.get",
            return_value=unready_run,
        ),
        patch.object(executor, "_validate_test_ready", return_value=False),
    ):
        setup_result = executor.execute_test(run_test_id, user_id, [str(uuid4())])

    assert setup_result["success"] is False
    assert setup_result["error"] == "Test is not ready to run"


def test_execute_call_get_status_and_cancel_sanitize_exceptions(capsys):
    executor = TestExecutor()
    run_test = SimpleNamespace(id=uuid4(), organization=None)
    scenario = SimpleNamespace(id=uuid4(), name="Scenario B")
    test_exec = SimpleNamespace(id=uuid4())

    with (
        structlog.testing.capture_logs() as logs,
        patch.object(
            executor,
            "_validate_call_prerequisites",
            side_effect=RuntimeError(MARKER),
        ),
    ):
        call_res = executor._execute_call(
            run_test, scenario, {"metadata": {}}, test_exec, str(uuid4())
        )
        with patch(
            "simulate.services.test_executor.user_executions",
            side_effect=RuntimeError(MARKER),
        ):
            status_res = executor.get_test_status(str(uuid4()))
        with patch(
            "simulate.services.test_executor.TestExecution.objects.get",
            side_effect=RuntimeError(MARKER),
        ):
            cancel_res = executor.cancel_test(str(uuid4()), str(uuid4()))

    captured = capsys.readouterr()
    assert call_res["error"] == _CALL_EXECUTION_FAILED_ERROR
    assert status_res["error"] == _TEST_STATUS_RETRIEVAL_ERROR
    assert cancel_res["error"] == _TEST_CANCEL_FAILED_ERROR
    for payload in (call_res, status_res, cancel_res):
        assert MARKER not in str(payload)
    assert MARKER not in captured.out
    assert MARKER not in captured.err
    assert MARKER not in str(logs)
