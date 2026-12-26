"""Outbound URL fetch guard for the standalone model-serving service.

Validates every hop against the same IP classification rules as
``tfc.utils.ssrf_guard`` (private, loopback, link-local, metadata, and
embedded IPv4-in-IPv6 addresses) and refuses configured storage endpoint
addresses (``MINIO_URL``, ``S3_ENDPOINT_URL``, ``S3_ENDPOINT``), pinning
each connection to the validated address without environment proxies.
"""

import enum
import io
import ipaddress
import math
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, Self, TypeVar
from urllib.parse import SplitResult, urljoin, urlparse, urlsplit

import certifi
import idna
import structlog
import urllib3

logger = structlog.get_logger(__name__)

_MAX_REDIRECTS = 5
_DEFAULT_TIMEOUT_SECONDS = 10.0
_DEFAULT_TOTAL_TIMEOUT_SECONDS = 30.0
_DEFAULT_MAX_BODY_BYTES = 50 * 1024 * 1024
MAX_IMAGE_FILE_SIZE = 50 * 1024 * 1024
# Audio keeps the serving limits long uncompressed recordings rely on: 100 MiB
# and up to 200 s for a download.
MAX_AUDIO_FILE_SIZE = 100 * 1024 * 1024
IMAGE_FETCH_TIMEOUT_SECONDS = 10.0
IMAGE_FETCH_TOTAL_TIMEOUT_SECONDS = 30.0
AUDIO_FETCH_TIMEOUT_SECONDS = 200.0
AUDIO_FETCH_TOTAL_TIMEOUT_SECONDS = 200.0

_BLOCKED_URL_MESSAGE = "Outbound URL is not allowed."
_FETCH_FAILED_MESSAGE = "Failed to fetch outbound URL."
_DEADLINE_EXCEEDED_MESSAGE = "URL fetch time budget exceeded."

_monotonic: Callable[[], float] = time.monotonic
_T = TypeVar("_T")

# getaddrinfo has no timeout API. Bound the caller's wait and the number of
# outstanding resolver threads; an expired lookup can finish but never connect.
_RESOLVERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="url-resolver")
_RESOLVER_SLOTS = threading.BoundedSemaphore(4)

_MINIO_URL_DEFAULT = "http://localhost:9005"
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
_ENDPOINT_ERROR = "Storage endpoint must be a host[:port] or an HTTP(S) URL"
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+")
_URLLIB3_PATH_RE = re.compile(r"(with url:\s*)\S+", re.IGNORECASE)

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# Never reachable, beyond what ipaddress flags: "this network", broadcast,
# and cloud metadata services outside link-local (Alibaba inside CGNAT,
# AWS/OCI/GCE IPv6 instance services inside fc00::/7, Azure WireServer).
_NEVER_ALLOWED_NETWORKS: tuple[_Network, ...] = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "255.255.255.255/32",
        "100.100.100.200/32",
        "fd00:ec2::/32",
        "fd00:c1::a9fe:a9fe/128",
        "fd20:ce::254/128",
        "168.63.129.16/32",
    )
)
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")
_IPV6_ZERO_BLOCK = ipaddress.ip_network("::/8")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_IPV6_SITE_LOCAL_NETWORK = ipaddress.ip_network("fec0::/10")

METADATA_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
    }
)


class SsrfBlocked(ValueError):
    """Permanent outbound address or URL rejection — never retriable."""


class HostNotResolved(SsrfBlocked):
    """The URL host has no resolved address."""


class BodyTooLarge(ValueError):
    """The response body exceeds the caller's byte limit."""


class FetchError(ValueError):
    """Transient HTTP transport error during a guarded fetch."""


class IPClass(enum.Enum):
    """Address classification for outbound requests."""

    PUBLIC = "public"
    PRIVATE = "private"
    NEVER = "never"


