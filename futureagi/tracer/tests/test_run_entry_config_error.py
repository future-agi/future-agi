"""A deterministic per-entry configuration error ends the entry once.

An evaluator that cannot run because its mapping lacks a required input
(``Missing required input(s) for eval: ...``) records the entry ERRORED
with that message, returns normally (so the run activity is not retried),
and a second run of the same entry does nothing.
"""

import uuid

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import MissingRequiredInputError
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.models.trace import Trace
from tracer.services.eval_tasks import run_entry as run_entry_module
from tracer.services.eval_tasks.run_entry import RECLAIMED, run_entry

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

_MESSAGE = (
    "Missing required input(s) for eval: conversation. "
    "Required keys: ['conversation']. Optional keys: []. "
    "Mapped inputs: ['transcript']. Map each missing key to a field "
    "in this evaluator's variable mapping."
)


def test_a_missing_mapped_input_errors_the_entry_once(
    project, custom_eval_config, eval_task, monkeypatch
):
    runs = []

    def config_error(entry, config, **_kwargs):
        runs.append(entry.id)
        raise MissingRequiredInputError(_MESSAGE)

    monkeypatch.setattr(run_entry_module, "_run_for_target", config_error)
    trace = Trace.objects.create(project=project, name="t")
    entry = EvalLogger(
        target_type=EvalTargetType.SPAN,
        observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
        trace=trace,
        custom_eval_config=custom_eval_config,
        eval_task_id=str(eval_task.id),
        status=EvalEntryStatus.RUNNING,
    )
    EvalLogger.objects.bulk_create([entry])

    assert run_entry(entry) == EvalEntryStatus.ERRORED
    entry.refresh_from_db()
    assert entry.status == EvalEntryStatus.ERRORED
    assert entry.error is True
    assert entry.error_message == _MESSAGE
    assert entry.config_hash

    # The entry is terminal: running it again evaluates nothing.
    assert run_entry(entry) == RECLAIMED
    assert runs == [entry.id]
