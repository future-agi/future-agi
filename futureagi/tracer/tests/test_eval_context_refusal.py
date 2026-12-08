"""A span, trace or session eval whose data-injection context cannot be read
(span content that trajectory hydration refused) records an errored run. The
evaluator is never handed an empty context, and the run's API call log row is
closed as an error rather than left processing."""

from __future__ import annotations

import pytest

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle, as in test_eval_task_runtime.py.
import model_hub.tasks  # noqa: F401
from tfc.constants.api_calls import APICallStatusChoices
from tracer.models.observation_span import EvalLogger
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
)

RUN_PARAMS = {"input": "hello", "output": "world"}
CONTEXTS = {"span_context": True, "trace_context": True, "session_context": True}


def _refuse(*_args, **_kwargs):
    raise TrajectoryHydrationUnavailable("items_not_yet_visible")


@pytest.fixture
def refused_contexts(monkeypatch, custom_eval_config, stub_cost_log):
    """Every data-injection context is asked for, and every builder that reads
    spans refuses. Returns the API call log rows the runs open."""
    custom_eval_config.config = {
        **(custom_eval_config.config or {}),
        "run_config": {"data_injection": dict(CONTEXTS)},
    }
    custom_eval_config.save(update_fields=["config"])
    monkeypatch.setattr("tracer.utils.eval.build_trace_context", _refuse)
    monkeypatch.setattr("tracer.utils.eval.build_session_context", _refuse)
    rows = []

    def _record(**kwargs):
        row = stub_cost_log(**kwargs)
        rows.append(row)
        return row

    monkeypatch.setattr(
        "tracer.utils.eval.log_and_deduct_cost_for_api_request", _record
    )
    return rows


def _assert_errored(custom_eval_config, rows, stub_run_eval):
    eval_log = (
        EvalLogger.objects.filter(custom_eval_config=custom_eval_config)
        .order_by("-created_at")
        .first()
    )
    assert eval_log is not None
    assert eval_log.error is True
    assert "items_not_yet_visible" in eval_log.error_message
    assert stub_run_eval.requests == []
    [row] = rows
    assert row.status == APICallStatusChoices.ERROR.value


@pytest.mark.django_db
def test_span_eval_with_an_unreadable_session_context_errors(
    trace_session, observation_span, custom_eval_config, stub_run_eval, refused_contexts
):
    from tracer.utils.eval import OBSERVE, _execute_evaluation

    # The span is handed over as loaded, its trace bound to a session.
    observation_span.trace.session = trace_session

    _execute_evaluation(
        observation_span_id=observation_span.id,
        custom_eval_config_id=custom_eval_config.id,
        eval_task_id=None,
        type=OBSERVE,
        run_params=dict(RUN_PARAMS),
        observation_span=observation_span,
        project_id=observation_span.project_id,
    )

    _assert_errored(custom_eval_config, refused_contexts, stub_run_eval)


@pytest.mark.django_db
def test_trace_eval_with_an_unreadable_trace_context_errors(
    trace, observation_span, custom_eval_config, stub_run_eval, refused_contexts
):
    from tracer.utils.eval import _execute_evaluation_for_trace

    _execute_evaluation_for_trace(
        trace=trace,
        anchor_span=observation_span,
        custom_eval_config=custom_eval_config,
        eval_task_id=None,
        run_params=dict(RUN_PARAMS),
    )

    _assert_errored(custom_eval_config, refused_contexts, stub_run_eval)


@pytest.mark.django_db
def test_session_eval_with_an_unreadable_session_context_errors(
    trace_session, custom_eval_config, stub_run_eval, refused_contexts
):
    from tracer.utils.eval import _execute_evaluation_for_session

    _execute_evaluation_for_session(
        trace_session=trace_session,
        custom_eval_config=custom_eval_config,
        eval_task_id=None,
        run_params=dict(RUN_PARAMS),
    )

    _assert_errored(custom_eval_config, refused_contexts, stub_run_eval)