class SsrfResponse:
    """Bounded HTTP response returned by ``safe_fetch``."""

    __slots__ = ("status_code", "headers", "content", "final_url")

    def __init__(
        self,
        status_code: int,
        headers: Mapping[str, str] | None,
        content: bytes,
        final_url: str,
    ) -> None:
        self.status_code = status_code
        self.headers = (
            urllib3.HTTPHeaderDict(headers)
            if headers is not None
            else urllib3.HTTPHeaderDict()
        )
        self.content = content
        self.final_url = final_url

    def iter_content(self, chunk_size: int = 8192) -> Iterator[bytes]:
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise urllib3.exceptions.HTTPError(f"HTTP {self.status_code}")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


def is_valid_url(url_string: str) -> bool:
    """Cheap syntactic URL check (no network). Does not imply safety."""
    try:
        parsed = urlparse(url_string)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _strip_zone(address: str) -> str:
    return address.split("%", 1)[0]


def _unwrap_embedded_ipv4(addr: ipaddress.IPv6Address) -> _Address:
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    if addr.sixtofour is not None:
        return addr.sixtofour
    if addr in _NAT64_WELL_KNOWN:
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return addr


def classify_ip(ip: str | _Address) -> IPClass:
    """Classify an IP address.

    IPv6 forms that embed an IPv4 address (mapped, 6to4, well-known NAT64)
    count as that IPv4 address; Teredo, local-use NAT64, and the rest of
    ``::/8`` are never reachable.
    """
    raw: str | _Address = _strip_zone(ip) if isinstance(ip, str) else ip
    addr: _Address = ipaddress.ip_address(raw)
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.teredo is not None:
            return IPClass.NEVER
        if addr in _NAT64_LOCAL_USE:
            return IPClass.NEVER
        if (
            addr in _IPV6_ZERO_BLOCK
            and addr.ipv4_mapped is None
            and addr not in _NAT64_WELL_KNOWN
        ):
            return IPClass.NEVER
        addr = _unwrap_embedded_ipv4(addr)
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or any(addr in net for net in _NEVER_ALLOWED_NETWORKS)
    ):
        return IPClass.NEVER
    if (
        addr.is_private
        or addr.is_reserved
        or addr in _CGNAT_NETWORK
        or addr in _IPV6_SITE_LOCAL_NETWORK
    ):
        return IPClass.PRIVATE
    return IPClass.PUBLIC


def _address_value(address: object) -> _Address | None:
    """Canonical IP value without a zone, unwrapping embedded IPv4 forms."""
    try:
        value: _Address = ipaddress.ip_address(_strip_zone(str(address)))
    except ValueError:
        return None
    if isinstance(value, ipaddress.IPv6Address):
        return _unwrap_embedded_ipv4(value)
    return value


def _split_endpoint(raw_endpoint: str) -> tuple[SplitResult, bool]:
    endpoint = raw_endpoint.strip()
    if not endpoint or any(c.isspace() for c in endpoint):
        raise ValueError(_ENDPOINT_ERROR)
    has_scheme = "://" in endpoint
    return urlsplit(endpoint if has_scheme else "//" + endpoint), has_scheme


def _parse_endpoint(raw_endpoint: str) -> tuple[str, bool | None]:
    try:
        parsed, has_scheme = _split_endpoint(raw_endpoint)
        if (
            (has_scheme and parsed.scheme not in ("http", "https"))
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.netloc.endswith(":")
            or parsed.port == 0
        ):
            raise ValueError(_ENDPOINT_ERROR)
        host = parsed.hostname
        if ":" in host:
            ipaddress.IPv6Address(host)
            host = f"[{host}]"
        else:
            if not host.isascii():
                host = idna.encode(host, uts46=True).decode("ascii")
            if any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-._" for c in host):
                raise ValueError(_ENDPOINT_ERROR)
            if not host.strip("."):
                raise ValueError(_ENDPOINT_ERROR)
    except ValueError:
        raise ValueError(_ENDPOINT_ERROR) from None
    authority = f"{host}:{parsed.port}" if parsed.port is not None else host
    return authority, parsed.scheme == "https" if has_scheme else None


def _host_form(host: str | None) -> str | None:
    if not host:
        return None
    if ":" in host:
        address = _address_value(host)
        if address is None:
            return None
        return f"[{address}]" if address.version == 6 else str(address)
    try:
        name = _parse_endpoint(host)[0].rstrip(".")
    except ValueError:
        return None
    address = _address_value(name)
    return name if address is None else str(address)


