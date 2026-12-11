"""Outbound URL fetch guard for the standalone model-serving service.

Validates every hop against the same IP classification rules as
``tfc.utils.ssrf_guard`` (private, loopback, link-local, metadata, and
embedded IPv4-in-IPv6 addresses) and refuses configured storage endpoint
addresses (``MINIO_URL``, ``S3_ENDPOINT_URL``, ``S3_ENDPOINT``), pinning
each connection to the validated address without environment proxies.
"""

import enum
import ipaddress
import os
import socket
from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import partial
from typing import Any, Self
from urllib.parse import SplitResult, urljoin, urlparse, urlsplit

import certifi
import idna
import urllib3

_MAX_REDIRECTS = 5
_DEFAULT_TIMEOUT_SECONDS = 10.0
_DEFAULT_MAX_BODY_BYTES = 50 * 1024 * 1024
MAX_IMAGE_FILE_SIZE = 50 * 1024 * 1024
MAX_AUDIO_FILE_SIZE = 50 * 1024 * 1024

_MINIO_URL_DEFAULT = "http://localhost:9005"
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
_ENDPOINT_ERROR = "Storage endpoint must be a host[:port] or an HTTP(S) URL"
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})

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

    def __exit__(self, *exc_info: object) -> bool:
        return False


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


def _shared_provider_host(host: str) -> bool:
    """Shared cloud storage hosts serve every customer's buckets."""
    if host in ("amazonaws.com", "storage.googleapis.com"):
        return True
    return host.endswith(".amazonaws.com")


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


def _storage_endpoint_addresses() -> set[tuple[_Address, int]]:
    addresses: set[tuple[_Address, int]] = set()
    for host, listeners in _own_endpoints():
        if _shared_provider_host(host):
            continue
        try:
            answers = socket.getaddrinfo(host.strip("[]"), None)
        except (OSError, UnicodeError):
            continue
        for answer in answers:
            address = _address_value(answer[4][0])
            if address is None:
                continue
            addresses.update((address, port) for _, port in listeners)
    return addresses


def storage_endpoint_address(address: str, port: int) -> bool:
    """Whether ``(address, port)`` is a configured storage endpoint listener."""
    value = _address_value(address)
    if value is None:
        return False
    return (value, port) in _storage_endpoint_addresses()


def _refusing(
    refuse_address: Callable[[str, int], bool] | None,
    port: int,
) -> Callable[[str], bool] | None:
    if refuse_address is None:
        return None
    return lambda address: refuse_address(address, port)


def _reject_unsafe_ip(ip_str: str, host: str) -> None:
    if classify_ip(ip_str) is IPClass.PUBLIC:
        return
    raise SsrfBlocked(f"URL host '{host}' resolves to a private/internal address.")


def _validated_ips(
    host: str,
    ips: Iterable[str],
    refused: Callable[[str], bool] | None = None,
) -> list[str]:
    """Return all resolved addresses only if every address is allowed."""
    resolved_ips = sorted(set(ips))
    if not resolved_ips:
        raise HostNotResolved(f"Cannot resolve URL host '{host}'.")
    for ip_str in resolved_ips:
        _reject_unsafe_ip(ip_str, host)
        if refused is not None and refused(ip_str):
            raise SsrfBlocked(f"URL host '{host}' resolves to a refused address.")
    return resolved_ips


def _resolve_pinned_ip(
    host: str,
    refused: Callable[[str], bool] | None = None,
) -> str:
    """Resolve ``host`` and validate every A/AAAA record. Returns one pinned IP."""
    try:
        infos = socket.getaddrinfo(host, None)
    except UnicodeError:
        raise SsrfBlocked("Cannot encode the URL host for lookup.") from None
    except socket.gaierror as e:
        raise HostNotResolved(f"Cannot resolve URL host '{host}': {e}") from None
    return _validated_ips(host, (str(info[4][0]) for info in infos), refused)[0]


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


