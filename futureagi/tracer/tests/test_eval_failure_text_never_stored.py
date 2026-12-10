"""A failed eval run never stores, returns or logs the judge's own text.

A judge's exception can quote a provider's reply, so the span, trace and
session paths record a fixed reason, and log the error class only. The input
errors a user can fix (a missing attribute on a trace or session) keep their
own text, which the backend writes. Synthetic data only.
"""

import json
import uuid

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

import model_hub.tasks  # noqa: F401 -- breaks the tracer.utils.eval import cycle
from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
from tfc.constants.api_calls import APICallStatusChoices
from tracer.models.observation_span import EvalLogger
from tracer.utils.eval import (
    _SAFE_FILTER_MAPPING_ERROR,
    EvalInputError,
    _run_failure_text,
    evaluate_observation_span,
    evaluate_observation_span_observe,
    evaluate_trace_observe,
    evaluate_trace_session_observe,
)

MARKER = "synthetic-judge-body-41c9"
RUN_PARAMS = {"input": "hello", "output": "world"}
FAILED_MESSAGE = f"Error during evaluation: {EVALUATION_FAILED_REASON}"
SPAN_ENTRY_POINTS = [
    pytest.param(evaluate_observation_span, id="experiment"),
    pytest.param(evaluate_observation_span_observe, id="observe"),
]


class _CostRow:
    """What ``log_and_deduct_cost_for_api_request`` hands back, without billing."""

    def __init__(self, config):
        self.status = APICallStatusChoices.PROCESSING.value
        self.config = json.dumps(config)
        self.log_id = uuid.uuid4()

    def save(self):
        pass


@pytest.fixture
def cost_rows(monkeypatch):
    """The cost-log rows the run created, in order."""
    rows = []

    def _log(*, organization, api_call_type, source, source_id, config, **kwargs):
        rows.append(_CostRow(config))
        return rows[-1]

    monkeypatch.setattr("tracer.utils.eval.log_and_deduct_cost_for_api_request", _log)
    return rows


@pytest.fixture
def failing_judge(monkeypatch):
    def _fail(_request):
        raise RuntimeError(f"provider replied 500: {MARKER}")

    monkeypatch.setattr("evaluations.engine.run_eval", _fail, raising=False)
    monkeypatch.setattr("evaluations.engine.runner.run_eval", _fail, raising=False)


@pytest.fixture
def span_run(mocker, observation_span, project_version):
    """A span the activities can load; the mapping step resolves fixed inputs."""
    observation_span.project_version = project_version
    observation_span.save(update_fields=["project_version"])
    mocker.patch(
        "tracer.services.clickhouse.v2.eval_loader.get_observation_span",
        return_value=observation_span,
    )
    mocker.patch("tracer.utils.eval._process_mapping", return_value=dict(RUN_PARAMS))
    return observation_span


@pytest.fixture
def no_retired_redirect(mocker):
    mocker.patch(
        "tracer.utils.eval._redirect_retired_eval_task_activity",
        return_value=False,
    )


@pytest.fixture
def session_id(monkeypatch, trace_session):
    """The id of a session the activity can resolve without ClickHouse."""
    sid = str(trace_session.id)
    fields = {
        "display_name": None,
        "external_session_id": "synthetic-session",
        "first_seen": timezone.now(),
        "bookmarked": False,
    }
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_session_dict_reader."
        "resolve_session_fields",
        lambda ids, **kwargs: {sid: fields},
    )
    return sid


def assert_fixed_failure_row(row):
    assert row.error is True
    assert row.results_explanation == {"reason": EVALUATION_FAILED_REASON}
    assert row.error_message == FAILED_MESSAGE
    assert row.output_metadata["error"] == EVALUATION_FAILED_REASON
    stored = [
        row.output_metadata,
        row.results_explanation,
        row.eval_explanation,
        row.error_message,
        row.output_str,
    ]
    assert MARKER not in repr(stored)


def assert_fixed_cost_row(cost_rows):
    [row] = cost_rows
    assert row.status == APICallStatusChoices.ERROR.value
    assert json.loads(row.config)["output"] == {
        "output": None,
        "reason": EVALUATION_FAILED_REASON,
    }
    assert MARKER not in row.config


def assert_logged_by_class_only(logs, capsys):
    assert MARKER not in repr(logs)
    failed = [e for e in logs if e.get("event") == "evaluation_run_failed"]
    assert [e["error_type"] for e in failed] == ["RuntimeError"]
    assert not [e for e in logs if e.get("exc_info")]
    captured = capsys.readouterr()
    assert MARKER not in captured.out
    assert MARKER not in captured.err


def assert_input_error_logged(logs, event, error_type):
    assert MARKER not in repr(logs)
    [warning] = [e for e in logs if e.get("event") == event]
    assert warning["error_type"] == error_type
    assert warning["log_level"] == "warning"
    assert not [e for e in logs if e.get("exc_info")]


# -- 1. Span path: the judge raises inside _execute_evaluation ----------------