def _client_scheme(has_scheme: bool, scheme: str) -> str:
    secure_env = os.getenv("S3_SECURE")
    if secure_env is not None:
        secure = secure_env.lower() == "true"
    elif has_scheme:
        secure = scheme == "https"
    else:
        secure = os.getenv("STORAGE_BACKEND", "s3").lower() == "s3"
    return "https" if secure else "http"


def _endpoint_settings() -> tuple[tuple[str, bool], ...]:
    return (
        (os.getenv("MINIO_URL", _MINIO_URL_DEFAULT), False),
        (os.getenv("S3_ENDPOINT_URL", ""), True),
        (os.getenv("S3_ENDPOINT", ""), True),
    )


_AWS_SHARED_S3_HOST_RE = re.compile(
    r"^s3(?:(?:-fips)?(?:\.dualstack)?\.[a-z0-9-]+)?\.amazonaws\.com$"
)


def _shared_provider_host(host: str) -> bool:
    """Shared cloud storage hosts serve every customer's buckets."""
    lower = host.lower()
    if lower == "storage.googleapis.com":
        return True
    return bool(_AWS_SHARED_S3_HOST_RE.fullmatch(lower))


def _own_endpoints() -> list[tuple[str, frozenset[tuple[str, int]]]]:
    endpoints: list[tuple[str, frozenset[tuple[str, int]]]] = []
    for raw, client_endpoint in _endpoint_settings():
        try:
            _parse_endpoint(raw)
            parsed, has_scheme = _split_endpoint(raw)
            port = parsed.port
        except ValueError:
            continue
        host = _host_form(parsed.hostname)
        if host is None:
            continue
        written = parsed.scheme.lower() if has_scheme else "http"
        schemes = {written}
        if client_endpoint:
            schemes.add(_client_scheme(has_scheme, written))
        listeners = frozenset(
            (scheme, _DEFAULT_PORTS[scheme] if port is None else port)
            for scheme in schemes
        )
        endpoints.append((host, listeners))
    return endpoints


def _storage_endpoint_addresses(
    deadline: float | None = None,
) -> set[tuple[_Address | None, int]]:
    effective_deadline = (
        _monotonic() + _DEFAULT_TIMEOUT_SECONDS if deadline is None else deadline
    )
    addresses: set[tuple[_Address | None, int]] = set()
    for host, listeners in _own_endpoints():
        if _shared_provider_host(host):
            continue
        try:
            answers = run_before_deadline(
                socket.getaddrinfo,
                (host.strip("[]"), None),
                effective_deadline,
            )
        except TimeoutError:
            if deadline is not None:
                raise
            # Fail closed when a direct storage-endpoint lookup times out.
            addresses.update((None, port) for _, port in listeners)
            continue
        except (OSError, UnicodeError):
            # Fail closed when a configured storage endpoint cannot be resolved:
            # record a wildcard sentinel for its listener ports so outbound
            # fetches to those ports are refused instead of failing open.
            addresses.update((None, port) for _, port in listeners)
            continue
        for answer in answers:
            address = _address_value(answer[4][0])
            if address is None:
                continue
            addresses.update((address, port) for _, port in listeners)
    return addresses


def storage_endpoint_address(
    address: str, port: int, *, deadline: float | None = None
) -> bool:
    """Whether ``(address, port)`` is a configured storage endpoint listener."""
    value = _address_value(address)
    if value is None:
        return False
    endpoints = _storage_endpoint_addresses(deadline=deadline)
    return (value, port) in endpoints or (None, port) in endpoints


def _refusing(
    refuse_address: Callable[[str, int], bool] | None,
    port: int,
    deadline: float | None = None,
) -> Callable[[str], bool] | None:
    if refuse_address is None:
        return None
    if refuse_address is storage_endpoint_address:
        # Resolve storage-endpoint listeners once per hop on the caller thread
        # before entering the resolver pool so lookups stay deadline-bounded
        # without nesting inside _RESOLVER_SLOTS.
        endpoints = _storage_endpoint_addresses(deadline=deadline)

        def _refuse_storage(address: str) -> bool:
            value = _address_value(address)
            if value is None:
                return False
            return (value, port) in endpoints or (None, port) in endpoints

        return _refuse_storage
    return lambda address: refuse_address(address, port)