def _exchange(
    open_pool: Callable[[], Any],
    url: str,
    method: str,
    path: str,
    headers: dict[str, str],
    max_bytes: int,
) -> SsrfResponse:
    pool = open_pool()
    response: Any = None
    try:
        response = pool.request(
            method,
            path,
            headers=headers,
            redirect=False,
            preload_content=False,
        )
        content = b""
        if method != "HEAD" and 200 <= response.status < 300:
            buffer = bytearray()
            for chunk in response.stream(64 * 1024):
                buffer.extend(chunk)
                if len(buffer) > max_bytes:
                    raise BodyTooLarge(f"URL body exceeds {max_bytes} byte limit.")
            content = bytes(buffer)
        return SsrfResponse(response.status, response.headers, content, url)
    except urllib3.exceptions.HTTPError as e:
        raise FetchError(f"Cannot access URL: {e}") from None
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
    max_bytes: int = _DEFAULT_MAX_BODY_BYTES,
    headers: Mapping[str, str] | None = None,
    follow_redirects: bool = True,
    refuse_address: Callable[[str, int], bool] | None = storage_endpoint_address,
) -> SsrfResponse:
    """Fetch ``url`` with outbound address checks and IP pinning.

    Validates every hop against ``classify_ip`` (public addresses only) and
    ``refuse_address(address, port)`` (configured storage endpoints by
    default), connects directly to the validated IP without environment
    proxies, re-validates every redirect hop, and caps the response body at
    ``max_bytes``.
    """
    if method not in ("GET", "HEAD"):
        raise ValueError("Method must be GET or HEAD.")
    current_url = url
    caller_headers = dict(headers) if headers is not None else {}
    try:
        origin_host = urlparse(url).hostname
    except ValueError:
        raise SsrfBlocked("Invalid URL.") from None

    for _ in range(_MAX_REDIRECTS):
        if (
            any(ord(char) < 32 or ord(char) == 127 for char in current_url)
            or "\\" in current_url
        ):
            raise SsrfBlocked("Invalid URL characters.")
        try:
            parsed = urlparse(current_url)
        except ValueError:
            raise SsrfBlocked("Invalid URL.") from None
        if parsed.username is not None or parsed.password is not None:
            raise SsrfBlocked("URL credentials are not allowed.")
        if parsed.scheme not in ("http", "https"):
            raise SsrfBlocked(f"Unsupported URL scheme: '{parsed.scheme}'.")
        host = parsed.hostname
        if not host:
            raise SsrfBlocked("Invalid URL: missing host.")
        if host.rstrip(".").lower() in METADATA_HOSTNAMES:
            raise SsrfBlocked(f"URL host '{host}' resolves to a metadata address.")
        try:
            named_port = parsed.port
        except ValueError:
            raise SsrfBlocked("URL port is not valid.") from None
        if named_port == 0:
            raise SsrfBlocked("URL port is not valid.")
        port = named_port or (443 if parsed.scheme == "https" else 80)

        pinned_ip = _resolve_pinned_ip(host, _refusing(refuse_address, port))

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
            if lower_key == "host":
                continue
            if host != origin_host and lower_key in _SENSITIVE_HEADERS:
                continue
            hop_headers[key] = value

        answer = _exchange(
            partial(_open_pinned_pool, parsed.scheme, pinned_ip, host, port, timeout),
            current_url,
            method,
            path,
            {**hop_headers, "Host": host_header},
            max_bytes,
        )
        if answer.status_code in (301, 302, 303, 307, 308) and follow_redirects:
            location = (answer.headers.get("Location") or "").strip()
            if not location:
                raise ValueError("Redirect with no Location header.")
            current_url = urljoin(current_url, location)
            if not is_valid_url(current_url):
                raise SsrfBlocked("Redirect target is not a valid URL.")
            continue
        return answer

    raise ValueError("Too many redirects.")
