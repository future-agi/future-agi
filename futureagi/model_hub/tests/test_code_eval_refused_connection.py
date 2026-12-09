"""A code eval whose connection the sandbox refuses gets the network-policy
sentence, as an unknown host does, never "Please retry".

The code sandbox's egress rules reject private and local destinations (and any
port it does not allow), so a connect from the eval's code to 127.0.0.1 or a
private address fails with ECONNREFUSED or EHOSTUNREACH; an unreachable network
fails with ENETUNREACH, and a proxy that refuses the CONNECT says so. The
executor returns the error the code raised after "Runtime error: ". The sandbox
client (sandbox.py) reads that answer and types it under SANDBOX_POLICY_KEY;
an executor answer can never type itself.

urlopen is replaced at the urllib boundary with the code-executor's answer.
"""

import json
import socket
import urllib.error
import urllib.request
from unittest import mock

import pytest
from rest_framework import status

from agentic_eval.core_evals.fi_utils import sandbox
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

NETWORK_MESSAGE = (
    "This code's network call failed: its host could not be reached. Code "
    "evals reach only public internet addresses, on the ports this "
    "deployment allows (80 and 443 by default)."
)
RETRY_TEXT = "could not be completed"
POLICY_CODE = "sandbox_policy_blocked"
UNKNOWN_HOST_ERROR = (
    "Runtime error: <urlopen error [Errno -2] Name or service not known>"
)
NON_NETWORK_ERROR = "Runtime error: division by zero"

PY_CODE = (
    "import urllib.request\n"
    "def evaluate(output, expected):\n"
    "    urllib.request.urlopen('http://127.0.0.1:9/')\n"
    "    return output == expected\n"
)


# The real urlopen: the executor_answers fixture replaces urllib.request.urlopen.
_REAL_URLOPEN = urllib.request.urlopen


def _closed_local_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _refused_connection_error() -> str:
    """The executor's answer for urlopen to a closed 127.0.0.1 port, made by a
    real connect: "Runtime error: " and the error, as the runner words it."""
    try:
        _REAL_URLOPEN(f"http://127.0.0.1:{_closed_local_port()}/", timeout=5)
    except urllib.error.URLError as error:
        return f"Runtime error: {error}"
    raise AssertionError("a closed local port accepted the connection")


REFUSED_CONNECTION_RESULTS = [
    pytest.param(
        "Runtime error: <urlopen error [Errno 111] Connection refused>",
        id="econnrefused-urlopen",
    ),
    pytest.param("Runtime error: [Errno 111] Connection refused", id="econnrefused"),
    pytest.param(
        "Runtime error: HTTPConnectionPool(host='127.0.0.1', port=9): Max retries "
        "exceeded with url: / (Caused by NewConnectionError('<urllib3.connection."
        "HTTPConnection object at 0x7f>: Failed to establish a new connection: "
        "[Errno 111] Connection refused'))",
        id="econnrefused-requests",
    ),
    pytest.param(
        "Runtime error: [Errno 111] Connect call failed ('127.0.0.1', 9)",
        id="econnrefused-asyncio",
    ),
    pytest.param("Runtime error: [Errno 113] No route to host", id="ehostunreach"),
    pytest.param(
        "Runtime error: <urlopen error [Errno 113] No route to host>",
        id="ehostunreach-urlopen",
    ),
    pytest.param(
        "Runtime error: <urlopen error [Errno 101] Network is unreachable>",
        id="enetunreach-urlopen",
    ),
    pytest.param(
        "Runtime error: <urlopen error Tunnel connection failed: 403 Forbidden>",
        id="proxy-connect-refused-urlopen",
    ),
    pytest.param(
        "Runtime error: HTTPSConnectionPool(host='api.example.com', port=443): Max "
        "retries exceeded with url: / (Caused by ProxyError('Unable to connect to "
        "proxy', OSError('Tunnel connection failed: 403 Forbidden')))",
        id="proxy-connect-refused-requests",
    ),
    pytest.param(
        "Runtime error: connect ECONNREFUSED 127.0.0.1:9", id="node-econnrefused"
    ),
    pytest.param(
        "Runtime error: connect EHOSTUNREACH 10.0.0.1:443", id="node-ehostunreach"
    ),
]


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


