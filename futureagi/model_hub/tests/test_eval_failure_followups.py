"""Regression coverage for evaluation failure handling parity and log sanitization."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
from model_hub.utils.eval_input_validation import MissingEvalInputError
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
from sdk.utils.evaluations import StandaloneEvaluationError
from sdk.views.evaluations import _standalone_error_response
from tfc.temporal.evaluations.activities import (
    _failure_message,
    _run_single_evaluation_sync,
)
from tfc.tests import usage_refusal_fixtures
from tfc.utils.general_methods import GeneralMethods

usage_refusals = usage_refusal_fixtures.usage_refusals

MARKER = "synthetic-judge-reply-marker-91b7c3"


def _skip_connection_cleanup(monkeypatch, module) -> None:
    """These tests use no database. The production code calls
    close_old_connections(), which reaches pytest-django's blocker as soon as
    an earlier test on the same worker has left a connection open."""
    monkeypatch.setattr(module, "close_old_connections", lambda: None)


def _marked_error() -> RuntimeError:
    return RuntimeError(f"provider raw reply: {MARKER}")


def _assert_marker_absent(logs: list[dict], *extra_values: object) -> None:
    assert MARKER not in repr(logs)
    for entry in logs:
        assert "exc_info" not in entry
        assert "exception" not in entry
    for value in extra_values:
        assert MARKER not in repr(value)


def test_sync_and_async_missing_input_error_record_same_reason(monkeypatch):
    from sdk.utils import evaluations as sdk_evals

    template = SimpleNamespace(
        id=uuid.uuid4(),
        name="missing-input-parity",
        template_type="single",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
        },
    )
    user = SimpleNamespace(id=uuid.uuid4())
    org = SimpleNamespace(id=uuid.uuid4())
    workspace = SimpleNamespace(id=uuid.uuid4())
    expected = "No input received for 'input'. Please check your input."

    monkeypatch.setattr(
        "evaluations.engine.version_switch.build_from_version_enabled",
        lambda: False,
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        MagicMock(side_effect=MissingEvalInputError(expected, fields=("input",))),
    )

    with pytest.raises(StandaloneEvaluationError) as raised:
        sdk_evals._run_eval(
            eval_template=template,
            inputs={"input": ""},
            model="turing_large",
            user=user,
            workspace=workspace,
            eval_config={},
            organization=org,
        )

    sync_response = _standalone_error_response(GeneralMethods(), raised.value)
    async_reason = _failure_message(raised.value)

    assert sync_response.status_code == 400
    assert sync_response.data["message"] == expected
    assert async_reason == expected
    assert sync_response.data["message"] == async_reason


def test_sdk_crafted_refusal_code_without_enterprise_class_gets_fixed_reason():
    class CraftedRefusal(ValueError):
        code = INPUT_TOO_LARGE_NOT_SENT

    crafted = CraftedRefusal(f"crafted refusal text: {MARKER}")
    wrapped = StandaloneEvaluationError(crafted)

    response = _standalone_error_response(GeneralMethods(), wrapped)

    assert response.status_code == 400
    assert response.data.get("code") != INPUT_TOO_LARGE_NOT_SENT
    assert response.data["message"] == EVALUATION_FAILED_REASON
    assert MARKER not in repr(response.data)


def test_async_evaluation_activity_hides_marker_in_row_result_and_logs(monkeypatch):
    from model_hub.models.evaluation import Evaluation, StatusChoices
    from sdk.utils import evaluations as sdk_evals
    from tfc.temporal.evaluations import activities
    from tfc.temporal.evaluations import activities as eval_activities

    _skip_connection_cleanup(monkeypatch, activities)
    eval_id = str(uuid.uuid4())
    fake_eval = SimpleNamespace(
        id=eval_id,
        user=SimpleNamespace(id=uuid.uuid4()),
        eval_template=SimpleNamespace(id=uuid.uuid4(), name="async-marker-test"),
        workspace=SimpleNamespace(id=uuid.uuid4()),
        organization=SimpleNamespace(id=uuid.uuid4()),
        input_data={"input": "hello"},
        model_name="turing_large",
        eval_config={},
        status=StatusChoices.PENDING,
        error_message=None,
        metadata={},
        save=MagicMock(),
    )

    monkeypatch.setattr(eval_activities, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        Evaluation.objects,
        "select_related",
        lambda *_args: SimpleNamespace(get=lambda **_kw: fake_eval),
    )
    monkeypatch.setattr(
        Evaluation.no_workspace_objects,
        "filter",
        lambda **_kw: SimpleNamespace(update=lambda **_u: 1),
    )
    monkeypatch.setattr(
        sdk_evals,
        "_run_eval",
        MagicMock(side_effect=StandaloneEvaluationError(_marked_error())),
    )

    with capture_logs() as logs:
        outcome = _run_single_evaluation_sync(eval_id)

    assert outcome["status"] == "FAILED"
    assert outcome["error"] == EVALUATION_FAILED_REASON
    assert fake_eval.error_message == EVALUATION_FAILED_REASON
    _assert_marker_absent(logs, outcome, fake_eval.error_message)


def test_xl_run_simulate_evaluations_sanitizes_outer_exception(monkeypatch):
    from simulate.temporal.activities import xl
    from simulate.temporal.types.activities import RunSimulateEvaluationsInput

    _skip_connection_cleanup(monkeypatch, xl)

    class _FakeHeartbeater:
        def __init__(self, **_kwargs):
            self.details = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr("tfc.temporal.common.heartbeat.Heartbeater", _FakeHeartbeater)
    monkeypatch.setattr(xl.activity, "is_cancelled", lambda: False)
    select_related = MagicMock(side_effect=_marked_error())
    monkeypatch.setattr(xl.CallExecution.objects, "select_related", select_related)

    with capture_logs() as logs:
        output = asyncio.run(
            xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(uuid.uuid4()))
            )
        )

    assert output.success is False
    assert output.error == EVALUATION_FAILED_REASON
    [failed] = [
        e for e in logs if e.get("event") == "simulate_evaluations_activity_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    # The marked error came from the call, not from an earlier step.
    select_related.assert_called_once()
    _assert_marker_absent(logs, output)


def test_xl_run_evaluations_standalone_sanitizes_outer_exception(monkeypatch):
    from simulate.temporal.activities import xl

    _skip_connection_cleanup(monkeypatch, xl)

    call_execution = SimpleNamespace(
        id=uuid.uuid4(),
        test_execution=SimpleNamespace(run_test=SimpleNamespace(id=uuid.uuid4())),
        refresh_from_db=MagicMock(side_effect=_marked_error()),
        eval_outputs={},
    )
    monkeypatch.setattr(xl, "_check_eval_completion", MagicMock())

    with capture_logs() as logs:
        xl._run_evaluations_standalone(call_execution)

    # The marked error came from the call, not from an earlier step.
    call_execution.refresh_from_db.assert_called_once()
    [failed] = [
        e for e in logs if e.get("event") == "simulate_evaluations_standalone_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(logs)


def test_xl_run_tool_call_evaluation_sanitizes_outer_exception(monkeypatch):
    from simulate.temporal.activities import xl
    from simulate.temporal.types.activities import RunToolCallEvaluationInput

    _skip_connection_cleanup(monkeypatch, xl)

    class _FakeHeartbeater:
        def __init__(self, **_kwargs):
            self.details = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr("tfc.temporal.common.heartbeat.Heartbeater", _FakeHeartbeater)
    monkeypatch.setattr(xl.activity, "is_cancelled", lambda: False)
    select_related = MagicMock(side_effect=_marked_error())
    monkeypatch.setattr(xl.CallExecution.objects, "select_related", select_related)

    with capture_logs() as logs:
        output = asyncio.run(
            xl.run_tool_call_evaluation(
                RunToolCallEvaluationInput(call_execution_id=str(uuid.uuid4()))
            )
        )

    assert output.success is False
    assert output.error == EVALUATION_FAILED_REASON
    [failed] = [
        e
        for e in logs
        if e.get("event") == "simulate_tool_call_evaluation_activity_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    # The marked error came from the call, not from an earlier step.
    select_related.assert_called_once()
    _assert_marker_absent(logs, output)


@pytest.mark.requires_ee
def test_xl_tool_eval_usage_refusal_keeps_actionable_reason(
    monkeypatch, usage_refusals
):
    from simulate.models import AgentDefinition, CallExecution
    from simulate.temporal.activities import xl

    usage_message = "Monthly tool evaluation quota reached."
    org = SimpleNamespace(id=uuid.uuid4())
    workspace = SimpleNamespace(id=uuid.uuid4())
    agent_version = SimpleNamespace(configuration_snapshot={})
    agent_def = SimpleNamespace(
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        latest_version=agent_version,
    )
    run_test = SimpleNamespace(
        organization=org,
        workspace=workspace,
        id=uuid.uuid4(),
        agent_definition=agent_def,
    )
    test_execution = SimpleNamespace(
        id=uuid.uuid4(),
        run_test=run_test,
        agent_definition=agent_def,
        agent_version=None,
        execution_metadata={},
    )
    call_execution = SimpleNamespace(
        id=uuid.uuid4(),
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        service_provider_call_id=None,
        test_execution=test_execution,
        tool_outputs={},
        evaluation_data={},
        save=MagicMock(),
    )
    fake_agent = SimpleNamespace(
        llm=SimpleNamespace(model_name="turing_large"),
        evaluate_tool_calls=MagicMock(
            return_value={
                "tool_calls_data": [
                    {"tool_call_id": "tc-1", "tool_name": "lookup_order"},
                ],
                "conversation_context": [],
            }
        ),
    )

    monkeypatch.setattr(xl, "append_tool_columns_to_execution_metadata", MagicMock())
    monkeypatch.setattr(
        "ee.agenthub.tool_eval_agent.adapters.ChatToolCallAdapter.get_tool_call_transcript",
        lambda _self, _call: [SimpleNamespace(role="user", content="hi")],
    )
    monkeypatch.setattr(
        "ee.agenthub.tool_eval_agent.tool_eval_agent.ToolEvalAgent",
        MagicMock(return_value=fake_agent),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        MagicMock(
            return_value=SimpleNamespace(
                allowed=False,
                reason=usage_message,
                error_code="FREE_TIER_LIMIT",
                dimension="ai_credits",
                current_usage=2000,
                limit=2000,
            )
        ),
    )

    with capture_logs() as logs:
        xl._run_tool_evaluation_standalone(call_execution, test_execution)

    [entry] = list(call_execution.tool_outputs.values())
    assert entry["status"] == "failed"
    assert entry["error"] is True
    assert entry["reason"] == usage_message
    [failed] = [e for e in logs if e.get("event") == "simulate_tool_evaluation_failed"]
    assert failed["error_type"] == EvalConfigError.__name__
    usage_refusals.assert_one_warning(
        org.id, "FREE_TIER_LIMIT", current_usage=2000, limit=2000
    )


def test_separate_evals_composite_handlers_sanitize_logs(monkeypatch):
    from model_hub.models.evaluation import Evaluation
    from model_hub.views import separate_evals

    monkeypatch.setattr(
        Evaluation.objects, "create", MagicMock(side_effect=_marked_error())
    )
    parent_template = SimpleNamespace(
        id=uuid.uuid4(),
        aggregation_enabled=True,
        aggregation_function="mean",
    )
    outcome = SimpleNamespace(
        aggregate_score=0.5,
        aggregate_pass=True,
        summary="ok",
        child_results=[],
    )

    with capture_logs() as logs:
        persisted = separate_evals._persist_composite_evaluation(
            user=SimpleNamespace(id=uuid.uuid4()),
            org=SimpleNamespace(id=uuid.uuid4()),
            workspace=SimpleNamespace(id=uuid.uuid4()),
            parent_template=parent_template,
            child_links=[],
            outcome=outcome,
        )

    assert persisted is None
    [failed] = [
        e for e in logs if e.get("event") == "composite_evaluation_persist_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(logs)

    monkeypatch.setattr(
        separate_evals,
        "_get_accessible_eval_template_for_request",
        MagicMock(side_effect=_marked_error()),
    )
    monkeypatch.setattr(
        separate_evals.EvalTemplate.no_workspace_objects,
        "filter",
        MagicMock(side_effect=_marked_error()),
    )
    org = SimpleNamespace(id=uuid.uuid4())
    req_exec = SimpleNamespace(
        validated_data={"mapping": {"output": "sample"}},
        organization=org,
        user=SimpleNamespace(organization=org),
    )
    with capture_logs() as logs_exec:
        resp_exec = inspect.unwrap(separate_evals.CompositeEvalExecuteView.post)(
            separate_evals.CompositeEvalExecuteView(),
            req_exec,
            str(uuid.uuid4()),
        )
    assert resp_exec.status_code == 400
    [exec_failed] = [
        e for e in logs_exec if e.get("event") == "composite_eval_execute_failed"
    ]
    assert exec_failed["error_type"] == "RuntimeError"
    assert exec_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(logs_exec, resp_exec.data)

    req_adhoc = SimpleNamespace(
        validated_data={
            "child_template_ids": [str(uuid.uuid4())],
            "aggregation_enabled": True,
            "aggregation_function": "weighted_avg",
            "mapping": {"output": "sample"},
        },
        organization=org,
        user=SimpleNamespace(organization=org),
    )
    with capture_logs() as logs_adhoc:
        resp_adhoc = inspect.unwrap(separate_evals.CompositeEvalAdhocExecuteView.post)(
            separate_evals.CompositeEvalAdhocExecuteView(),
            req_adhoc,
        )
    assert resp_adhoc.status_code == 400
    [adhoc_failed] = [
        e for e in logs_adhoc if e.get("event") == "composite_eval_adhoc_execute_failed"
    ]
    assert adhoc_failed["error_type"] == "RuntimeError"
    assert adhoc_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(logs_adhoc, resp_adhoc.data)


def test_sdk_composite_and_result_record_handlers_sanitize_logs(monkeypatch):
    from sdk.utils import evaluations as sdk_evals

    user = SimpleNamespace(id=uuid.uuid4())
    org = SimpleNamespace(id=uuid.uuid4())
    workspace = SimpleNamespace(id=uuid.uuid4())
    template = SimpleNamespace(
        id=uuid.uuid4(),
        name="comp",
        template_type="composite",
        config={},
        aggregation_enabled=True,
        aggregation_function="mean",
    )

    monkeypatch.setattr(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        lambda **_kw: SimpleNamespace(
            select_related=lambda *_a: SimpleNamespace(
                order_by=lambda *_o: [
                    SimpleNamespace(
                        child_id=uuid.uuid4(),
                        child=SimpleNamespace(id=uuid.uuid4(), config={}),
                    )
                ]
            )
        ),
    )
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.prepare_composite_child",
        lambda link, **_kw: (link.child, None),
    )
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        MagicMock(side_effect=_marked_error()),
    )

    with capture_logs() as comp_logs:
        with pytest.raises(StandaloneEvaluationError):
            sdk_evals._run_composite_eval(
                eval_template=template,
                inputs={"input": "hello"},
                model="turing_large",
                user=user,
                workspace=workspace,
                eval_config={},
                organization=org,
            )

    [comp_failed] = [
        e for e in comp_logs if e.get("event") == "standalone_composite_eval_failed"
    ]
    assert comp_failed["error_type"] == "RuntimeError"
    assert comp_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(comp_logs)

    single_template = SimpleNamespace(
        id=uuid.uuid4(),
        name="single",
        template_type="single",
        config={"eval_type_id": "CustomPromptEvaluator"},
    )
    log_row = SimpleNamespace(
        config="{}",
        status="processing",
        save=MagicMock(side_effect=_marked_error()),
    )
    monkeypatch.setattr(
        "evaluations.engine.version_switch.build_from_version_enabled",
        lambda: False,
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda _t, vals, **_kw: (None, vals),
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        MagicMock(),
    )
    monkeypatch.setattr(sdk_evals, "_claim_standalone_eval_charge", lambda _id: True)
    monkeypatch.setattr(
        sdk_evals,
        "_log_and_deduct_cost_for_standalone_eval",
        lambda *_a, **_kw: log_row,
    )
    monkeypatch.setattr(sdk_evals, "_mark_log_row_error", MagicMock())
    monkeypatch.setattr(
        "evaluations.engine.run_eval",
        MagicMock(
            return_value=SimpleNamespace(
                data={},
                failure=False,
                reason="ok",
                runtime=10,
                model_used="turing_large",
                metrics={},
                metadata={},
                output_type="Pass/Fail",
                value="Passed",
                token_usage={},
            )
        ),
    )

    with capture_logs() as record_logs:
        with pytest.raises(RuntimeError):
            sdk_evals._run_eval(
                eval_template=single_template,
                inputs={"input": "hello"},
                model="turing_large",
                user=user,
                workspace=workspace,
                eval_config={},
                organization=org,
            )

    [record_failed] = [
        e
        for e in record_logs
        if e.get("event") == "standalone_eval_result_record_failed"
    ]
    assert record_failed["error_type"] == "RuntimeError"
    assert record_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(record_logs)


def test_eval_runner_cell_upsert_sanitizes_logs(monkeypatch):
    from model_hub.views import eval_runner

    runner = object.__new__(eval_runner.EvaluationRunner)
    runner.is_only_eval = False
    runner.replace_column_id = None
    runner.source_configs = {}
    runner.user_eval_metric_id = uuid.uuid4()
    monkeypatch.setattr(
        "model_hub.services.experiment_utils.is_user_eval_stopped",
        lambda _id: False,
    )
    monkeypatch.setattr(
        eval_runner.Cell.objects,
        "update_or_create",
        MagicMock(side_effect=_marked_error()),
    )

    with capture_logs() as logs:
        with pytest.raises(RuntimeError):
            runner._create_cell(
                dataset=SimpleNamespace(id=uuid.uuid4()),
                column=SimpleNamespace(id=uuid.uuid4()),
                row=SimpleNamespace(id=uuid.uuid4()),
                response={"reason": "ok"},
                value="Passed",
                status="completed",
            )

    [failed] = [e for e in logs if e.get("event") == "eval_runner_cell_upsert_failed"]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(logs)


def test_user_evaluation_task_handlers_sanitize_logs(monkeypatch):
    from model_hub.tasks import user_evaluation

    _skip_connection_cleanup(monkeypatch, user_evaluation)
    metric = SimpleNamespace(
        id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        organization=SimpleNamespace(id=uuid.uuid4()),
        dataset=SimpleNamespace(id=uuid.uuid4()),
        template=SimpleNamespace(
            id=uuid.uuid4(), name="t", template_type="single", config={}
        ),
        model="turing_large",
        config={},
        mapping={},
        pinned_version_id=None,
    )
    fake_runner = SimpleNamespace(
        run_prompt=MagicMock(side_effect=_marked_error()),
        _get_all_column_ids_being_used=lambda: [],
        experiment=SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(user_evaluation, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        user_evaluation.evaluation_tracker,
        "is_running",
        lambda *_a, **_kw: False,
    )
    monkeypatch.setattr(
        user_evaluation.evaluation_tracker,
        "mark_completed",
        MagicMock(),
    )
    monkeypatch.setattr(
        user_evaluation.evaluation_tracker,
        "clear_cancel_flag",
        MagicMock(),
    )
    monkeypatch.setattr(
        user_evaluation.Row.objects,
        "filter",
        lambda **_kw: SimpleNamespace(count=lambda: 1),
    )
    monkeypatch.setattr(
        user_evaluation.Column.objects,
        "filter",
        lambda **_kw: [],
    )
    monkeypatch.setattr(user_evaluation, "get_mixpanel_properties", lambda **_kw: {})
    monkeypatch.setattr(user_evaluation, "track_mixpanel_event", MagicMock())
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_kw: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "evaluations.engine.version_switch.resolve_version_for_tracking",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        user_evaluation.evaluation_tracker,
        "mark_running",
        MagicMock(),
    )
    # Both read the database: no recorded run scores this evaluation.
    monkeypatch.setattr(
        "model_hub.services.experiment_submit.recorded_run_scores",
        lambda *_a: False,
    )
    monkeypatch.setattr(
        "model_hub.services.experiment_submit.mark_results_in_cells", MagicMock()
    )
    monkeypatch.setattr(
        user_evaluation,
        "EvaluationRunner",
        MagicMock(return_value=fake_runner),
    )
    monkeypatch.setattr(
        user_evaluation,
        "ExperimentRunner",
        MagicMock(
            return_value=SimpleNamespace(
                load_experiment=MagicMock(),
                run_additional_evaluations=MagicMock(side_effect=_marked_error()),
                experiment=SimpleNamespace(id=uuid.uuid4(), name="exp"),
            )
        ),
    )

    with capture_logs() as single_logs:
        with pytest.raises(RuntimeError):
            user_evaluation.process_single_evaluation(metric)
    [single_failed] = [
        e for e in single_logs if e.get("event") == "process_single_evaluation_error"
    ]
    assert single_failed["error_type"] == "RuntimeError"
    assert single_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(single_logs)

    with capture_logs() as exp_logs:
        with pytest.raises(RuntimeError):
            user_evaluation.process_experiment_evaluation(metric)
    [exp_failed] = [
        e for e in exp_logs if e.get("event") == "process_experiment_evaluation_error"
    ]
    assert exp_failed["error_type"] == "RuntimeError"
    assert exp_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(exp_logs)

    monkeypatch.setattr(
        user_evaluation.UserEvalMetric.objects,
        "filter",
        MagicMock(side_effect=_marked_error()),
    )
    with capture_logs() as exec_logs:
        with pytest.raises(RuntimeError):
            user_evaluation.execute_evaluation._original_func()
    [exec_failed] = [
        e for e in exec_logs if e.get("event") == "execute_evaluation_failed"
    ]
    assert exec_failed["error_type"] == "RuntimeError"
    assert exec_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(exec_logs)

    monkeypatch.setattr(
        user_evaluation.Column.objects,
        "get",
        MagicMock(side_effect=_marked_error()),
    )
    with capture_logs() as batch_logs:
        user_evaluation.process_eval_batch_async_task._original_func(
            column_id=str(uuid.uuid4()),
            row_ids=[str(uuid.uuid4())],
            runner_params={},
        )
    [batch_failed] = [
        e
        for e in batch_logs
        if e.get("event") == "process_eval_batch_async_task_failed"
    ]
    assert batch_failed["error_type"] == "RuntimeError"
    assert batch_failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    _assert_marker_absent(batch_logs)


@pytest.mark.requires_ee
def test_agent_evaluator_outer_handler_never_logs_error_text_or_upstream_body(
    monkeypatch,
):
    from ee.evals.llm.agent_evaluator.evaluator import (
        USER_FACING_EVAL_FAILED,
        AgentEvaluator,
    )

    evaluator = AgentEvaluator(
        rule_prompt="Grade {{ input }}",
        model="turing_large",
        output_type="Pass/Fail",
        organization_id="org-1",
        workspace_id="ws-1",
    )

    class _GatewayFault(RuntimeError):
        status_code = 502
        request_id = "gw-req-42"
        body = f"raw upstream body: {MARKER}"

    monkeypatch.setattr(
        evaluator,
        "_run_agent",
        MagicMock(side_effect=_GatewayFault(f"raw message: {MARKER}")),
    )

    with (
        capture_logs() as logs,
        patch(
            "ee.evals.llm.agent_evaluator.evaluator._extract_gateway_diagnostics",
            return_value={
                "upstream_status_code": 502,
                "gateway_request_id": "gw-req-42",
                "upstream_body": f"raw upstream body: {MARKER}",
            },
        ),
    ):
        with pytest.raises(ValueError, match=USER_FACING_EVAL_FAILED):
            evaluator._evaluate(input="hello")

    [failed] = [e for e in logs if e.get("event") == "agent_evaluator_error"]
    assert failed["error_type"] == "_GatewayFault"
    assert failed["upstream_status_code"] == 502
    assert failed["gateway_request_id"] == "gw-req-42"
    assert "error" not in failed
    assert "upstream_body" not in failed
    assert failed["exception_traceback"][0]["error_type"] == "_GatewayFault"
    _assert_marker_absent(logs)


@pytest.mark.requires_ee
def test_tool_eval_agent_parse_failure_raises_instead_of_returning_completed():
    from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent

    agent = object.__new__(ToolEvalAgent)
    agent.llm = SimpleNamespace(
        model_name="turing_large",
        _get_completion_content=MagicMock(return_value=f"not-json {MARKER}"),
    )
    agent._parse_evaluation_response = MagicMock(
        side_effect=ValueError(f"bad json: {MARKER}")
    )

    with capture_logs() as logs:
        with pytest.raises(ValueError):
            agent._evaluate_single_tool_call(
                tool_call={
                    "tool_call_id": "tc-9",
                    "tool_name": "search",
                    "context_before": [],
                    "context_after": [],
                },
                conversation_context=[],
                all_tool_calls=[],
            )

    [failed] = [
        e for e in logs if e.get("event") == "tool_eval_agent_response_parse_failed"
    ]
    assert failed["error_type"] == "ValueError"
    assert failed["exception_traceback"][0]["error_type"] == "ValueError"
    _assert_marker_absent(logs)
