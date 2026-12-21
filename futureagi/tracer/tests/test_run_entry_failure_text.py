"""A failed eval-task entry records a fixed reason, never the run's own text.

A judge's exception text can quote a provider's reply. An entry whose run
raises records the fixed reason and logs the error class only. A row the run
could not find keeps its own text, which names only ids. Synthetic data only.
"""

import logging
import uuid

import pytest

from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.trace import Trace
from tracer.services.eval_tasks import run_entry as run_entry_module
from tracer.services.eval_tasks.run_entry import run_entry

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

MARKER = "synthetic-judge-body-5d2e"


def _entry(project, custom_eval_config, eval_task):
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
    return entry


def _fail_with(monkeypatch, error):
    def run_for_target(entry, config, **_kwargs):
        raise error

    monkeypatch.setattr(run_entry_module, "_run_for_target", run_for_target)


def test_a_failed_run_records_the_fixed_reason_and_logs_the_class(
    project, custom_eval_config, eval_task, monkeypatch, caplog
):
    entry = _entry(project, custom_eval_config, eval_task)
    _fail_with(monkeypatch, RuntimeError(f"provider replied 500: {MARKER}"))

    with caplog.at_level(logging.WARNING, logger=run_entry_module.logger.name):
        assert run_entry(entry) == EvalEntryStatus.ERRORED

    entry.refresh_from_db()
    assert entry.error is True
    assert entry.error_message == EVALUATION_FAILED_REASON
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    messages = [record.getMessage() for record in caplog.records]
    assert any("RuntimeError" in message for message in messages)


def test_a_row_the_run_could_not_find_keeps_its_own_text(
    project, custom_eval_config, eval_task, monkeypatch
):
    entry = _entry(project, custom_eval_config, eval_task)
    message = "Span span-synthetic not in ClickHouse for project project-synthetic"
    _fail_with(monkeypatch, ObservationSpan.DoesNotExist(message))

    assert run_entry(entry) == EvalEntryStatus.ERRORED

    entry.refresh_from_db()
    assert entry.error_message == message