@pytest.mark.django_db
@pytest.mark.parametrize("activity", SPAN_ENTRY_POINTS)
def test_a_failed_span_run_stores_and_logs_no_judge_text(
    activity,
    span_run,
    custom_eval_config,
    failing_judge,
    cost_rows,
    capsys,
):
    with capture_logs() as logs:
        # ``_original_func``: the Temporal wrapper would close the test connection.
        result = activity._original_func(span_run.id, custom_eval_config.id)

    assert result is True
    row = EvalLogger.objects.get(
        observation_span=span_run, custom_eval_config=custom_eval_config
    )
    assert_fixed_failure_row(row)
    assert_fixed_cost_row(cost_rows)
    assert_logged_by_class_only(logs, capsys)


# -- 2. Trace and session paths: the judge raises inside the executor ---------


@pytest.mark.django_db
def test_a_failed_trace_run_stores_and_logs_no_judge_text(
    mocker,
    trace,
    observation_span,
    custom_eval_config,
    failing_judge,
    cost_rows,
    capsys,
):
    mocker.patch(
        "tracer.utils.eval._process_trace_mapping", return_value=dict(RUN_PARAMS)
    )

    with capture_logs() as logs:
        result = evaluate_trace_observe._original_func(
            trace_id=str(trace.id),
            custom_eval_config_id=str(custom_eval_config.id),
        )

    assert result is True
    row = EvalLogger.objects.get(trace=trace, custom_eval_config=custom_eval_config)
    assert_fixed_failure_row(row)
    assert_fixed_cost_row(cost_rows)
    assert_logged_by_class_only(logs, capsys)


@pytest.mark.django_db
def test_a_failed_session_run_stores_and_logs_no_judge_text(
    mocker,
    session_id,
    custom_eval_config,
    failing_judge,
    cost_rows,
    capsys,
):
    mocker.patch(
        "tracer.utils.eval._process_session_mapping", return_value=dict(RUN_PARAMS)
    )

    with capture_logs() as logs:
        result = evaluate_trace_session_observe._original_func(
            session_id=session_id,
            custom_eval_config_id=str(custom_eval_config.id),
        )

    assert result is True
    row = EvalLogger.objects.get(
        trace_session_id=session_id, custom_eval_config=custom_eval_config
    )
    assert_fixed_failure_row(row)
    assert_fixed_cost_row(cost_rows)
    assert_logged_by_class_only(logs, capsys)


# -- 3. A plain ValueError out of the mapping step ----------------------------


@pytest.mark.django_db
def test_a_trace_value_error_records_the_fixed_reason(
    mocker,
    no_retired_redirect,
    trace,
    observation_span,
    custom_eval_config,
    eval_task,
    capsys,
):
    mocker.patch(
        "tracer.utils.eval._process_trace_mapping",
        side_effect=ValueError(f"mapping blew up: {MARKER}"),
    )

    with capture_logs() as logs:
        result = evaluate_trace_observe._original_func(
            trace_id=str(trace.id),
            custom_eval_config_id=str(custom_eval_config.id),
            eval_task_id=str(eval_task.id),
        )

    assert result is False
    eval_task.refresh_from_db()
    assert eval_task.failed_spans[-1]["error"] == EVALUATION_FAILED_REASON
    assert MARKER not in repr(eval_task.failed_spans)
    row = EvalLogger.objects.get(trace=trace, custom_eval_config=custom_eval_config)
    assert row.error is True
    assert row.results_explanation == {"reason": EVALUATION_FAILED_REASON}
    assert row.error_message == FAILED_MESSAGE
    assert MARKER not in repr(
        [row.output_metadata, row.results_explanation, row.eval_explanation]
    )
    assert_input_error_logged(logs, "evaluate_trace_observe_input_error", "ValueError")
    captured = capsys.readouterr()
    assert MARKER not in captured.out + captured.err


@pytest.mark.django_db
def test_a_session_value_error_records_the_fixed_reason(
    mocker,
    no_retired_redirect,
    session_id,
    custom_eval_config,
    eval_task,
    capsys,
):
    mocker.patch(
        "tracer.utils.eval._process_session_mapping",
        side_effect=ValueError(f"mapping blew up: {MARKER}"),
    )

    with capture_logs() as logs:
        result = evaluate_trace_session_observe._original_func(
            session_id=session_id,
            custom_eval_config_id=str(custom_eval_config.id),
            eval_task_id=str(eval_task.id),
        )

    assert result is False
    eval_task.refresh_from_db()
    assert eval_task.failed_spans[-1]["error"] == EVALUATION_FAILED_REASON
    assert MARKER not in repr(eval_task.failed_spans)
    row = EvalLogger.objects.get(
        trace_session_id=session_id, custom_eval_config=custom_eval_config
    )
    assert row.error is True
    assert row.results_explanation == {"reason": EVALUATION_FAILED_REASON}
    assert row.error_message == FAILED_MESSAGE
    assert MARKER not in repr(
        [row.output_metadata, row.results_explanation, row.eval_explanation]
    )
    assert_input_error_logged(
        logs, "evaluate_trace_session_observe_input_error", "ValueError"
    )
    captured = capsys.readouterr()
    assert MARKER not in captured.out + captured.err


# -- 4. A missing required attribute is user-fixable text and is kept ---------


