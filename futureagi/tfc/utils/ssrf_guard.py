"""SSRF-safe URL fetch primitive.

The IP that gets validated is the exact IP that gets connected to (no
DNS-rebinding TOCTOU gap), and every redirect hop is re-validated.
"""

import enum
import functools
import importlib
import io
import ipaddress
import math
import os
import re
import socket
import ssl
import threading
import time
import urllib.request
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit

import certifi
import httpcore
import httpx
import urllib3

from tfc.utils.path_redaction import redact_url_for_label, redact_urls_in_text
from tfc.utils.redaction import http_client_span_url_scope

_MAX_REDIRECTS = 5
# Redirects are only followed for these, without a body. Other methods must
# pass follow_redirects=False and get any 3xx back as the response.
_REDIRECTABLE_METHODS = frozenset({"HEAD", "GET"})
_METHODS = _REDIRECTABLE_METHODS | {"POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_DEFAULT_TIMEOUT_SECONDS = 5
_DEFAULT_MAX_BODY_BYTES = 25 * 1024 * 1024
_SPAN_PATH_MAX_LEN = 40
_HTTP_CONNECTION_POOL_CLS = urllib3.HTTPConnectionPool
# Checked addresses dialled at most per connection, in their checked order.
MAX_CONNECT_CANDIDATES = 4
_monotonic = time.monotonic


class SsrfBlocked(ValueError):
    """Permanent SSRF rejection — never retriable.

    Subclasses ValueError so existing `except ValueError` sites keep working,
    but retry loops can catch it specifically and fail fast instead of
    burning the exponential-backoff budget on a URL that will never succeed.
    """


class HostNotResolved(SsrfBlocked):
    """The URL host has no address. A subclass, so every existing handler of the
    base error keeps working; callers that show a message can tell it apart."""


class BodyTooLarge(ValueError):
    """The response body is over the caller's byte limit. A ValueError, so every
    existing handler keeps working; callers can tell it from a failed
    connection."""


class IPClass(enum.Enum):
    """What an address is to a request made on someone else's say-so."""

    PUBLIC = "public"
    # Private, LAN and reserved ranges: refused unless a caller lets the
    # operator opt in (a local model server, say).
    PRIVATE = "private"
    # Loopback, link-local (cloud metadata answers on 169.254.169.254),
    # multicast, broadcast, "this network", and the metadata services outside
    # link-local: never reachable.
    NEVER = "never"


# Never reachable, beyond what ipaddress flags: "this network", broadcast,
# and the metadata services outside link-local (Alibaba's inside CGNAT, OCI's
# legacy one in 192.0.0.0/24, AWS's IPv6 instance services in fd00:ec2::/32
# and the other cloud metadata addresses inside fc00::/7, Azure's WireServer
# in public space).
_NEVER_ALLOWED_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "255.255.255.255/32",
        "100.100.100.200/32",
        "192.0.0.192/32",
        "fd00:ec2::/32",
        "fd00:c1::a9fe:a9fe/128",
        "fd20:ce::254/128",
        "168.63.129.16/32",
    )
)
# IPv6 forms that reach an IPv4 address through a translator: NAT64's
# well-known prefix carries it in the last 32 bits (RFC 6052); the local-use
# NAT64 prefix (RFC 8215) can embed it anywhere, so it is never reachable.
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")
# ::/8 holds the unspecified and loopback addresses and the IPv4-compatible
# (RFC 4291) and IPv4-translated (RFC 2765) forms, as well as the IPv4-mapped
# and well-known NAT64 ranges, which are classified by the address they carry.
_IPV6_ZERO_BLOCK = ipaddress.ip_network("::/8")
# 100.64.0.0/10 is RFC 6598 carrier-grade NAT (used by some cloud providers,
# Tailscale). Not covered by ipaddress.is_private/is_reserved.
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
# fec0::/10 is IPv6 site-local (deprecated by RFC 3879, still routed inside some
# networks). Not covered by ipaddress.is_private/is_reserved either.
_IPV6_SITE_LOCAL_NETWORK = ipaddress.ip_network("fec0::/10")
# IPv6 special ranges kept non-public across Python versions (RFC 9637
# 3fff::/20 is absent from Python 3.11's ipaddress tables).
_IPV6_SPECIAL_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "fe00::/9",
        "2001:db8::/32",
        "3fff::/20",
    )
)
# Metadata endpoints by name, for callers that refuse them before any lookup.
METADATA_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        "metadata.azure.internal",
        "metadata.tencentyun.com",
    }
)


