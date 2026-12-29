"""The HTTP session used by model discovery and webhooks connects only to the
address it checked, and checks each redirect hop again."""

import io
import ipaddress
import socket
import sys
import threading
import time
from functools import partial
from unittest.mock import patch

import pytest
import requests
import urllib3

from agentcc.services import url_safety
from agentcc.services.url_safety import (
    ALLOW_PRIVATE_PROVIDER_URLS_ENV,
    _proxy_keeps_checked_address,
    build_ssrf_safe_session,
    ensure_public_http_url,
)
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet

GETADDRINFO = "agentcc.services.url_safety.socket.getaddrinfo"
LOGGER = "agentcc.services.url_safety.logger"
PUBLIC = "104.18.6.192"
OTHER_PUBLIC = "104.18.7.192"
INTERNAL = "10.0.0.12"
REFUSED = "Connection to private address blocked"
PROXY = "http://proxy.example:3128"
PROXY_WITH_CREDENTIALS = "http://synthetic-user:synthetic-pass@proxy.example:3128"
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


@pytest.fixture(autouse=True)
def no_ambient_proxies(monkeypatch):
    # Each test sets the proxy variables it uses; the lower-case names win.
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture(autouse=True, params=[None, 60], ids=["no-deadline", "deadline"])
def deadline(request, monkeypatch):
    """Every rule in this file holds for a session with a deadline too."""
    if request.param:
        monkeypatch.setattr(
            sys.modules[__name__],
            "build_ssrf_safe_session",
            partial(build_ssrf_safe_session, deadline=time.monotonic() + request.param),
        )


def _resolver(answers):
    """A getaddrinfo stub: each name answers with the next address in its list,
    then the last one; IP literals answer themselves. Returns the stub and the
    list of names it was asked for (literals are left out)."""
    remaining = {name: list(addresses) for name, addresses in answers.items()}
    looked_up = []

    def resolve(host, *_args, **_kwargs):
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError:
            looked_up.append(host)
            queue = remaining[host]
            address = queue.pop(0) if len(queue) > 1 else queue[0]
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, 0),
            )
        ]

    return resolve, looked_up


def _response(status, body=b"", headers=None):
    return urllib3.HTTPResponse(
        body=io.BytesIO(body),
        headers=headers or {},
        status=status,
        preload_content=False,
    )


def test_a_later_lookup_cannot_move_the_connection():
    # The first lookup answers a public address and every later one an internal
    # address: the connection goes to the first, with no lookup of its own.
    resolve, looked_up = _resolver({"models.example": [PUBLIC, INTERNAL]})
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address)
        raise OSError("stop here")

    with (
        patch(GETADDRINFO, resolve),
        patch("urllib3.util.connection.create_connection", connect),
        pytest.raises(requests.exceptions.ConnectionError),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert connected == [(PUBLIC, 80)]
    assert looked_up == ["models.example"]


def test_a_checked_ipv6_address_is_connected_to_directly():
    public_ipv6 = "2606:4700:4700::1111"
    resolve, _ = _resolver({"models.example": [public_ipv6]})
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address)
        raise OSError("stop here")

    with (
        patch(GETADDRINFO, resolve),
        patch("urllib3.util.connection.create_connection", connect),
        pytest.raises(requests.exceptions.ConnectionError),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert connected == [(public_ipv6, 80)]


def test_model_listing_refuses_a_base_url_whose_next_lookup_is_internal(monkeypatch):
    # Model listing checks the base URL first; the request's own lookup then
    # answers an internal address and is refused without connecting.
    monkeypatch.delenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, raising=False)
    resolve, looked_up = _resolver({"models.example": [PUBLIC, INTERNAL]})
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address)
        raise OSError("stop here")

    with (
        patch(GETADDRINFO, resolve),
        patch("urllib3.util.connection.create_connection", connect),
        pytest.raises(ConnectionError, match=REFUSED),
    ):
        AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            "custom", "https://models.example/v1", "sk-synthetic", "openai"
        )

    assert connected == []
    assert looked_up == ["models.example", "models.example"]


