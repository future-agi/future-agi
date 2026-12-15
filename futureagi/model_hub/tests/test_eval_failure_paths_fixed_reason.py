"""These eval failure paths record the fixed reason and log only the class.

A judge's exception text can quote a provider's reply, so none of these paths
stores it, returns it or logs it. The judge is a fake that raises; synthetic
data only. The dataset-row preview, the dataset evaluation runner, the
template test, playground and trace-run endpoints, composite children and
dataset runs, the traced composite runs and the tag-triggered span runner are
covered here; the simulate and standalone paths are covered next to their
existing tests.
"""

import json
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

import model_hub.views.eval_runner as runner_module
import model_hub.views.utils.evals as evals_module
from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
from tfc.utils.error_codes import get_error_message

MARKER = "synthetic-provider-body-7f3a"
REFUSAL_TEXT = "This input is too large to grade. Nothing was sent or charged."


# Stands in for the enterprise refusal class, matched by its module and name.
InputTooLarge = type(
    "InputTooLargeNotSent",
    (Exception,),
    {
        "__module__": "ee.evals.llm.agent_evaluator.evaluator",
        "code": INPUT_TOO_LARGE_NOT_SENT,
    },
)


class CodedOnly(Exception):
    """Carries the refusal's code but is not the refusal."""

    code = INPUT_TOO_LARGE_NOT_SENT


def judge_error():
    return RuntimeError(f"provider replied 500: {{'detail': '{MARKER}'}}")


def judge_value_error():
    """A ValueError, whose text the old reason helper passed through."""
    return ValueError(f"provider replied 500: {{'detail': '{MARKER}'}}")


def assert_no_live_exception_or_text(logs):
    assert MARKER not in repr(logs)
    assert not [e for e in logs if e.get("exc_info")]


