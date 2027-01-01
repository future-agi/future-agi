"""A failed eval run never stores, returns or logs the judge's own text.

A judge's exception can quote a provider's reply, so the span, trace and
session paths record a fixed reason, and log the error class only. The input
errors a user can fix (a missing attribute on a trace or session) keep their
own text, which the backend writes. Synthetic data only.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

import model_hub.tasks  # noqa: F401 -- breaks the tracer.utils.eval import cycle
from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
from model_hub.types import CompositeChildResult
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


# Stands in for the enterprise refusal class, matched by its module and name.
_InputTooLarge = type(
    "InputTooLargeNotSent",
    (Exception,),
    {
        "__module__": "ee.evals.llm.agent_evaluator.evaluator",
        "code": INPUT_TOO_LARGE_NOT_SENT,
    },
)


class _CodedOnly(Exception):
    """Carries the refusal's code but is not the refusal."""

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


def test_an_error_that_only_carries_the_refusal_code_gives_the_fixed_reason():
    try:
        try:
            raise _CodedOnly(f"provider replied 500: {MARKER}")
        except _CodedOnly as coded:
            raise RuntimeError("wrapped") from coded
    except RuntimeError as wrapped:
        reason = _run_failure_text(wrapped)

    assert reason == EVALUATION_FAILED_REASON
    assert _run_failure_text(_CodedOnly(MARKER)) == EVALUATION_FAILED_REASON


def test_a_judge_error_gives_the_fixed_reason():
    error = RuntimeError(f"provider replied 500: {MARKER}")

    assert _run_failure_text(error) == EVALUATION_FAILED_REASON


def test_a_plain_value_error_gives_the_fixed_reason():
    error = ValueError(f"judge said: {MARKER}")

    assert _run_failure_text(error) == EVALUATION_FAILED_REASON


PHONE = "+15550100999"
PROVIDER_MARKER = "synthetic-provider-body-91c2"


def _raise_with_marker():
    return RuntimeError(f"provider replied 500: {PROVIDER_MARKER}")


# -- 7. The voice call-log fallback logs no payload text ---------------------


def test_a_voice_call_log_parse_error_logs_no_payload_text(mocker):
    from tracer.utils.eval import _voice_call_log

    mocker.patch(
        "tracer.services.observability_providers.ObservabilityService.process_raw_logs",
        side_effect=ValueError(f"bad startedAt '{PHONE}'"),
    )
    span = SimpleNamespace(id="span-voice-1", provider="vapi")

    with capture_logs() as logs:
        result = _voice_call_log(span, {"startedAt": PHONE}, {})

    assert result == {}
    [event] = [e for e in logs if e.get("event") == "voice_call_log_unavailable"]
    assert event["error_type"] == "ValueError"
    assert "exception_traceback" in event
    assert "exc_info" not in event
    for value in event.values():
        assert PHONE not in repr(value)
    assert PHONE not in repr(logs)


# -- 8. The SDK evaluation activity stores and returns the fixed reason ------


def test_a_failed_sdk_evaluation_stores_and_returns_the_fixed_reason(mocker):
    from tfc.temporal.evaluations import activities

    evaluation = SimpleNamespace(
        id="evaluation-1",
        status="pending",
        input_data={},
        model_name=None,
        user=None,
        workspace=None,
        eval_config={},
        organization=None,
        eval_template=None,
        metadata=None,
        error_message=None,
        save=MagicMock(),
    )
    model = MagicMock()
    model.objects.select_related.return_value.get.return_value = evaluation
    mocker.patch("model_hub.models.evaluation.Evaluation", model)
    mocker.patch.object(activities, "close_old_connections", lambda: None)
    mocker.patch("sdk.utils.evaluations._run_eval", side_effect=_raise_with_marker())

    with capture_logs() as logs:
        result = activities._run_single_evaluation_sync("evaluation-1")

    assert result["status"] == "FAILED"
    assert result["error"] == EVALUATION_FAILED_REASON
    assert evaluation.error_message == EVALUATION_FAILED_REASON
    assert PROVIDER_MARKER not in repr([result, evaluation.__dict__, logs])


# -- 9. Composite failure rows hold the fixed reason --------------------------


