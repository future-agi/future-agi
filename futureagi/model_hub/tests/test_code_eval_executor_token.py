"""Code evals send code-executor its bearer token, and a refusal over it is a
setup error users can read.

The executor (code-executor/server.py) answers 401 executor_token_invalid to a
missing or wrong token and 503 executor_token_unconfigured when it has none.
Both come back as one of the backend's own setup texts, never the raw HTTP
error, and neither is mistaken for the retryable timeout or starts the local
runner.

urlopen is replaced at the urllib boundary.
"""

import json
import subprocess
import urllib.error
import urllib.request
from email.message import Message
from io import BytesIO
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils import sandbox
from agentic_eval.core_evals.fi_utils.exceptions import CodeEvalSetupError

PYTHON_CODE = "def evaluate(output, **kwargs):\n    return True\n"
JS_CODE = "function evaluate(inputData) { return true; }\n"
LANGUAGES = [
    pytest.param(sandbox.execute_sandboxed_python, PYTHON_CODE, id="python"),
    pytest.param(sandbox.execute_sandboxed_javascript, JS_CODE, id="javascript"),
]
TOKEN = "unit-test-executor-token-0123456789"
EXECUTOR_RESULT = {"status": "success", "data": {"result": 1.0, "reason": "executor"}}


@pytest.fixture
def urlopen(monkeypatch):
    opener = mock.MagicMock()
    response = opener.return_value.__enter__.return_value
    body = json.dumps(EXECUTOR_RESULT).encode()
    response.read.side_effect = lambda amt=-1: body if amt < 0 else body[:amt]
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    return opener


@pytest.fixture
def local_run(monkeypatch, settings):
    """The local runner, enabled, so a test can show it never starts."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    run = mock.Mock(side_effect=AssertionError("the local runner started"))
    monkeypatch.setattr(subprocess, "run", run)
    return run


def _refused(code: int, body: dict | None) -> urllib.error.HTTPError:
    raw = b"" if body is None else json.dumps(body).encode()
    return urllib.error.HTTPError(
        sandbox.CODE_EXECUTOR_URL, code, "refused", Message(), BytesIO(raw)
    )


def _sent_headers(urlopen) -> dict:
    request = urlopen.call_args.args[0]
    return {name.lower(): value for name, value in request.header_items()}


@pytest.mark.parametrize("execute,code", LANGUAGES)
def test_the_token_is_sent_as_a_bearer_token(execute, code, urlopen, monkeypatch):
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", f"  {TOKEN}\n")

    assert execute(code, {"output": "x"}, timeout=5) == EXECUTOR_RESULT

    assert _sent_headers(urlopen)["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("execute,code", LANGUAGES)
def test_without_a_token_no_authorization_header_is_sent(
    execute, code, urlopen, monkeypatch
):
    # An executor from before the token answers as before; a current one
    # refuses, and the refusal below says why.
    monkeypatch.delenv("CODE_EXECUTOR_API_TOKEN", raising=False)

    assert execute(code, {"output": "x"}, timeout=5) == EXECUTOR_RESULT

    assert "authorization" not in _sent_headers(urlopen)


@pytest.mark.parametrize("execute,code", LANGUAGES)
@pytest.mark.parametrize(
    "status,body,message",
    [
        (
            401,
            {"error": "executor_token_invalid"},
            sandbox.EXECUTOR_TOKEN_INVALID_MESSAGE,
        ),
        (401, None, sandbox.EXECUTOR_TOKEN_INVALID_MESSAGE),
        (
            503,
            {"status": "error", "error": "executor_token_unconfigured"},
            sandbox.EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE,
        ),
    ],
)
def test_a_token_refusal_is_a_setup_error(
    execute, code, status, body, message, urlopen, local_run, monkeypatch
):
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", TOKEN)
    urlopen.side_effect = _refused(status, body)

    result = execute(code, {"output": "x"}, timeout=5)

    assert result == {"status": "error", "data": message, "setup_error": True}
    assert message in sandbox.SETUP_ERROR_MESSAGES
    assert message != sandbox.EXECUTOR_TIMEOUT_MESSAGE
    assert TOKEN not in json.dumps(result)
    local_run.assert_not_called()


@pytest.mark.parametrize("execute,code", LANGUAGES)
@pytest.mark.parametrize("body", [None, {"error": "overloaded"}, ["not", "a", "dict"]])
def test_another_503_stays_an_http_error(execute, code, body, urlopen, local_run):
    # A proxy in front of the executor may answer 503 for its own reasons.
    urlopen.side_effect = _refused(503, body)

    result = execute(code, {"output": "x"}, timeout=5)

    assert result == {"status": "error", "data": "Code executor error: HTTP 503"}
    local_run.assert_not_called()


def _unreadable_body() -> mock.Mock:
    body = mock.Mock()
    body.read.side_effect = OSError("connection reset")
    return body


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(BytesIO(b"\xff\xfe not utf-8"), id="not-utf8"),
        pytest.param(BytesIO(b"[" * 4096), id="deeply-nested"),
        pytest.param(_unreadable_body(), id="read-fails"),
    ],
)
def test_an_unusable_503_body_stays_an_http_error(body, urlopen, local_run):
    # Reading the refusal code never raises out of the client.
    urlopen.side_effect = urllib.error.HTTPError(
        sandbox.CODE_EXECUTOR_URL, 503, "refused", Message(), body
    )

    result = sandbox.execute_sandboxed_python(PYTHON_CODE, {"output": "x"}, timeout=5)

    assert result == {"status": "error", "data": "Code executor error: HTTP 503"}
    local_run.assert_not_called()


@pytest.mark.parametrize(
    "status,body,message",
    [
        (
            401,
            {"error": "executor_token_invalid"},
            sandbox.EXECUTOR_TOKEN_INVALID_MESSAGE,
        ),
        (
            503,
            {"error": "executor_token_unconfigured"},
            sandbox.EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE,
        ),
    ],
)
def test_users_see_the_refusal_text(status, body, message, urlopen, monkeypatch):
    """custom_code_eval raises the setup error with the backend's own text."""
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", TOKEN)
    urlopen.side_effect = _refused(status, body)

    with pytest.raises(CodeEvalSetupError) as raised:
        custom_code_eval(code=PYTHON_CODE, language="python", output="x")

    assert str(raised.value) == message