def test_https_connects_to_the_checked_address_and_verifies_the_host_name():
    resolve, looked_up = _resolver({"models.example": [PUBLIC, INTERNAL]})
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address)
        raise OSError("stop here")

    session = build_ssrf_safe_session(REFUSED)
    with (
        patch(GETADDRINFO, resolve),
        patch("urllib3.util.connection.create_connection", connect),
        pytest.raises(requests.exceptions.ConnectionError),
    ):
        session.get("https://models.example:8443/v1/models", timeout=5)

    assert connected == [(PUBLIC, 8443)]
    assert looked_up == ["models.example"]
    pools = session.get_adapter("https://models.example").poolmanager.pools
    (pool,) = [pools[key] for key in pools.keys()]
    assert (pool.host, pool.port) == (PUBLIC, 8443)
    assert pool.conn_kw["server_hostname"] == "models.example"
    assert pool.assert_hostname == "models.example"


def test_a_public_host_answers_as_before():
    resolve, looked_up = _resolver({"models.example": [PUBLIC]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool.host, pool.port, method, url, kwargs["headers"]["Host"]))
        return _response(
            200,
            b'{"data": [{"id": "synthetic-model"}]}',
            {"Content-Type": "application/json"},
        )

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
    ):
        resp = build_ssrf_safe_session(REFUSED).get(
            "https://models.example:8443/v1/models", timeout=5
        )

    assert resp.status_code == 200
    assert resp.json() == {"data": [{"id": "synthetic-model"}]}
    assert calls == [(PUBLIC, 8443, "GET", "/v1/models", "models.example:8443")]
    assert looked_up == ["models.example"]


def test_a_caller_host_header_is_kept():
    resolve, _ = _resolver({"models.example": [PUBLIC]})
    hosts = []

    def urlopen(pool, method, url, **kwargs):
        hosts.append(kwargs["headers"]["Host"])
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models",
            headers={"Host": "alias.example"},
            timeout=5,
        )

    assert hosts == ["alias.example"]


def test_an_http_url_does_not_go_through_a_forwarding_proxy(monkeypatch):
    # A forwarding proxy would look the name up itself, so plain http connects
    # directly to the checked address, and a warning says the proxy was skipped.
    monkeypatch.setenv("HTTP_PROXY", PROXY)
    resolve, _ = _resolver({"models.example": [PUBLIC]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool.host, pool.proxy, url))
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
        patch(LOGGER) as logger,
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert calls == [(PUBLIC, None, "/v1/models")]
    logger.warning.assert_called_once_with(
        "forwarding_proxy_skipped_for_http_url", proxy_host="proxy.example"
    )


@pytest.mark.parametrize(
    ("proxy", "proxy_host"),
    [
        ("proxy.example:3128", "proxy.example"),
        ("proxy.example", "proxy.example"),
        ("socks-gw.example:3128", "socks-gw.example"),
    ],
)
def test_a_proxy_without_a_scheme_is_a_forwarding_proxy(monkeypatch, proxy, proxy_host):
    # requests reads a value without a scheme as an http proxy, so plain http
    # connects directly and the warning names the proxy's host.
    monkeypatch.setenv("HTTP_PROXY", proxy)
    resolve, _ = _resolver({"models.example": [PUBLIC]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool.host, pool.proxy, url))
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
        patch(LOGGER) as logger,
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert calls == [(PUBLIC, None, "/v1/models")]
    logger.warning.assert_called_once_with(
        "forwarding_proxy_skipped_for_http_url", proxy_host=proxy_host
    )