@pytest.fixture
def failing_composite(mocker):
    children = MagicMock()
    chain = children.objects.filter.return_value.select_related.return_value
    chain.order_by.return_value = [object()]
    mocker.patch("model_hub.models.evals_metric.CompositeEvalChild", children)
    mocker.patch(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        side_effect=_raise_with_marker(),
    )
    return MagicMock()


def _persisted_composite_row(mocker, logger_kwargs, target):
    from tracer.utils.eval import _write_eval_logger

    persist = mocker.patch("tracer.utils.eval._persist_eval_logger")
    _write_eval_logger(logger_kwargs, target, logger_kwargs["custom_eval_config"], None)
    [call] = persist.call_args_list
    return call.args[0]


def assert_fixed_composite_row(row):
    composite_message = f"Composite eval failed: {EVALUATION_FAILED_REASON}"
    assert row["error"] is True
    assert row["output_metadata"]["error"] == EVALUATION_FAILED_REASON
    assert row["results_explanation"] == {"reason": EVALUATION_FAILED_REASON}
    assert row["error_message"] == composite_message
    assert row["eval_explanation"] == composite_message
    assert PROVIDER_MARKER not in repr(row)


def test_a_failed_span_composite_row_holds_the_fixed_reason(mocker, failing_composite):
    from tracer.utils import eval as eval_module

    config = MagicMock()
    mocker.patch.object(eval_module, "CustomEvalConfig", MagicMock())
    eval_module.CustomEvalConfig.objects.using.return_value.get.return_value = config

    with capture_logs() as logs:
        kwargs = eval_module._execute_composite_on_span(
            "span-1", "config-1", None, observation_span=failing_composite
        )
        row = _persisted_composite_row(mocker, kwargs, failing_composite)

    assert_fixed_composite_row(row)
    assert PROVIDER_MARKER not in repr(logs)


def test_a_failed_trace_composite_row_holds_the_fixed_reason(mocker, failing_composite):
    from tracer.utils import eval as eval_module

    with capture_logs() as logs:
        kwargs = eval_module._execute_composite_on_trace(
            trace=failing_composite,
            anchor_span=MagicMock(),
            custom_eval_config=MagicMock(),
            eval_task_id=None,
        )
        row = _persisted_composite_row(mocker, kwargs, failing_composite)

    assert_fixed_composite_row(row)
    assert PROVIDER_MARKER not in repr(logs)


def test_a_failed_session_composite_row_holds_the_fixed_reason(
    mocker, failing_composite
):
    from tracer.utils import eval as eval_module

    with capture_logs() as logs:
        kwargs = eval_module._execute_composite_on_session(
            trace_session=failing_composite,
            custom_eval_config=MagicMock(),
            eval_task_id=None,
        )
        row = _persisted_composite_row(mocker, kwargs, failing_composite)

    assert_fixed_composite_row(row)
    assert PROVIDER_MARKER not in repr(logs)


@pytest.mark.parametrize("target", ["span", "trace", "session"])
def test_a_composite_with_a_failed_child_stores_an_error_and_no_score(
    mocker, failing_composite, target
):
    from tracer.utils import eval as eval_module

    children = [
        CompositeChildResult(child_id="1", child_name="tone", order=0, score=1.0),
        CompositeChildResult(
            child_id="2",
            child_name="facts",
            order=1,
            status="failed",
            error=EVALUATION_FAILED_REASON,
        ),
    ]
    mocker.patch(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        return_value=SimpleNamespace(
            aggregate_score=1.0,
            aggregate_pass=False,
            summary="one failed",
            child_results=children,
        ),
    )
    config = MagicMock()
    config.eval_template = SimpleNamespace(
        id="parent", aggregation_enabled=True, aggregation_function="avg", config={}
    )

    if target == "span":
        mocker.patch.object(eval_module, "CustomEvalConfig", MagicMock())
        using = eval_module.CustomEvalConfig.objects.using
        using.return_value.get.return_value = config
        row = eval_module._execute_composite_on_span(
            "span-1", "config-1", None, observation_span=failing_composite
        )
    elif target == "trace":
        row = eval_module._execute_composite_on_trace(
            trace=failing_composite,
            anchor_span=MagicMock(),
            custom_eval_config=config,
            eval_task_id=None,
        )
    else:
        row = eval_module._execute_composite_on_session(
            trace_session=failing_composite,
            custom_eval_config=config,
            eval_task_id=None,
        )

    reason = f"1 of 2 child evaluations failed. facts: {EVALUATION_FAILED_REASON}"
    assert (row["error"], row["output_str"]) == (True, "ERROR")
    assert row["error_message"] == f"Composite eval failed: {reason}"
    assert "output_float" not in row
    assert row["output_metadata"]["error"] == reason
    assert [child["status"] for child in row["output_metadata"]["children"]] == [
        "completed",
        "failed",
    ]


