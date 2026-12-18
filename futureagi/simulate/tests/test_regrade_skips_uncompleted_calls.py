"""Grading a finished run again covers only its completed calls.

A failed or cancelled call was not graded the first time, so grading again
must not put a placeholder on it, queue a grader for it, or bill it.
"""

from __future__ import annotations

import pytest

from simulate.models import CallExecution, TestExecution
from simulate.services.run_regrade import regrade_run_evals
from simulate.tests import test_harness_environment_evals as env_evals
from simulate.tests import test_harness_environment_regrade as env_regrade
from simulate.tests.test_harness_environment_regrade import _mapped_eval

# A built environment, one finished run of it, and a spy on the grading job,
# as the environment's regrade tests build them.
environment = env_regrade.environment
finished_run = env_regrade.finished_run
dispatch = env_regrade.dispatch


@pytest.mark.django_db
@pytest.mark.parametrize("uncompleted", ["failed", "cancelled"])
def test_regrade_queues_and_pends_only_completed_calls(
    environment, finished_run, dispatch, uncompleted
):
    cfg = _mapped_eval(environment)
    key = str(cfg.id)
    completed = env_evals._call(
        finished_run,
        metadata=env_evals._graded(),
        eval_outputs={key: env_evals._verdict()},
    )
    other = env_evals._call(
        finished_run,
        status=uncompleted,
        metadata=env_evals._graded(),
    )

    queued = regrade_run_evals(
        environment.run_test,
        [str(finished_run.id)],
        {str(finished_run.id): TestExecution.ExecutionStatus.COMPLETED},
        [cfg.id],
        harness_run=True,
    )

    assert queued == 1
    dispatch.assert_called_once()
    call_ids, _config_ids = dispatch.call_args.kwargs["args"]
    assert call_ids == [str(completed.id)]
    completed.refresh_from_db()
    other.refresh_from_db()
    assert completed.eval_outputs[key] == {"status": "pending"}
    assert key not in other.eval_outputs
    assert other.call_metadata == env_evals._graded()
    assert other.status == getattr(CallExecution.CallStatus, uncompleted.upper())
