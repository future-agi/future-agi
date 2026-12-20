"""Pinned-address httpx clients: what they refuse, and that the checked address
is the one connected to."""

import asyncio
import itertools
import socket
import ssl

import anyio
import httpcore
import httpx
import pytest

from tfc.utils import ssrf_guard, ssrf_httpx
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked
from tfc.utils.ssrf_httpx import (
    check_outbound_url,
    pinned_async_client,
    pinned_client,
    refuse_internal_name,
)

PUBLIC_IP = "93.184.216.34"


class FakeDNS:
    """Answers getaddrinfo from a table; a host can be given a new answer later."""

    def __init__(self, table):
        self.table = dict(table)
        self.calls = []

    def __call__(self, host, port, *args, **kwargs):
        if isinstance(host, bytes):
            host = host.decode("ascii")
        self.calls.append(host)
        try:
            addresses = self.table[host]
        except KeyError:
            raise socket.gaierror(socket.EAI_NONAME, "not known") from None
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port or 0),
            )
            for ip in addresses
        ]


@pytest.fixture
def dns(monkeypatch):
    fake = FakeDNS({})
    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", fake)
    return fake


class Connected(Exception):
    """Raised by the stand-in network backend once a connection is attempted."""


@pytest.fixture
def connects(monkeypatch):
    seen = []

    def connect_tcp(self, host, port, **kwargs):
        seen.append((host, port))
        raise Connected(host)

    async def async_connect_tcp(self, host, port, **kwargs):
        seen.append((host, port))
        raise Connected(host)

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", async_connect_tcp)
    return seen


REFUSED_ADDRESSES = [
    "127.0.0.1",
    "127.1.2.3",
    "::1",
    "::ffff:127.0.0.1",
    "10.0.0.5",
    "172.16.4.4",
    "192.168.1.10",
    "169.254.169.254",
    "169.254.10.10",
    "fe80::1",
    "fd00:ec2::254",
    "fc00::7",
    "0.0.0.0",
    "::",
    "224.0.0.1",
    "100.64.0.1",
]


@pytest.mark.parametrize("address", REFUSED_ADDRESSES)
def test_every_non_public_address_class_is_refused(dns, address):
    dns.table["service.example.com"] = [address]
    with pytest.raises(SsrfBlocked):
        check_outbound_url("https://service.example.com/mcp")


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://[::1]:8080/",
        "http://[::ffff:127.0.0.1]/",
        "http://169.254.169.254/",
        "http://[fd00:ec2::254]/",
        "http://10.1.2.3:9000/",
    ],
)
def test_ip_literals_are_checked_the_same_way(dns, url):
    with pytest.raises(SsrfBlocked):
        check_outbound_url(url)


def test_a_host_with_one_bad_record_among_good_ones_is_refused(dns):
    dns.table["mixed.example.com"] = [PUBLIC_IP, "10.0.0.8"]
    with pytest.raises(SsrfBlocked):
        check_outbound_url("https://mixed.example.com/")


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "api.localhost",
        "metadata.google.internal",
        "db.internal",
        "backend.default.svc",
        "backend.default.svc.cluster.local",
        "printer.local",
        "redis",
    ],
)
def test_internal_names_are_refused_before_any_lookup(dns, host):
    with pytest.raises(SsrfBlocked):
        check_outbound_url(f"http://{host}/")
    assert host not in dns.calls


@pytest.mark.parametrize(
    "url",
    [
        "ftp://files.example.com/",
        "file:///etc/hosts",
        "https://user:pass@service.example.com/",
        "https:///nohost",
        "https://service.example.com:99999/",
    ],
)
def test_malformed_or_credentialed_urls_are_refused(dns, url):
    dns.table["service.example.com"] = [PUBLIC_IP]
    with pytest.raises(SsrfBlocked):
        check_outbound_url(url)


def test_a_public_host_is_accepted(dns):
    dns.table["service.example.com"] = [PUBLIC_IP]
    check_outbound_url("https://service.example.com/mcp")


def test_unresolvable_host_is_refused_unless_saving(dns):
    with pytest.raises(SsrfBlocked):
        check_outbound_url("https://nowhere.example.com/")
    check_outbound_url("https://nowhere.example.com/", allow_unresolvable=True)