def _reject_unsafe_ip(ip_str: str, host: str) -> None:
    if classify_ip(ip_str) is IPClass.PUBLIC:
        return
    logger.warning("outbound_fetch_blocked", reason="private_or_internal_ip", host=host)
    raise SsrfBlocked(_BLOCKED_URL_MESSAGE)


def _validated_ips(
    host: str,
    ips: Iterable[str],
    refused: Callable[[str], bool] | None = None,
) -> list[str]:
    """Return all resolved addresses only if every address is allowed."""
    resolved_ips = sorted(set(ips))
    if not resolved_ips:
        logger.warning(
            "outbound_fetch_blocked", reason="no_resolved_addresses", host=host
        )
        raise HostNotResolved(_BLOCKED_URL_MESSAGE)
    for ip_str in resolved_ips:
        _reject_unsafe_ip(ip_str, host)
        if refused is not None and refused(ip_str):
            logger.warning(
                "outbound_fetch_blocked", reason="refused_address", host=host
            )
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
    return resolved_ips


def _resolve_pinned_ip(
    host: str,
    refused: Callable[[str], bool] | None = None,
) -> str:
    """Resolve ``host`` and validate every A/AAAA record. Returns one pinned IP."""
    try:
        infos = socket.getaddrinfo(host, None)
    except UnicodeError:
        logger.warning(
            "outbound_fetch_blocked", reason="invalid_host_encoding", host=host
        )
        raise SsrfBlocked(_BLOCKED_URL_MESSAGE) from None
    except socket.gaierror as e:
        logger.warning(
            "outbound_fetch_blocked",
            reason="host_not_resolved",
            host=host,
            error=str(e),
        )
        raise HostNotResolved(_BLOCKED_URL_MESSAGE) from None
    return _validated_ips(host, (str(info[4][0]) for info in infos), refused)[0]


def _remaining(deadline: float) -> float:
    remaining = deadline - _monotonic()
    if remaining <= 0:
        raise TimeoutError(_DEADLINE_EXCEEDED_MESSAGE)
    return remaining


def _effective_timeout(per_op: object, remaining: float) -> float:
    if isinstance(per_op, int | float) and not isinstance(per_op, bool):
        return min(float(per_op), remaining)
    return remaining


def run_before_deadline(
    function: Callable[..., _T],
    args: tuple[Any, ...],
    deadline: float,
    pool: ThreadPoolExecutor | None = None,
    slots: threading.BoundedSemaphore | None = None,
) -> _T:
    """Return ``function(*args)`` run on ``pool``, or raise TimeoutError at
    ``deadline`` (a monotonic clock value).

    Each call holds one of ``slots`` until ``function`` actually returns, so
    lookups that outlive their caller's deadline cannot pile up unboundedly.
    """
    active_pool = _RESOLVERS if pool is None else pool
    active_slots = _RESOLVER_SLOTS if slots is None else slots
    if not active_slots.acquire(timeout=_remaining(deadline)):
        raise TimeoutError(_DEADLINE_EXCEEDED_MESSAGE)
    try:
        _remaining(deadline)
        future = active_pool.submit(function, *args)
    except BaseException:
        active_slots.release()
        raise
    future.add_done_callback(lambda _: active_slots.release())
    try:
        result = future.result(timeout=_remaining(deadline))
    except TimeoutError:
        future.cancel()
        raise TimeoutError(_DEADLINE_EXCEEDED_MESSAGE) from None
    _remaining(deadline)
    return result


def _resolve_before_deadline(
    host: str,
    deadline: float,
    refused: Callable[[str], bool] | None = None,
) -> str:
    return run_before_deadline(_resolve_pinned_ip, (host, refused), deadline)