def test_a_failed_dataset_row_preview_records_and_returns_a_fixed_reason(
    monkeypatch,
):
    monkeypatch.setattr(evals_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(evals_module, "get_current_organization", lambda: None)
    monkeypatch.setattr(evals_module, "read_evaluation_column_types", lambda _: {})
    monkeypatch.setattr(evals_module, "read_evaluation_workspace", lambda _: None)
    monkeypatch.setattr(evals_module, "process_mapping", lambda *_a, **_kw: ([], []))
    log = SimpleNamespace(config="{}", status="processing", save=MagicMock())
    runner = MagicMock()
    runner._handle_api_call.return_value = log
    runner.map_fields.side_effect = judge_error()

    with capture_logs() as logs:
        result = evals_module.process_eval_for_single_row(
            runner,
            SimpleNamespace(organization=None),
            SimpleNamespace(id=1),
            {},
            {},
            False,
            None,
            MagicMock(),
            False,
            "dataset",
            1,
        )

    assert result == {"reason": EVALUATION_FAILED_REASON, "output_type": "reason"}
    assert json.loads(log.config)["output"] == {
        "output": None,
        "reason": EVALUATION_FAILED_REASON,
    }
    log.save.assert_called_once()
    assert MARKER not in log.config
    [failed] = [e for e in logs if e.get("event") == "evaluation_row_run_failed"]
    assert failed["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)


def test_a_failed_traced_composite_run_records_a_fixed_reason():
    from tracer.utils.eval import _composite_failure_reason

    with capture_logs() as logs:
        reason = _composite_failure_reason(judge_error())

    assert reason == EVALUATION_FAILED_REASON
    [failed] = [e for e in logs if e.get("event") == "composite_evaluation_failed"]
    assert failed["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)


RUNNER_CONFIG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
RUNNER_TAGS = [
    {
        "type": "OBSERVATION_SPAN_TYPE",
        "value": "LLM",
        "custom_eval_config_id": str(RUNNER_CONFIG_ID),
    }
]


def _tag_runner_span(monkeypatch, save):
    """A span the tag-triggered runner loads, with its reads and writes faked."""
    from tracer.services.clickhouse.v2 import eval_loader
    from tracer.utils import eval as eval_module

    span = SimpleNamespace(
        id="span-runner-1",
        project_id="project-runner-1",
        trace=None,
        observation_type="llm",
        eval_status=None,
        save=save,
    )
    monkeypatch.setattr(
        eval_module, "_runner_span_project_id", lambda _span_id: span.project_id
    )
    monkeypatch.setattr(
        eval_loader, "get_observation_span", lambda _span_id, project_id: span
    )
    custom_eval_config = MagicMock()
    scoped_configs = (
        custom_eval_config.no_workspace_objects.using.return_value.filter.return_value
    )
    scoped_configs.values_list.return_value = [RUNNER_CONFIG_ID]
    monkeypatch.setattr(eval_module, "CustomEvalConfig", custom_eval_config)
    monkeypatch.setattr(eval_module, "EvalLogger", MagicMock())
    return eval_module, span


def test_a_failed_tag_triggered_span_eval_records_a_fixed_reason(monkeypatch):
    from model_hub.models.choices import StatusType

    eval_module, span = _tag_runner_span(monkeypatch, MagicMock())

    def failing_evaluation(*_args, **_kwargs):
        raise judge_error()

    monkeypatch.setattr(eval_module, "evaluate_observation_span", failing_evaluation)

    with capture_logs() as logs:
        eval_module.eval_observation_span_runner._original_func(span.id, RUNNER_TAGS)

    stored = eval_module.EvalLogger.objects.create.call_args.kwargs
    assert stored["output_metadata"]["error"] == EVALUATION_FAILED_REASON
    assert stored["results_explanation"] == {"reason": EVALUATION_FAILED_REASON}
    expected_message = f"Error during evaluation: {EVALUATION_FAILED_REASON}"
    assert stored["error_message"] == expected_message
    assert stored["eval_explanation"] == expected_message
    assert MARKER not in repr(stored)
    [failed] = [
        e for e in logs if e.get("event") == "eval_observation_span_runner_eval_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)
    assert span.eval_status == StatusType.COMPLETED.value


def test_a_failed_tag_triggered_run_logs_only_the_error_class(monkeypatch, capsys):
    from model_hub.models.choices import StatusType

    # The first save (marking the span completed) fails; the second marks it
    # failed.
    eval_module, span = _tag_runner_span(
        monkeypatch, MagicMock(side_effect=[judge_error(), None])
    )
    monkeypatch.setattr(
        eval_module, "evaluate_observation_span", lambda *_args, **_kwargs: True
    )

    with capture_logs() as logs:
        eval_module.eval_observation_span_runner._original_func(span.id, RUNNER_TAGS)

    assert span.eval_status == StatusType.FAILED.value
    assert span.save.call_count == 2
    [failed] = [
        e for e in logs if e.get("event") == "eval_observation_span_runner_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)
    printed = capsys.readouterr()
    assert MARKER not in printed.out
    assert MARKER not in printed.err


def _row_runner(monkeypatch, error):
    """A dataset runner whose evaluation of a row raises ``error``."""
    monkeypatch.setattr(
        runner_module, "read_evaluation_column_types", lambda *_a, **_kw: {}
    )
    runner = object.__new__(runner_module.EvaluationRunner)
    runner.user_eval_metric = SimpleNamespace(
        config={"config": {}, "reason_column": False}, name="failure-path-metric"
    )
    runner.experiment_dataset = None
    runner.optimize = None
    runner.update_config_list_values = MagicMock(return_value={})
    runner._handle_api_call = MagicMock(return_value=None)
    runner._run_evaluation = MagicMock(side_effect=error)
    runner._handle_api_call_status = MagicMock()
    return runner


def _run_row(runner):
    row = SimpleNamespace(id=1, dataset_id=1)
    with capture_logs() as logs:
        response, status, value = runner._process_eval_result(row, {})
    return response, status, value, logs


def test_a_failed_dataset_runner_row_records_a_fixed_reason(monkeypatch, capsys):
    from model_hub.models.choices import CellStatus

    runner = _row_runner(monkeypatch, judge_value_error())

    response, status, value, logs = _run_row(runner)

    assert response == {"reason": EVALUATION_FAILED_REASON}
    assert status == value == CellStatus.ERROR.value
    [failed] = [e for e in logs if e.get("event") == "Error in evaluation of row"]
    assert failed["error_type"] == "ValueError"
    assert_no_live_exception_or_text(logs)
    printed = capsys.readouterr()
    assert MARKER not in printed.out
    assert MARKER not in printed.err


def test_a_refused_dataset_runner_row_keeps_the_refusal_text(monkeypatch):
    runner = _row_runner(monkeypatch, InputTooLarge(REFUSAL_TEXT))

    response, _status, _value, logs = _run_row(runner)

    assert response == {"reason": REFUSAL_TEXT}
    [refused] = [e for e in logs if e.get("error_code") == INPUT_TOO_LARGE_NOT_SENT]
    assert refused["log_level"] == "warning"


def test_an_error_that_only_carries_the_refusal_code_is_an_ordinary_failure(
    monkeypatch,
):
    try:
        try:
            raise CodedOnly(f"provider replied 500: {MARKER}")
        except CodedOnly as coded:
            raise RuntimeError("wrapped") from coded
    except RuntimeError as wrapped:
        runner = _row_runner(monkeypatch, wrapped)

    response, _status, _value, logs = _run_row(runner)

    assert response == {"reason": EVALUATION_FAILED_REASON}
    assert_no_live_exception_or_text(logs)


@pytest.mark.parametrize(
    "error",
    [
        EvalConfigError("No input received for 'response'. Please check your input."),
        ValueError(get_error_message("EVALUATION_NOT_FOR_ERROR_CELL")),
    ],
    ids=["missing-input", "error-cell"],
)
def test_a_dataset_runner_row_keeps_the_text_of_an_input_the_user_can_fix(
    monkeypatch, error
):
    runner = _row_runner(monkeypatch, error)

    response, _status, _value, _logs = _run_row(runner)

    assert response == {"reason": str(error)}


def test_a_row_without_a_mapping_keeps_the_backends_own_reason(monkeypatch):
    runner = _row_runner(monkeypatch, judge_value_error())

    with capture_logs():
        response, _status, _value = runner._process_eval_result(
            SimpleNamespace(id=1, dataset_id=1), None
        )

    assert response == {"reason": runner_module.EVAL_NO_MAPPING_REASON}
    runner._run_evaluation.assert_not_called()


def test_a_column_that_cannot_be_read_does_not_carry_the_nested_text(monkeypatch):
    def unreadable(*_args, **_kwargs):
        raise judge_value_error()

    monkeypatch.setattr(runner_module, "_resolve_column_reference", unreadable)
    runner = object.__new__(runner_module.EvaluationRunner)
    runner.replace_column_id = None
    runner.column = SimpleNamespace(id=1)
    runner.dataset = SimpleNamespace(id=1)

    with capture_logs() as logs:
        with pytest.raises(EvalConfigError) as raised:
            row = SimpleNamespace(dataset_id=1)
            runner._replace_dynamic_ids("{{some_column}}", row)

    assert "some_column" in str(raised.value)
    assert MARKER not in str(raised.value)
    assert MARKER not in repr(logs)


def test_a_failed_dataset_row_task_logs_only_the_error_class(monkeypatch):
    monkeypatch.setattr(runner_module, "close_old_connections", lambda: None)
    runner = object.__new__(runner_module.EvaluationRunner)
    runner._process_eval_result = MagicMock(side_effect=judge_value_error())

    with capture_logs() as logs:
        with pytest.raises(ValueError):
            runner._process_and_create_cell(SimpleNamespace(id=7), {}, None, None)

    [failed] = [e for e in logs if e.get("event") == "eval_row_processing_failed"]
    assert failed["error_type"] == "ValueError"
    assert_no_live_exception_or_text(logs)


@pytest.mark.parametrize("prior_score", ["", "0.93"], ids=["empty", "scored"])
def test_a_failed_dataset_row_future_stores_a_fixed_reason_in_its_cell(
    monkeypatch, prior_score
):
    import tfc.utils.distributed_state as distributed_state
    from model_hub.models.choices import CellStatus

    row = SimpleNamespace(id=7)
    rows = MagicMock()
    rows.__iter__.return_value = iter([row])
    query = MagicMock()
    query.filter.return_value = query
    query.order_by.return_value = rows
    row_model = MagicMock()
    row_model.objects.filter.return_value.select_related.return_value = query
    cell_model = MagicMock()
    cell_model.objects.filter.return_value.first.return_value = SimpleNamespace(
        id=4, status=CellStatus.RUNNING.value, value=prior_score, value_infos="{}"
    )
    for name, value in {
        "Dataset": MagicMock(),
        "Row": row_model,
        "Cell": cell_model,
        "bulk_update_or_create_cells": MagicMock(),
        "wrap_for_thread": lambda function: function,
    }.items():
        monkeypatch.setattr(runner_module, name, value)
    monkeypatch.setattr(
        distributed_state,
        "evaluation_tracker",
        SimpleNamespace(should_cancel=lambda _metric_id: False),
    )
    runner = object.__new__(runner_module.EvaluationRunner)
    runner.dataset = SimpleNamespace(id=1)
    runner.user_eval_metric = SimpleNamespace(
        id=2, name="failure-path-metric", config={"mapping": {}}
    )
    runner.experiment_dataset = None
    runner.optimize = None
    runner.cancel_event = False
    runner._get_column_config = MagicMock()
    runner._create_or_update_column = MagicMock(return_value=SimpleNamespace(id=3))
    runner._process_and_create_cell = MagicMock(side_effect=judge_value_error())
    runner._check_and_update_eval_status = MagicMock()

    with capture_logs() as logs:
        runner.update_cell(row_ids=[7])

    update = cell_model.objects.filter.return_value.update
    update.assert_called_once()
    fields = update.call_args.kwargs
    assert fields["status"] == CellStatus.ERROR.value
    stored = json.loads(fields["value_infos"])
    assert stored["error"] == EVALUATION_FAILED_REASON
    assert stored["reason"] == EVALUATION_FAILED_REASON
    if prior_score:
        assert fields["value"] == prior_score
        assert stored["preserved_value"] == prior_score
    else:
        assert json.loads(fields["value"]) == stored
    assert MARKER not in repr(update.call_args_list)
    [failed] = [e for e in logs if e.get("event") == "eval_row_future_failed"]
    assert failed["error_type"] == "ValueError"
    assert_no_live_exception_or_text(logs)


def test_a_failed_dataset_run_records_a_fixed_reason(monkeypatch, capsys):
    from model_hub.utils import eval_cell_status

    stopped = MagicMock()
    monkeypatch.setattr(eval_cell_status, "mark_eval_cells_stopped", stopped)
    monkeypatch.setattr(runner_module, "UserEvalMetric", MagicMock())
    runner = object.__new__(runner_module.EvaluationRunner)
    runner.user_eval_metric = SimpleNamespace(id=2, status=None)
    runner.user_eval_metric_id = 2
    runner.load_user_eval_metric = MagicMock(side_effect=judge_value_error())

    with capture_logs() as logs:
        with pytest.raises(ValueError):
            runner.run_prompt()

    assert stopped.call_args.kwargs["reason"] == EVALUATION_FAILED_REASON
    [failed] = [e for e in logs if e.get("event") == "Exception in run_prompt"]
    assert failed["error_type"] == "ValueError"
    assert_no_live_exception_or_text(logs)
    printed = capsys.readouterr()
    assert MARKER not in printed.out
    assert MARKER not in printed.err


@pytest.mark.django_db
def test_a_failed_template_test_logs_only_the_error_class(auth_client, user, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name="failure-path-template-test",
        organization=user.organization,
        workspace=workspace,
        owner="user",
        eval_type="code",
        config={
            "code": "def evaluate(**kwargs): return True",
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output"],
        },
    )
    with (
        capture_logs() as logs,
        patch(
            "model_hub.views.separate_evals.run_eval_func",
            side_effect=judge_error(),
        ),
    ):
        response = auth_client.post(
            "/model-hub/test-evaluation/",
            {
                "name": "failure-path-template-test",
                "template_type": "Function",
                "template_id": str(template.id),
                "eval_type_id": "CustomCodeEval",
                "model": "",
                "output_type": "Pass/Fail",
                "required_keys": ["output"],
                "input_data_types": {"output": "text"},
                "config": {
                    "mapping": {"output": "same"},
                    "config": {"code": "def evaluate(**kwargs): return True"},
                },
            },
            format="json",
        )

    assert response.status_code == 400
    assert MARKER not in response.content.decode()
    [failed] = [e for e in logs if e.get("event") == "evaluation_template_test_failed"]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)


def _code_template(organization, workspace, name):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="code",
        config={
            "code": "def evaluate(**kwargs): return True",
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output"],
        },
        visible_ui=True,
    )


@pytest.mark.django_db
def test_a_failed_playground_run_logs_only_the_error_class(
    auth_client, user, workspace
):
    template = _code_template(user.organization, workspace, "failure-path-playground")
    with (
        capture_logs() as logs,
        patch(
            "model_hub.views.separate_evals.run_eval_func",
            side_effect=judge_error(),
        ) as run,
    ):
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(template.id),
                "model": "",
                "mapping": {"output": "same"},
                "config": {"params": {}},
            },
            format="json",
        )

    run.assert_called_once()
    assert response.status_code == 400
    assert response.data["message"] == EVALUATION_FAILED_REASON
    assert MARKER not in response.content.decode()
    [failed] = [e for e in logs if e.get("event") == "eval_playground_execution_failed"]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)


