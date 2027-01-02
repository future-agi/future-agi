"""safe_fetch dials the next checked address when a TCP connection to the first
one cannot be made; no network, the resolver and connection pool are stubbed."""

import io
import socket

import pytest
import urllib3

from tfc.utils import ssrf_guard
from tfc.utils.ssrf_guard import safe_fetch

PUBLIC_IP = "93.184.216.34"
# A public IPv6 answer sorts before PUBLIC_IP, so it is dialled first.
PUBLIC_IPV6 = "2606:2800:220:1:248:1893:25c8:1946"


@pytest.fixture
def lookups(monkeypatch):
    """Resolve public.example to the IPv6 address, then the IPv4 one."""
    seen = []

    def getaddrinfo(host, port, *args, **kwargs):
        seen.append(host)
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port or 0),
            )
            for ip in (PUBLIC_IPV6, PUBLIC_IP)
        ]

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", getaddrinfo)
    return seen


def _fetch(url):
    # The same call the chat link fetcher makes: an overall deadline is set.
    return safe_fetch(
        url,
        method="GET",
        timeout=15,
        total_timeout=15,
        max_bytes=1024,
        headers={"User-Agent": "test"},
    )


def test_safe_fetch_falls_back_to_the_next_checked_address(lookups, monkeypatch):
    # IPv4-only worker: the IPv6 answer has no route, the IPv4 one works.
    dialled, delivered = [], []

    def request(pool, method, path, **kwargs):
        dialled.append(pool.host.strip("[]"))
        if ":" in pool.host:
            raise urllib3.exceptions.NewConnectionError(None, "Network is unreachable")
        delivered.append((method, path, kwargs["headers"]["Host"]))
        return urllib3.HTTPResponse(
            status=200,
            headers={"Content-Type": "text/plain"},
            body=io.BytesIO(b"ok"),
            preload_content=False,
        )

    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)

    response = _fetch("https://public.example/page")

    assert response.status_code == 200
    assert response.content == b"ok"
    assert response.final_url == "https://public.example/page"
    assert lookups == ["public.example"]
    assert dialled == [PUBLIC_IPV6, PUBLIC_IP]
    assert delivered == [("GET", "/page", "public.example")]


def test_safe_fetch_does_not_retry_a_connect_timeout_on_another_address(
    lookups, monkeypatch
):
    dialled = []

    def request(pool, method, path, **kwargs):
        dialled.append(pool.host.strip("[]"))
        raise urllib3.exceptions.ConnectTimeoutError(None, "timed out")

    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)

    with pytest.raises(ValueError, match="Cannot access URL"):
        _fetch("https://public.example/page")

    assert lookups == ["public.example"]
    assert dialled == [PUBLIC_IPV6]


def _refuse_every_dial(monkeypatch):
    dialled = []

    def request(pool, method, path, **kwargs):
        dialled.append(pool.host.strip("[]"))
        raise urllib3.exceptions.NewConnectionError(None, "Connection refused")

    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)
    return dialled


def test_safe_fetch_dials_at_most_four_checked_addresses(monkeypatch):
    addresses = [f"93.184.216.{n}" for n in range(30, 36)]
    monkeypatch.setattr(
        ssrf_guard.socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, 1, 6, "", (ip, 0)) for ip in addresses],
    )
    dialled = _refuse_every_dial(monkeypatch)
    with pytest.raises(ValueError, match="Cannot access URL"):
        _fetch("https://public.example/page")
    assert dialled == sorted(addresses)[:4]


def test_the_order_of_the_resolver_is_kept_only_when_asked_for(monkeypatch):
    # Four IPv4 and eight IPv6 addresses. Sorted, the IPv6 ones come first, and
    # no address that an IPv4-only server can reach is among the first four.
    v4 = [f"93.184.216.{n}" for n in (34, 31, 33, 32)]
    v6 = [f"2606:2800:220:1::{n}" for n in range(1, 9)]
    monkeypatch.setattr(
        ssrf_guard.socket,
        "getaddrinfo",
        lambda *a, **k: [(0, 1, 6, "", (ip, 0)) for ip in [*v4, *v4[:1], *v6]],
    )
    dialled = _refuse_every_dial(monkeypatch)
    url = "https://public.example/page"

    with pytest.raises(ValueError, match="Cannot access URL"):
        safe_fetch(url, method="GET", total_timeout=15, resolver_order=True)
    assert dialled == v4

    dialled.clear()
    with pytest.raises(ValueError, match="Cannot access URL"):
        safe_fetch(url, method="GET", total_timeout=15)
    assert dialled == sorted(v6)[:4]


