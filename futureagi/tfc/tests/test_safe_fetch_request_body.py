"""safe_fetch with methods other than HEAD/GET and with a request body."""

import socket
from unittest.mock import Mock, patch

import pytest
import urllib3

from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, safe_fetch


def _upstream(status, body=b"", headers=None):
    """A urllib3-like response from the pinned connection pool."""
    response = Mock()
    response.status = status
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


@pytest.fixture
def pinned_pool():
    """Resolve to a checked address and hand out a fake pool; no network."""
    with (
        patch(
            "tfc.utils.ssrf_guard._resolve_pinned_ip", return_value="203.0.113.10"
        ) as resolve,
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        yield resolve, open_pool


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_body_is_sent_to_the_checked_address(pinned_pool, method):
    resolve, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(201, b'{"id": 7}')

    response = safe_fetch(
        "https://api.example.com/items?x=1",
        method=method,
        body=b'{"name": "a"}',
        headers={"Content-Type": "application/json"},
        follow_redirects=False,
    )

    resolve.assert_called_once_with("api.example.com")
    open_pool.assert_called_once_with(
        "https", "203.0.113.10", "api.example.com", 443, 5
    )
    call = open_pool.return_value.request.call_args
    assert call.args == (method, "/items?x=1")
    assert call.kwargs["body"] == b'{"name": "a"}'
    assert call.kwargs["headers"]["Host"] == "api.example.com"
    assert call.kwargs["redirect"] is False
    assert response.status_code == 201
    assert response.content == b'{"id": 7}'


def test_get_without_body_passes_no_body(pinned_pool):
    _, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(200, b"ok")

    response = safe_fetch("https://api.example.com/", method="GET")

    assert "body" not in open_pool.return_value.request.call_args.kwargs
    assert response.content == b"ok"


@pytest.mark.parametrize(
    ("url", "target"),
    [
        (
            "https://api.example.com/v1/items;format=json?x=1",
            "/v1/items;format=json?x=1",
        ),
        ("https://api.example.com/v1/items;?x=1", "/v1/items;?x=1"),
        ("https://api.example.com/lookup/a;", "/lookup/a;"),
    ],
)
def test_path_parameters_are_kept_in_the_request_target(pinned_pool, url, target):
    _, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(200, b"ok")

    safe_fetch(url, method="GET")

    call = open_pool.return_value.request.call_args
    assert call.args == ("GET", target)


def test_failed_lookup_raises_host_not_resolved():
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=socket.gaierror("Name or service not known"),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        pytest.raises(HostNotResolved),
    ):
        safe_fetch("https://missing.example.com/", method="GET")

    open_pool.assert_not_called()


def test_head_body_is_not_read(pinned_pool):
    _, open_pool = pinned_pool
    upstream = _upstream(200, b"ignored")
    open_pool.return_value.request.return_value = upstream

    response = safe_fetch("https://api.example.com/", method="HEAD")

    upstream.stream.assert_not_called()
    assert response.content == b""


def test_redirect_is_returned_not_followed(pinned_pool):
    resolve, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(
        302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
    )

    response = safe_fetch(
        "https://api.example.com/start",
        method="POST",
        body=b"{}",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.content == b""
    resolve.assert_called_once()
    open_pool.assert_called_once()


@pytest.mark.parametrize(
    ("method", "body"),
    [("POST", None), ("DELETE", None), ("GET", b"{}")],
)
def test_redirects_must_be_off_for_requests_that_change_or_carry_data(
    pinned_pool, method, body
):
    resolve, open_pool = pinned_pool

    with pytest.raises(ValueError, match="follow_redirects=False"):
        safe_fetch("https://api.example.com/", method=method, body=body)

    resolve.assert_not_called()
    open_pool.assert_not_called()


def test_unknown_method_is_refused(pinned_pool):
    resolve, open_pool = pinned_pool

    with pytest.raises(ValueError):
        safe_fetch("https://api.example.com/", method="TRACE")

    resolve.assert_not_called()
    open_pool.assert_not_called()


def test_post_to_internal_address_never_connects():
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("10.0.0.5", 0))],
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        pytest.raises(SsrfBlocked),
    ):
        safe_fetch(
            "https://internal.example.com/",
            method="POST",
            body=b"{}",
            follow_redirects=False,
        )

    open_pool.assert_not_called()