def test_proxy_credentials_never_reach_a_direct_destination(monkeypatch):
    # Redirect handling adds the proxy's credentials to an http hop's headers;
    # that hop connects directly, so they would only reach the destination.
    monkeypatch.setenv("HTTP_PROXY", PROXY_WITH_CREDENTIALS)
    resolve, _ = _resolver({"models.example": [PUBLIC], "next.example": [OTHER_PUBLIC]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append(
            (pool.host, pool.proxy, url, "Proxy-Authorization" in kwargs["headers"])
        )
        if len(calls) == 1:
            return _response(302, headers={"Location": "http://next.example/v1/m"})
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
        patch(LOGGER) as logger,
    ):
        resp = build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert resp.status_code == 204
    assert calls == [
        (PUBLIC, None, "/v1/models", False),
        (OTHER_PUBLIC, None, "/v1/m", False),
    ]
    # Each hop logs the skipped proxy by host only, never its credentials.
    assert logger.warning.call_count == 2
    assert "synthetic-user" not in str(logger.mock_calls)
    assert "synthetic-pass" not in str(logger.mock_calls)


@pytest.mark.parametrize("variable", ["HTTPS_PROXY", "https_proxy", "ALL_PROXY"])
def test_an_https_url_is_tunnelled_through_the_proxy_to_the_checked_address(
    monkeypatch, variable
):
    monkeypatch.setenv(variable, PROXY)
    resolve, looked_up = _resolver({"models.example": [PUBLIC, INTERNAL]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool, url, kwargs["headers"]["Host"]))
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
        patch(LOGGER) as logger,
    ):
        resp = build_ssrf_safe_session(REFUSED).get(
            "https://models.example/v1/models", timeout=5
        )

    assert resp.status_code == 204
    logger.warning.assert_not_called()
    ((pool, url, host),) = calls
    # The proxy is asked for a tunnel to the checked address, and TLS inside it
    # still sends and verifies the host name.
    assert (pool.proxy.host, pool.proxy.port) == ("proxy.example", 3128)
    assert (pool.host, pool.port) == (PUBLIC, 443)
    assert pool.conn_kw["server_hostname"] == "models.example"
    assert pool.assert_hostname == "models.example"
    assert url == "/v1/models"
    assert host == "models.example"
    assert looked_up == ["models.example"]


def test_the_connection_to_a_proxy_asks_for_the_checked_address(monkeypatch):
    listener = socket.create_server(("127.0.0.1", 0))
    asked = []

    def proxy():
        connection, _ = listener.accept()
        with connection:
            asked.append(connection.recv(4096).decode().splitlines()[0])
            connection.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")

    thread = threading.Thread(target=proxy, daemon=True)
    thread.start()
    port = listener.getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(
        url_safety, "_checked_addresses", lambda *_args, **_kwargs: [PUBLIC]
    )

    with listener, pytest.raises(requests.exceptions.ProxyError):
        build_ssrf_safe_session(REFUSED).get("https://models.example/v1", timeout=5)

    thread.join(5)
    # The HTTP version of the line depends on the Python version.
    assert [line.rsplit(" ", 1)[0] for line in asked] == [f"CONNECT {PUBLIC}:443"]


def test_proxy_credentials_go_to_the_tunnel_not_the_destination(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", PROXY_WITH_CREDENTIALS)
    resolve, _ = _resolver({"models.example": [PUBLIC]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool, "Proxy-Authorization" in kwargs["headers"]))
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "https://models.example/v1/models", timeout=5
        )

    ((pool, sent_to_destination),) = calls
    assert pool.host == PUBLIC
    assert "Proxy-Authorization" in pool.proxy_headers
    # requests adds the header to request headers only on a redirect to an
    # http URL (covered above), so this guards later changes, not the strip.
    assert not sent_to_destination


def test_no_proxy_sends_a_matching_host_direct(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", PROXY)
    monkeypatch.setenv("NO_PROXY", "models.example")
    resolve, _ = _resolver({"models.example": [PUBLIC]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool.host, pool.proxy, url))
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "https://models.example/v1/models", timeout=5
        )

    assert calls == [(PUBLIC, None, "/v1/models")]


