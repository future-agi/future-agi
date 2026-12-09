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


def test_caller_host_header_preserves_the_url_identity_for_tls():
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
        patch("tfc.utils.ssrf_guard.urllib3.HTTPSConnectionPool") as pool,
    ):
        resolve.return_value = [(socket.AF_INET, 1, 6, "", ("1.1.1.1", 0))]
        request = pool.return_value.request
        request.return_value = _upstream(200)

        safe_fetch(
            "https://service.example.invalid/check",
            headers={"Host": "route.example.invalid"},
            follow_redirects=False,
        )

    assert pool.call_count == 1
    assert pool.call_args.args == ("1.1.1.1",)
    assert pool.call_args.kwargs["assert_hostname"] == "service.example.invalid"
    assert pool.call_args.kwargs["server_hostname"] == "service.example.invalid"
    assert pool.call_args.kwargs["cert_reqs"] == "CERT_REQUIRED"
    assert request.call_args.kwargs["headers"] == {"Host": "route.example.invalid"}


def test_https_trusts_the_configured_ca_bundle_and_ignores_the_environment_proxy(
    monkeypatch, tmp_path
):
    ssl_bundle = str(tmp_path / "deployment.pem")
    monkeypatch.setenv("SSL_CERT_FILE", ssl_bundle)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "requests.pem"))
    monkeypatch.setenv("https_proxy", "http://proxy.example.invalid:3128")
    monkeypatch.setenv("no_proxy", "other.example.invalid")
    with (
        patch("tfc.utils.ssrf_guard._resolve_pinned_ip", return_value="1.1.1.1"),
        patch.object(urllib3.HTTPSConnectionPool, "request", autospec=True) as send,
    ):
        send.return_value = _upstream(200)
        safe_fetch("https://voice.example.invalid/")

    send.assert_called_once()
    pool = send.call_args.args[0]
    assert (pool.host, pool.port) == ("1.1.1.1", 443)
    assert pool.proxy is None
    assert pool.ca_certs == ssl_bundle
    assert pool.cert_reqs == "CERT_REQUIRED"


@pytest.mark.parametrize("char", ["\\", "\t", "\r", "\n", "\x00", "\x7f"])
def test_invalid_url_characters_are_refused_before_lookup(pinned_pool, char):
    resolve, open_pool = pinned_pool

    with pytest.raises(SsrfBlocked):
        safe_fetch(f"https://service.example.invalid/a{char}b")

    resolve.assert_not_called()
    open_pool.assert_not_called()


@pytest.mark.parametrize(
    ("family", "address", "allowed"),
    [
        (socket.AF_INET, "10.0.0.5", True),
        (socket.AF_INET, "127.0.0.1", False),
        (socket.AF_INET6, "2002:7f00:1::", False),
    ],
)
def test_private_opt_in_checks_every_https_address(family, address, allowed):
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        resolve.return_value = [
            (socket.AF_INET, 1, 6, "", ("1.1.1.1", 0)),
            (family, 1, 6, "", (address, 0)),
        ]
        url = "https://service.example.invalid/check"
        if allowed:
            open_pool.return_value.request.return_value = _upstream(200)
            assert safe_fetch(url, allow_private=True).status_code == 200
            open_pool.assert_called_once()
        else:
            with pytest.raises(SsrfBlocked):
                safe_fetch(url, allow_private=True)
            open_pool.assert_not_called()

    resolve.assert_called_once()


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
