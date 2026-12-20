"""Raw column results and eval scores use distinct executor contracts.

Dataset Python-code columns ask the code-executor for main()'s own value
(raw_result). The executor confirms that mode in a response header it sets
itself; a success without it came from an executor that ignored raw_result and
returned an eval score, so the client refuses it instead of storing that score.
urlopen is replaced at the urllib boundary with the executor's answer.
"""

import errno
import json
import urllib.error
import urllib.request

import pytest

from agentic_eval.core_evals.fi_utils import sandbox

RAW_HEADERS = {
    sandbox.FAULT_CATEGORY_HEADER: sandbox.FAULT_CATEGORY_NONE,
    sandbox.FAULT_LANGUAGE_HEADER: "python",
    sandbox.RESULT_MODE_HEADER: sandbox.RESULT_MODE_RAW,
}
EVAL_HEADERS = {
    sandbox.FAULT_CATEGORY_HEADER: sandbox.FAULT_CATEGORY_NONE,
    sandbox.FAULT_LANGUAGE_HEADER: "python",
}


class _Response:
    def __init__(self, body: dict, headers: dict):
        self._body = json.dumps(body).encode()
        self.headers = headers

    def read(self, amt=-1):
        return self._body if amt is None or amt < 0 else self._body[:amt]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def executor(monkeypatch):
    """Replace urlopen with the executor's answer and record each request body."""
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor.test")
    sent = []
    answer = {}

    def urlopen(req, timeout=None):
        sent.append(json.loads(req.data.decode()))
        if "error" in answer:
            raise answer["error"]
        return _Response(answer["body"], answer["headers"])

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    def respond(body=None, headers=None, error=None):
        answer.clear()
        if error is not None:
            answer["error"] = error
        else:
            answer["body"] = body
            answer["headers"] = headers or {}

    respond.sent = sent
    return respond


@pytest.mark.parametrize(
    "value",
    ["HI THERE", 42, {"score": 42, "label": "answer"}, None],
    ids=["string", "number", "dict", "none"],
)
def test_raw_result_confirmed_by_executor_is_returned_unchanged(executor, value):
    executor({"status": "success", "data": value}, RAW_HEADERS)

    result = sandbox.execute_sandboxed_python(
        "def main(**kwargs):\n    return 1", {"question": "hi"}, raw_result=True
    )

    assert result["status"] == "success"
    assert result["data"] == value
    assert executor.sent[0]["raw_result"] is True


def test_raw_result_without_executor_confirmation_is_refused(executor):
    # An executor without raw mode ignores the flag and returns an eval score.
    executor(
        {"status": "success", "data": {"result": 1.0, "reason": "numeric"}},
        EVAL_HEADERS,
    )

    result = sandbox.execute_sandboxed_python(
        "def main(**kwargs):\n    return 42", {}, raw_result=True
    )

    assert result["status"] == "error"
    assert result["data"] == sandbox.EXECUTOR_NO_RAW_RESULT_MESSAGE
    assert result["setup_error"] is True
    assert result.fault_category == sandbox.FAULT_CATEGORY_SETUP


def test_raw_mode_error_passes_through(executor):
    executor(
        {"status": "error", "data": "Must define evaluate() or main()"},
        {
            sandbox.FAULT_CATEGORY_HEADER: sandbox.FAULT_CATEGORY_SCRIPT,
            sandbox.FAULT_LANGUAGE_HEADER: "python",
        },
    )

    result = sandbox.execute_sandboxed_python("x = 1", {}, raw_result=True)

    assert result["status"] == "error"
    assert result["data"] == "Must define evaluate() or main()"
    assert result.fault_category == sandbox.FAULT_CATEGORY_SCRIPT


def test_eval_request_and_score_contract_unchanged(executor):
    score = {"result": 1.0, "reason": "numeric"}
    executor({"status": "success", "data": score}, EVAL_HEADERS)

    result = sandbox.execute_sandboxed_python("def main(**kwargs):\n    return 42", {})

    assert result["status"] == "success"
    assert result["data"] == score
    assert "raw_result" not in executor.sent[0]


def test_raw_result_fails_closed_when_executor_unreachable(executor):
    executor(
        error=urllib.error.URLError(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        )
    )

    result = sandbox.execute_sandboxed_python(
        "def main(**kwargs):\n    return 42", {}, raw_result=True
    )

    assert result["status"] == "error"
    assert result["error_code"] == "EGRESS_POLICY_UNAVAILABLE"
