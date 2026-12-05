"""A code eval this install cannot run says how to fix the setup.

Standalone's built-in sandbox has no Node.js, so a JavaScript eval fails with
the code-executor's hint to turn on the `sandbox` profile. Dataset cells show
it; the eval playground and "Test Evaluation" must show it too instead of their
generic retry message. They also show the sandbox deadline for a timed-out run.
Only known messages count: the executor passes an eval script's result through
as is, so a result's setup_error flag proves nothing.

urlopen is replaced at the urllib boundary with the code-executor's answer.
"""

import errno
import json
import signal
import subprocess
import urllib.error
import urllib.request
from unittest import mock

import pytest
from rest_framework import status

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils import sandbox
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalSetupError,
    EvalConfigError,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

JS_CODE = "function evaluate(output, expected) { return output === expected; }\n"
# code-executor/server.py's answer to a JavaScript eval without Node.js.
NO_NODE_MESSAGE = sandbox.EXECUTOR_NO_NODE_MESSAGE
NO_NODE_RESULT = {
    "status": "error",
    "data": NO_NODE_MESSAGE,
    "setup_error": True,
    "execution_time": 0.001,
}
PRIVATE_ERROR = "Sandbox error: /app/backend/secret-path"


@pytest.fixture
def executor_answers(monkeypatch, settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = False
    opener = mock.MagicMock()
    monkeypatch.setattr(urllib.request, "urlopen", opener)

    def answer(result: dict):
        body = json.dumps(result).encode()
        response = opener.return_value.__enter__.return_value
        response.read.side_effect = lambda amt=-1: body if amt < 0 else body[:amt]

    return answer


@pytest.mark.parametrize(
    "result, message",
    [
        (NO_NODE_RESULT, NO_NODE_MESSAGE),
        # An executor image from before the flag gives the same text.
        ({"status": "error", "data": NO_NODE_MESSAGE}, NO_NODE_MESSAGE),
        (
            {
                "status": "error",
                "data": sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
                "setup_error": True,
            },
            sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
        ),
        (
            {
                "status": "error",
                "data": sandbox.LOCAL_NO_NODE_MESSAGE,
                "setup_error": True,
            },
            sandbox.LOCAL_NO_NODE_MESSAGE,
        ),
    ],
    ids=["no-node", "no-node-unflagged", "unavailable", "local-no-node"],
)
def test_a_setup_error_keeps_the_sandbox_message(result, message):
    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value=result,
    ):
        with pytest.raises(CodeEvalSetupError) as raised:
            custom_code_eval(JS_CODE, language="javascript", output="a")

    assert str(raised.value) == message


# The eval's own code can print this result: the executor returns it as is.
FAKED_SETUP_ERROR = {"status": "error", "data": PRIVATE_ERROR, "setup_error": True}


@pytest.mark.parametrize(
    "result",
    [{"status": "error", "data": PRIVATE_ERROR}, FAKED_SETUP_ERROR],
    ids=["plain", "flagged"],
)
def test_other_code_eval_errors_are_not_setup_errors(result):
    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value=result,
    ):
        with pytest.raises(ValueError) as raised:
            custom_code_eval(JS_CODE, language="javascript", output="a")

    assert not isinstance(raised.value, CodeEvalSetupError)


def test_the_local_javascript_runner_without_node_is_a_setup_error(
    executor_answers, settings, monkeypatch
):
    """CODE_EXECUTOR_LOCAL_FALLBACK with the executor down and no Node.js."""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    # urlopen is the fixture's stand-in: the executor is not reachable.
    urllib.request.urlopen.side_effect = urllib.error.URLError(
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    )
    monkeypatch.setattr(sandbox.os.path, "isfile", lambda path: False)

    with pytest.raises(CodeEvalSetupError) as raised:
        custom_code_eval(JS_CODE, language="javascript", output="a")

    assert str(raised.value) == sandbox.LOCAL_NO_NODE_MESSAGE


