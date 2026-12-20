"""The ApiCall function eval sends its request through the guarded fetch."""

import json
import socket
from unittest.mock import Mock, patch

import pytest
import urllib3

from agentic_eval.core_evals.fi_evals.function import functions
from agentic_eval.core_evals.fi_evals.function.functions import (
    API_CALL_TIMEOUT_SECONDS,
    api_call,
)
from tfc.utils.api_call_policy import ALLOW_PRIVATE_API_CALL_URLS_ENV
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


def _upstream(status_code, body=b"", headers=None):
    response = Mock()
    response.status = status_code
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


def _fake_getaddrinfo(answers):
    def resolve(host, *args, **kwargs):
        ips = answers.get(host, [host])
        if isinstance(ips, str):
            ips = [ips]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]

    return resolve


@pytest.fixture
def self_hosted(monkeypatch):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    monkeypatch.delenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, raising=False)
    try:
        from django.conf import settings as django_settings
    except ImportError:
        django_settings = None
    if django_settings is not None and django_settings.configured:
        monkeypatch.setattr(django_settings, "CLOUD_DEPLOYMENT", "", raising=False)
    try:
        from ee.usage.deployment import _detect_mode
    except ImportError:
        _detect_mode = None
    if _detect_mode is not None:
        _detect_mode.cache_clear()
    yield
    if _detect_mode is not None:
        _detect_mode.cache_clear()


@pytest.mark.parametrize(
    ("url", "resolved_ip"),
    [
        ("http://10.0.0.5:8080/score", "10.0.0.5"),
        ("http://172.16.0.10/score", "172.16.0.10"),
        ("http://192.168.1.20/score", "192.168.1.20"),
        ("http://100.64.0.1/score", "100.64.0.1"),
        ("http://[fd12:3456:789a::1]/score", "fd12:3456:789a::1"),
        ("http://scorer.internal/score", "10.0.0.5"),
    ],
)
def test_private_addresses_are_refused_by_default(self_hosted, url, resolved_ip):
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo(
                {"scorer.internal": resolved_ip, resolved_ip: resolved_ip}
            ),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        outcome = api_call(url, "x")

    assert outcome == {"result": False, "reason": REFUSED}
    open_pool.assert_not_called()


@pytest.mark.parametrize("raw_value", ["1", "t", "true", " TRUE "])
def test_self_hosted_opt_in_passes_allow_private_to_safe_fetch(
    self_hosted, monkeypatch, raw_value
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, raw_value)
    reply = json.dumps({"result": True, "reason": "ok"}).encode()

    with patch.object(
        functions, "safe_fetch", return_value=_response(200, reply)
    ) as fetch:
        outcome = api_call("http://10.0.0.5:8080/score", "the answer")

    assert outcome == {"result": True, "reason": "ok"}
    assert fetch.call_args.kwargs["allow_private"] is True


@pytest.mark.parametrize(
    ("url", "host", "resolved_ip", "port"),
    [
        ("http://10.0.0.5:8080/score", "10.0.0.5", "10.0.0.5", 8080),
        ("http://scorer.internal/score", "scorer.internal", "192.168.1.20", 80),
        (
            "http://[fd12:3456:789a::1]:9000/score",
            "fd12:3456:789a::1",
            "fd12:3456:789a::1",
            9000,
        ),
    ],
)
def test_self_hosted_opt_in_reaches_private_address_through_real_guard(
    self_hosted, monkeypatch, url, host, resolved_ip, port
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    reply = json.dumps({"result": True, "reason": "lan-ok"}).encode()

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo({host: resolved_ip}),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.return_value = _upstream(200, reply)
        outcome = api_call(url, "the answer")

    assert outcome == {"result": True, "reason": "lan-ok"}
    open_pool.assert_called_once_with(
        "http", resolved_ip, host, port, API_CALL_TIMEOUT_SECONDS
    )


@pytest.mark.parametrize("deployment", ["US", "EU", "DEV", " us "])
def test_managed_cloud_deployment_ignores_private_opt_in(
    self_hosted, monkeypatch, deployment
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    monkeypatch.setenv("CLOUD_DEPLOYMENT", deployment)

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo({"10.0.0.5": "10.0.0.5"}),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        outcome = api_call("http://10.0.0.5:8080/score", "x")

    assert outcome == {"result": False, "reason": REFUSED}
    open_pool.assert_not_called()


@pytest.mark.parametrize(
    ("url", "answers"),
    [
        ("http://127.0.0.1:8080/score", {"127.0.0.1": "127.0.0.1"}),
        ("http://[::1]:8080/score", {"::1": "::1"}),
        (
            "http://169.254.169.254/latest/meta-data/",
            {"169.254.169.254": "169.254.169.254"},
        ),
        ("http://[fe80::1]/score", {"fe80::1": "fe80::1"}),
        (
            "http://100.100.100.200/latest/meta-data/",
            {"100.100.100.200": "100.100.100.200"},
        ),
        (
            "http://[fd00:ec2::254]/latest/meta-data/",
            {"fd00:ec2::254": "fd00:ec2::254"},
        ),
        ("http://168.63.129.16/machine/", {"168.63.129.16": "168.63.129.16"}),
        ("http://0.0.0.0/score", {"0.0.0.0": "0.0.0.0"}),
        ("http://[::]/score", {"::": "::"}),
        ("http://224.0.0.1/score", {"224.0.0.1": "224.0.0.1"}),
        ("http://[ff02::1]/score", {"ff02::1": "ff02::1"}),
        ("http://localhost:8080/score", {"localhost": "10.0.0.5"}),
        ("http://app.localhost:8080/score", {"app.localhost": "10.0.0.5"}),
        (
            "http://metadata.google.internal/computeMetadata/v1/",
            {"metadata.google.internal": "10.0.0.5"},
        ),
        (
            "http://instance-data.ec2.internal/latest/meta-data/",
            {"instance-data.ec2.internal": "10.0.0.5"},
        ),
        (
            "http://dual.internal/score",
            {"dual.internal": ["10.0.0.5", "169.254.169.254"]},
        ),
    ],
)
def test_always_refused_targets_stay_blocked_with_opt_in(
    self_hosted, monkeypatch, url, answers
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo(answers),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        outcome = api_call(url, "x")

    assert outcome == {"result": False, "reason": REFUSED}
    open_pool.assert_not_called()
