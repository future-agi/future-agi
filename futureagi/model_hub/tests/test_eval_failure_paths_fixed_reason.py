"""Every eval failure path records the fixed reason and logs only the class.

A judge's exception text can quote a provider's reply, so none of these paths
stores it, returns it or logs it. The judge is a fake that raises; synthetic
data only. The dataset-row preview, the template test endpoint, composite
children, the traced composite runs and the tag-triggered span runner are
covered here; the simulate and standalone paths are covered next to their
existing tests.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

import model_hub.views.utils.evals as evals_module
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

MARKER = "synthetic-provider-body-7f3a"


def judge_error():
    return RuntimeError(f"provider replied 500: {{'detail': '{MARKER}'}}")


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
    monkeypatch.setattr(
        evals_module, "process_mapping", lambda *_a, **_kw: ([], [])
    )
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


@pytest.mark.django_db
def test_a_failed_template_test_logs_only_the_error_class(
    auth_client, user, workspace
):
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


@pytest.mark.django_db
def test_a_failed_composite_child_records_a_fixed_reason(
    organization, workspace, caplog
):
    from model_hub.utils.composite_execution import execute_composite_children_sync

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
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "model_hub.views.utils.evals.run_eval_func", side_effect=judge_error()
        ),
    ):
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=[link],
            mapping={"input": "hello"},
            config={},
            org=organization,
        )

    [child_result] = outcome.child_results
    assert child_result.status == "failed"
    assert child_result.error == EVALUATION_FAILED_REASON
    assert MARKER not in repr(outcome)
    assert MARKER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_a_failed_traced_composite_run_records_a_fixed_reason():
    from tracer.utils.eval import _composite_failure_reason

    with capture_logs() as logs:
        reason = _composite_failure_reason(judge_error())

    assert reason == EVALUATION_FAILED_REASON
    [failed] = [e for e in logs if e.get("event") == "composite_evaluation_failed"]
    assert failed["error_type"] == "RuntimeError"
    assert_no_live_exception_or_text(logs)


RUNNER_TAGS = [
    {
        "type": "OBSERVATION_SPAN_TYPE",
        "value": "LLM",
        "custom_eval_config_id": "config-runner-1",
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
    monkeypatch.setattr(eval_module, "CustomEvalConfig", MagicMock())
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


def test_a_failed_composite_dataset_row_records_a_fixed_reason(monkeypatch, caplog):
    from model_hub.tasks import composite_runner as module

    cell = MagicMock()
    monkeypatch.setattr(module, "Cell", cell)
    runner = object.__new__(module.CompositeEvaluationRunner)
    runner.dataset = SimpleNamespace(id=1)
    runner.user_eval_metric = SimpleNamespace(id=2, config={})
    runner._resolve_row_mapping = MagicMock(side_effect=judge_error())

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
