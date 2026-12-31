"""A span, trace or session eval whose data-injection context cannot be read
(span content that trajectory hydration refused) is never handed an empty
context, and the run's API call log row is closed as an error rather than
left processing.

Outside the eval-task engine the run records an errored result. Under the
engine, a refusal that can clear (replica lag, a failed items read) hands the
entry back to the run-entry activity's retry policy instead; a refusal that
cannot clear, and content that is gone, still record an errored result."""

from __future__ import annotations

import uuid

import pytest

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle, as in test_eval_task_runtime.py.
import model_hub.tasks  # noqa: F401
from tfc.constants.api_calls import APICallStatusChoices
from tracer.models.observation_span import EvalLogger
from tracer.services.eval_tasks.entries import writing_onto_entry
from tracer.services.trajectdb.eval_loader import EvalTelemetryReadError


class TrajectoryHydrationUnavailable(EvalTelemetryReadError):
    """Typed native read refusal used by eval context tests."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

    @property
    def retryable(self):
        return self.code in {"items_not_yet_visible", "items_query_failed", "logical_content_not_yet_visible"}


class TrajectoryContentUnavailable(TrajectoryHydrationUnavailable):
    def __init__(self, *, surface: str = ""):
        self.surface = surface
        super().__init__("logical_content_unavailable")

RUN_PARAMS = {"input": "hello", "output": "world"}
CONTEXTS = {"span_context": True, "trace_context": True, "session_context": True}
TARGETS = ["span", "trace", "session"]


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
    from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

    assert eval_log.error is True
    # The run records the fixed failure reason, never the refusal's own text.
    assert EVALUATION_FAILED_REASON in eval_log.error_message
    assert "items_not_yet_visible" not in eval_log.error_message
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


# --------------------------------------------------------------------------- #
# Under the eval-task engine
# --------------------------------------------------------------------------- #
def _evaluate(target, *, trace, trace_session, observation_span, custom_eval_config):
    """Run the span, trace or session eval core once, as ``run_entry`` does."""
    from tracer.utils.eval import (
        OBSERVE,
        _execute_evaluation,
        _execute_evaluation_for_session,
        _execute_evaluation_for_trace,
    )

    if target == "span":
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
    elif target == "trace":
        _execute_evaluation_for_trace(
            trace=trace,
            anchor_span=observation_span,
            custom_eval_config=custom_eval_config,
            eval_task_id=None,
            run_params=dict(RUN_PARAMS),
        )
    else:
        _execute_evaluation_for_session(
            trace_session=trace_session,
            custom_eval_config=custom_eval_config,
            eval_task_id=None,
            run_params=dict(RUN_PARAMS),
        )


def _refuse_contexts_with(monkeypatch, error):
    def refuse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr("tracer.utils.eval.build_trace_context", refuse)
    monkeypatch.setattr("tracer.utils.eval.build_session_context", refuse)


def _recorded_results(monkeypatch):
    """The results the runs write onto their entry, recorded, not written."""
    results = []

    def persist(logger_kwargs):
        results.append(dict(logger_kwargs))

    monkeypatch.setattr("tracer.utils.eval._persist_eval_logger", persist)
    return results


@pytest.mark.django_db
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "code",
    ["items_not_yet_visible", "logical_content_not_yet_visible", "items_query_failed"],
)
def test_engine_run_with_a_context_not_readable_yet_is_retried(
    monkeypatch,
    target,
    code,
    trace,
    trace_session,
    observation_span,
    custom_eval_config,
    stub_run_eval,
    refused_contexts,
):
    """A sibling span still lagging on this replica is no answer: the entry
    goes back to the run-entry activity's retry policy (``run_entry``
    re-raises ``EvalTelemetryReadError``) instead of ending ERRORED for good.
    The API call log row is closed as an error, the evaluator never runs and
    nothing is written onto the entry."""
    refusal = TrajectoryHydrationUnavailable(code)
    _refuse_contexts_with(monkeypatch, refusal)
    results = _recorded_results(monkeypatch)

    with (
        writing_onto_entry(str(uuid.uuid4())),
        pytest.raises(EvalTelemetryReadError) as caught,
    ):
        _evaluate(
            target,
            trace=trace,
            trace_session=trace_session,
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
        )

    assert caught.value.__cause__ is refusal
    assert code in str(caught.value)
    assert results == []
    assert stub_run_eval.requests == []
    [row] = refused_contexts
    assert row.status == APICallStatusChoices.ERROR.value


@pytest.mark.django_db
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "code",
    ["items_query_row_cap", "logical_content_unavailable", None],
    ids=["deterministic", "logical_content_unavailable", "content_gone"],
)
def test_engine_run_with_a_context_that_cannot_clear_records_an_error(
    monkeypatch,
    target,
    code,
    trace,
    trace_session,
    observation_span,
    custom_eval_config,
    stub_run_eval,
    refused_contexts,
):
    """Retrying cannot help a refusal that will not change, nor content that
    is gone: the engine's run records its error as before."""
    refusal = (
        TrajectoryContentUnavailable(surface="eval_context")
        if code is None
        else TrajectoryHydrationUnavailable(code)
    )
    _refuse_contexts_with(monkeypatch, refusal)
    results = _recorded_results(monkeypatch)

    with writing_onto_entry(str(uuid.uuid4())):
        _evaluate(
            target,
            trace=trace,
            trace_session=trace_session,
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
        )

    [result] = results
    assert result["error"] is True
    assert result["output_str"] == "ERROR"
    assert stub_run_eval.requests == []
    [row] = refused_contexts
    assert row.status == APICallStatusChoices.ERROR.value


@pytest.mark.django_db
@pytest.mark.parametrize("target", TARGETS)
def test_engine_run_whose_evaluator_is_refused_is_not_run_again(
    monkeypatch,
    target,
    trace,
    trace_session,
    observation_span,
    custom_eval_config,
    refused_contexts,
):
    """Only the inputs are retried: once they are built, the evaluator has
    run, and a refusal it meets records an error rather than running the
    evaluation a second time."""
    monkeypatch.setattr(
        "tracer.utils.eval.build_trace_context", lambda *_args, **_kwargs: {}
    )
    monkeypatch.setattr(
        "tracer.utils.eval.build_session_context", lambda *_args, **_kwargs: {}
    )
    evaluated = []

    def evaluator_refuses(request):
        evaluated.append(request)
        raise TrajectoryHydrationUnavailable("items_not_yet_visible")

    monkeypatch.setattr("evaluations.engine.run_eval", evaluator_refuses, raising=False)
    monkeypatch.setattr(
        "evaluations.engine.runner.run_eval", evaluator_refuses, raising=False
    )
    results = _recorded_results(monkeypatch)

    with writing_onto_entry(str(uuid.uuid4())):
        _evaluate(
            target,
            trace=trace,
            trace_session=trace_session,
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
        )

    assert len(evaluated) == 1
    [result] = results
    assert result["error"] is True
    [row] = refused_contexts
    assert row.status == APICallStatusChoices.ERROR.value