@pytest.mark.parametrize(
    ("url", "proxies", "kept"),
    [
        ("https://models.example/v1", {"https": PROXY}, True),
        ("https://models.example/v1", {"all": PROXY}, True),
        ("http://models.example/v1", {"http": "socks5://proxy.example:1080"}, True),
        ("http://models.example/v1", {"http": "SOCKS5H://proxy.example:1080"}, True),
        ("http://models.example/v1", {"http": PROXY}, False),
        ("https://models.example/v1", {"http": PROXY}, False),
        ("https://models.example/v1", {}, False),
        ("https://models.example/v1", None, False),
        # Without a scheme requests reads the value as an http proxy, whatever
        # its host name starts with.
        ("http://models.example/v1", {"http": "proxy.example:3128"}, False),
        ("http://models.example/v1", {"http": "proxy.example"}, False),
        ("http://models.example/v1", {"http": "socks-gw.example:3128"}, False),
        ("http://models.example/v1", {"http": "socks-gw.example"}, False),
        ("http://models.example/v1", {"all": "socks-gw.example:3128"}, False),
        ("https://models.example/v1", {"https": "proxy.example:3128"}, True),
        ("https://models.example/v1", {"https": "socks-gw.example:3128"}, True),
        ("http://models.example/v1", {"http": "socks5h://proxy.example:1080"}, True),
        ("http://models.example/v1", {"all": "socks5://proxy.example:1080"}, True),
        ("https://models.example/v1", {"https": "socks5h://proxy.example:1080"}, True),
        # A port out of range does not parse; the value is classified as written.
        ("http://models.example/v1", {"http": "http://proxy.example:99999"}, False),
        ("http://models.example/v1", {"http": "socks5://proxy.example:99999"}, True),
    ],
)
def test_a_proxy_is_kept_only_when_it_reaches_the_checked_address(url, proxies, kept):
    assert _proxy_keeps_checked_address(url, proxies) is kept


def test_each_redirect_hop_uses_its_own_checked_address_and_host():
    resolve, looked_up = _resolver(
        {"models.example": [PUBLIC], "next.example": [OTHER_PUBLIC]}
    )
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool.host, kwargs["headers"]["Host"]))
        if len(calls) == 1:
            return _response(302, headers={"Location": "http://next.example/v1/m"})
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
    ):
        resp = build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert resp.status_code == 204
    assert calls == [(PUBLIC, "models.example"), (OTHER_PUBLIC, "next.example")]
    assert looked_up == ["models.example", "next.example"]


def test_a_redirect_to_an_internal_host_is_refused():
    resolve, _ = _resolver({"models.example": [PUBLIC], "next.example": [INTERNAL]})
    hosts = []

    def urlopen(pool, method, url, **kwargs):
        hosts.append(pool.host)
        return _response(302, headers={"Location": "http://next.example/v1/m"})

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
        pytest.raises(ConnectionError, match=REFUSED),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert hosts == [PUBLIC]


@pytest.mark.parametrize("address", [INTERNAL, "fec0::1"])
def test_a_host_with_a_non_public_address_is_refused_before_connecting(address):
    resolve, _ = _resolver({"models.example": [address]})
    connected = []

    def connect(target, *_args, **_kwargs):
        connected.append(target)
        raise OSError("stop here")

    with (
        patch(GETADDRINFO, resolve),
        patch("urllib3.util.connection.create_connection", connect),
        pytest.raises(ConnectionError, match=REFUSED),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert connected == []


def test_a_site_local_ipv6_literal_is_not_public():
    resolve, _ = _resolver({})
    with patch(GETADDRINFO, resolve):
        with pytest.raises(ValueError, match="refused"):
            ensure_public_http_url("http://[fec0::1]/v1", "refused")
        ensure_public_http_url("http://[fec0::1]/v1", "refused", allow_private=True)