def test_operator_opt_in_allows_private_but_never_loopback_or_link_local(dns):
    dns.table["mcp.corp.example"] = ["10.20.0.4"]
    check_outbound_url("http://mcp.corp.example/", allow_private=True)
    refuse_internal_name("mcp-server", allow_private=True)
    for address in ("127.0.0.1", "169.254.169.254", "fd00:ec2::254"):
        with pytest.raises(SsrfBlocked):
            check_outbound_url(
                f"http://[{address}]/" if ":" in address else f"http://{address}/",
                allow_private=True,
            )
    with pytest.raises(SsrfBlocked):
        refuse_internal_name("metadata.google.internal", allow_private=True)


def test_the_connection_goes_to_the_checked_address(dns, connects):
    dns.table["service.example.com"] = [PUBLIC_IP]
    with pinned_client() as client, pytest.raises(Connected):
        client.get("https://service.example.com/mcp")
    assert connects == [(PUBLIC_IP, 443)]


def test_a_changed_dns_answer_cannot_redirect_the_connection(dns, connects):
    dns.table["rebind.example.com"] = [PUBLIC_IP]
    check_outbound_url("https://rebind.example.com/")
    # The next answer points inside: the connection is refused, never made.
    dns.table["rebind.example.com"] = ["10.0.0.9"]
    with pinned_client() as client, pytest.raises(SsrfBlocked):
        client.get("https://rebind.example.com/")
    assert connects == []


def test_async_client_checks_each_connection_too(dns, connects):
    dns.table["rebind.example.com"] = ["169.254.169.254"]

    async def call():
        async with pinned_async_client() as client:
            await client.get("http://rebind.example.com/")

    with pytest.raises(SsrfBlocked):
        asyncio.run(call())
    assert connects == []

    dns.table["rebind.example.com"] = [PUBLIC_IP]
    with pytest.raises(Connected):
        asyncio.run(call())
    assert connects == [(PUBLIC_IP, 80)]


async def test_async_client_requires_every_address_to_be_allowed(dns, connects):
    dns.table["service.example.com"] = [PUBLIC_IP, "::ffff:203.0.113.10"]
    async with pinned_async_client() as client:
        with pytest.raises(SsrfBlocked) as exc_info:
            await client.get("https://service.example.com/")
    assert not isinstance(exc_info.value, HostNotResolved)
    assert "service.example.com" in dns.calls
    assert connects == []


async def test_async_client_fallback_passes_remaining_connect_timeout(dns, monkeypatch):
    second_ip = "93.184.216.35"
    dns.table["dual.example.com"] = [PUBLIC_IP, second_ip]
    attempts = []

    async def connect_tcp(self, host, port, timeout=None, **kwargs):
        attempts.append((host, port, timeout))
        if len(attempts) == 1:
            await anyio.sleep(0.1)
            raise httpcore.ConnectError("refused")
        raise Connected(host)

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)

    async with pinned_async_client(timeout=httpx.Timeout(1.0)) as client:
        with pytest.raises(Connected):
            await client.get("https://dual.example.com/")

    assert [(host, port) for host, port, _ in attempts] == [
        (PUBLIC_IP, 443),
        (second_ip, 443),
    ]
    first_timeout = attempts[0][2]
    second_timeout = attempts[1][2]
    assert first_timeout is not None and 0 < first_timeout <= 1.0
    assert second_timeout is not None and 0 < second_timeout < first_timeout - 0.05


class _OneResponseStream(httpcore.NetworkStream):
    def __init__(self, raw: bytes):
        self._raw = raw

    def read(self, max_bytes, timeout=None):
        chunk, self._raw = self._raw[:max_bytes], self._raw[max_bytes:]
        return chunk

    def write(self, buffer, timeout=None):
        return None

    def close(self):
        return None


