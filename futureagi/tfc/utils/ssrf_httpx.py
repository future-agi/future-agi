"""httpx clients whose every connection goes only to an address that was checked.

For callers that need a real HTTP client (sessions, JSON-RPC over HTTP, OAuth
endpoints) to a URL someone else supplied. Each new TCP connection resolves the
host, refuses it unless every A/AAAA record is allowed (see
``tfc.utils.ssrf_guard.classify_ip``), and connects only to addresses validated
from that one answer, so a second DNS answer cannot redirect it. TLS still
verifies and sends SNI for the
URL's hostname. Redirects are not followed unless the caller asks, and then
every hop's connection goes through the same check. Proxies from the
environment are ignored, because a proxy would make the checked address
irrelevant.
"""

import ipaddress
import os
import socket
import ssl
import time
from collections.abc import Callable
from urllib.parse import urlparse

import anyio
import httpcore
import httpx

from tfc.utils.ssrf_guard import (
    MAX_CONNECT_CANDIDATES,
    METADATA_HOSTNAMES,
    CheckedAddress,
    HostNotResolved,
    SsrfBlocked,
    _reject_unsafe_ip,
    _resolve_pinned_ip,
    _validated_ips,
    checked_addresses,
)

# Names that only resolve inside a deployment: Kubernetes service names,
# provider-internal zones, mDNS. A single-label name ("redis", "backend") is
# resolved through the cluster's search domains, so it is internal too.
_INTERNAL_SUFFIXES = (".internal", ".svc", ".cluster.local", ".local", ".localdomain")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def refuse_internal_name(host: str, *, allow_private: bool = False) -> None:
    """Raise ``SsrfBlocked`` for host names that can only reach internal services.

    ``localhost`` and the provider-reserved names in ``METADATA_HOSTNAMES`` are
    always refused. Internal suffixes and
    single-label names are refused unless ``allow_private`` (an operator's
    opt-in for private targets). IP literals are left to the address check.
    """
    name = host.rstrip(".").lower()
    if not name:
        raise SsrfBlocked("URL host is missing.")
    if _is_ip_literal(name):
        return
    if name in METADATA_HOSTNAMES or name == "localhost" or name.endswith(".localhost"):
        raise SsrfBlocked(f"URL host '{host}' is not allowed.")
    if allow_private:
        return
    if "." not in name or name.endswith(_INTERNAL_SUFFIXES):
        raise SsrfBlocked(f"URL host '{host}' is an internal name.")


def _checked_literal(host: str, allow_private: bool) -> str | None:
    refuse_internal_name(host, allow_private=allow_private)
    literal = host.strip("[]")
    if _is_ip_literal(literal):
        _reject_unsafe_ip(literal, host, allow_private)
        return literal
    return None


def _reject_refused_ips(
    host: str,
    addresses: list[str],
    refuse_address: Callable[[str, int], bool] | None,
    port: int | None,
) -> list[str]:
    if refuse_address is None:
        return addresses
    if port is None:
        raise ValueError("port is required when refuse_address is provided.")
    for address in addresses:
        if refuse_address(address, port):
            raise SsrfBlocked(f"URL host '{host}' resolves to a refused address.")
    return addresses


def pinned_address(
    host: str,
    *,
    allow_private: bool = False,
    refuse_address: Callable[[str, int], bool] | None = None,
    port: int | None = None,
) -> str:
    """The address to connect to for ``host``, after every check."""
    if refuse_address is not None and port is None:
        raise ValueError("port is required when refuse_address is provided.")
    if literal := _checked_literal(host, allow_private):
        return _reject_refused_ips(host, [literal], refuse_address, port)[0]
    if refuse_address is not None:
        try:
            infos = socket.getaddrinfo(host, None)
        except UnicodeError:
            raise SsrfBlocked("Cannot encode the URL host for lookup.") from None
        except socket.gaierror as exc:
            raise HostNotResolved(f"Cannot resolve URL host '{host}': {exc}") from None
        addresses = _validated_ips(
            host, (str(info[4][0]) for info in infos), allow_private
        )
        checked = _reject_refused_ips(host, addresses, refuse_address, port)
        pinned = CheckedAddress(checked[0])
        pinned.addresses = tuple(checked)
        return pinned
    if allow_private:
        return _resolve_pinned_ip(host, True)
    return _resolve_pinned_ip(host)


async def _async_pinned_addresses(
    host: str,
    allow_private: bool,
    *,
    refuse_address: Callable[[str, int], bool] | None = None,
    port: int | None = None,
) -> list[str]:
    if refuse_address is not None and port is None:
        raise ValueError("port is required when refuse_address is provided.")
    if literal := _checked_literal(host, allow_private):
        return _reject_refused_ips(host, [literal], refuse_address, port)
    try:
        infos = await anyio.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise HostNotResolved(f"Cannot resolve URL host '{host}': {exc}") from None
    addresses = _validated_ips(host, (str(info[4][0]) for info in infos), allow_private)
    return _reject_refused_ips(host, addresses, refuse_address, port)