class _DeadlineReader(io.RawIOBase):
    """Budget every raw receive, including reads hidden inside HTTP buffering."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock: Any = sock
        self._deadline = deadline
        self._raw: io.RawIOBase = sock.makefile("rb", buffering=0)
        self._timeout: object = sock.gettimeout()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        remaining = _remaining(self._deadline)
        self._sock.settimeout(_effective_timeout(self._timeout, remaining))
        return self._raw.readinto(buffer)

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock: Any = sock
        self._deadline = deadline

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)

    def makefile(self, mode: str, buffering: int | None = None) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError(f"Unsupported socket makefile mode: {mode!r}")
        return io.BufferedReader(_DeadlineReader(self._sock, self._deadline))


class _DeadlineHTTPConnection(urllib3.connection.HTTPConnection):
    def __init__(self, *args: Any, deadline: float, **kwargs: Any) -> None:
        self._deadline = deadline
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        self.timeout = _effective_timeout(self.timeout, _remaining(self._deadline))
        super().connect()

    def _new_conn(self) -> socket.socket:
        sock: socket.socket = super()._new_conn()
        # TCP establishment and TLS negotiation share the same budget.
        try:
            sock.settimeout(
                _effective_timeout(self.timeout, _remaining(self._deadline))
            )
            return sock
        except BaseException:
            sock.close()
            raise

    def send(self, data: Any) -> None:
        sock: Any = self.sock
        if sock is None:
            self.connect()
            sock = self.sock
        # Connection setup (including TLS) has already spent part of the budget.
        if sock is not None:
            sock.settimeout(
                _effective_timeout(self.timeout, _remaining(self._deadline))
            )
        super().send(data)

    def getresponse(self) -> Any:
        _remaining(self._deadline)
        wrapped_sock: Any = _DeadlineSocket(self.sock, self._deadline)
        self.sock = wrapped_sock
        return super().getresponse()


class _DeadlineHTTPSConnection(
    _DeadlineHTTPConnection, urllib3.connection.HTTPSConnection
):
    """Keep urllib3's TLS verification/SNI, sharing only the deadline hooks."""


def configured_ca_locations() -> tuple[str | None, str | None]:
    """CA file or directory for pinned HTTPS pools."""
    if cafile := os.environ.get("SSL_CERT_FILE"):
        return cafile, None
    if capath := os.environ.get("SSL_CERT_DIR"):
        return None, capath
    return certifi.where(), None


def _open_pinned_pool(
    scheme: str,
    pinned_ip: str,
    host: str,
    port: int,
    timeout: float,
) -> urllib3.HTTPConnectionPool:
    if scheme == "https":
        ca_certs, ca_cert_dir = configured_ca_locations()
        tls_host = host.rstrip(".")
        options: dict[str, Any] = {
            "timeout": timeout,
            "retries": False,
            "assert_hostname": tls_host,
            "server_hostname": tls_host,
            "cert_reqs": "CERT_REQUIRED",
            "ca_certs": ca_certs,
            "ca_cert_dir": ca_cert_dir,
        }
        return urllib3.HTTPSConnectionPool(pinned_ip, port=port, **options)
    return urllib3.HTTPConnectionPool(
        pinned_ip, port=port, timeout=timeout, retries=False
    )


def _content_encoding_header(headers: Any) -> str:
    if headers is None:
        return ""
    if isinstance(headers, urllib3.HTTPHeaderDict):
        return str(headers.get("Content-Encoding", "") or "")
    if isinstance(headers, Mapping):
        parts = [
            str(value)
            for key, value in headers.items()
            if str(key).lower() == "content-encoding" and value
        ]
        return ", ".join(parts)
    return str(headers.get("Content-Encoding", "") or "")


def _reject_disallowed_encoding(response: Any, host: str) -> None:
    raw_encoding = _content_encoding_header(response.headers)
    codings = [part.strip().lower() for part in raw_encoding.split(",") if part.strip()]
    if any(coding != "identity" for coding in codings):
        logger.warning(
            "outbound_fetch_blocked",
            reason="disallowed_content_encoding",
            host=host,
            content_encoding=raw_encoding,
        )
        raise SsrfBlocked(_BLOCKED_URL_MESSAGE)