class SsrfResponse:
    """Small requests.Response-like object returned by safe_fetch.

    `content` is fully buffered in memory (bounded by max_bytes). `iter_content`
    yields chunks of that already-loaded buffer — it does NOT stream; keeping
    the method for drop-in compatibility with callers migrated off requests.
    """

    __slots__ = ("status_code", "headers", "content", "final_url")

    def __init__(self, status_code, headers, content, final_url):
        self.status_code = status_code
        # HTTPHeaderDict is case-insensitive (matches requests.Response's
        # CaseInsensitiveDict contract): callers can look up 'Content-Type'
        # regardless of the casing the server sent (or a test constructed).
        self.headers = (
            urllib3.HTTPHeaderDict(headers)
            if headers is not None
            else urllib3.HTTPHeaderDict()
        )
        self.content = content
        self.final_url = final_url

    def iter_content(self, chunk_size=8192):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise urllib3.exceptions.HTTPError(f"HTTP {self.status_code}")

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def is_valid_url(url_string: str) -> bool:
    """Cheap syntactic URL check (no network). Does not imply safety."""
    try:
        parsed = urlparse(url_string)
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def classify_ip(ip: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> IPClass:
    """Classify an address. IPv6 forms that embed an IPv4 address (mapped,
    6to4, NAT64) count as that IPv4 address; Teredo, local-use NAT64 and the
    rest of ::/8 (IPv4-compatible and IPv4-translated forms) are never
    reachable."""
    ip = ipaddress.ip_address(ip)
    if ip.version == 6:
        if ip.teredo:
            return IPClass.NEVER  # a tunnel to an obfuscated IPv4 address
        if ip in _NAT64_LOCAL_USE:
            # The IPv4 address may sit anywhere in it (RFC 8215), so the
            # address it reaches cannot be told.
            return IPClass.NEVER
        if (
            ip in _IPV6_ZERO_BLOCK
            and ip.ipv4_mapped is None
            and ip not in _NAT64_WELL_KNOWN
        ):
            # ::, ::1, IPv4-compatible ::a.b.c.d and IPv4-translated
            # ::ffff:0:a.b.c.d: never unpacked, so they can only be refused.
            return IPClass.NEVER
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour:
            ip = ip.sixtofour
        elif ip in _NAT64_WELL_KNOWN:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if (
        ip.is_loopback
        or ip.is_link_local  # covers 169.254.169.254 metadata endpoint
        or ip.is_multicast
        or ip.is_unspecified
        or any(ip in net for net in _NEVER_ALLOWED_NETWORKS)
    ):
        return IPClass.NEVER
    if (
        ip.is_private
        or ip.is_reserved
        or ip in _CGNAT_NETWORK
        or ip in _IPV6_SITE_LOCAL_NETWORK
        or any(ip in net for net in _IPV6_SPECIAL_PRIVATE_NETWORKS)
    ):
        return IPClass.PRIVATE
    return IPClass.PUBLIC


def _reject_unsafe_ip(ip_str: str, host: str, allow_private: bool = False) -> None:
    ip_class = classify_ip(ip_str)
    if ip_class is IPClass.PUBLIC or (allow_private and ip_class is IPClass.PRIVATE):
        return
    raise SsrfBlocked(f"URL host '{host}' resolves to a private/internal address.")


def _validated_ips(
    host: str,
    ips: Iterable[str],
    allow_private: bool,
    refused: Callable[[str], bool] | None = None,
) -> list[str]:
    """Return the entire answer only if every address is allowed.
    ``refused`` names addresses that no record may be, whatever their class."""
    resolved_ips = sorted(set(ips))
    if not resolved_ips:
        raise HostNotResolved(f"Cannot resolve URL host '{host}'.")
    for ip_str in resolved_ips:
        _reject_unsafe_ip(ip_str, host, allow_private)
        if refused is not None and refused(ip_str):
            raise SsrfBlocked(f"URL host '{host}' resolves to a refused address.")
    return resolved_ips


class CheckedAddress(str):
    """An address to dial first; ``addresses`` holds every checked answer, so a
    caller whose TCP connection fails can dial the next without a new lookup.
    ``resolver_order`` holds the same addresses in the order of the answer."""

    addresses: tuple[str, ...] = ()
    resolver_order: tuple[str, ...] = ()


def checked_addresses(address: str, resolver_order: bool = False) -> tuple[str, ...]:
    """Every checked address to try for ``address``, in dialling order."""
    if not isinstance(address, CheckedAddress):
        return (address,)
    if resolver_order and address.resolver_order:
        return address.resolver_order
    return address.addresses or (address,)


def _resolve_pinned_ip(
    host: str,
    allow_private: bool = False,
    refused: Callable[[str], bool] | None = None,
) -> str:
    """Resolve `host` and validate every A/AAAA record. Returns one pinned IP.
    ``allow_private`` also lets private/LAN addresses through, never the others.
    ``refused`` names addresses that no record may be, whatever their class."""
    try:
        infos = socket.getaddrinfo(host, None)
    except UnicodeError:
        raise SsrfBlocked("Cannot encode the URL host for lookup.") from None
    except socket.gaierror as e:
        raise HostNotResolved(f"Cannot resolve URL host '{host}': {e}") from None
    answer = [str(info[4][0]) for info in infos]
    resolved_ips = _validated_ips(host, answer, allow_private, refused)
    pinned = CheckedAddress(resolved_ips[0])
    pinned.addresses = tuple(resolved_ips)
    pinned.resolver_order = tuple(dict.fromkeys(answer))
    return pinned


def assert_url_host_public(url: str, *, deadline: float | None = None) -> None:
    """Raise SsrfBlocked unless `url`'s host resolves entirely to public IPs.

    A pre-flight check only; it connects to nothing. The request itself goes
    through safe_fetch or a tfc.utils.ssrf_httpx client, which check the
    address again as they connect and connect to that same address, with no
    proxy from the environment. A vendor client that opens its own connections
    is the exception (see model_hub.utils.api_column_request
    .check_client_address). `deadline` (a time.monotonic() value) bounds the
    lookup as safe_fetch's does; past it, TimeoutError is raised. None keeps
    the unbounded lookup.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise SsrfBlocked("Invalid URL.") from None
    if parsed.scheme not in ("http", "https"):
        raise SsrfBlocked(f"Unsupported URL scheme: '{parsed.scheme}'.")
    if not host:
        raise SsrfBlocked("Invalid URL: missing host.")
    if host.rstrip(".").lower() in METADATA_HOSTNAMES:
        raise SsrfBlocked("URL host resolves to a private/internal address.")
    # Both resolve and reject every A/AAAA record.
    if deadline is None:
        _resolve_pinned_ip(host)
    else:
        _resolve_before_deadline(host, deadline)


# getaddrinfo has no timeout API. Bound the caller's wait and the number of
# outstanding resolver threads; an expired lookup can finish but never connect.
_RESOLVERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="url-resolver")
_RESOLVER_SLOTS = threading.BoundedSemaphore(4)


def _remaining(deadline):
    remaining = deadline - _monotonic()
    if remaining <= 0:
        raise TimeoutError("URL fetch deadline exceeded.")
    return remaining


def _resolving(
    host: str, allow_private: bool, refused: Callable[[str], bool] | None = None
) -> tuple:
    """``_resolve_pinned_ip``'s arguments, passing the opt-in only when it is on
    and ``refused`` only when there is one."""
    if refused is not None:
        return (host, allow_private, refused)
    return (host, True) if allow_private else (host,)


def _refusing(
    refuse_address: Callable[[str, int], bool] | None, port: int
) -> Callable[[str], bool] | None:
    """``refuse_address`` for one port, or None when there is none."""
    if refuse_address is None:
        return None
    return lambda address: refuse_address(address, port)


def run_before_deadline(function, args, deadline, pool=None, slots=None):
    """Return ``function(*args)`` run on ``pool``, or raise TimeoutError at
    ``deadline`` (a time.monotonic value).

    Each call holds one of ``slots`` until ``function`` really returns, so
    calls that outlive their caller's deadline never pile up: once every slot
    is held, a later caller waits for one only until its own deadline.
    ``pool`` and ``slots`` default to this module's URL resolvers.
    """
    pool = _RESOLVERS if pool is None else pool
    slots = _RESOLVER_SLOTS if slots is None else slots
    if not slots.acquire(timeout=_remaining(deadline)):
        raise TimeoutError("URL fetch deadline exceeded.")
    try:
        _remaining(deadline)
        future = pool.submit(function, *args)
    except BaseException:
        slots.release()
        raise
    # Keep the slot until the call really finishes. Cancelling a queued future
    # does not remove its work item from ThreadPoolExecutor's unbounded queue,
    # but the work item then returns without calling ``function``.
    future.add_done_callback(lambda _: slots.release())
    try:
        return future.result(timeout=_remaining(deadline))
    except TimeoutError:
        future.cancel()
        raise TimeoutError("URL fetch deadline exceeded.") from None


def _resolve_before_deadline(host, deadline, allow_private=False, refused=None):
    return run_before_deadline(
        _resolve_pinned_ip, _resolving(host, allow_private, refused), deadline
    )


class _DeadlineReader(io.RawIOBase):
    """Budget every raw receive, including reads hidden inside HTTP buffering.

    Checking response.stream() chunks is insufficient: one chunk (or one HTTP
    header/chunk-size line) can require arbitrarily many slowly progressing
    socket reads. Keep urllib3's parser/decompression, but bound each raw read.
    """

    def __init__(self, sock, deadline):
        self._sock = sock
        self._deadline = deadline
        self._raw = sock.makefile("rb", buffering=0)
        self._timeout = sock.gettimeout()

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = _remaining(self._deadline)
        timeout = (
            min(self._timeout, remaining) if self._timeout is not None else remaining
        )
        self._sock.settimeout(timeout)
        return self._raw.readinto(buffer)

    def close(self):
        try:
            self._raw.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock, deadline):
        self._sock = sock
        self._deadline = deadline

    def __getattr__(self, name):
        return getattr(self._sock, name)

    def makefile(self, mode, buffering=None):
        # http.client requests a buffered binary reader for headers and body.
        assert mode == "rb"
        return io.BufferedReader(_DeadlineReader(self._sock, self._deadline))


class _DeadlineHTTPConnection(urllib3.connection.HTTPConnection):
    def __init__(self, *args, deadline, **kwargs):
        self._deadline = deadline
        super().__init__(*args, **kwargs)

    def connect(self):
        self.timeout = min(self.timeout, _remaining(self._deadline))
        super().connect()

    def _new_conn(self):
        sock = super()._new_conn()
        # TCP establishment and TLS negotiation share the same budget.
        try:
            sock.settimeout(min(self.timeout, _remaining(self._deadline)))
            return sock
        except BaseException:
            sock.close()
            raise

    def send(self, data):
        if self.sock is None:
            self.connect()
        # Connection setup (including TLS) has already spent part of the budget.
        self.sock.settimeout(min(self.timeout, _remaining(self._deadline)))
        return super().send(data)

    def getresponse(self):
        _remaining(self._deadline)
        self.sock = _DeadlineSocket(self.sock, self._deadline)
        return super().getresponse()


class _DeadlineHTTPSConnection(
    _DeadlineHTTPConnection, urllib3.connection.HTTPSConnection
):
    """Keep urllib3's TLS verification/SNI, sharing only the deadline hooks."""


def configured_ca_locations() -> tuple[str | None, str | None]:
    """The (CA file, CA directory) pinned HTTPS pools trust, in the order the
    httpx clients use (``tfc.utils.ssrf_httpx.tls_verify``): SSL_CERT_FILE, then
    SSL_CERT_DIR, then certifi's bundle. A deployment CA bundle reaches the pods
    through these variables. Verification itself is never turned off."""
    if cafile := os.environ.get("SSL_CERT_FILE"):
        return cafile, None
    if capath := os.environ.get("SSL_CERT_DIR"):
        return None, capath
    return certifi.where(), None


def _open_pinned_pool(scheme, pinned_ip, host, port, timeout, ca_cert_data=None):
    if scheme == "https":
        # A caller's own CA bundle (PEM) replaces the configured trust store.
        trust: dict[str, Any]
        if ca_cert_data:
            trust = {"ca_cert_data": ca_cert_data}
        else:
            ca_certs, ca_cert_dir = configured_ca_locations()
            trust = {"ca_certs": ca_certs, "ca_cert_dir": ca_cert_dir}
        tls_host = host.rstrip(".")
        options: dict[str, Any] = {
            "timeout": timeout,
            "retries": False,
            "assert_hostname": tls_host,
            "server_hostname": tls_host,
            "cert_reqs": "CERT_REQUIRED",
            **trust,
        }
        return urllib3.HTTPSConnectionPool(pinned_ip, port=port, **options)
    return urllib3.HTTPConnectionPool(
        pinned_ip, port=port, timeout=timeout, retries=False
    )


def _current_otel_span() -> Any:
    try:
        from opentelemetry import trace
    except ImportError:
        return None
    return trace.get_current_span()


def _span_url_already_sanitized(attrs: Any, url: str) -> bool:
    """Return True when the span's URL attribute no longer carries the raw path."""
    if not isinstance(attrs, Mapping):
        return False
    try:
        raw_path = urlsplit(url).path
    except ValueError:
        return False
    if not raw_path or raw_path == "/":
        return False
    for key in ("http.url", "url.full"):
        current = attrs.get(key)
        if isinstance(current, str) and current:
            return raw_path not in current
    return False


def _redact_client_span(span: Any, method: str, url: str) -> None:
    """Redact URL attributes and span name on an active urllib3 client span.

    Scoping redaction to the active span avoids installing a global
    ``URLLib3Instrumentor`` ``url_filter`` that would alter URLs before
    query-based tracing exclusions run, while still masking credentials,
    tokens, and signature query parameters on every hop (including redirects).
    """
    if span is None or not span.is_recording():
        return
    if _span_url_already_sanitized(getattr(span, "attributes", None), url):
        # Scope-aware instrumentation (http_client_span_url_scope) already
        # rewrote the span to a stricter path shape; never loosen it.
        return
    redacted_url = redact_url_for_label(url)
    try:
        parts = urlsplit(redacted_url)
    except ValueError:
        host = "unknown"
        redacted_path = "/"
    else:
        host = parts.netloc or "unknown"
        redacted_path = parts.path or "/"
    span_path = (
        redacted_path[: _SPAN_PATH_MAX_LEN - 3] + "..."
        if len(redacted_path) > _SPAN_PATH_MAX_LEN
        else redacted_path
    )
    span.update_name(f"{method} {host}{span_path}")

    attrs = getattr(span, "attributes", None)
    if not isinstance(attrs, Mapping):
        span.set_attribute("http.url", redacted_url)
        return
    if "http.url" in attrs:
        span.set_attribute("http.url", redacted_url)
    if "url.full" in attrs:
        span.set_attribute("url.full", redacted_url)
    if "http.target" in attrs:
        span.set_attribute("http.target", redacted_path)
    if "url.path" in attrs:
        span.set_attribute("url.path", redacted_path)
    if "url.query" in attrs:
        span.set_attribute("url.query", "")


def _install_span_redaction(pool: Any, method: str, url: str, parent: Any) -> None:
    """Hook the pinned pool so the child urllib3 span is redacted before I/O."""
    if not isinstance(pool, _HTTP_CONNECTION_POOL_CLS):
        return
    redacted = False

    def _redact_once() -> None:
        nonlocal redacted
        if redacted:
            return
        span = _current_otel_span()
        if span is None or span is parent or not span.is_recording():
            return
        redacted = True
        _redact_client_span(span, method, url)

    orig_is_same_host = pool.is_same_host

    def _wrapped_is_same_host(*args: Any, **kwargs: Any) -> bool:
        _redact_once()
        return bool(orig_is_same_host(*args, **kwargs))

    orig_get_timeout = pool._get_timeout

    def _wrapped_get_timeout(*args: Any, **kwargs: Any) -> Any:
        _redact_once()
        return orig_get_timeout(*args, **kwargs)

    # Typed Any so the instance-level overrides are plain attribute writes.
    hooked: Any = pool
    hooked.is_same_host = _wrapped_is_same_host
    hooked._get_timeout = _wrapped_get_timeout


def _exchange(
    open_pool: Callable[[], Any] | Sequence[Callable[[], Any]],
    scheme: str,
    url: str,
    method: str,
    path: str,
    headers: dict,
    body: bytes | None,
    max_bytes: int,
    allowed_content_encodings: Collection[str | None] | Collection[str] | None,
    deadline: float | None,
    truncate_at_max_bytes: bool = False,
    read_error_body_max_bytes: int = 0,
) -> SsrfResponse:
    pool_factories: Sequence[Callable[[], Any]] = (
        (open_pool,) if callable(open_pool) else tuple(open_pool)
    )
    pool = None
    response = None
    body_kwargs: dict[str, Any] = {} if body is None else {"body": body}
    try:
        for attempt, factory in enumerate(pool_factories, start=1):
            if pool is not None:
                pool.close()
            pool = factory()
            if deadline is not None:
                _remaining(deadline)
                pool.ConnectionCls = (
                    _DeadlineHTTPSConnection
                    if scheme == "https"
                    else _DeadlineHTTPConnection
                )
                pool.conn_kw["deadline"] = deadline
            _install_span_redaction(pool, method, url, _current_otel_span())
            try:
                response = pool.request(
                    method,
                    path,
                    headers=headers,
                    redirect=False,
                    preload_content=False,
                    **body_kwargs,
                )
                break
            except urllib3.exceptions.NewConnectionError:
                # No TCP connection, so nothing was sent: dial the next
                # checked address, only within an overall deadline.
                if attempt == len(pool_factories) or deadline is None:
                    raise
                _remaining(deadline)
        if response is None:
            raise ValueError("Cannot access URL.")
        if deadline is not None:
            _remaining(deadline)
        encoding = response.headers.get("Content-Encoding", "").strip().lower()
        if (
            allowed_content_encodings is not None
            and encoding not in allowed_content_encodings
        ):
            raise SsrfBlocked("URL content encoding is not allowed.")

        content = b""
        if method != "HEAD" and 200 <= response.status < 300:
            buffer = bytearray()
            for chunk in response.stream(64 * 1024):
                if deadline is not None:
                    # Second guard after the raw reader's per-read budget.
                    _remaining(deadline)
                buffer.extend(chunk)
                if len(buffer) >= max_bytes:
                    if truncate_at_max_bytes:
                        del buffer[max_bytes:]
                        break
                    if len(buffer) > max_bytes:
                        raise BodyTooLarge(f"URL body exceeds {max_bytes} byte limit.")
            content = bytes(buffer)
        elif (
            method != "HEAD"
            and response.status >= 400
            and read_error_body_max_bytes > 0
        ):
            # Diagnostic error-body reads are best-effort so a truncated/corrupt error
            # stream never masks the HTTP status code that was already received.
            buffer = bytearray()
            try:
                for chunk in response.stream(min(64 * 1024, read_error_body_max_bytes)):
                    if deadline is not None:
                        _remaining(deadline)
                    buffer.extend(chunk)
                    if len(buffer) >= read_error_body_max_bytes:
                        del buffer[read_error_body_max_bytes:]
                        break
                content = bytes(buffer)
            except urllib3.exceptions.HTTPError:
                content = b""

        if deadline is not None:
            _remaining(deadline)
        return SsrfResponse(response.status, response.headers, content, url)
    except urllib3.exceptions.HTTPError as e:
        if deadline is not None:
            _remaining(deadline)
        safe_error = redact_urls_in_text(str(e), raw_url=url, raw_path=path)
        raise ValueError(f"Cannot access URL: {safe_error}") from None
    finally:
        if response is not None:
            response.close()
            response.release_conn()
        if pool is not None:
            pool.close()


def safe_fetch(
    url: str,
    *,
    method: str = "HEAD",
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = _DEFAULT_MAX_BODY_BYTES,
    headers: dict | None = None,
    allowed_hosts: Collection[str] | None = None,
    allowed_schemes: Collection[str] | None = None,
    allowed_ports: Collection[int] | None = None,
    deadline: float | None = None,
    allowed_urls: Collection[str] | None = None,
    allowed_content_encodings: Collection[str] | None = None,
    total_timeout: float | None = None,
    follow_redirects: bool = True,
    allow_private: bool = False,
    body: bytes | None = None,
    ca_cert_data: str | None = None,
    refuse_address: Callable[[str, int], bool] | None = None,
    truncate_at_max_bytes: bool = False,
    read_error_body_max_bytes: int = 0,
    resolver_order: bool = False,
) -> SsrfResponse:
    """Fetch `url` with SSRF protection.

    Method: HEAD, GET, POST, PUT, PATCH, DELETE or OPTIONS; `body` is sent as
    is. For every method but HEAD, a 2xx body is buffered up to `max_bytes`.
    Redirects are followed manually (5 hops max), re-validating each hop, or
    returned as they are when not `follow_redirects`; they are only followed
    for HEAD or GET without a body, so any other request must pass
    follow_redirects=False. The connection goes to the
    address that was checked, never to a second lookup. `allow_private` also
    allows private/LAN addresses (an operator's opt-in), never the others.
    `ca_cert_data` (PEM) replaces the default CA bundle for HTTPS hops.
    A port that is not one (0, above 65535, not a number) is refused.
    `refuse_address(address, port)` refuses a hop when it is true for any
    address the host resolves to, on the port the hop connects to.
    `resolver_order`, with a deadline, tries the checked addresses in the order
    of the resolver, which puts those this machine has a route to first. Without
    it they are tried sorted, so a site with many IPv6 addresses can be out of
    reach for a server that has only IPv4.
    Raises ValueError when the URL or response is rejected. Optional total_timeout
    bounds DNS waiting, connection setup, headers and body across all hops;
    None preserves the existing per-operation inactivity timeout. A deadline
    raises TimeoutError and closes the active response/pool.
    """
    if read_error_body_max_bytes < 0:
        raise ValueError("read_error_body_max_bytes must be non-negative.")
    if deadline is not None and not math.isfinite(deadline):
        raise ValueError("deadline must be finite.")
    if total_timeout is not None:
        if not math.isfinite(total_timeout) or total_timeout <= 0:
            raise ValueError("total_timeout must be finite and positive.")
        relative_deadline = _monotonic() + total_timeout
        deadline = (
            relative_deadline if deadline is None else min(deadline, relative_deadline)
        )
    if method not in _METHODS:
        raise ValueError(f"Use one of {', '.join(sorted(_METHODS))}.")
    if follow_redirects and (method not in _REDIRECTABLE_METHODS or body is not None):
        raise ValueError(
            "Redirects are only followed for HEAD or GET without a body; "
            "pass follow_redirects=False."
        )
    current_url = url
    caller_headers = headers or {}
    try:
        origin_host = urlparse(url).hostname
    except ValueError:
        raise SsrfBlocked("Invalid URL.") from None
    for _ in range(_MAX_REDIRECTS):
        if deadline is not None:
            _remaining(deadline)
        if (
            any(ord(char) < 32 or ord(char) == 127 for char in current_url)
            or "\\" in current_url
        ):
            raise SsrfBlocked("Invalid URL characters.")
        if allowed_urls is not None and current_url not in allowed_urls:
            raise SsrfBlocked("URL is outside the allowed resource set.")
        try:
            parsed = urlparse(current_url)
            host = parsed.hostname
        except ValueError:
            raise SsrfBlocked("Invalid URL.") from None
        if parsed.username is not None or parsed.password is not None:
            raise SsrfBlocked("URL credentials are not allowed.")
        if allowed_schemes is not None and parsed.scheme not in allowed_schemes:
            raise SsrfBlocked("URL scheme is not allowed.")
        if parsed.scheme not in ("http", "https"):
            raise SsrfBlocked(f"Unsupported URL scheme: '{parsed.scheme}'.")
        if not host:
            raise SsrfBlocked("Invalid URL: missing host.")
        if host.rstrip(".").lower() in METADATA_HOSTNAMES:
            raise SsrfBlocked("URL host resolves to a private/internal address.")
        try:
            raw_port = parsed.port
        except ValueError:
            raise SsrfBlocked("URL port is not valid.") from None
        if raw_port == 0:
            # Not "no port": an HTTP client would connect to the default one.
            raise SsrfBlocked("URL port is not valid.")
        port = raw_port or (443 if parsed.scheme == "https" else 80)
        if allowed_hosts is not None and host not in allowed_hosts:
            raise SsrfBlocked("URL host is not allowed.")
        if allowed_ports is not None and port not in allowed_ports:
            raise SsrfBlocked("URL port is not allowed.")
        refused = _refusing(refuse_address, port)
        pinned_ip = (
            _resolve_pinned_ip(*_resolving(host, allow_private, refused))
            if deadline is None
            else _resolve_before_deadline(host, deadline, allow_private, refused)
        )

        # urlsplit keeps ";params" in the path as given; urlparse splits them
        # off the last segment and loses a bare trailing ';'.
        path = urlsplit(current_url).path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        # Host header keeps IPv6 literals bracketed and non-default ports explicit.
        default_port = 443 if parsed.scheme == "https" else 80
        authority_host = f"[{host}]" if ":" in host else host
        host_header = (
            authority_host if port == default_port else f"{authority_host}:{port}"
        )

        # Strip sensitive headers on cross-origin hops so a redirect to
        # attacker.com does not leak Authorization/Cookie/etc.
        hop_headers = dict(caller_headers)
        if host != origin_host:
            for sensitive in ("Authorization", "Cookie", "Proxy-Authorization"):
                hop_headers.pop(sensitive, None)
                hop_headers.pop(sensitive.lower(), None)

        # The CA bundle is passed only when there is one, so fakes of
        # _open_pinned_pool that predate it keep working.
        options = {"ca_cert_data": ca_cert_data} if ca_cert_data else {}
        candidates = (
            (pinned_ip,)
            if deadline is None
            else checked_addresses(pinned_ip, resolver_order)[:MAX_CONNECT_CANDIDATES]
        )
        open_pools = [
            partial(
                _open_pinned_pool,
                parsed.scheme,
                candidate,
                host,
                port,
                timeout,
                **options,
            )
            for candidate in candidates
        ]
        with http_client_span_url_scope(redact_path=True, host_override=host_header):
            answer = _exchange(
                open_pools,
                parsed.scheme,
                current_url,
                method,
                path,
                {"Host": host_header, **hop_headers},
                body,
                max_bytes,
                allowed_content_encodings,
                deadline,
                truncate_at_max_bytes=truncate_at_max_bytes,
                read_error_body_max_bytes=read_error_body_max_bytes,
            )
        if answer.status_code in (301, 302, 303, 307, 308) and follow_redirects:
            location = answer.headers.get("Location")
            if not location:
                raise ValueError("Redirect with no Location header.")
            current_url = urljoin(current_url, location)
            if not is_valid_url(current_url):
                raise SsrfBlocked("Redirect target is not a valid URL.")
            continue
        return answer

    raise ValueError("Too many redirects.")


# ---------------------------------------------------------------------------
# Endpoint policy and pinned httpx transports (shared by Falcon AI / model endpoints)
# ---------------------------------------------------------------------------

_TRUTHY = frozenset({"1", "true", "yes", "on"})
DENY_PRIVATE_MODEL_ENDPOINTS_ENV = "CUSTOM_MODEL_DENY_PRIVATE_ENDPOINTS"
LINK_LOCAL_ALLOWED_ENV = "CUSTOM_MODEL_ALLOWED_LINK_LOCAL_CIDRS"
_MODEL_ENDPOINT_DEFAULT_TIMEOUT = 30.0
_MODEL_ENDPOINT_CONNECT_TIMEOUT_CAP = 10.0
_MODEL_ENDPOINT_MAX_ADDRESSES = 2
_LOCAL_USE_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")

_ALWAYS_REFUSED_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "100.100.100.200/32",
        "192.0.0.192/32",
        "fd00:ec2::254/128",
        "fd00:ec2::23/128",
        "fd20:ce::254/128",
        "168.63.129.16/32",
        "255.255.255.255/32",
    )
)
_LINK_LOCAL_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
)
_NEVER_ADMITTED_LINK_LOCAL = (
    ipaddress.ip_network("169.254.169.0/24"),
    ipaddress.ip_network("169.254.170.0/24"),
)
_METADATA_AND_FORWARDING_HEADERS = frozenset(
    {
        "metadata-flavor",
        "x-google-metadata-request",
        "metadata",
        "forwarded",
        "x-real-ip",
        "x-scope-orgid",
    }
)
_STRIPPED_ENDPOINT_HEADERS = _METADATA_AND_FORWARDING_HEADERS | frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "expect",
    }
)
_STRIPPED_ENDPOINT_HEADER_PREFIXES = (
    "x-aws-ec2-metadata-token",
    "x-forwarded-",
    "proxy-",
    "x-clickhouse-",
    "x-envoy-",
)