# -- 10. Class-only handlers log the class, not the error text ----------------


def assert_class_only_event(logs, event):
    [entry] = [e for e in logs if e.get("event") == event]
    assert entry["error_type"] == "RuntimeError"
    assert PROVIDER_MARKER not in repr(logs)
    assert not [e for e in logs if e.get("exc_info")]


def test_a_failed_composite_write_logs_the_class_only(mocker):
    from tracer.utils.eval import _write_eval_logger

    mocker.patch(
        "tracer.utils.eval._persist_eval_logger", side_effect=_raise_with_marker()
    )

    with capture_logs() as logs:
        _write_eval_logger({}, MagicMock(), MagicMock(), None)

    assert_class_only_event(logs, "composite_eval_logger_write_failed")


@pytest.mark.django_db
def test_an_unexpected_trace_failure_logs_the_class_only(
    mocker, no_retired_redirect, trace, observation_span, custom_eval_config
):
    mocker.patch(
        "tracer.utils.eval._process_trace_mapping", side_effect=_raise_with_marker()
    )

    with capture_logs() as logs:
        result = evaluate_trace_observe._original_func(
            trace_id=str(trace.id),
            custom_eval_config_id=str(custom_eval_config.id),
        )

    assert result is False
    assert_class_only_event(logs, "evaluate_trace_observe_failed")


@pytest.mark.django_db
def test_an_unexpected_session_failure_logs_the_class_only(
    mocker, no_retired_redirect, session_id, custom_eval_config
):
    mocker.patch(
        "tracer.utils.eval._process_session_mapping", side_effect=_raise_with_marker()
    )

    with capture_logs() as logs:
        result = evaluate_trace_session_observe._original_func(
            session_id=session_id,
            custom_eval_config_id=str(custom_eval_config.id),
        )

    assert result is False
    assert_class_only_event(logs, "evaluate_trace_session_observe_failed")


@pytest.mark.django_db
def test_a_failed_trace_task_update_logs_the_class_only(
    mocker, no_retired_redirect, trace, observation_span, custom_eval_config, eval_task
):
    mocker.patch(
        "tracer.utils.eval._process_trace_mapping",
        side_effect=ValueError("mapping failed"),
    )
    mocker.patch.object(
        type(eval_task), "save", side_effect=_raise_with_marker(), create=True
    )

    with capture_logs() as logs:
        evaluate_trace_observe._original_func(
            trace_id=str(trace.id),
            custom_eval_config_id=str(custom_eval_config.id),
            eval_task_id=str(eval_task.id),
        )

    assert_class_only_event(logs, "trace_eval_failed_spans_update_failed")


@pytest.mark.django_db
def test_a_failed_session_task_update_logs_the_class_only(
    mocker, no_retired_redirect, session_id, custom_eval_config, eval_task
):
    mocker.patch(
        "tracer.utils.eval._process_session_mapping",
        side_effect=ValueError("mapping failed"),
    )
    mocker.patch.object(
        type(eval_task), "save", side_effect=_raise_with_marker(), create=True
    )

    with capture_logs() as logs:
        evaluate_trace_session_observe._original_func(
            session_id=session_id,
            custom_eval_config_id=str(custom_eval_config.id),
            eval_task_id=str(eval_task.id),
        )

    assert_class_only_event(logs, "session_eval_failed_spans_update_failed")


def test_a_setup_error_keeps_its_own_text():
    from agentic_eval.core.embeddings.serving_client import ServingUnavailableError

    text = "Synthetic setup text that says what to change."

    assert _run_failure_text(ServingUnavailableError(text)) == text
