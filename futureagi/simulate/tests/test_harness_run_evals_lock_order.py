"""Queueing and unqueueing a run's evals lock the run before its calls.

The batch and rerun paths lock execution -> call, so these two must take the
rows in the same order or two requests on one run can deadlock.
"""

from __future__ import annotations

import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import TestExecution
from simulate.services.harness_run_evals import (
    _ABSENT,
    EVAL_QUEUED_KEY,
    _clear_queued_stamps,
    queue_evals_for_finished_calls,
)
from simulate.services.test_executor import TestExecutor
from simulate.tests import test_scoring_status as scoring
from simulate.tests.test_scoring_status import CLOSED, _call, _config, _run

# The scoring tests' run test, eval template and hand-off spies.
agent_definition = scoring.agent_definition
simulator_agent = scoring.simulator_agent
scenario = scoring.scenario
run_test = scoring.run_test
eval_template = scoring.eval_template
dispatch = scoring.dispatch
_capturable_test_executor_logger = scoring._capturable_test_executor_logger

EXECUTION_TABLE = "simulate_test_execution"
CALL_TABLE = "simulate_call_execution"


def _locked_tables(queries):
    """The tables of the row-locking SELECTs, in the order they ran."""
    tables = []
    for query in queries:
        sql = query["sql"]
        if "FOR UPDATE" not in sql:
            continue
        match = re.search(r'FROM "(\w+)"', sql)
        if match:
            tables.append(match.group(1))
    return tables


@pytest.mark.django_db
def test_queueing_a_runs_evals_locks_the_run_before_its_calls(
    run_test, eval_template, django_capture_on_commit_callbacks
):
    config = _config(run_test, eval_template, name="Politeness")
    execution = _run(run_test, TestExecution.ExecutionStatus.COMPLETED)
    _call(execution, metadata=dict(CLOSED))

    with django_capture_on_commit_callbacks(execute=True):
        with CaptureQueriesContext(connection) as captured:
            counts = queue_evals_for_finished_calls(
                execution, [config], keep_replaced=False
            )

    assert counts[str(config.id)]["queued"] == 1
    tables = _locked_tables(captured.captured_queries)
    assert EXECUTION_TABLE in tables
    assert CALL_TABLE in tables
    assert tables.index(EXECUTION_TABLE) < tables.index(CALL_TABLE)


@pytest.mark.django_db
def test_putting_back_a_runs_stamps_locks_the_run_before_its_calls(
    run_test, eval_template
):
    config = _config(run_test, eval_template, name="Politeness")
    execution = _run(run_test, TestExecution.ExecutionStatus.EVALUATING)
    call = _call(execution, metadata=dict(CLOSED))

    with CaptureQueriesContext(connection) as captured:
        _clear_queued_stamps(
            [str(call.id)],
            str(config.id),
            reopened_run_id=str(execution.id),
            test_execution_id=str(execution.id),
        )

    tables = _locked_tables(captured.captured_queries)
    assert EXECUTION_TABLE in tables
    assert CALL_TABLE in tables
    assert tables.index(EXECUTION_TABLE) < tables.index(CALL_TABLE)


@pytest.mark.django_db
def test_putting_back_stamps_of_a_deleted_run_still_works(run_test, eval_template):
    config = _config(run_test, eval_template, name="Politeness")
    config_id = str(config.id)
    execution = _run(run_test, TestExecution.ExecutionStatus.EVALUATING)
    call = _call(
        execution,
        metadata={
            "eval_started": True,
            "eval_completed": False,
            EVAL_QUEUED_KEY: {config_id: timezone.now().isoformat()},
        },
        eval_outputs={config_id: {"status": "pending"}},
    )
    before = {
        "entry": _ABSENT,
        "eval_completed": _ABSENT,
        "eval_started": _ABSENT,
        "stamp": _ABSENT,
    }

    _clear_queued_stamps(
        [str(call.id)],
        config_id,
        {str(call.id): before},
        reopened_run_id="00000000-0000-0000-0000-000000000000",
    )

    call.refresh_from_db()
    assert call.call_metadata == {EVAL_QUEUED_KEY: {}}
    assert call.eval_outputs == {}


@pytest.mark.django_db
def test_grading_a_call_locks_the_run_before_the_call(run_test, eval_template):
    config = _config(run_test, eval_template, name="Politeness")
    config_id = str(config.id)
    execution = _run(run_test, TestExecution.ExecutionStatus.EVALUATING)
    call = _call(
        execution,
        metadata={"eval_started": True, "eval_completed": False},
        eval_outputs={config_id: {"status": "Completed", "output": "Passed"}},
    )

    with CaptureQueriesContext(connection) as captured:
        TestExecutor(initialize_voice_service=False)._check_and_update_eval_completion(
            call, eval_config_ids=[config_id]
        )

    call.refresh_from_db()
    assert call.call_metadata["eval_completed"] is True
    tables = _locked_tables(captured.captured_queries)
    assert EXECUTION_TABLE in tables
    assert CALL_TABLE in tables
    assert tables.index(EXECUTION_TABLE) < tables.index(CALL_TABLE)