ENDPOINT_ERROR_MESSAGES = {
    "invalid_url": (
        "The endpoint URL must be an http:// or https:// URL with a host name."
    ),
    "blocked": (
        "The endpoint URL is not allowed: its host is, or resolves to, a "
        "private, loopback, link-local or cloud metadata address."
    ),
    "unresolvable": "The endpoint host name could not be resolved.",
    "redirect": (
        "The endpoint answered with a redirect, which is not followed. Use the "
        "endpoint's final URL."
    ),
    "timeout": "The endpoint did not answer in time.",
    "connect": "Could not connect to the endpoint.",
    "tls": "The TLS connection to the endpoint failed (certificate or handshake).",
    "bad_response": "The endpoint's response could not be read.",
    "too_large": "The endpoint's response is larger than the allowed size.",
    "invalid_request": (
        "The request to the endpoint could not be sent; check the configured headers."
    ),
    "unsupported": "This model type cannot be called at a custom endpoint URL.",
    "failed": "The call to the model endpoint failed.",
}

_MAPPED = ipaddress.ip_network("::ffff:0:0/96")
_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_COMPAT = ipaddress.ip_network("::/96")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_6TO4 = ipaddress.ip_network("2002::/16")
_TEREDO = ipaddress.ip_network("2001::/32")