def test_a_single_address_is_still_the_first_when_sorted(monkeypatch):
    # Webhooks and custom model addresses connect to this one alone.
    answer = ["93.184.216.35", "93.184.216.34"]
    monkeypatch.setattr(
        ssrf_guard.socket,
        "getaddrinfo",
        lambda *a, **k: [(0, 1, 6, "", (ip, 0)) for ip in answer],
    )

    assert ssrf_guard._resolve_pinned_ip("public.example") == "93.184.216.34"


def test_safe_fetch_without_a_deadline_does_not_fall_back(lookups, monkeypatch):
    dialled = _refuse_every_dial(monkeypatch)
    with pytest.raises(ValueError, match="Cannot access URL"):
        safe_fetch("https://public.example/page", method="GET", timeout=15)
    assert dialled == [PUBLIC_IPV6]


@pytest.mark.parametrize(
    "outcome",
    [
        urllib3.exceptions.SSLError("certificate verify failed"),
        urllib3.exceptions.ProtocolError("Connection aborted."),
        503,
    ],
)
def test_safe_fetch_does_not_fall_back_after_a_tls_protocol_or_status_error(
    lookups, monkeypatch, outcome
):
    dialled = []

    def request(pool, method, path, **kwargs):
        dialled.append(pool.host.strip("[]"))
        if isinstance(outcome, Exception):
            raise outcome
        return urllib3.HTTPResponse(
            status=outcome, body=io.BytesIO(b""), preload_content=False
        )

    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)
    if isinstance(outcome, Exception):
        with pytest.raises(ValueError, match="Cannot access URL"):
            _fetch("https://public.example/page")
    else:
        assert _fetch("https://public.example/page").status_code == 503
    assert dialled == [PUBLIC_IPV6]


def test_safe_fetch_dials_no_later_address_once_the_deadline_has_passed(
    lookups, monkeypatch
):
    now = [100.0]
    monkeypatch.setattr(ssrf_guard, "_monotonic", lambda: now[0])
    dialled = []

    def request(pool, method, path, **kwargs):
        dialled.append(pool.host.strip("[]"))
        now[0] += 20  # the first attempt spends all of the 15 s budget
        raise urllib3.exceptions.NewConnectionError(None, "Connection refused")

    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)
    with pytest.raises(TimeoutError):
        _fetch("https://public.example/page")
    assert dialled == [PUBLIC_IPV6]


def test_safe_fetch_drops_error_body_by_default_and_reads_bounded_body_on_opt_in(
    lookups, monkeypatch
):
    error_payload = (
        b'{"error":{"code":"key_scope_denied","message":"' + b"x" * 200 + b'"}}'
    )

    def request(pool, method, path, **kwargs):
        return urllib3.HTTPResponse(
            status=403,
            headers={"Content-Type": "application/json"},
            body=io.BytesIO(error_payload),
            preload_content=False,
        )

    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)

    default_resp = safe_fetch(
        "https://public.example/v1beta/models",
        method="GET",
        timeout=5,
        follow_redirects=False,
    )
    assert default_resp.status_code == 403
    assert default_resp.content == b""

    capped_resp = safe_fetch(
        "https://public.example/v1beta/models",
        method="GET",
        timeout=5,
        follow_redirects=False,
        read_error_body_max_bytes=64,
    )
    assert capped_resp.status_code == 403
    assert len(capped_resp.content) == 64
    assert capped_resp.content == error_payload[:64]

    full_resp = safe_fetch(
        "https://public.example/v1beta/models",
        method="GET",
        timeout=5,
        follow_redirects=False,
        read_error_body_max_bytes=4096,
    )
    assert full_resp.status_code == 403
    assert full_resp.content == error_payload


def test_safe_fetch_rejects_negative_read_error_body_max_bytes():
    with pytest.raises(ValueError, match="read_error_body_max_bytes"):
        safe_fetch(
            "https://public.example/v1beta/models",
            method="GET",
            follow_redirects=False,
            read_error_body_max_bytes=-1,
        )


def test_safe_fetch_error_body_stream_error_preserves_http_status(lookups, monkeypatch):
    class _BrokenErrorResponse(urllib3.HTTPResponse):
        def stream(self, amt=65536, decode_content=None):
            raise urllib3.exceptions.DecodeError("corrupt gzip")

    def request(pool, method, path, **kwargs):
        return _BrokenErrorResponse(
            status=403,
            headers={"Content-Type": "application/json"},
            body=io.BytesIO(b""),
            preload_content=False,
        )

    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)
    resp = safe_fetch(
        "https://public.example/v1beta/models",
        method="GET",
        timeout=5,
        follow_redirects=False,
        read_error_body_max_bytes=4096,
    )
    assert resp.status_code == 403
    assert resp.content == b""