def check_outbound_url(
    url: str,
    *,
    allow_private: bool = False,
    allow_unresolvable: bool = False,
    refuse_address: Callable[[str, int], bool] | None = None,
) -> None:
    """Raise ``SsrfBlocked`` unless ``url`` is an http(s) URL this module would
    connect to. ``allow_unresolvable`` accepts a name that does not resolve
    here (for saving a URL; the connection is checked again every time)."""
    if not isinstance(url, str):
        raise SsrfBlocked("URL must be a string.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SsrfBlocked("URL must use http or https.")
    if parsed.username is not None or parsed.password is not None:
        raise SsrfBlocked("URL credentials are not allowed.")
    host = parsed.hostname
    if not host:
        raise SsrfBlocked("URL host is missing.")
    try:
        named_port = parsed.port
    except ValueError:
        raise SsrfBlocked("URL port is invalid.") from None
    if named_port == 0:
        raise SsrfBlocked("URL port is invalid.")
    port = named_port or (443 if parsed.scheme == "https" else 80)
    refuse_internal_name(host, allow_private=allow_private)
    try:
        if refuse_address is not None:
            pinned_address(
                host,
                allow_private=allow_private,
                refuse_address=refuse_address,
                port=port,
            )
        else:
            pinned_address(host, allow_private=allow_private)
    except SsrfBlocked as exc:
        if allow_unresolvable and str(exc).startswith("Cannot resolve URL host"):
            return
        raise


def _dial_plan(address: str, timeout):
    """``(address, connect timeout)`` for up to ``MAX_CONNECT_CANDIDATES`` of
    the checked addresses, in turn. All attempts share the caller's one
    connect budget; a later address is only dialled while some of it is left.
    The host is never looked up again."""
    deadline = None if timeout is None else time.monotonic() + timeout
    candidates = checked_addresses(address)[:MAX_CONNECT_CANDIDATES]
    for index, candidate in enumerate(candidates):
        if index and deadline is not None:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return
        yield candidate, timeout


class _PinnedBackend(httpcore.NetworkBackend):
    def __init__(
        self,
        allow_private: bool,
        refuse_address: Callable[[str, int], bool] | None = None,
    ):
        self._inner = httpcore.SyncBackend()
        self._allow_private = allow_private
        self._refuse_address = refuse_address

    def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        if self._refuse_address is not None:
            address = pinned_address(
                host,
                allow_private=self._allow_private,
                refuse_address=self._refuse_address,
                port=port,
            )
        else:
            address = pinned_address(host, allow_private=self._allow_private)
        for candidate, budget in _dial_plan(address, timeout):
            try:
                return self._inner.connect_tcp(
                    candidate,
                    port,
                    timeout=budget,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                # No TCP connection, so nothing was sent: try the next one.
                error = exc
        raise error

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise SsrfBlocked("Unix socket connections are not allowed.")

    def sleep(self, seconds):
        self._inner.sleep(seconds)


class _AsyncPinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        allow_private: bool,
        refuse_address: Callable[[str, int], bool] | None = None,
    ):
        self._inner = httpcore.AnyIOBackend()
        self._allow_private = allow_private
        self._refuse_address = refuse_address

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        try:
            with anyio.fail_after(timeout) as budget:
                if self._refuse_address is not None:
                    addresses = await _async_pinned_addresses(
                        host,
                        self._allow_private,
                        refuse_address=self._refuse_address,
                        port=port,
                    )
                else:
                    addresses = await _async_pinned_addresses(host, self._allow_private)
                candidates = addresses[:MAX_CONNECT_CANDIDATES]
                for index, address in enumerate(candidates):
                    remaining = None
                    if timeout is not None:
                        remaining = budget.deadline - anyio.current_time()
                        if remaining <= 0:
                            raise TimeoutError
                    try:
                        return await self._inner.connect_tcp(
                            address,
                            port,
                            timeout=remaining,
                            local_address=local_address,
                            socket_options=socket_options,
                        )
                    except httpcore.ConnectError:
                        if index == len(candidates) - 1:
                            raise
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("Connect deadline exceeded") from exc

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise SsrfBlocked("Unix socket connections are not allowed.")

    async def sleep(self, seconds):
        await self._inner.sleep(seconds)


def tls_verify() -> ssl.SSLContext | bool:
    """Certificate trust for these clients. They set trust_env=False so proxy
    variables stay out, which in httpx 0.28 also drops SSL_CERT_FILE and
    SSL_CERT_DIR (the Helm chart's global.caBundle); honour those here."""
    if cafile := os.environ.get("SSL_CERT_FILE"):
        return ssl.create_default_context(cafile=cafile)
    if capath := os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context(capath=capath)
    return True


def _install_backend(transport, backend) -> None:
    # httpx 0.28 builds its httpcore pool without a backend argument; the pool
    # keeps the backend it uses for every new connection on this attribute.
    pool = transport._pool
    if not hasattr(pool, "_network_backend"):
        raise RuntimeError("httpcore pool no longer exposes its network backend")
    pool._network_backend = backend


def pinned_client(
    *,
    allow_private: bool = False,
    follow_redirects: bool = False,
    refuse_address: Callable[[str, int], bool] | None = None,
    **kwargs,
) -> httpx.Client:
    """An ``httpx.Client`` that connects only to checked addresses."""
    verify = tls_verify()
    # With a transport given, httpx uses the transport's verify setting.
    transport = httpx.HTTPTransport(verify=verify)
    _install_backend(transport, _PinnedBackend(allow_private, refuse_address))
    return httpx.Client(
        transport=transport,
        follow_redirects=follow_redirects,
        trust_env=False,
        verify=verify,
        **kwargs,
    )


def pinned_async_client(
    *,
    allow_private: bool = False,
    follow_redirects: bool = False,
    refuse_address: Callable[[str, int], bool] | None = None,
    **kwargs,
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` that connects only to checked addresses."""
    verify = tls_verify()
    transport = httpx.AsyncHTTPTransport(verify=verify)
    _install_backend(transport, _AsyncPinnedBackend(allow_private, refuse_address))
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=follow_redirects,
        trust_env=False,
        verify=verify,
        **kwargs,
    )