def _embedded_ipv4(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address]:
    if ip.version != 6:
        return []
    v = int(ip)
    out: list[ipaddress.IPv4Address] = []
    if ip in _MAPPED or ip in _TRANSLATED or (ip in _COMPAT and v > 1):
        out.append(ipaddress.IPv4Address(v & 0xFFFFFFFF))
    if ip in _NAT64:
        out.append(ipaddress.IPv4Address(v & 0xFFFFFFFF))
    if ip in _6TO4:
        out.append(ipaddress.IPv4Address((v >> 80) & 0xFFFFFFFF))
    if ip in _TEREDO:
        out.append(ipaddress.IPv4Address((v >> 64) & 0xFFFFFFFF))
        out.append(ipaddress.IPv4Address((~v) & 0xFFFFFFFF))
    return out


class EndpointPolicy(enum.Enum):
    PUBLIC_ONLY = "public_only"
    PRIVATE_ALLOWED = "private_allowed"


class EndpointBlocked(SsrfBlocked):
    def __init__(self, category: str = "blocked"):
        self.category = category
        super().__init__(ENDPOINT_ERROR_MESSAGES[category])


class GuardedRequestError(ValueError):
    def __init__(self, category: str = "failed"):
        self.category = category
        super().__init__(ENDPOINT_ERROR_MESSAGES[category])


