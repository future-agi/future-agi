"""Localizer write failures should identify the source without logging its data."""

import sys
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import DataError
from structlog.processors import format_exc_info
from structlog.testing import capture_logs

from model_hub.tasks import user_evaluation as tasks

_INPUT = "customer-input-marker"
_RESULT = "eval-result-marker"
_EXPLANATION = "explanation-marker"
_MAPPING = {"query": f"{_INPUT}\x00"}


@pytest.fixture(params=[DataError, ValueError])
def write_error(request):
    return request.param(f"invalid NUL byte: {_INPUT}\x00 {_RESULT} {_EXPLANATION}")


@pytest.fixture
def task_model(monkeypatch):
    model = Mock()
    model.DoesNotExist = tasks.ErrorLocalizerTask.DoesNotExist
    monkeypatch.setattr(tasks, "ErrorLocalizerTask", model)
    monkeypatch.setattr(tasks, "_get_input_type", lambda _data: {"query": "text"})
    return model


@pytest.fixture
def template():
    return Mock(id=uuid4(), config={"rule_prompt": "rule"}, pass_threshold=0.5)


def _assert_failure(logs, error, event, **ids):
    for marker in ("invalid NUL byte", _INPUT, _RESULT, _EXPLANATION):
        assert marker not in str(logs)
    assert logs == [
        {
            "event": event,
            "log_level": "error",
            "error_type": type(error).__name__,
            **ids,
        }
    ]


def test_standalone_create_failure(task_model, write_error, template):
    evaluation = Mock(
        id=uuid4(),
        eval_template=template,
        eval_config={},
        input_data=_MAPPING,
        data=_RESULT,
        reason=_EXPLANATION,
    )
    create = task_model.objects.create
    create.side_effect = write_error

    with capture_logs(processors=[format_exc_info]) as logs:
        assert tasks.trigger_error_localization_for_standalone(evaluation) is None

    create.assert_called_once()
    _assert_failure(
        logs,
        write_error,
        "error_localizer_standalone_trigger_failed",
        evaluation_id=str(evaluation.id),
    )


@pytest.mark.parametrize("existing", [False, True], ids=["create", "update"])
def test_playground_save_failure(task_model, write_error, template, existing):
    log = Mock(log_id=uuid4())
    if existing:
        task = task_model.objects.get.return_value
        task.metadata = {}
    else:
        task_model.objects.get.side_effect = task_model.DoesNotExist
        task = task_model.return_value
    task.save.side_effect = write_error

    with capture_logs(processors=[format_exc_info]) as logs:
        tasks.trigger_error_localization_for_playground(
            template, log, _RESULT, _MAPPING, _EXPLANATION
        )

    task.save.assert_called_once_with()
    _assert_failure(
        logs,
        write_error,
        "error_localizer_playground_trigger_failed",
        log_id=str(log.log_id),
        eval_template_id=str(template.id),
    )


def test_simulate_upsert_failure(task_model, write_error, template, monkeypatch):
    # The optional audio module is imported inside the trigger.
    monkeypatch.setitem(sys.modules, "ee.evals.localizer.conversation_audio", Mock())
    execution = Mock(id=uuid4())
    config = Mock(id=uuid4(), config={"rule_prompt": "rule"})
    upsert = task_model.no_workspace_objects.update_or_create
    upsert.side_effect = write_error

    with capture_logs(processors=[format_exc_info]) as logs:
        tasks.trigger_error_localization_for_simulate(
            template, execution, config, _RESULT, _MAPPING, _EXPLANATION
        )

    upsert.assert_called_once()
    _assert_failure(
        logs,
        write_error,
        "error_localizer_simulate_trigger_failed",
        call_execution_id=str(execution.id),
        eval_config_id=str(config.id),
    )
