"""SSRF guard and test ping for per-project OTLP forwarding.

The blocked ranges match the collector (fi-collector/pkg/forwarding): private,
loopback, link-local (incl. cloud metadata), unspecified, multicast and CGNAT.
"""

import http.client
import ipaddress
import json
import secrets
import socket
import ssl
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from integrations.services.credentials import CredentialManager

# Overall wall-clock budget for one test ping (connect, TLS, send, every recv).
TEST_TIMEOUT_SECONDS = 10
TEST_PING_LIMIT = 5
TEST_PING_WINDOW_SECONDS = 60

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_UNIQUE_LOCAL = ipaddress.ip_network("fc00::/7")
_BLOCKED_V4 = (
    ipaddress.ip_network("198.18.0.0/15"),  # benchmarking
    ipaddress.ip_network("192.0.0.0/24"),  # IETF protocol assignments
)
_BLOCKED_V6 = (
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64
    ipaddress.ip_network("2002::/16"),  # 6to4
)


class EndpointRejected(ValueError):
    """The destination is not an acceptable public https OTLP endpoint."""


def is_blocked_ip(ip) -> bool:
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%", 1)[0])
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or (ip.version == 4 and ip in _CGNAT)
        or (ip.version == 6 and ip in _UNIQUE_LOCAL)
        or (ip.version == 4 and any(ip in n for n in _BLOCKED_V4))
        or (ip.version == 6 and any(ip in n for n in _BLOCKED_V6))
    )


def _getaddrinfo(host, port, timeout):
    """``socket.getaddrinfo`` bounded by ``timeout`` seconds (None: unbounded).

    The resolver call cannot be cancelled, so it runs on a daemon thread that
    is abandoned on timeout; it ends when the OS resolver gives up.
    """
    if timeout is None:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except BaseException as exc:  # noqa: BLE001 - marshaled and re-raised on the caller thread
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(max(timeout, 0))
    if worker.is_alive():
        raise TimeoutError("endpoint_url host resolution exceeded the deadline")
    if "error" in box:
        raise box["error"]
    return box["infos"]


def resolve_public_addresses(
    url: str, timeout: float | None = None
) -> tuple[str, int, list[str]]:
    """Validate ``url`` and return (host, port, ips); every A/AAAA must be public.

    ``timeout`` bounds DNS resolution so it counts against a caller's deadline.
    """
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as exc:
        raise EndpointRejected("endpoint_url is not a valid URL") from exc
    if parts.scheme != "https":
        raise EndpointRejected("endpoint_url must use https")
    if not host:
        raise EndpointRejected("endpoint_url must include a host")
    if parts.username or parts.password:
        raise EndpointRejected("endpoint_url must not contain credentials")
    port = port or 443
    try:
        infos = _getaddrinfo(host, port, timeout)
    except TimeoutError as exc:
        raise EndpointRejected(
            "endpoint_url host could not be resolved in time"
        ) from exc
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise EndpointRejected("endpoint_url host could not be resolved") from exc
    ips = []
    for info in infos:
        ip = info[4][0]
        try:
            blocked = is_blocked_ip(ip)
        except ValueError:
            blocked = True
        if blocked:
            raise EndpointRejected("endpoint_url resolves to a disallowed address")
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise EndpointRejected("endpoint_url host could not be resolved")
    return host, port, ips


def validate_endpoint_url(url: str) -> None:
    # DNS on the save path runs under the same deadline as the test ping.
    resolve_public_addresses(url, timeout=TEST_TIMEOUT_SECONDS)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to a pre-validated IP while keeping SNI/cert checks on the hostname."""

    def __init__(self, host, port, ip, timeout):
        ssl_context = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=ssl_context)
        self._ssl_context = ssl_context
        self._ip = ip
        self._raw = None

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self._raw = sock
        # wrap_socket detaches ``sock``; handshake after assigning self.sock so
        # abort() (the overall deadline) can interrupt a stalled handshake.
        self.sock = self._ssl_context.wrap_socket(
            sock, server_hostname=self.host, do_handshake_on_connect=False
        )
        self.sock.do_handshake()

    def abort(self):
        """Kill the socket from another thread; unblocks any pending I/O."""
        for s in (self.sock, self._raw):
            if s is not None:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def _http_post(*, url, ip, headers, body, timeout=TEST_TIMEOUT_SECONDS) -> int:
    """POST ``body`` to ``url`` over a connection pinned to ``ip``; no redirects."""
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    conn = _PinnedHTTPSConnection(parts.hostname, parts.port or 443, ip, timeout)
    expired = threading.Event()

    def on_deadline():
        expired.set()
        conn.abort()

    # ``timeout`` is a total budget: per-recv timeouts alone let a server that
    # trickles bytes hold the request open indefinitely.
    watchdog = threading.Timer(timeout, on_deadline)
    watchdog.daemon = True
    watchdog.start()
    try:
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
        response.read(1024)
        return response.status
    except Exception:
        if expired.is_set():
            raise TimeoutError("test ping exceeded its overall deadline") from None
        raise
    finally:
        watchdog.cancel()
        conn.close()


def synthetic_span_payload() -> dict:
    now = time.time_ns()
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {
                            "key": "service.name",
                            "value": {"stringValue": "futureagi-test"},
                        }
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "futureagi.forwarding.test"},
                        "spans": [
                            {
                                "traceId": secrets.token_hex(16),
                                "spanId": secrets.token_hex(8),
                                "name": "futureagi-forwarding-test",
                                "kind": 1,
                                "startTimeUnixNano": str(now - 1_000_000),
                                "endTimeUnixNano": str(now),
                            }
                        ],
                    }
                ],
            }
        ]
    }


def decrypt_headers(blob) -> dict:
    if not blob:
        return {}
    return CredentialManager.decrypt(bytes(blob))


def send_test_span(config) -> dict:
    """Send one synthetic span to the saved destination. Never leaks secrets."""
    deadline = time.monotonic() + TEST_TIMEOUT_SECONDS
    try:
        _, _, ips = resolve_public_addresses(
            config.endpoint_url, timeout=TEST_TIMEOUT_SECONDS
        )
    except EndpointRejected as exc:
        return {"ok": False, "error": str(exc)}
    try:
        headers = {
            str(k): str(v) for k, v in decrypt_headers(config.headers_encrypted).items()
        }
    except ValueError:
        return {"ok": False, "error": "Saved headers can't be read. Save them again."}
    headers["Content-Type"] = "application/json"
    body = json.dumps(synthetic_span_payload()).encode()
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("test ping exceeded its overall deadline")
        status = _http_post(
            url=config.endpoint_url,
            ip=ips[0],
            headers=headers,
            body=body,
            timeout=remaining,
        )
    except Exception as exc:  # noqa: BLE001 - outbound OTLP test boundary; report error type only to avoid echoing request data
        return {"ok": False, "error": f"Request failed ({type(exc).__name__})"}
    if 200 <= status < 300:
        return {"ok": True, "status_code": status}
    return {
        "ok": False,
        "status_code": status,
        "error": f"Destination returned HTTP {status}",
    }