@pytest.mark.django_db
def test_a_trace_missing_attribute_keeps_its_own_text(
    no_retired_redirect, trace, observation_span, custom_eval_config, eval_task
):
    custom_eval_config.mapping = {"input": "no_such_trace_field"}
    custom_eval_config.save(update_fields=["mapping"])
    expected = (
        "Required attribute 'no_such_trace_field' for key 'input' "
        f"not found on trace {trace.id}"
    )

    with capture_logs() as logs:
        result = evaluate_trace_observe._original_func(
            trace_id=str(trace.id),
            custom_eval_config_id=str(custom_eval_config.id),
            eval_task_id=str(eval_task.id),
        )

    assert result is False
    eval_task.refresh_from_db()
    assert eval_task.failed_spans[-1]["error"] == expected
    row = EvalLogger.objects.get(trace=trace, custom_eval_config=custom_eval_config)
    assert row.error is True
    assert row.results_explanation == {"reason": expected}
    assert row.error_message == f"Error during evaluation: {expected}"
    [warning] = [
        e for e in logs if e.get("event") == "evaluate_trace_observe_input_error"
    ]
    assert warning["error_type"] == "EvalInputError"


@pytest.mark.django_db
def test_a_session_missing_attribute_keeps_its_own_text(
    no_retired_redirect, session_id, custom_eval_config, eval_task
):
    custom_eval_config.mapping = {"input": "no_such_session_field"}
    custom_eval_config.save(update_fields=["mapping"])
    expected = (
        "Required attribute 'no_such_session_field' for key 'input' "
        f"not found on session {session_id}"
    )

    with capture_logs() as logs:
        result = evaluate_trace_session_observe._original_func(
            session_id=session_id,
            custom_eval_config_id=str(custom_eval_config.id),
            eval_task_id=str(eval_task.id),
        )

    assert result is False
    eval_task.refresh_from_db()
    assert eval_task.failed_spans[-1]["error"] == expected
    row = EvalLogger.objects.get(
        trace_session_id=session_id, custom_eval_config=custom_eval_config
    )
    assert row.error is True
    assert row.results_explanation == {"reason": expected}
    assert row.error_message == f"Error during evaluation: {expected}"
    [warning] = [
        e
        for e in logs
        if e.get("event") == "evaluate_trace_session_observe_input_error"
    ]
    assert warning["error_type"] == "EvalInputError"


# -- 5. A span missing a mapped attribute is a skip, not a failure ------------


@pytest.mark.django_db
@pytest.mark.parametrize("activity", SPAN_ENTRY_POINTS)
def test_a_span_missing_attribute_is_a_skip(
    activity, mocker, observation_span, custom_eval_config
):
    mocker.patch(
        "tracer.services.clickhouse.v2.eval_loader.get_observation_span",
        return_value=observation_span,
    )
    custom_eval_config.mapping = {"input": "no_such_attribute"}
    custom_eval_config.save(update_fields=["mapping"])

    result = activity._original_func(observation_span.id, custom_eval_config.id)

    assert result is False
    row = EvalLogger.objects.get(
        observation_span=observation_span, custom_eval_config=custom_eval_config
    )
    assert row.error is False
    assert row.skipped_reason.startswith("missing_required_attribute")
    assert row.skipped_reason == "missing_required_attribute: no_such_attribute"


# -- 6. _run_failure_text -----------------------------------------------------


class _InputTooLarge(Exception):
    code = INPUT_TOO_LARGE_NOT_SENT


def test_an_input_error_keeps_its_text():
    text = "Required attribute 'a' for key 'b' not found on trace 1"

    assert _run_failure_text(EvalInputError(text)) == text


def test_the_fixed_filter_mapping_refusal_keeps_its_text():
    error = ValueError(_SAFE_FILTER_MAPPING_ERROR)

    assert _run_failure_text(error) == _SAFE_FILTER_MAPPING_ERROR


def test_an_input_too_large_refusal_keeps_its_text():
    text = "The input is too large to grade."

    assert _run_failure_text(_InputTooLarge(text)) == text


def test_an_error_wrapping_a_refusal_records_only_the_refusal_text():
    text = "The input is too large to grade."
    try:
        try:
            raise _InputTooLarge(text)
        except _InputTooLarge as refusal:
            raise RuntimeError(f"provider replied 500: {MARKER}") from refusal
    except RuntimeError as wrapped:
        reason = _run_failure_text(wrapped)

    assert reason == text
    assert MARKER not in reason


def test_a_judge_error_gives_the_fixed_reason():
    error = RuntimeError(f"provider replied 500: {MARKER}")

    assert _run_failure_text(error) == EVALUATION_FAILED_REASON


def test_a_plain_value_error_gives_the_fixed_reason():
    error = ValueError(f"judge said: {MARKER}")

    assert _run_failure_text(error) == EVALUATION_FAILED_REASON


def test_a_setup_error_keeps_its_own_text():
    from agentic_eval.core.embeddings.serving_client import ServingUnavailableError

    text = "Synthetic setup text that says what to change."

    assert _run_failure_text(ServingUnavailableError(text)) == text