def _js_code_eval(user, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="js-setup-error",
        organization=user.organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        config={
            "code": JS_CODE,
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
            "name": "js-setup-error-test",
            "template_type": "Function",
            "template_id": str(template.id),
            "eval_type_id": "CustomCodeEval",
            "model": "",
            "output_type": "Pass/Fail",
            "required_keys": ["output", "expected"],
            "input_data_types": {"output": "text", "expected": "text"},
            "config": {
                "mapping": {"output": "same", "expected": "same"},
                "config": {"code": JS_CODE},
            },
        },
        format="json",
    )


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
def test_javascript_eval_without_node_shows_the_sandbox_hint(
    call, auth_client, user, workspace, executor_answers
):
    executor_answers(NO_NODE_RESULT)

    response = call(auth_client, _js_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert NO_NODE_MESSAGE in str(response.data)
    assert "Please retry" not in str(response.data)


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
@pytest.mark.parametrize(
    "executor_text",
    [
        "Code evaluation timed out after 30 s.",
        "Timed out (30s)",
        "Execution timed out (30s)",
    ],
    ids=["executor", "older-executor-without-nsjail", "older-executor-image"],
)
def test_code_eval_deadline_is_not_an_input_validation_error(
    call, executor_text, auth_client, user, workspace, executor_answers
):
    # Executor images from before the shared text had their own, which they
    # still return.
    executor_answers({"status": "error", "data": executor_text, "execution_time": 30.1})

    response = call(auth_client, _js_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert sandbox.TIMEOUT_MESSAGE in str(response.data)
    assert "input validation" not in str(response.data)


PY_CODE = "def evaluate(output, **kwargs):\n    return True\n"
# The local Python runner's RLIMIT_CPU kill: SIGXCPU and no output.
CPU_LIMIT_KILL = subprocess.CompletedProcess([], -signal.SIGXCPU, "", "")


@pytest.mark.parametrize(
    "code, language, run",
    [
        (PY_CODE, "python", {"side_effect": subprocess.TimeoutExpired("python", 30)}),
        (PY_CODE, "python", {"return_value": CPU_LIMIT_KILL}),
        (JS_CODE, "javascript", {"side_effect": subprocess.TimeoutExpired("node", 30)}),
    ],
    ids=["python-wall-clock", "python-cpu-limit", "javascript-wall-clock"],
)
def test_a_local_runner_deadline_is_a_timeout(
    code, language, run, executor_answers, settings, monkeypatch
):
    """CODE_EXECUTOR_LOCAL_FALLBACK with the executor down: the runners' texts."""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    # urlopen is the fixture's stand-in: the executor is not reachable.
    urllib.request.urlopen.side_effect = urllib.error.URLError(
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    )
    isfile = sandbox.os.path.isfile
    monkeypatch.setattr(
        sandbox.os.path,
        "isfile",
        lambda path: path == "/usr/local/bin/node" or isfile(path),
    )
    monkeypatch.setattr(sandbox.subprocess, "run", mock.Mock(**run))

    runner = {
        "python": sandbox.execute_sandboxed_python,
        "javascript": sandbox.execute_sandboxed_javascript,
    }[language]
    # The code executor's result for a run it stops at the deadline.
    assert runner(code, {"output": "a"}) == {
        "status": "error",
        "data": sandbox.TIMEOUT_MESSAGE,
    }
    with pytest.raises(EvalConfigError) as raised:
        custom_code_eval(code, language=language, output="a")

    assert str(raised.value) == sandbox.TIMEOUT_MESSAGE


# A run's own exit(152) (sys.exit / process.exit) shortly after it starts.
OWN_EXIT_152 = subprocess.CompletedProcess([], 152, "", "")


@pytest.mark.parametrize(
    "code, language", [(PY_CODE, "python"), (JS_CODE, "javascript")]
)
def test_a_local_runner_own_exit_152_is_not_a_timeout(
    code, language, executor_answers, settings, monkeypatch
):
    """CODE_EXECUTOR_LOCAL_FALLBACK: 152 is not 128 + SIGXCPU outside nsjail."""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    # urlopen is the fixture's stand-in: the executor is not reachable.
    urllib.request.urlopen.side_effect = urllib.error.URLError(
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    )
    isfile = sandbox.os.path.isfile
    monkeypatch.setattr(
        sandbox.os.path,
        "isfile",
        lambda path: path == "/usr/local/bin/node" or isfile(path),
    )
    run = mock.Mock(return_value=OWN_EXIT_152)
    monkeypatch.setattr(sandbox.subprocess, "run", run)

    runner = {
        "python": sandbox.execute_sandboxed_python,
        "javascript": sandbox.execute_sandboxed_javascript,
    }[language]
    result = runner(code, {"output": "a"})
    assert result["status"] == "error"
    assert sandbox.is_timeout_result({**result, "execution_time": 0.2}) is False
    with pytest.raises(ValueError) as raised:
        custom_code_eval(code, language=language, output="a")

    assert not isinstance(raised.value, EvalConfigError)
    assert result["exit_code"] == 152
    assert result["signal"] is None


@pytest.mark.parametrize(
    "result, timed_out",
    [
        # Without nsjail: RLIMIT_CPU's SIGXCPU, also before the deadline.
        (
            {
                "status": "error",
                "data": "No output. Exit: -24. ",
                "exit_code": -signal.SIGXCPU,
                "execution_time": 2.0,
            },
            True,
        ),
        (
            {
                "status": "error",
                "data": "No output. Exit: -24. ",
                "exit_code": -signal.SIGXCPU,
                "signal": signal.SIGXCPU,
                "execution_time": 2.0,
            },
            True,
        ),
        # 128 + SIGXCPU (the mapping only), only in nsjail's text without a
        # "signal" field, as older nsjail images return it.
        (
            {
                "status": "error",
                "data": "No output. Exit code: 152. ",
                "execution_time": 2.0,
            },
            True,
        ),
        # Without nsjail, a run's own exit(152) is not 128 + SIGXCPU.
        (
            {
                "status": "error",
                "data": "No output. Exit: 152. ",
                "exit_code": 152,
                "signal": None,
                "execution_time": 0.2,
            },
            False,
        ),
        # The same from an older image without nsjail: no field, no nsjail text.
        (
            {
                "status": "error",
                "data": "No output. Exit: 152. ",
                "execution_time": 0.2,
            },
            False,
        ),
        # The "signal" field wins over a text that reads like nsjail's.
        (
            {
                "status": "error",
                "data": "No output. Exit code: 152. Stderr: ",
                "exit_code": 152,
                "signal": None,
                "execution_time": 0.2,
            },
            False,
        ),
        # A SIGKILL once the run took its whole time: the deadline's.
        (
            {
                "status": "error",
                "data": "No output. Exit code: 137. ",
                "execution_time": 30.2,
            },
            True,
        ),
        (
            {
                "status": "error",
                "data": "No output. Exit: -9. ",
                "exit_code": -signal.SIGKILL,
                "execution_time": 31.0,
            },
            True,
        ),
        # Older JavaScript-under-nsjail images: "Exit:" text, no fields.
        (
            {
                "status": "error",
                "data": "No output. Exit: 137. ",
                "execution_time": 30.2,
            },
            True,
        ),
        # An earlier SIGKILL isn't a timeout.
        (
            {
                "status": "error",
                "data": "No output. Exit code: 137. ",
                "execution_time": 1.5,
            },
            False,
        ),
        (
            {
                "status": "error",
                "data": "No output. Exit: 137. ",
                "execution_time": 1,
            },
            False,
        ),
        (
            {
                "status": "error",
                "data": "No output. Exit: -9. ",
                "exit_code": -signal.SIGKILL,
            },
            False,
        ),
        (
            {
                "status": "error",
                "data": "No output. Exit: 1. ",
                "exit_code": 1,
                "execution_time": 31.0,
            },
            False,
        ),
    ],
    ids=[
        "sigxcpu-field",
        "sigxcpu-signal-field",
        "nsjail-text-152-mapping",
        "exit-152-without-nsjail",
        "exit-152-older-image-without-nsjail",
        "exit-152-signal-field-over-text",
        "nsjail-deadline-sigkill",
        "deadline-sigkill-field",
        "older-js-nsjail-deadline-sigkill",
        "early-sigkill",
        "older-js-nsjail-early-sigkill",
        "sigkill-without-time",
        "plain-exit",
    ],
)
def test_a_cpu_limit_exit_status_is_a_timeout(result, timed_out):
    assert sandbox.is_timeout_result(result) is timed_out
    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value=result,
    ):
        with pytest.raises(ValueError) as raised:
            custom_code_eval(PY_CODE, language="python", output="a")

    assert isinstance(raised.value, EvalConfigError) is timed_out
    if timed_out:
        assert str(raised.value) == sandbox.TIMEOUT_MESSAGE


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
@pytest.mark.parametrize(
    "result",
    [
        {"status": "error", "data": PRIVATE_ERROR},
        FAKED_SETUP_ERROR,
        {
            "status": "error",
            "data": f"Code evaluation timed out after 30 s. {PRIVATE_ERROR}",
        },
    ],
    ids=["plain", "flagged", "timeout-with-private-detail"],
)
def test_other_code_eval_failures_stay_generic(
    call, result, auth_client, user, workspace, executor_answers
):
    executor_answers({**result, "execution_time": 0})

    response = call(auth_client, _js_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert PRIVATE_ERROR not in str(response.data)
    assert "could not be completed" in str(response.data)