def _is_hosted() -> bool:
    try:
        from django.conf import settings

        cloud_deployment = getattr(settings, "CLOUD_DEPLOYMENT", None)
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        cloud_deployment = None
    if cloud_deployment is None:
        cloud_deployment = os.environ.get("CLOUD_DEPLOYMENT")
    try:
        from tfc.ee_loader import is_cloud_env

        if is_cloud_env(cloud_deployment):
            return True
    except Exception:  # noqa: BLE001, S110 - fail closed; the cause is not exposed
        pass
    try:
        mod = importlib.import_module("tfc.views.deployment_mode")
        fn = getattr(mod, "is_hosted_deployment", None)
        if callable(fn):
            return bool(fn())
    except Exception:  # noqa: BLE001, S110 - fail closed; the cause is not exposed
        pass
    return False


def _private_connectors_allowed() -> bool:
    try:
        from django.conf import settings

        setting = getattr(settings, "FALCON_MCP_ALLOW_PRIVATE_URLS", None)
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        setting = None
    if setting is not None:
        return bool(setting)
    raw = os.environ.get("FALCON_MCP_ALLOW_PRIVATE_URLS", "")
    return raw.strip().lower() in _TRUTHY


def model_endpoint_policy() -> EndpointPolicy:
    if _is_hosted():
        return EndpointPolicy.PUBLIC_ONLY
    raw = os.environ.get(DENY_PRIVATE_MODEL_ENDPOINTS_ENV, "")
    if raw.strip().lower() in _TRUTHY:
        return EndpointPolicy.PUBLIC_ONLY
    if _private_connectors_allowed():
        return EndpointPolicy.PRIVATE_ALLOWED
    return EndpointPolicy.PUBLIC_ONLY


