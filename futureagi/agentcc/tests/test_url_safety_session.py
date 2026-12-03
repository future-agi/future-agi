"""The HTTP session used by model discovery and webhooks connects only to the
address it checked, and checks each redirect hop again."""

import io
import ipaddress
import socket
from unittest.mock import patch

import pytest
import requests
import urllib3

from agentcc.services.url_safety import (
    ALLOW_PRIVATE_PROVIDER_URLS_ENV,
    build_ssrf_safe_session,
    ensure_public_http_url,
)
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet

GETADDRINFO = "agentcc.services.url_safety.socket.getaddrinfo"
PUBLIC = "104.18.6.192"
OTHER_PUBLIC = "104.18.7.192"
INTERNAL = "10.0.0.12"
REFUSED = "Connection to private address blocked"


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


def test_environment_proxies_are_not_used(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    resolve, _ = _resolver({"models.example": [PUBLIC]})
    calls = []

    def urlopen(pool, method, url, **kwargs):
        calls.append((pool.host, url))
        return _response(204)

    with (
        patch(GETADDRINFO, resolve),
        patch.object(urllib3.HTTPConnectionPool, "urlopen", urlopen),
    ):
        build_ssrf_safe_session(REFUSED).get(
            "http://models.example/v1/models", timeout=5
        )

    assert calls == [(PUBLIC, "/v1/models")]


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
