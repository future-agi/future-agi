"""The ApiCall function eval sends its request through the guarded fetch."""

import json
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.fi_evals.function import functions
from agentic_eval.core_evals.fi_evals.function.functions import (
    API_CALL_TIMEOUT_SECONDS,
    api_call,
)
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, SsrfResponse

URL = "https://evals.example.com/score"
REFUSED = (
    "API Request Exception: the URL points to an address that an evaluation cannot "
    "call."
)


def _response(status_code, body=b""):
    return SsrfResponse(status_code, {}, body, URL)


def test_posts_the_payload_through_the_guarded_fetch():
    reply = json.dumps({"result": True, "reason": "matched"}).encode()
    with patch.object(
        functions, "safe_fetch", return_value=_response(200, reply)
    ) as fetch:
        outcome = api_call(
            URL,
            "the answer",
            query="the question",
            context="the context",
            expected_response="the expected answer",
            payload={"extra": 1},
            headers={"Authorization": "Bearer token"},
        )

    assert outcome == {"result": True, "reason": "matched"}
    fetch.assert_called_once()
    args, kwargs = fetch.call_args
    assert args == (URL,)
    assert kwargs["method"] == "POST"
    assert kwargs["timeout"] == API_CALL_TIMEOUT_SECONDS
    assert kwargs["follow_redirects"] is False
    assert "allow_private" not in kwargs
    assert kwargs["headers"] == {
        "Authorization": "Bearer token",
        "Content-Type": "application/json",
    }
    assert json.loads(kwargs["body"]) == {
        "extra": 1,
        "response": "the answer",
        "query": "the question",
        "context": "the context",
        "expected_response": "the expected answer",
    }


def test_keeps_a_given_content_type_and_drops_unset_headers():
    reply = json.dumps({"result": False, "reason": "no"}).encode()
    with patch.object(
        functions, "safe_fetch", return_value=_response(200, reply)
    ) as fetch:
        api_call(
            URL,
            "x",
            headers={
                "content-type": "application/json; charset=utf-8",
                "X-Empty": None,
                "X-Num": 3,
            },
        )

    assert fetch.call_args.kwargs["headers"] == {
        "content-type": "application/json; charset=utf-8",
        "X-Num": "3",
    }


@pytest.mark.parametrize(
    ("status_code", "reason_start"),
    [
        (400, "Bad Request"),
        (401, "Unauthorized"),
        (500, "Internal Server Error"),
        (302, "An error occurred: 302"),
        (418, "An error occurred: 418"),
    ],
)
def test_a_non_success_status_fails_the_eval(status_code, reason_start):
    with patch.object(functions, "safe_fetch", return_value=_response(status_code)):
        outcome = api_call(URL, "x")

    assert outcome["result"] is False
    assert outcome["reason"].startswith(reason_start)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            HostNotResolved("Cannot resolve URL host 'evals.example.com'"),
            "API Request Exception: the URL's host could not be resolved.",
        ),
        (
            SsrfBlocked("URL host 'evals.example.com' resolves to a private address."),
            REFUSED,
        ),
    ],
)
def test_a_refused_or_unresolved_host_fails_without_naming_it(error, reason):
    with patch.object(functions, "safe_fetch", side_effect=error):
        outcome = api_call(URL, "x")

    assert outcome == {"result": False, "reason": reason}
    assert "evals.example.com" not in outcome["reason"]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9/score",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/score",
    ],
)
def test_the_real_guard_refuses_internal_addresses(url):
    outcome = api_call(url, "x")

    assert outcome == {"result": False, "reason": REFUSED}
