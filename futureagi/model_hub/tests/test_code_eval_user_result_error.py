"""A code eval whose own code returns no usable result says so.

When the code-executor confirms that the user's evaluate() returned None or
a value that is not a bool, number or {"result"/"score": ...} dict, the eval
playground and "Test Evaluation" answer with the narrow user-script text,
never "could not be completed. Please retry", and log no backend error. An
answer the executor does not confirm stays generic and at ERROR (see
test_custom_code_fault_category).

CodeExecution.execute is replaced with the code-executor's answer.
"""

from unittest import mock

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from agentic_eval.core_evals.fi_utils.exceptions import (
    CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE,
    CODE_EVAL_USER_SCRIPT_SKIP_PUBLIC_MESSAGE,
)
from agentic_eval.core_evals.fi_utils.sandbox import (
    FAULT_CATEGORY_NONE,
    FAULT_CATEGORY_SCRIPT,
    SandboxResponse,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

PY_CODE = "def evaluate(output, expected, **kwargs):\n    pass\n"

VIEW_ERROR_EVENTS = {
    "eval_playground_execution_failed",
    "evaluation_template_test_failed",
}


@pytest.fixture
def executor_answers():
    """Replace the sandbox run with the code-executor's answer."""
    patcher = mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute"
    )
    execute = patcher.start()

    def answer(result: dict, fault_category: str | None = None):
        execute.return_value = SandboxResponse(
            result, fault_category=fault_category, actual_language="python"
        )

    yield answer
    patcher.stop()


def _py_code_eval(user, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="py-user-result-error",
        organization=user.organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        config={
            "code": PY_CODE,
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output", "expected"],
        },
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )


def _playground(auth_client, template):
    return auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "mapping": {"output": "same", "expected": "same"},
            "config": {"params": {}},
        },
        format="json",
    )


def _test_evaluation(auth_client, template):
    return auth_client.post(
        "/model-hub/test-evaluation/",
        {
            "name": "py-user-result-error-test",
            "template_type": "Function",
            "template_id": str(template.id),
            "eval_type_id": "CustomCodeEval",
            "model": "",
            "output_type": "Pass/Fail",
            "required_keys": ["output", "expected"],
            "input_data_types": {"output": "text", "expected": "text"},
            "config": {
                "mapping": {"output": "same", "expected": "same"},
                "config": {"code": PY_CODE},
            },
        },
        format="json",
    )


def _view_errors(logs):
    return [
        entry
        for entry in logs
        if entry.get("event") in VIEW_ERROR_EVENTS
        and entry.get("log_level") in ("error", "critical")
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
@pytest.mark.parametrize(
    "result, fault_category, message",
    [
        # evaluate() fell off the end: the sandbox reports a skip.
        (
            {"status": "skip", "data": None},
            FAULT_CATEGORY_SCRIPT,
            CODE_EVAL_USER_SCRIPT_SKIP_PUBLIC_MESSAGE,
        ),
        # evaluate() returned a string instead of a bool, number or dict.
        (
            {"status": "success", "data": "yes"},
            FAULT_CATEGORY_NONE,
            CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE,
        ),
        # evaluate() returned a dict without "result" or "score".
        (
            {"status": "success", "data": {"passed": True}},
            FAULT_CATEGORY_NONE,
            CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE,
        ),
    ],
    ids=["returned-none", "returned-string", "dict-without-result"],
)
def test_code_eval_without_a_usable_result_says_why(
    call,
    result,
    fault_category,
    message,
    auth_client,
    user,
    workspace,
    executor_answers,
):
    executor_answers({**result, "execution_time": 0}, fault_category)

    with capture_logs() as logs:
        response = call(auth_client, _py_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert message in str(response.data)
    assert "Please retry" not in str(response.data)
    assert "could not be completed" not in str(response.data)
    assert _view_errors(logs) == []


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
def test_a_valid_code_eval_still_returns_its_result(
    call, auth_client, user, workspace, executor_answers
):
    executor_answers({"status": "success", "data": True, "execution_time": 0})

    response = call(auth_client, _py_code_eval(user, workspace))

    assert response.status_code == status.HTTP_200_OK


@pytest.mark.django_db
@pytest.mark.parametrize("label", ["good", ["good", "bad"]])
def test_saved_choice_code_eval_passes_raw_label_to_the_playground(auth_client, label):
    response = auth_client.post(
        "/model-hub/eval-templates/create-v2/",
        {
            "name": "code-label",
            "eval_type": "code",
            "code": "def evaluate(output, expected):\n    return 'good' if output == expected else 'bad'",
            "code_language": "python",
            "output_type": "deterministic",
            "choice_scores": {"good": 1, "bad": 0},
            "multi_choice": isinstance(label, list),
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    template = EvalTemplate.no_workspace_objects.get(pk=response.data["result"]["id"])
    with mock.patch(
        "agentic_eval.core_evals.fi_utils.sandbox.execute_sandboxed_python",
        return_value={"status": "success", "data": label},
    ) as execute:
        result = _playground(auth_client, template)
    assert result.status_code == 200, result.data
    assert execute.call_args.kwargs["raw_result"] is True
    output = result.data["result"]["output"]
    if isinstance(label, list):
        assert output == {"choices": label, "score": 0.5}
    else:
        assert output == {"choice": label, "score": 1}
