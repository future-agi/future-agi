import ipaddress
import os
import socket
from typing import Any
from urllib.parse import urlparse

import requests as http_requests
import structlog
from requests.utils import prepend_scheme_if_needed, select_proxy
from urllib3.exceptions import LocationValueError

from tfc.utils.ssrf_guard import METADATA_HOSTNAMES, IPClass, classify_ip

logger = structlog.get_logger(__name__)

BLOCKED_PORTS = {22, 25, 2375, 2376, 2379, 3306, 5432, 6379, 9000, 9200, 11211, 27017}
WEBHOOK_PRIVATE_URL_ERROR = "Webhook URL cannot point to internal or private addresses"
SMTP_PRIVATE_HOST_ERROR = "SMTP host cannot point to internal or private addresses"

# Lets provider base URLs point at private and LAN addresses (a local Ollama
# or vLLM, a service on the Docker network) for model discovery and saving
# providers here. The gateway reads the same variable for the requests
# themselves. Off by default: on a shared deployment it would let any org reach
# internal hosts.
ALLOW_PRIVATE_PROVIDER_URLS_ENV = "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS"

PROVIDER_URL_ERROR = (
    "Invalid base URL: it must be an http(s) URL whose host resolves, and "
    "loopback, link-local and cloud metadata addresses are never allowed"
)
# Saving accepts a host that does not resolve here, so this one does not ask
# for that.
PROVIDER_SAVE_URL_ERROR = (
    "Invalid base URL: it must be an http(s) URL, and loopback, link-local and "
    "cloud metadata addresses are never allowed"
)
PROVIDER_PRIVATE_URL_ERROR = (
    "Base URL points to a private network address, which is refused by "
    "default. A self-hosted deployment can allow private/LAN provider URLs by "
    f"setting {ALLOW_PRIVATE_PROVIDER_URLS_ENV}=true on the backend and the "
    "gateway."
)


def private_provider_urls_allowed() -> bool:
    return os.environ.get(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "").strip().lower() in (
        "1",
        "t",
        "true",
    )


def _checked_addresses(
    url: str,
    message: str,
    exception_cls: type[Exception],
    *,
    allow_private: bool = False,
    private_message: str | None = None,
    allow_unresolvable: bool = False,
) -> list[str]:
    """Resolve ``url``'s host once and return its addresses, all of them allowed.

    Raises unless every address the host resolves to may be called. Loopback,
    link-local, metadata, multicast and unspecified addresses always raise
    ``message``. Private/LAN addresses raise ``private_message`` (or
    ``message``) unless ``allow_private``. A host that does not resolve raises
    ``message``, or returns no addresses when ``allow_unresolvable``.
    """
    parsed = urlparse(url)
    hostname = parsed.hostname
    port = parsed.port
    scheme = parsed.scheme.lower()

    if not hostname or scheme not in ("http", "https"):
        raise exception_cls(message)

    if port and port in BLOCKED_PORTS:
        raise exception_cls(message)

    if hostname.rstrip(".").lower() in METADATA_HOSTNAMES:
        raise exception_cls(message)

    try:
        resolved = socket.getaddrinfo(
            hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM
        )
    except socket.gaierror:
        if allow_unresolvable:
            return []
        raise exception_cls(message) from None

    addresses: list[str] = []
    for _, _, _, _, sockaddr in resolved:
        address = str(sockaddr[0])
        ip_class = classify_ip(address)
        if ip_class is IPClass.NEVER:
            raise exception_cls(message)
        if ip_class is IPClass.PRIVATE and not allow_private:
            raise exception_cls(private_message or message)
        addresses.append(address)
    return addresses


def _raise_if_unsafe_url(
    url: str,
    message: str,
    exception_cls: type[Exception],
    *,
    allow_private: bool = False,
    private_message: str | None = None,
    allow_unresolvable: bool = False,
) -> None:
    """Raise unless every address ``url``'s host resolves to may be called
    (see ``_checked_addresses``)."""
    _checked_addresses(
        url,
        message,
        exception_cls,
        allow_private=allow_private,
        private_message=private_message,
        allow_unresolvable=allow_unresolvable,
    )


MCP_A2A_URL_ERROR = (
    "Upstream URL must be an http(s) URL and cannot point to a private, "
    "loopback, link-local, or cloud metadata address"
)


