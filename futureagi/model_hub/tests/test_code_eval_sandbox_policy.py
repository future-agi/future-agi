"""A code eval whose code the sandbox refuses says so instead of asking to retry.

The code sandbox binds the file system read only apart from each run's own
temporary directories, runs the code as an unprivileged user, and lets it reach
only public addresses on the allowed ports. When the eval's own code hits one
of those limits, the executor's result carries the error the code raised, e.g.
"Runtime error: [Errno 30] Read-only file system: '/app/out.txt'" or
"Runtime error: <urlopen error [Errno -3] Temporary failure in name resolution>".
That is a refusal by the sandbox's policy, not a passing fault, so the eval
playground and "Test Evaluation" answer with a fixed sentence naming what was
refused (typed code sandbox_policy_blocked, kind file_write, file_access or
network), and
never with "Please retry". The sentence never quotes the code, the path or the
host. Failures that are transient (the executor timed out with no result) keep
the retry message.

urlopen is replaced at the urllib boundary with the code-executor's answer.
"""

import json
import urllib.error
import urllib.request
from unittest import mock

import pytest
from rest_framework import status

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils import exceptions as code_eval_exceptions
from agentic_eval.core_evals.fi_utils import sandbox
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

FILE_WRITE_MESSAGE = (
    "This code tried to write a file outside its temporary directories, "
    "which the code sandbox doesn't allow. Code evals can write only in "
    "their own temporary directories, such as /tmp; the rest of the file "
    "system is read-only."
)
FILE_ACCESS_MESSAGE = (
    "This code was denied access to a file. Code evals run as an "
    "unprivileged user that can open only the files it is permitted to, "
    "and can write only in their own temporary directories, such as /tmp."
)
NETWORK_MESSAGE = (
    "This code's network call failed: its host could not be reached. Code "
    "evals reach only public internet addresses, on the ports this "
    "deployment allows (80 and 443 by default)."
)
RETRY_MESSAGE = "Evaluation could not be completed. Please retry."
POLICY_CODE = "sandbox_policy_blocked"

PRIVATE_PATH = "/app/out.txt"
PRIVATE_HOST = "api.example.com"

# What the code-executor returned in the grader's run, word for word.
FILE_WRITE_ERROR = "Runtime error: [Errno 30] Read-only file system: '/app/out.txt'"
NETWORK_ERROR = (
    "Runtime error: <urlopen error [Errno -3] Temporary failure in name resolution>"
)

FILE_WRITE_RESULTS = [
    pytest.param(FILE_WRITE_ERROR, id="erofs"),
    pytest.param(
        "Compilation error: [Errno 30] Read-only file system: 'results.csv'",
        id="erofs-module-level",
    ),
    pytest.param(
        "Runtime error: EROFS: read-only file system, open '/app/out.txt'",
        id="node-erofs",
    ),
]
# EACCES/EPERM on a path can be a read or a write: the text does not say which.
FILE_ACCESS_ERROR = "Runtime error: [Errno 13] Permission denied: '/app/out.txt'"
FILE_ACCESS_RESULTS = [
    pytest.param(FILE_ACCESS_ERROR, id="eacces-path"),
    pytest.param(
        "Runtime error: [Errno 13] Permission denied: '/etc/shadow'",
        id="eacces-read",
    ),
    pytest.param(
        "Runtime error: [Errno 1] Operation not permitted: '/app/out.txt'",
        id="eperm-path",
    ),
    pytest.param(
        "Runtime error: EACCES: permission denied, open '/app/out.txt'",
        id="node-eacces",
    ),
]
NETWORK_RESULTS = [
    pytest.param(NETWORK_ERROR, id="eai-again"),
    pytest.param(
        "Runtime error: [Errno -3] Temporary failure in name resolution",
        id="eai-again-bare",
    ),
    pytest.param(
        "Runtime error: <urlopen error [Errno -2] Name or service not known>",
        id="eai-noname",
    ),
    pytest.param(
        "Runtime error: [Errno -4] Non-recoverable failure in name resolution",
        id="eai-fail",
    ),
    pytest.param("Runtime error: [Errno 101] Network is unreachable", id="enetunreach"),
    pytest.param(
        "Runtime error: <urlopen error [Errno 1] Operation not permitted>",
        id="eperm-connect",
    ),
    pytest.param(
        "Runtime error: <urlopen error [Errno 13] Permission denied>",
        id="eacces-connect",
    ),
    pytest.param(
        "Runtime error: HTTPSConnectionPool(host='api.example.com', port=443): "
        "Max retries exceeded with url: / (Caused by NameResolutionError("
        '"<urllib3.connection.HTTPSConnection object at 0x7f>: Failed to '
        "resolve 'api.example.com' ([Errno -3] Temporary failure in name "
        'resolution)"))',
        id="requests-dns",
    ),
    pytest.param(
        "Runtime error: getaddrinfo EAI_AGAIN api.example.com", id="node-eai-again"
    ),
    pytest.param(
        "Runtime error: connect ENETUNREACH 93.184.216.34:443", id="node-enetunreach"
    ),
]
NOT_POLICY_RESULTS = [
    # The executor answered late or not at all: transient.
    pytest.param("Code executor error: timed out", id="executor-timeout"),
    pytest.param("Execution timed out (30s)", id="run-timeout"),
    pytest.param("Timed out (30s)", id="run-timeout-short"),
    # The executor's own text, not the eval code's error: never classified,
    # whatever it mentions.
    pytest.param(
        "No output. Exit code: 1. [Errno 30] Read-only file system", id="no-output"
    ),
    pytest.param(
        "Sandbox error: [Errno 13] Permission denied: '/sandbox/scripts/eval_1.py'",
        id="sandbox-error",
    ),
    # An ordinary bug in the eval's code.
    pytest.param("Runtime error: division by zero", id="user-bug"),
    pytest.param(
        "Runtime error: [Errno 2] No such file or directory: 'x'", id="enoent"
    ),
]


