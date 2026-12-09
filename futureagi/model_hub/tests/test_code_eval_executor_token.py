"""OME-934: every backend call to the code executor's /execute carries the
deployment's CODE_EXECUTOR_API_TOKEN as a bearer token.

_call_executor_service is the one place that POSTs /execute: code evals
(execute_sandboxed_python / _javascript, which fi_code_execution and the setup
screen's test run use) and code columns (column_code.call_executor) all go
through it. urlopen is replaced at the urllib boundary.
"""

import json
import urllib.error
import urllib.request
from email.message import Message
from io import BytesIO
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_utils import sandbox

SYNTHETIC_TOKEN = "synthetic-test-token-0123456789abcdef0123456789"
ANSWER = {"status": "success", "data": {"result": "1"}}


@pytest.fixture
def urlopen(monkeypatch):
    opener = mock.MagicMock()
    response = opener.return_value.__enter__.return_value
    body = json.dumps(ANSWER).encode()
    response.read.side_effect = lambda amt=-1: body if amt < 0 else body[:amt]
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    monkeypatch.setattr(sandbox, "paused_code_refusal", lambda code: None)
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor.test:8060")
    return opener


def _sent(urlopen):
    request = urlopen.call_args[0][0]
    assert request.full_url == "http://code-executor.test:8060/execute"
    return request


CALLS = [
    pytest.param(
        lambda: sandbox._call_executor_service("def evaluate():\n    return 1\n", {}, "python", 5),
        id="call-executor-service",
    ),
    pytest.param(
        lambda: sandbox._call_executor_service(
            "def main():\n    return 1\n", {}, "python", 5,
            request_options={"network": "none", "require_sandbox": True},
        ),
        id="column-code-options",
    ),
    pytest.param(
        lambda: sandbox._call_executor_service("function evaluate() { return 1 }", {}, "javascript", 5),
        id="javascript",
    ),
]


@pytest.mark.parametrize("call", CALLS)
def test_every_execute_call_sends_the_deployment_token(call, urlopen, monkeypatch):
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", SYNTHETIC_TOKEN)
    assert call() == ANSWER
    assert _sent(urlopen).get_header("Authorization") == f"Bearer {SYNTHETIC_TOKEN}"


@pytest.mark.parametrize("call", CALLS)
def test_without_a_token_no_authorization_header_is_sent(call, urlopen, monkeypatch):
    monkeypatch.delenv("CODE_EXECUTOR_API_TOKEN", raising=False)
    call()
    assert _sent(urlopen).get_header("Authorization") is None


def test_surrounding_whitespace_is_not_sent(urlopen, monkeypatch):
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", f"{SYNTHETIC_TOKEN}\n")
    sandbox._call_executor_service("def evaluate():\n    return 1\n", {}, "python", 5)
    assert _sent(urlopen).get_header("Authorization") == f"Bearer {SYNTHETIC_TOKEN}"


def test_a_refused_token_names_the_setting(urlopen, monkeypatch):
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", "not-the-executors")
    urlopen.side_effect = urllib.error.HTTPError(
        sandbox.CODE_EXECUTOR_URL, 401, "Unauthorized", Message(), BytesIO(b"")
    )
    result = sandbox._call_executor_service("def evaluate():\n    return 1\n", {}, "python", 5)
    assert result["status"] == "error"
    assert "CODE_EXECUTOR_API_TOKEN" in result["data"]
    assert "not-the-executors" not in result["data"]


def test_column_code_and_code_evals_use_the_one_choke_point():
    """Nothing else in the backend POSTs to the executor: the column runner and the
    eval wrappers call _call_executor_service."""
    from pathlib import Path

    root = Path(sandbox.__file__).resolve().parents[3]
    column = (root / "model_hub/services/column_code.py").read_text()
    evals = (root / "agentic_eval/core_evals/fi_utils/fi_code_execution.py").read_text()
    assert "sandbox._call_executor_service(" in column
    assert "urlopen" not in column and "requests." not in column
    assert "execute_sandboxed_python" in evals and "execute_sandboxed_javascript" in evals
    assert "urlopen" not in evals and "requests." not in evals


def test_an_executor_without_a_token_is_a_named_setup_error(urlopen, monkeypatch):
    """The executor answers every request 503 API_TOKEN_UNSET when it has no token of its own."""
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", SYNTHETIC_TOKEN)
    body = json.dumps({"status": "error", "error_code": "API_TOKEN_UNSET", "data": "no token"}).encode()
    urlopen.side_effect = urllib.error.HTTPError(
        sandbox.CODE_EXECUTOR_URL, 503, "Service Unavailable", Message(), BytesIO(body)
    )
    result = sandbox._call_executor_service("def evaluate():\n    return 1\n", {}, "python", 5)
    assert result["status"] == "error"
    assert result["data"] == sandbox.EXECUTOR_TOKEN_UNSET_MESSAGE
    assert result["data"] in sandbox.SETUP_ERROR_MESSAGES
    assert result.get("setup_error") is True
    assert "CODE_EXECUTOR_API_TOKEN" in result["data"]


def test_another_503_stays_a_generic_executor_error(urlopen, monkeypatch):
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", SYNTHETIC_TOKEN)
    urlopen.side_effect = urllib.error.HTTPError(
        sandbox.CODE_EXECUTOR_URL, 503, "Service Unavailable", Message(), BytesIO(b"not json")
    )
    result = sandbox._call_executor_service("def evaluate():\n    return 1\n", {}, "python", 5)
    assert result["data"] == "Code executor error: HTTP 503"


@pytest.mark.parametrize("call", CALLS)
def test_a_token_under_32_characters_is_refused_before_any_call(call, urlopen, monkeypatch):
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", "short-synthetic-token")
    result = call()
    urlopen.assert_not_called()
    assert result["status"] == "error"
    assert result["data"] == sandbox.EXECUTOR_TOKEN_SHORT_MESSAGE
    assert result["data"] in sandbox.SETUP_ERROR_MESSAGES
    assert "short-synthetic-token" not in result["data"]