def _redact_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    trimmed = raw.rstrip(".,;:)")
    suffix = raw[len(trimmed) :]
    try:
        parsed = urlsplit(trimmed)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "[redacted-url]" + suffix
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not host:
        return "[redacted-url]" + suffix
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    if parsed.path and parsed.path != "/":
        return f"{scheme}://{authority}/[redacted]{suffix}"
    return f"{scheme}://{authority}{suffix}"


def _redact_transport_error(exc: object) -> str:
    text = str(exc)
    if not text:
        return ""
    text = _URL_RE.sub(_redact_url_match, text)
    return _URLLIB3_PATH_RE.sub(r"\1/[redacted]", text)


def _exchange(
    open_pool: Callable[[], Any],
    scheme: str,
    host: str,
    url: str,
    method: str,
    path: str,
    headers: dict[str, str],
    max_bytes: int,
    deadline: float,
) -> SsrfResponse:
    _remaining(deadline)
    pool = open_pool()
    response: Any = None
    try:
        _remaining(deadline)
        pool.ConnectionCls = (
            _DeadlineHTTPSConnection if scheme == "https" else _DeadlineHTTPConnection
        )
        if isinstance(getattr(pool, "conn_kw", None), dict):
            pool.conn_kw["deadline"] = deadline
        response = pool.request(
            method,
            path,
            headers=headers,
            redirect=False,
            preload_content=False,
        )
        _remaining(deadline)
        content = b""
        if method != "HEAD" and 200 <= response.status < 300:
            _reject_disallowed_encoding(response, host)
            buffer = bytearray()
            for chunk in response.stream(64 * 1024, decode_content=False):
                _remaining(deadline)
                buffer.extend(chunk)
                if len(buffer) > max_bytes:
                    raise BodyTooLarge(f"URL body exceeds {max_bytes} byte limit.")
            content = bytes(buffer)
        _remaining(deadline)
        return SsrfResponse(response.status, response.headers, content, url)
    except urllib3.exceptions.HTTPError as e:
        _remaining(deadline)
        logger.warning(
            "outbound_fetch_transport_error",
            host=host,
            error_type=type(e).__name__,
            error=_redact_transport_error(e),
        )
        raise FetchError(_FETCH_FAILED_MESSAGE) from None
    finally:
        if response is not None:
            response.close()
            response.release_conn()
        pool.close()