def _operator_link_local_networks() -> tuple[Any, ...]:
    networks: list[Any] = []
    for item in re.split(r"[\s,;]+", os.environ.get(LINK_LOCAL_ALLOWED_ENV, "")):
        if not item:
            continue
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            continue
        if any(
            (
                isinstance(network, ipaddress.IPv4Network)
                and isinstance(link_local, ipaddress.IPv4Network)
                and network.subnet_of(link_local)
            )
            or (
                isinstance(network, ipaddress.IPv6Network)
                and isinstance(link_local, ipaddress.IPv6Network)
                and network.subnet_of(link_local)
            )
            for link_local in _LINK_LOCAL_NETWORKS
        ):
            networks.append(network)
    return tuple(networks)


def _link_local_admitted(ip: Any, admitted: tuple[Any, ...]) -> bool:
    if ip.version == 4 and any(ip in net for net in _NEVER_ADMITTED_LINK_LOCAL):
        return False
    return any(ip.version == net.version and ip in net for net in admitted)


def _always_refused(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    admitted_link_local: tuple[Any, ...] = (),
) -> bool:
    if ip.version == 6 and ip in _LOCAL_USE_NAT64:
        return True
    for candidate in (ip, *_embedded_ipv4(ip)):
        if candidate.version == 6 and candidate.ipv4_mapped:
            candidate = candidate.ipv4_mapped
        if candidate.is_multicast or any(
            candidate in net for net in _ALWAYS_REFUSED_NETWORKS
        ):
            return True
        if candidate.is_link_local and not _link_local_admitted(
            candidate, admitted_link_local
        ):
            return True
    return False