def test_each_redirect_hop_is_checked(dns, monkeypatch):
    dns.table["public.example.com"] = [PUBLIC_IP]
    dns.table["inside.example.com"] = ["192.168.0.20"]
    redirect = (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: http://inside.example.com/secret\r\n"
        b"Content-Length: 0\r\n\r\n"
    )
    connected = []

    def connect_tcp(self, host, port, **kwargs):
        connected.append(host)
        return _OneResponseStream(redirect)

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)

    # Not followed unless asked: the redirect comes back as it is.
    with pinned_client() as client:
        response = client.get("http://public.example.com/")
    assert response.status_code == 302
    assert connected == [PUBLIC_IP]

    connected.clear()
    with pinned_client(follow_redirects=True) as client, pytest.raises(SsrfBlocked):
        client.get("http://public.example.com/")
    assert connected == [PUBLIC_IP]


# A public IPv6 answer sorts before PUBLIC_IP, so it is dialled first.
PUBLIC_IPV6 = "2606:2800:220:1:248:1893:25c8:1946"


class _AsyncStream(httpcore.AsyncNetworkStream):
    def __init__(self, stream):
        self._stream = stream

    async def read(self, max_bytes, timeout=None):
        return self._stream.read(max_bytes)

    async def write(self, buffer, timeout=None):
        self._stream.write(buffer)

    async def aclose(self):
        self._stream.close()