@pytest.mark.django_db
def test_a_failed_trace_run_returns_a_fixed_reason_and_logs_only_the_class(
    organization, workspace, monkeypatch
):
    from model_hub.views.separate_evals import TraceEvalView
    from tracer.models.trace import Trace

    template = _code_template(organization, workspace, "failure-path-trace-run")
    trace_id = "00000000-0000-4000-8000-0000000000a1"
    trace = SimpleNamespace(id=trace_id, input={"output": "same"}, output={})
    monkeypatch.setattr(Trace.objects, "get", lambda **_kw: trace)
    run = MagicMock(side_effect=judge_error())
    monkeypatch.setattr(evals_module, "run_eval_func", run)
    request = SimpleNamespace(
        data={"trace_id": trace_id, "model": "turing_large"},
        organization=organization,
    )

    with capture_logs() as logs:
        response = TraceEvalView().post(request, template.id)

    run.assert_called_once()
    assert response.status_code == 200
    result = response.data["result"]
    assert result["status"] == "failed"
    assert result["reason"] == EVALUATION_FAILED_REASON
    assert MARKER not in repr(response.data)
    [failed] = [
        e for e in logs if e.get("event") == "trace_evaluation_execution_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)


@pytest.fixture
def composite_child_link(organization, workspace):
    child = EvalTemplate.no_workspace_objects.create(
        name="failure-path-child",
        organization=organization,
        workspace=workspace,
        owner="user",
        config={"output": "Pass/Fail", "eval_type_id": "CustomPromptEvaluator"},
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name="failure-path-composite",
        organization=organization,
        workspace=workspace,
        owner="user",
        template_type="composite",
        config={},
    )
    link = CompositeEvalChild.objects.create(
        parent=parent, child=child, order=0, weight=1.0
    )
    return parent, link


def _run_composite_child(parent, link, organization, error, caplog):
    from model_hub.utils.composite_execution import execute_composite_children_sync

    with (
        caplog.at_level(logging.DEBUG),
        patch("model_hub.views.utils.evals.run_eval_func", side_effect=error),
    ):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=organization,
        )
    [child_result] = outcome.child_results
    return child_result, outcome