def _executor_result(data: str, **extra) -> dict:
    return {"status": "error", "data": data, "execution_time": 0.01, **extra}


def test_a_closed_local_port_is_a_refused_connection():
    assert "Connection refused" in _refused_connection_error()


@pytest.mark.parametrize("data", REFUSED_CONNECTION_RESULTS)
def test_a_refused_connection_is_classified_as_network(data):
    assert sandbox.sandbox_policy_refusal(_executor_result(data)) == "network"


@pytest.mark.parametrize("data", REFUSED_CONNECTION_RESULTS)
def test_the_sandbox_client_types_a_refused_connection(data, executor_answers):
    executor_answers(_executor_result(data))

    result = sandbox._call_executor_service(PY_CODE, {}, "python", 5)

    assert result[sandbox.SANDBOX_POLICY_KEY] == "network"
    assert sandbox.sandbox_policy_refusal(result) == "network"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(NON_NETWORK_ERROR, id="user-bug"),
        # The eval's own words, with no errno: not the sandbox's refusal.
        pytest.param("Runtime error: Connection refused", id="no-errno"),
        pytest.param("Runtime error: proxy said no", id="no-proxy-reply"),
    ],
)
def test_other_script_errors_are_typed_as_no_refusal(data, executor_answers):
    executor_answers(_executor_result(data))

    result = sandbox._call_executor_service(PY_CODE, {}, "python", 5)

    assert result[sandbox.SANDBOX_POLICY_KEY] is None
    assert sandbox.sandbox_policy_refusal(result) is None


@pytest.mark.parametrize("claimed", ["network", "file_write", "bogus"])
def test_an_executor_answer_cannot_type_its_own_refusal(claimed, executor_answers):
    executor_answers(
        _executor_result(NON_NETWORK_ERROR, **{sandbox.SANDBOX_POLICY_KEY: claimed})
    )

    result = sandbox._call_executor_service(PY_CODE, {}, "python", 5)

    assert result[sandbox.SANDBOX_POLICY_KEY] is None
    assert sandbox.sandbox_policy_refusal(result) is None


def test_a_successful_answer_is_not_typed_as_a_refusal(executor_answers):
    executor_answers(
        {
            "status": "success",
            "data": {"result": 1.0, "reason": "[Errno 111] Connection refused"},
            sandbox.SANDBOX_POLICY_KEY: "network",
        }
    )

    result = sandbox._call_executor_service(PY_CODE, {}, "python", 5)

    assert sandbox.SANDBOX_POLICY_KEY not in result
    assert sandbox.sandbox_policy_refusal(result) is None


# ---------------------------------------------------------------------------
# Through the eval playground and "Test Evaluation"
# ---------------------------------------------------------------------------


def _py_code_eval(user, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="py-refused-connection",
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
            "name": "py-refused-connection-test",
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


def _assert_network_policy_sentence(response):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == NETWORK_MESSAGE
    assert response.data["result"] == NETWORK_MESSAGE
    assert response.data["code"] == POLICY_CODE
    assert response.data["kind"] == "network"
    assert response.data["retryable"] is False
    body = str(response.data)
    assert "Please retry" not in body
    assert "127.0.0.1" not in body
    assert "Errno" not in body


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
def test_a_refused_connection_to_a_closed_local_port_says_the_network_policy(
    call, auth_client, user, workspace, executor_answers
):
    executor_answers(_executor_result(_refused_connection_error()))

    response = call(auth_client, _py_code_eval(user, workspace))

    _assert_network_policy_sentence(response)


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
def test_an_unknown_host_still_says_the_network_policy(
    call, auth_client, user, workspace, executor_answers
):
    executor_answers(_executor_result(UNKNOWN_HOST_ERROR))

    response = call(auth_client, _py_code_eval(user, workspace))

    _assert_network_policy_sentence(response)


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
def test_a_script_error_that_is_not_a_network_call_is_unchanged(
    call, auth_client, user, workspace, executor_answers
):
    executor_answers(_executor_result(NON_NETWORK_ERROR))

    response = call(auth_client, _py_code_eval(user, workspace))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert RETRY_TEXT in str(response.data)
    assert response.data.get("code") != POLICY_CODE
    assert "network call failed" not in str(response.data)
