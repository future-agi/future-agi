"""An executor that does not answer in time is reported as a timeout.

It used to reach the user as "Code eval input validation failed", which blames
the eval's input for a failure that a retry can clear. A script's own error
result keeps the validation message.

urlopen is replaced at the urllib boundary.
"""

import json
import urllib.error
import urllib.request
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval

PYTHON_CODE = "def evaluate(output, **kwargs):\n    return True\n"
JS_CODE = "function evaluate(inputData) { return true; }\n"


@pytest.fixture
def urlopen(monkeypatch, settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = False
    opener = mock.MagicMock()
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    return opener


@pytest.mark.parametrize(
    "code,language",
    [
        pytest.param(PYTHON_CODE, "python", id="python"),
        pytest.param(JS_CODE, "javascript", id="javascript"),
    ],
)
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(TimeoutError("timed out"), id="read"),
        pytest.param(urllib.error.URLError(TimeoutError("timed out")), id="connect"),
    ],
)
def test_executor_timeout_is_not_input_validation(urlopen, code, language, failure):
    urlopen.side_effect = failure

    with pytest.raises(ValueError) as raised:
        custom_code_eval(code, language=language, output="x")

    message = str(raised.value)
    assert "timed out" in message
    assert "retried" in message
    assert "input validation failed" not in message


def test_a_script_error_is_still_input_validation(urlopen):
    body = json.dumps({"status": "error", "data": "boom"}).encode()
    response = urlopen.return_value.__enter__.return_value
    response.read.side_effect = lambda amt=-1: body if amt < 0 else body[:amt]

    with pytest.raises(ValueError) as raised:
        custom_code_eval(PYTHON_CODE, language="python", output="x")

    assert str(raised.value) == "Code eval input validation failed: boom"