@pytest.mark.django_db
def test_a_failed_composite_child_records_a_fixed_reason(
    organization, composite_child_link, caplog
):
    parent, link = composite_child_link

    child_result, outcome = _run_composite_child(
        parent, link, organization, judge_value_error(), caplog
    )

    assert child_result.status == "failed"
    assert child_result.error == EVALUATION_FAILED_REASON
    assert MARKER not in repr(outcome)
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.django_db
def test_a_refused_composite_child_keeps_the_refusal_text(
    organization, composite_child_link, caplog
):
    parent, link = composite_child_link

    child_result, _outcome = _run_composite_child(
        parent, link, organization, InputTooLarge(REFUSAL_TEXT), caplog
    )

    assert child_result.status == "failed"
    assert child_result.error == REFUSAL_TEXT


@pytest.mark.django_db
def test_a_coded_composite_child_error_is_an_ordinary_failure(
    organization, composite_child_link, caplog
):
    parent, link = composite_child_link

    child_result, outcome = _run_composite_child(
        parent, link, organization, CodedOnly(f"provider: {MARKER}"), caplog
    )

    assert child_result.error == EVALUATION_FAILED_REASON
    assert MARKER not in repr(outcome)


def test_a_failed_composite_dataset_row_records_a_fixed_reason(monkeypatch, caplog):
    from model_hub.tasks import composite_runner as module

    cell = MagicMock()
    monkeypatch.setattr(module, "Cell", cell)
    runner = object.__new__(module.CompositeEvaluationRunner)
    runner.dataset = SimpleNamespace(id=1)
    runner.user_eval_metric = SimpleNamespace(id=2, config={})
    runner._resolve_row_mapping = MagicMock(side_effect=judge_value_error())

    with caplog.at_level(logging.DEBUG):
        runner._run_single_row(SimpleNamespace(id=3), SimpleNamespace(), None)

    updates = cell.objects.filter.return_value.update.call_args_list
    assert len(updates) == 2
    assert json.loads(updates[0].kwargs["value"])["error"] == EVALUATION_FAILED_REASON
    assert json.loads(updates[1].kwargs["value_infos"])["error"] == (
        EVALUATION_FAILED_REASON
    )
    assert MARKER not in repr(updates)
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_a_failed_composite_dataset_run_marks_its_cells_with_a_fixed_reason(
    monkeypatch, caplog
):
    from model_hub.tasks import composite_runner as module
    from model_hub.utils import eval_cell_status

    stopped = MagicMock()
    monkeypatch.setattr(eval_cell_status, "mark_eval_cells_stopped", stopped)
    runner = object.__new__(module.CompositeEvaluationRunner)
    runner.template = SimpleNamespace(id=1)
    runner.user_eval_metric_id = 2
    runner.user_eval_metric = SimpleNamespace(id=2)
    runner._set_metric_status = MagicMock()
    runner._get_or_create_column = MagicMock(side_effect=judge_value_error())

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ValueError):
            runner.run_prompt()

    assert stopped.call_args.kwargs["reason"] == EVALUATION_FAILED_REASON
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def _logged(caplog, message):
    return [record for record in caplog.records if record.getMessage() == message]