def _parse_literal_ip(hostname: str) -> str | None:
    """Return canonical IP string if hostname is an IP literal (including
    IPv4-mapped IPv6 or decimal/octal/hex IPv4), else None."""
    bare = hostname.strip("[]")
    try:
        return str(ipaddress.ip_address(bare))
    except ValueError:
        pass
    # Handle integer/decimal/hex/octal IPv4 notations (e.g. 2852039166).
    try:
        packed = socket.inet_aton(bare)
        return socket.inet_ntoa(packed)
    except OSError:
        return None


def ensure_mcp_or_a2a_upstream_url_allowed(
    url: str, *, label: str = "Upstream URL"
) -> None:
    """Validate an MCP server or A2A agent upstream URL at save time.

    Rejects non-http(s) schemes, blocked internal service ports, localhost and
    cloud metadata hostnames, IP literals in private/loopback/link-local/metadata
    ranges (including IPv4-mapped IPv6 and decimal IPv4), and any DNS host that
    resolves to one or more non-public IP addresses (including dual-A-record
    responses). Unresolvable non-localhost/non-metadata hostnames are permitted
    at save time because outbound connections enforce dial-time egress checks.
    """
    suffix = MCP_A2A_URL_ERROR.removeprefix("Upstream URL ")
    error_message = f"{label} {suffix}"
    if not isinstance(url, str) or not url.strip():
        raise ValueError(error_message)
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        raise ValueError(error_message) from None

    hostname = (parsed.hostname or "").rstrip(".").lower()
    scheme = parsed.scheme.lower()
    if not hostname or scheme not in ("http", "https"):
        raise ValueError(error_message)
    if port and port in BLOCKED_PORTS:
        raise ValueError(error_message)
    if (
        hostname == "localhost"
        or hostname.endswith(".localhost")
        or hostname == "localhost.localdomain"
        or hostname in METADATA_HOSTNAMES
    ):
        raise ValueError(error_message)

    literal = _parse_literal_ip(hostname)
    if literal is not None:
        if classify_ip(literal) is not IPClass.PUBLIC:
            raise ValueError(error_message)
        return

    try:
        resolved = socket.getaddrinfo(
            hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM
        )
    except socket.gaierror:
        return

    for _, _, _, _, sockaddr in resolved:
        address = str(sockaddr[0])
        if classify_ip(address) is not IPClass.PUBLIC:
            raise ValueError(error_message)


def ensure_public_http_url(
    url: str,
    error_message: str,
    *,
    allow_private: bool = False,
    private_message: str | None = None,
    allow_unresolvable: bool = False,
) -> None:
    _raise_if_unsafe_url(
        url,
        error_message,
        ValueError,
        allow_private=allow_private,
        private_message=private_message,
        allow_unresolvable=allow_unresolvable,
    )


def resolve_public_smtp_target(
    host: Any,
    port: Any = 587,
    error_message: str = SMTP_PRIVATE_HOST_ERROR,
) -> tuple[str, int, list[str]]:
    """Validate an SMTP host and port under the webhook private-network policy.

    Returns ``(clean_host, port_int, addresses)`` where every resolved IP is
    public and ``port_int`` is in ``1..65535`` and not in ``BLOCKED_PORTS``.
    """
    if not isinstance(host, str):
        raise ValueError(error_message)

    clean_host = host.strip()
    if not clean_host:
        raise ValueError(error_message)

    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
        try:
            ipaddress.IPv6Address(clean_host)
        except ValueError:
            raise ValueError(error_message) from None

    if any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "/?#@\\[]%"
        for ch in clean_host
    ):
        raise ValueError(error_message)

    if ":" in clean_host:
        try:
            ipaddress.IPv6Address(clean_host)
        except ValueError:
            raise ValueError(error_message) from None

    if port is None:
        port_int = 587
    elif isinstance(port, bool):
        raise ValueError(error_message)
    elif isinstance(port, int):
        port_int = port
    elif isinstance(port, str):
        stripped_port = port.strip()
        if not stripped_port.isascii() or not stripped_port.isdigit():
            raise ValueError(error_message)
        port_int = int(stripped_port)
    else:
        raise ValueError(error_message)

    if port_int < 1 or port_int > 65535:
        raise ValueError(error_message)

    authority = f"[{clean_host}]" if ":" in clean_host else clean_host
    try:
        addresses = _checked_addresses(
            f"http://{authority}:{port_int}",
            error_message,
            ValueError,
            allow_private=False,
        )
    except ValueError:
        raise ValueError(error_message) from None

    if not addresses:
        raise ValueError(error_message)
    return clean_host, port_int, addresses