def endpoint_address_allowed(ip: Any, policy: Any) -> bool:
    parsed = ipaddress.ip_address(ip)
    admitted = (
        _operator_link_local_networks()
        if policy == EndpointPolicy.PRIVATE_ALLOWED
        else ()
    )
    if _always_refused(parsed, admitted):
        return False
    if policy == EndpointPolicy.PRIVATE_ALLOWED:
        return True
    return classify_ip(parsed) == IPClass.PUBLIC


def is_metadata_or_forwarding_header(name: Any) -> bool:
    lowered = str(name).strip().lower()
    return lowered in _METADATA_AND_FORWARDING_HEADERS or lowered.startswith(
        _STRIPPED_ENDPOINT_HEADER_PREFIXES
    )


def is_stripped_endpoint_header(name: Any) -> bool:
    lowered = str(name).strip().lower()
    return lowered in _STRIPPED_ENDPOINT_HEADERS or lowered.startswith(
        _STRIPPED_ENDPOINT_HEADER_PREFIXES
    )


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _origin(scheme: str, host: str, port: int) -> str:
    default_port = 443 if scheme == "https" else 80
    netloc = _url_host(host) if port == default_port else f"{_url_host(host)}:{port}"
    return f"{scheme}://{netloc}"


def _env_proxy_for(url: str) -> str | None:
    from requests.utils import (
        prepend_scheme_if_needed,
        select_proxy,
        should_bypass_proxies,
    )

    proxies = {
        scheme: value
        for scheme, value in urllib.request.getproxies_environment().items()
        if scheme != "no" and value
    }
    if not proxies:
        return None
    try:
        if should_bypass_proxies(url, no_proxy=None):
            return None
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        return None
    proxy = select_proxy(url, proxies)
    if not proxy:
        return None
    res = prepend_scheme_if_needed(proxy, "http")
    return str(res) if res is not None else None


def _resolution_optional(proxy_url: str | None, policy: Any) -> bool:
    return proxy_url is not None and policy == EndpointPolicy.PRIVATE_ALLOWED


def _parse_endpoint(url: Any) -> tuple[str, str, int, Any]:
    if not isinstance(url, str):
        raise EndpointBlocked("invalid_url")
    url = url.strip()
    if not url or any(ch.isspace() or not ch.isprintable() for ch in url):
        raise EndpointBlocked("invalid_url")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise EndpointBlocked("invalid_url") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host:
        raise EndpointBlocked("invalid_url")
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise EndpointBlocked("invalid_url") from None
    return scheme, host, port or (443 if scheme == "https" else 80), parts