def _failing_composite_run(monkeypatch, set_status, stopped):
    """A composite run whose column step fails, then ``set_status`` and
    ``stopped`` run its clean-up."""
    from model_hub.tasks import composite_runner as module
    from model_hub.utils import eval_cell_status

    monkeypatch.setattr(eval_cell_status, "mark_eval_cells_stopped", stopped)
    runner = object.__new__(module.CompositeEvaluationRunner)
    runner.template = SimpleNamespace(id=1)
    runner.user_eval_metric_id = 2
    runner.user_eval_metric = SimpleNamespace(id=2)
    runner._set_metric_status = set_status
    runner._get_or_create_column = MagicMock(side_effect=judge_value_error())
    return runner


def test_a_composite_run_whose_status_update_fails_logs_only_the_error_class(
    monkeypatch, caplog
):
    stopped = MagicMock()
    # The first call marks the run running; the second, marking it failed,
    # raises.
    set_status = MagicMock(side_effect=[None, judge_error()])
    runner = _failing_composite_run(monkeypatch, set_status, stopped)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ValueError):
            runner.run_prompt()

    assert set_status.call_count == 2
    assert stopped.call_args.kwargs["reason"] == EVALUATION_FAILED_REASON
    failed = "Failed to mark user_eval_metric as ERROR: RuntimeError"
    assert len(_logged(caplog, failed)) == 1
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_a_composite_run_whose_cells_cannot_be_marked_logs_only_the_error_class(
    monkeypatch, caplog
):
    stopped = MagicMock(side_effect=judge_error())
    runner = _failing_composite_run(monkeypatch, MagicMock(), stopped)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ValueError):
            runner.run_prompt()

    assert stopped.call_args.kwargs["reason"] == EVALUATION_FAILED_REASON
    failed = "Failed to mark composite cells as ERROR: RuntimeError"
    assert len(_logged(caplog, failed)) == 1
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_a_composite_row_whose_cells_cannot_be_marked_logs_only_the_error_class(
    monkeypatch, caplog
):
    from model_hub.tasks import composite_runner as module

    cell = MagicMock()
    update = cell.objects.filter.return_value.update
    update.side_effect = judge_error()
    monkeypatch.setattr(module, "Cell", cell)
    runner = object.__new__(module.CompositeEvaluationRunner)
    runner.dataset = SimpleNamespace(id=1)
    runner.user_eval_metric = SimpleNamespace(id=2, config={})
    runner._resolve_row_mapping = MagicMock(side_effect=judge_value_error())

    with caplog.at_level(logging.DEBUG):
        runner._run_single_row(SimpleNamespace(id=3), SimpleNamespace(), None)

    stored = json.loads(update.call_args.kwargs["value"])
    assert stored["error"] == EVALUATION_FAILED_REASON
    assert MARKER not in repr(update.call_args_list)
    failed = "Failed to mark composite cell as ERROR: RuntimeError"
    assert len(_logged(caplog, failed)) == 1
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