def ensure_public_smtp_host_port(
    host: Any,
    port: Any = 587,
    error_message: str = SMTP_PRIVATE_HOST_ERROR,
) -> tuple[str, int]:
    """Raise ``ValueError`` unless ``(host, port)`` passes the public SMTP policy."""
    clean_host, port_int, _ = resolve_public_smtp_target(
        host,
        port,
        error_message=error_message,
    )
    return clean_host, port_int


def ensure_provider_base_url_allowed(
    base_url: str, *, saved_base_url: str | None = None
) -> None:
    """Raise ``ValueError`` if a provider may not be saved with ``base_url``.

    Checked on model discovery's terms, which are close to the gateway's (not
    identical: this also refuses some ports and reserved ranges the gateway
    lets through), so a provider whose every request would be refused is not
    saved. Empty means the provider's default endpoint. A host that does not
    resolve from here passes: the gateway checks it again on every request, and
    saving should not depend on this container's DNS. An unchanged saved base
    URL passes too, so rows saved earlier (or while the opt-in was on) can
    still be edited.
    """
    if not base_url:
        return
    if not isinstance(base_url, str):
        raise ValueError(PROVIDER_SAVE_URL_ERROR)
    if saved_base_url and base_url.rstrip("/") == saved_base_url.rstrip("/"):
        return
    _raise_if_unsafe_url(
        base_url,
        PROVIDER_SAVE_URL_ERROR,
        ValueError,
        allow_private=private_provider_urls_allowed(),
        private_message=PROVIDER_PRIVATE_URL_ERROR,
        allow_unresolvable=True,
    )