def safe_fetch(
    url: str,
    *,
    method: str = "GET",
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    total_timeout: float | None = None,
    deadline: float | None = None,
    max_bytes: int = _DEFAULT_MAX_BODY_BYTES,
    headers: Mapping[str, str] | None = None,
    allowed_ports: Collection[int] | None = None,
    follow_redirects: bool = True,
    refuse_address: Callable[[str, int], bool] | None = storage_endpoint_address,
) -> SsrfResponse:
    """Fetch ``url`` with outbound address checks, IP pinning, and a time budget.

    Validates every hop against ``classify_ip`` (public addresses only) and
    ``refuse_address(address, port)`` (configured storage endpoints by
    default), connects directly to the validated IP without environment
    proxies, re-validates every redirect hop, declines responses with any
    ``Content-Encoding`` other than ``identity`` without decoding, caps the
    response body at ``max_bytes``, and bounds DNS lookups, connection setup,
    headers, body reads, and redirect hops under one monotonic deadline.

    Port policy: ``allowed_ports`` defaults to ``None``, permitting any valid
    port (1-65535) on a public address other than configured storage-endpoint
    listeners; callers may pass an explicit ``allowed_ports`` collection
    (for example ``{80, 443}``) to restrict ports further.
    """
    if method not in ("GET", "HEAD"):
        raise ValueError("Method must be GET or HEAD.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive.")
    if deadline is not None and not math.isfinite(deadline):
        raise ValueError("deadline must be finite.")
    if total_timeout is not None:
        if not math.isfinite(total_timeout) or total_timeout <= 0:
            raise ValueError("total_timeout must be finite and positive.")
        relative_deadline = _monotonic() + total_timeout
        effective_deadline = (
            relative_deadline if deadline is None else min(deadline, relative_deadline)
        )
    elif deadline is not None:
        effective_deadline = deadline
    else:
        effective_deadline = _monotonic() + max(
            float(timeout), _DEFAULT_TOTAL_TIMEOUT_SECONDS
        )

    current_url = url
    caller_headers = dict(headers) if headers is not None else {}
    try:
        origin_host = urlparse(url).hostname
    except ValueError:
        logger.warning("outbound_fetch_blocked", reason="invalid_url")
        raise SsrfBlocked(_BLOCKED_URL_MESSAGE) from None

    for _ in range(_MAX_REDIRECTS):
        _remaining(effective_deadline)
        if (
            any(ord(char) < 32 or ord(char) == 127 for char in current_url)
            or "\\" in current_url
        ):
            logger.warning("outbound_fetch_blocked", reason="invalid_url_characters")
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
        try:
            parsed = urlparse(current_url)
        except ValueError:
            logger.warning("outbound_fetch_blocked", reason="invalid_url")
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE) from None
        if parsed.username is not None or parsed.password is not None:
            logger.warning("outbound_fetch_blocked", reason="credentials_not_allowed")
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
        if parsed.scheme not in ("http", "https"):
            logger.warning(
                "outbound_fetch_blocked",
                reason="unsupported_scheme",
                scheme=parsed.scheme,
            )
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
        host = parsed.hostname
        if not host:
            logger.warning("outbound_fetch_blocked", reason="missing_host")
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
        if host.rstrip(".").lower() in METADATA_HOSTNAMES:
            logger.warning(
                "outbound_fetch_blocked", reason="metadata_hostname", host=host
            )
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
        try:
            named_port = parsed.port
        except ValueError:
            logger.warning("outbound_fetch_blocked", reason="invalid_port", host=host)
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE) from None
        if named_port == 0:
            logger.warning("outbound_fetch_blocked", reason="invalid_port", host=host)
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
        port = named_port or (443 if parsed.scheme == "https" else 80)
        if allowed_ports is not None and port not in allowed_ports:
            logger.warning(
                "outbound_fetch_blocked",
                reason="disallowed_port",
                host=host,
                port=port,
            )
            raise SsrfBlocked(_BLOCKED_URL_MESSAGE)

        pinned_ip = _resolve_before_deadline(
            host,
            effective_deadline,
            _refusing(refuse_address, port, effective_deadline),
        )
        hop_timeout = _effective_timeout(timeout, _remaining(effective_deadline))

        split = urlsplit(current_url)
        path = split.path or "/"
        if split.query:
            path = f"{path}?{split.query}"

        default_port = 443 if parsed.scheme == "https" else 80
        authority_host = f"[{host}]" if ":" in host else host
        host_header = (
            authority_host if port == default_port else f"{authority_host}:{port}"
        )

        hop_headers: dict[str, str] = {}
        for key, value in caller_headers.items():
            lower_key = key.lower()
            if lower_key in ("host", "accept-encoding"):
                continue
            if host != origin_host and lower_key in _SENSITIVE_HEADERS:
                continue
            hop_headers[key] = value

        answer = _exchange(
            partial(
                _open_pinned_pool,
                parsed.scheme,
                pinned_ip,
                host,
                port,
                hop_timeout,
            ),
            parsed.scheme,
            host,
            current_url,
            method,
            path,
            {**hop_headers, "Host": host_header, "Accept-Encoding": "identity"},
            max_bytes,
            effective_deadline,
        )
        if answer.status_code in (301, 302, 303, 307, 308) and follow_redirects:
            location = (answer.headers.get("Location") or "").strip()
            if not location:
                raise ValueError("Redirect with no Location header.")
            current_url = urljoin(current_url, location)
            if not is_valid_url(current_url):
                logger.warning(
                    "outbound_fetch_blocked", reason="invalid_redirect_target"
                )
                raise SsrfBlocked(_BLOCKED_URL_MESSAGE)
            continue
        return answer

    raise ValueError("Too many redirects.")