@pytest.mark.parametrize("use_async", [False, True])
def test_an_unreachable_first_address_falls_back_to_the_next(
    dns, monkeypatch, use_async
):
    # IPv4-only worker: the IPv6 answer has no route, the IPv4 one works.
    dns.table["mcp.example"] = [PUBLIC_IPV6, PUBLIC_IP]
    dialled, written = [], []

    class Stream(_OneResponseStream):
        def write(self, buffer, timeout=None):
            written.append(bytes(buffer))

    def connect_tcp(self, host, port, **kwargs):
        dialled.append(host)
        if ":" in host:
            raise httpcore.ConnectError("[Errno 101] Network is unreachable")
        return Stream(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

    async def async_connect_tcp(self, host, port, **kwargs):
        return _AsyncStream(connect_tcp(self, host, port, **kwargs))

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", async_connect_tcp)

    async def async_call():
        async with pinned_async_client() as client:
            return await client.get("http://mcp.example/mcp")

    if use_async:
        response = asyncio.run(async_call())
    else:
        with pinned_client() as client:
            response = client.get("http://mcp.example/mcp")

    assert response.status_code == 200
    assert response.text == "ok"
    assert dns.calls == ["mcp.example"]
    assert dialled == [PUBLIC_IPV6, PUBLIC_IP]
    assert b"".join(written).count(b"GET /mcp HTTP/1.1") == 1


def test_a_connect_timeout_is_not_retried_on_another_address(dns, monkeypatch):
    dns.table["mcp.example"] = [PUBLIC_IPV6, PUBLIC_IP]
    dialled = []

    def connect_tcp(self, host, port, **kwargs):
        dialled.append(host)
        raise httpcore.ConnectTimeout("timed out")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    with pinned_client() as client, pytest.raises(httpx.ConnectTimeout):
        client.get("http://mcp.example/mcp")
    assert dialled == [PUBLIC_IPV6]


@pytest.fixture
def refused(monkeypatch):
    dialled = []

    def connect_tcp(self, host, port, **kwargs):
        dialled.append(host)
        raise httpcore.ConnectError("[Errno 111] Connection refused")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    return dialled


def test_at_most_four_checked_addresses_are_dialled(dns, refused):
    addresses = [f"93.184.216.{n}" for n in range(30, 36)]
    dns.table["mcp.example"] = addresses
    with pinned_client() as client, pytest.raises(httpx.ConnectError):
        client.get("http://mcp.example/mcp")
    assert refused == sorted(addresses)[:4]


def test_no_later_address_is_dialled_once_the_connect_budget_is_spent(
    dns, refused, monkeypatch
):
    dns.table["mcp.example"] = [PUBLIC_IPV6, PUBLIC_IP]
    # Each clock reading is 6 s on: the 5 s budget is gone after the first dial.
    clock = itertools.count(100.0, 6.0)
    monkeypatch.setattr(ssrf_httpx.time, "monotonic", lambda: next(clock))
    with pytest.raises(httpcore.ConnectError):
        ssrf_httpx._PinnedBackend(False).connect_tcp("mcp.example", 80, timeout=5.0)
    assert refused == [PUBLIC_IPV6]


@pytest.mark.parametrize(
    "error",
    [ssl.SSLError("handshake failed"), httpcore.ReadError("connection reset")],
)
def test_only_a_connect_error_moves_on_to_the_next_address(dns, monkeypatch, error):
    dns.table["mcp.example"] = [PUBLIC_IPV6, PUBLIC_IP]
    dialled = []

    def connect_tcp(self, host, port, **kwargs):
        dialled.append(host)
        raise error

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    with pytest.raises(type(error)):
        ssrf_httpx._PinnedBackend(False).connect_tcp("mcp.example", 80, timeout=5.0)
    assert dialled == [PUBLIC_IPV6]


def test_a_tls_failure_or_an_error_status_is_not_retried_elsewhere(dns, monkeypatch):
    dns.table["mcp.example"] = [PUBLIC_IPV6, PUBLIC_IP]
    dialled = []

    class Stream(_OneResponseStream):
        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            raise ssl.SSLCertVerificationError("certificate verify failed")

    def connect_tcp(self, host, port, **kwargs):
        dialled.append(host)
        return Stream(b"HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\n\r\n")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    with pinned_client() as client:
        with pytest.raises(ssl.SSLError):
            client.get("https://mcp.example/mcp")
        assert dialled == [PUBLIC_IPV6]
        assert client.get("http://mcp.example/mcp").status_code == 503
    assert dialled == [PUBLIC_IPV6, PUBLIC_IPV6]


@pytest.mark.parametrize(
    ("records", "allow_private"),
    [(["1.1.1.1", "10.0.0.5"], False), (["10.0.0.5", "127.0.0.1"], True)],
)
def test_one_refused_record_means_no_address_is_dialled(
    dns, connects, records, allow_private
):
    dns.table["mixed.example.com"] = records
    with pinned_client(allow_private=allow_private) as client:
        with pytest.raises(SsrfBlocked, match="private/internal address"):
            client.get("http://mixed.example.com/")
    assert connects == []


def test_unix_sockets_are_refused():
    from tfc.utils.ssrf_httpx import _PinnedBackend

    with pytest.raises(SsrfBlocked):
        _PinnedBackend(False).connect_unix_socket("/var/run/docker.sock")


def test_environment_proxies_are_ignored(monkeypatch, dns, connects):
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    dns.table["service.example.com"] = [PUBLIC_IP]
    with pinned_client() as client, pytest.raises(Connected):
        client.get("https://service.example.com/")
    assert connects == [(PUBLIC_IP, 443)]


@pytest.mark.parametrize(
    "url",
    ["http://[fe80::1%25eth0]/", "http://[fe80::abcd%251]:8080/mcp"],
)
def test_ipv6_scoped_link_local_literals_are_refused(dns, url):
    with pytest.raises(SsrfBlocked):
        check_outbound_url(url)
    with pytest.raises(SsrfBlocked):
        check_outbound_url(url, allow_private=True)


# These use the real resolver: the C library reads numeric host forms itself,
# without any lookup, and they all mean 127.0.0.1.
@pytest.mark.parametrize(
    "host",
    ["2130706433", "0177.0.0.1", "0x7f.0.0.1", "0x7f000001", "127.1", "017700000001"],
)
@pytest.mark.parametrize("allow_private", [False, True])
def test_decimal_octal_and_hex_ipv4_forms_are_refused(host, allow_private):
    with pytest.raises(SsrfBlocked):
        check_outbound_url(f"http://{host}/", allow_private=allow_private)


@pytest.mark.parametrize("host", ["0177.0.0.1", "2130706433", "0x7f000001"])
def test_numeric_forms_are_refused_at_connect_too(connects, host):
    # httpx itself rejects some dotted forms as invalid URLs; either way no
    # connection is made.
    with pinned_client(allow_private=True) as client:
        with pytest.raises((SsrfBlocked, httpx.InvalidURL)):
            client.get(f"http://{host}/")
    assert connects == []


def test_private_ca_bundle_from_the_environment_is_honoured(monkeypatch, tmp_path):
    import certifi

    from tfc.utils.ssrf_httpx import tls_verify

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    assert tls_verify() is True

    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    context = tls_verify()
    assert context is not True
    assert context.verify_mode is ssl.CERT_REQUIRED