def _host_header(url: str) -> str | None:
    """The Host header for ``url``: IPv6 literals bracketed, the port only when
    it is not the scheme's default."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").rstrip(".")
    if not host:
        return None
    authority = f"[{host}]" if ":" in host else host
    port = parsed.port
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    if port is None or port == default_port:
        return authority
    return f"{authority}:{port}"


def _normalised_proxy(proxy: str) -> str:
    """``proxy`` as requests uses it: a value without a scheme is read as http.

    A value urllib3 cannot parse is returned unchanged and classified as written;
    where the proxy is kept, requests then rejects it."""
    try:
        normalised: str = prepend_scheme_if_needed(proxy, "http")
    except LocationValueError:
        return proxy
    return normalised


def _proxy_keeps_checked_address(url: str, proxies: Any) -> bool:
    """Whether the proxy that requests picks for ``url`` (if any) connects on to
    the address the pool is pinned to.

    An https URL goes through a CONNECT tunnel whose target is the pool's host,
    and a SOCKS proxy connects to the pool's host too: both reach the checked
    address. A forwarding proxy for a plain http URL is handed the URL and
    looks the name up itself, so it does not. A proxy value without a scheme is
    read as http, as requests reads it, whatever its host name starts with.
    """
    proxy = select_proxy(url, proxies or {})
    if not proxy:
        return False
    if urlparse(url).scheme.lower() == "https":
        return True
    return urlparse(_normalised_proxy(proxy)).scheme.lower().startswith("socks")


def build_ssrf_safe_session(
    connect_error_message: str, *, allow_private: bool = False
) -> http_requests.Session:
    """A session that connects only to an address it has just checked.

    Every request, and every redirect hop, resolves its host once, raises
    ``ConnectionError(connect_error_message)`` unless each address passes
    ``_checked_addresses``, and connects to the first of those addresses, so a
    later DNS answer cannot change where the connection goes. The Host header,
    TLS SNI and certificate verification keep the URL's host name.

    Proxies from the environment (``HTTPS_PROXY``, ``ALL_PROXY``, ``NO_PROXY``)
    apply as requests decides, when the proxy reaches the checked address: an
    https URL is tunnelled with CONNECT to that address (so the proxy sees the
    IP address, not the name), and a SOCKS proxy connects to it. A plain http
    URL is never handed to a forwarding proxy, which would look the name up
    itself: it connects directly, and a warning names the skipped proxy's host.
    """

    class _PinnedAddressAdapter(http_requests.adapters.HTTPAdapter):
        def build_connection_pool_key_attributes(
            self,
            request: http_requests.PreparedRequest,
            verify: Any,
            cert: Any = None,
        ) -> Any:
            attributes: Any = super().build_connection_pool_key_attributes(
                request, verify, cert
            )
            host_params: dict[str, Any] = dict(attributes[0])
            pool_kwargs: dict[str, Any] = dict(attributes[1])
            addresses = _checked_addresses(
                request.url or "",
                connect_error_message,
                ConnectionError,
                allow_private=allow_private,
            )
            if not addresses:
                raise ConnectionError(connect_error_message)
            # As urllib3 does, TLS uses the name without a trailing dot.
            host = str(host_params["host"]).rstrip(".")
            # Same shape as the shared pinned-pool helper: the pool connects to
            # the checked address, and TLS sends and verifies the host name.
            # IPv6 bracketed, as requests passes it: a proxy tunnel's CONNECT
            # target is built from it.
            address = addresses[0]
            host_params["host"] = f"[{address}]" if ":" in address else address
            if host_params["scheme"] == "https":
                pool_kwargs["server_hostname"] = host
                pool_kwargs["assert_hostname"] = host
            return host_params, pool_kwargs

        def send(self, request, **kwargs):
            # Redirect hops are built from the caller's request, so the Host
            # header goes on a copy and never reaches the next hop.
            request = request.copy()
            host_header = _host_header(request.url)
            if host_header and "Host" not in request.headers:
                request.headers["Host"] = host_header
            # A tunnel or SOCKS proxy gets its credentials from the proxy URL,
            # and a direct connection has no proxy, so redirect handling's
            # copy in the request headers would only reach the destination.
            request.headers.pop("Proxy-Authorization", None)
            proxies = kwargs.get("proxies")
            if not _proxy_keeps_checked_address(request.url, proxies):
                skipped_proxy = select_proxy(request.url, proxies or {})
                if skipped_proxy:
                    # Says why a configured proxy was not used. Only the
                    # proxy's host: its URL, and the request's, can carry
                    # credentials.
                    logger.warning(
                        "forwarding_proxy_skipped_for_http_url",
                        proxy_host=urlparse(_normalised_proxy(skipped_proxy)).hostname,
                    )
                kwargs["proxies"] = {}
            return super().send(request, **kwargs)

    session = http_requests.Session()
    adapter = _PinnedAddressAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


# --- Gateway V2 additive helpers ---
SMTP_HOST_ERROR = (
    "Invalid SMTP host: loopback, link-local and cloud metadata addresses, and "
    "database ports, are never allowed"
)

SMTP_PRIVATE_HOST_ERROR = (
    "SMTP host points to a private network address, which is refused by "
    "default. A self-hosted deployment can allow a private/LAN SMTP host by "
    f"setting {ALLOW_PRIVATE_PROVIDER_URLS_ENV}=true on the backend."
)


def _port_number(port) -> int | None:
    """``port`` as an int when it is one (or all digits), else None."""
    if isinstance(port, bool):
        return None
    if isinstance(port, int):
        return port
    if isinstance(port, str) and port.strip().isdigit():
        return int(port.strip())
    return None


def smtp_connect_addresses(host: str, port=None) -> list[str]:
    """The addresses an SMTP connection to ``host`` may open, in the
    resolver's order: ``host`` is resolved once and every address checked on
    ``ensure_smtp_host_allowed``'s terms (one that does not resolve is refused
    here). The caller tries them in this order and never resolves the name
    again (email_sender._PinnedSMTP), so every address connected to is an
    address checked. Raises ``ValueError``."""
    if not isinstance(host, str) or not host.strip():
        raise ValueError(SMTP_HOST_ERROR)
    return _checked_addresses(  # type: ignore[misc]
        host.strip(),
        _port_number(port),  # type: ignore[arg-type]
        SMTP_HOST_ERROR,  # type: ignore[arg-type]
        ValueError,  # type: ignore[arg-type]
        allow_private=private_provider_urls_allowed(),
        private_message=SMTP_PRIVATE_HOST_ERROR,
    )
