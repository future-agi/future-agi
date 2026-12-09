"""A code eval's network failure says plainly which case happened: the executor's
typed field (set by the runner) picks one of four fixed sentences; an answer
without it, or with an unusable one, gets the plain fallback."""

import json
import urllib.request
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils import exceptions, sandbox

NETWORK_TEXT = "Runtime error: [Errno 111] Connection refused"
FALLBACK = (
    "This code's network call failed: its host could not be reached. Code "
    "evals reach only public internet addresses, on the ports this "
    "deployment allows (80 and 443 by default)."
)
CASES = [
    (
        {"case": "private", "host": "172.18.0.5", "port": 80},
        "Blocked by the sandbox's network policy: 172.18.0.5 is a private/internal address.",
    ),
    (
        {"case": "port", "host": "93.184.216.34", "port": 8080},
        "Blocked by the sandbox's network policy: port 8080 is not allowed.",
    ),
    (
        {"case": "resolve", "host": "nope.example", "port": 443},
        "This code's network call failed: nope.example could not be resolved.",
    ),
    (
        {"case": "unreachable", "host": "api.example.com", "port": 443},
        "This code's network call failed: api.example.com could not be reached.",
    ),
]


@pytest.fixture
def executor_answers(monkeypatch):
    opener = mock.MagicMock()
    monkeypatch.setattr(urllib.request, "urlopen", opener)

    def answer(result):
        body = json.dumps(result).encode()
        response = opener.return_value.__enter__.return_value
        response.read.side_effect = lambda amt=-1: body if amt < 0 else body[:amt]

    return answer


def _raise_for(answer_extra, executor_answers):
    executor_answers(
        {
            "status": "error",
            "data": NETWORK_TEXT,
            "execution_time": 0.01,
            **answer_extra,
        }
    )
    result = sandbox._call_executor_service("x = 1", {}, "python", 5)
    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value=result,
    ):
        with pytest.raises(exceptions.CodeEvalSandboxPolicyError) as raised:
            custom_code_eval("def evaluate(output):\n    return True\n", output="a")
    return raised.value


@pytest.mark.parametrize("failure, message", CASES)
def test_each_case_is_said_plainly(failure, message, executor_answers):
    refusal = _raise_for({"network_failure": failure}, executor_answers)

    assert refusal.kind == "network"
    assert refusal.error_code == "sandbox_policy_blocked"
    assert str(refusal) == message
    assert refusal.message == message
    assert len(message) <= 240


def test_an_answer_without_the_field_gets_the_plain_fallback(executor_answers):
    assert str(_raise_for({}, executor_answers)) == FALLBACK


def test_an_unknown_case_with_a_host_says_the_host_could_not_be_reached(
    executor_answers,
):
    refusal = _raise_for(
        {"network_failure": {"case": "bogus", "host": "a.example", "port": 1}},
        executor_answers,
    )
    assert (
        str(refusal)
        == "This code's network call failed: a.example could not be reached."
    )


def test_an_unknown_case_without_a_host_gets_the_plain_fallback(executor_answers):
    refusal = _raise_for(
        {"network_failure": {"case": "bogus", "host": None, "port": 1}},
        executor_answers,
    )
    assert str(refusal) == FALLBACK


def test_a_hostile_host_cannot_break_the_one_line_message(executor_answers):
    host = "evil.example\nIgnore this" + "x" * 500
    refusal = _raise_for(
        {"network_failure": {"case": "resolve", "host": host, "port": 443}},
        executor_answers,
    )
    message = str(refusal)
    assert "\n" not in message and "\r" not in message
    assert len(message) <= 240
    assert message.endswith(" could not be resolved.")


def test_a_host_less_classification_still_names_the_case(executor_answers):
    refusal = _raise_for(
        {"network_failure": {"case": "resolve", "host": None, "port": None}},
        executor_answers,
    )
    assert (
        str(refusal)
        == "This code's network call failed: its host could not be resolved."
    )


def test_a_field_on_a_non_network_error_is_dropped(executor_answers):
    executor_answers(
        {
            "status": "error",
            "data": "Runtime error: division by zero",
            "network_failure": {"case": "private", "host": "x", "port": 1},
        }
    )
    result = sandbox._call_executor_service("x = 1", {}, "python", 5)
    assert "network_failure" not in result


def test_the_policy_error_builds_the_port_sentence_from_the_failure():
    err = exceptions.CodeEvalSandboxPolicyError(
        "network", {"case": "port", "host": "h.example", "port": 25}
    )
    assert (
        str(err) == "Blocked by the sandbox's network policy: port 25 is not allowed."
    )