def _endpoint_addresses(
    host: str, policy: Any, *, allow_unresolvable: bool = False
) -> list[str]:
    if host.rstrip(".").lower() in METADATA_HOSTNAMES:
        raise EndpointBlocked("blocked")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not endpoint_address_allowed(literal, policy):
            raise EndpointBlocked("blocked")
        return [host]
    try:
        infos = socket.getaddrinfo(host, None, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        infos = []
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        if allow_unresolvable:
            return []
        raise EndpointBlocked("unresolvable")
    for address in addresses:
        try:
            allowed = endpoint_address_allowed(address, policy)
        except ValueError:
            allowed = False
        if not allowed:
            raise EndpointBlocked("blocked")
    return addresses


def check_endpoint_url(
    url: Any, *, policy: Any = None, allow_unresolvable: bool = False
) -> None:
    scheme, host, port, _parts = _parse_endpoint(url)
    effective_policy = policy or model_endpoint_policy()
    _endpoint_addresses(
        host,
        effective_policy,
        allow_unresolvable=allow_unresolvable
        or _resolution_optional(
            _env_proxy_for(_origin(scheme, host, port)), effective_policy
        ),
    )


class _PinnedNetworkBackend(httpcore.NetworkBackend):
    def __init__(self, policy: Any):
        self._policy = policy
        self._inner = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        addresses = _endpoint_addresses(host, self._policy)
        last_error: Exception | None = None
        for address in addresses[:_MODEL_ENDPOINT_MAX_ADDRESSES]:
            try:
                return self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        raise last_error or httpcore.ConnectError("No address to connect to.")

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("A model endpoint is not a Unix socket.")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _AsyncPinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, policy: Any):
        self._policy = policy
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        import anyio

        addresses = await anyio.to_thread.run_sync(
            functools.partial(_endpoint_addresses, host, self._policy)
        )
        last_error: Exception | None = None
        for address in addresses[:_MODEL_ENDPOINT_MAX_ADDRESSES]:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        raise last_error or httpcore.ConnectError("No address to connect to.")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("A model endpoint is not a Unix socket.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


_NO_KEEPALIVE = httpx.Limits(max_keepalive_connections=0)


def _ssl_context(verify: Any) -> ssl.SSLContext:
    if isinstance(verify, ssl.SSLContext):
        return verify
    return httpx.create_ssl_context(verify=verify)


def _prepare_endpoint_request(request: httpx.Request, policy: Any) -> str | None:
    url = request.url
    scheme = url.scheme.lower()
    host = url.raw_host.decode("ascii", "replace") if url.raw_host else ""
    if scheme not in ("http", "https") or not host:
        raise EndpointBlocked("invalid_url")
    if host.rstrip(".").lower() in METADATA_HOSTNAMES:
        raise EndpointBlocked("blocked")
    for name in list(request.headers.keys()):
        if is_metadata_or_forwarding_header(name):
            del request.headers[name]
    request.headers["Host"] = url.netloc.decode("ascii")
    port = url.port or (443 if scheme == "https" else 80)
    proxy_url = _env_proxy_for(_origin(scheme, host, port))
    if proxy_url is not None:
        _endpoint_addresses(
            host, policy, allow_unresolvable=_resolution_optional(proxy_url, policy)
        )
    return proxy_url


class GuardedHTTPTransport(httpx.HTTPTransport):
    def __init__(self, policy: Any = None, *, verify: Any = True):
        self._policy = policy or model_endpoint_policy()
        self._ssl = _ssl_context(verify)
        super().__init__(verify=self._ssl, retries=0, limits=_NO_KEEPALIVE)
        self._pool.close()
        self._pool = httpcore.ConnectionPool(
            ssl_context=self._ssl,
            max_keepalive_connections=0,
            retries=0,
            network_backend=_PinnedNetworkBackend(self._policy),
        )
        self._proxied: dict[str, httpx.HTTPTransport] = {}

    def _through(self, proxy_url: str) -> httpx.HTTPTransport:
        if proxy_url not in self._proxied:
            try:
                self._proxied[proxy_url] = httpx.HTTPTransport(
                    verify=self._ssl, proxy=proxy_url, retries=0, limits=_NO_KEEPALIVE
                )
            except ImportError:
                raise GuardedRequestError("connect") from None
        return self._proxied[proxy_url]

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        proxy_url = _prepare_endpoint_request(request, self._policy)
        if proxy_url is None:
            response = super().handle_request(request)
        else:
            response = self._through(proxy_url).handle_request(request)
        if 300 <= response.status_code < 400:
            response.close()
            raise GuardedRequestError("redirect")
        return response

    def close(self) -> None:
        super().close()
        for transport in self._proxied.values():
            transport.close()


async def _run_in_thread(function: Any, *args: Any) -> Any:
    import anyio

    return await anyio.to_thread.run_sync(functools.partial(function, *args))


class AsyncGuardedHTTPTransport(httpx.AsyncHTTPTransport):
    def __init__(self, policy: Any = None, *, verify: Any = True):
        self._policy = policy or model_endpoint_policy()
        self._ssl = _ssl_context(verify)
        super().__init__(verify=self._ssl, retries=0, limits=_NO_KEEPALIVE)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=self._ssl,
            max_keepalive_connections=0,
            retries=0,
            network_backend=_AsyncPinnedNetworkBackend(self._policy),
        )
        self._proxied: dict[str, httpx.AsyncHTTPTransport] = {}

    def _through(self, proxy_url: str) -> httpx.AsyncHTTPTransport:
        if proxy_url not in self._proxied:
            try:
                self._proxied[proxy_url] = httpx.AsyncHTTPTransport(
                    verify=self._ssl, proxy=proxy_url, retries=0, limits=_NO_KEEPALIVE
                )
            except ImportError:
                raise GuardedRequestError("connect") from None
        return self._proxied[proxy_url]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        proxy_url = await _run_in_thread(
            _prepare_endpoint_request, request, self._policy
        )
        if proxy_url is None:
            response = await super().handle_async_request(request)
        else:
            response = await self._through(proxy_url).handle_async_request(request)
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise GuardedRequestError("redirect")
        return response

    async def aclose(self) -> None:
        await super().aclose()
        for transport in self._proxied.values():
            await transport.aclose()


def _endpoint_client_kwargs(timeout: Any) -> dict[str, Any]:
    return {
        "follow_redirects": False,
        "trust_env": False,
        "timeout": timeout
        if timeout is not None
        else httpx.Timeout(
            _MODEL_ENDPOINT_DEFAULT_TIMEOUT,
            connect=_MODEL_ENDPOINT_CONNECT_TIMEOUT_CAP,
        ),
    }


def guarded_httpx_client(
    policy: Any = None, *, verify: Any = True, timeout: Any = None
) -> httpx.Client:
    return httpx.Client(
        transport=GuardedHTTPTransport(policy, verify=verify),
        **_endpoint_client_kwargs(timeout),
    )


def guarded_async_httpx_client(
    policy: Any = None, *, verify: Any = True, timeout: Any = None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=AsyncGuardedHTTPTransport(policy, verify=verify),
        **_endpoint_client_kwargs(timeout),
    )