def _policy_error_class():
    return code_eval_exceptions.CodeEvalSandboxPolicyError


@pytest.mark.parametrize("data", FILE_WRITE_RESULTS)
def test_a_blocked_file_write_is_classified_as_file_write(data):
    result = {"status": "error", "data": data}

    assert sandbox.sandbox_policy_refusal(result) == "file_write"


@pytest.mark.parametrize("data", FILE_ACCESS_RESULTS)
def test_a_denied_file_access_is_not_classified_as_a_file_write(data):
    result = {"status": "error", "data": data}

    assert sandbox.sandbox_policy_refusal(result) == "file_access"


@pytest.mark.parametrize("data", NETWORK_RESULTS)
def test_a_blocked_network_call_is_classified_as_network(data):
    result = {"status": "error", "data": data}

    assert sandbox.sandbox_policy_refusal(result) == "network"


@pytest.mark.parametrize("data", NOT_POLICY_RESULTS)
def test_other_failures_are_not_sandbox_policy_refusals(data):
    assert sandbox.sandbox_policy_refusal({"status": "error", "data": data}) is None


def test_a_successful_result_is_not_a_sandbox_policy_refusal():
    result = {"status": "success", "data": {"result": FILE_WRITE_ERROR}}

    assert sandbox.sandbox_policy_refusal(result) is None


@pytest.mark.parametrize(
    "data, kind, message",
    [
        (FILE_WRITE_ERROR, "file_write", FILE_WRITE_MESSAGE),
        (FILE_ACCESS_ERROR, "file_access", FILE_ACCESS_MESSAGE),
        (NETWORK_ERROR, "network", NETWORK_MESSAGE),
    ],
    ids=["file-write", "file-access", "network"],
)
def test_custom_code_eval_raises_the_typed_policy_refusal(data, kind, message):
    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value={"status": "error", "data": data, "execution_time": 0.01},
    ):
        with pytest.raises(_policy_error_class()) as raised:
            custom_code_eval("def evaluate(output):\n    return True\n", output="a")

    refusal = raised.value
    assert refusal.error_code == POLICY_CODE
    assert refusal.kind == kind
    assert str(refusal) == message
    assert PRIVATE_PATH not in str(refusal)
    assert PRIVATE_HOST not in str(refusal)
    # Still a ValueError, so callers that treat eval failures as ValueError
    # keep doing so.
    assert isinstance(refusal, ValueError)


def test_a_policy_refusal_is_not_a_setup_error():
    """A setup error means this install cannot run code evals (a 503 on the
    SDK); a policy refusal is about this eval's code."""
    from agentic_eval.core_evals.fi_utils.exceptions import CodeEvalSetupError

    assert not issubclass(_policy_error_class(), CodeEvalSetupError)


# ---------------------------------------------------------------------------
# Through the eval playground and "Test Evaluation"
# ---------------------------------------------------------------------------

PY_CODE = (
    "def evaluate(output, expected):\n"
    "    open('/app/out.txt', 'w').write(output)\n"
    "    return output == expected\n"
)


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

    answer.opener = opener
    return answer


def _py_code_eval(user, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="py-sandbox-policy",
        organization=user.organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        config={
            "code": PY_CODE,
            "language": "python",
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
            "name": "py-sandbox-policy-test",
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


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
@pytest.mark.parametrize(
    "data, kind, message",
    [
        (FILE_WRITE_ERROR, "file_write", FILE_WRITE_MESSAGE),
        (FILE_ACCESS_ERROR, "file_access", FILE_ACCESS_MESSAGE),
        (NETWORK_ERROR, "network", NETWORK_MESSAGE),
    ],
    ids=["file-write", "file-access", "network"],
)
def test_a_sandbox_refusal_says_what_the_sandbox_blocks(
    call, data, kind, message, auth_client, user, workspace, executor_answers
):
    executor_answers({"status": "error", "data": data, "execution_time": 0.01})

    response = call(auth_client, _py_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == message
    # The interceptor-flattened error the frontend reads keeps it as text.
    assert response.data["result"] == message
    assert response.data["code"] == POLICY_CODE
    assert response.data["kind"] == kind
    assert response.data["retryable"] is False
    body = str(response.data)
    assert "Please retry" not in body
    assert PRIVATE_PATH not in body
    assert PRIVATE_HOST not in body
    assert "Errno" not in body
    assert "open(" not in body


@pytest.mark.django_db
def test_an_executor_timeout_keeps_the_retry_message(
    auth_client, user, workspace, executor_answers
):
    """No result from the executor in time is transient: retrying can help."""
    executor_answers.opener.side_effect = urllib.error.URLError(
        TimeoutError("timed out")
    )

    response = _playground(auth_client, _py_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == RETRY_MESSAGE
    assert response.data["code"] != POLICY_CODE
    assert "sandbox doesn't allow" not in str(response.data)


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
def test_a_run_timeout_is_not_called_a_sandbox_refusal(
    call, auth_client, user, workspace, executor_answers
):
    executor_answers(
        {"status": "error", "data": "Execution timed out (30s)", "execution_time": 30}
    )

    response = call(auth_client, _py_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "could not be completed" in str(response.data)
    assert "sandbox doesn't allow" not in str(response.data)
