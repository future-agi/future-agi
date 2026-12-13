"""httpx clients whose every connection goes only to an address that was checked.

For callers that need a real HTTP client (sessions, JSON-RPC over HTTP, OAuth
endpoints) to a URL someone else supplied. Each new TCP connection resolves the
host, refuses it unless every A/AAAA record is allowed (see
``tfc.utils.ssrf_guard.classify_ip``), and connects to that same address, so a
second DNS answer cannot redirect it. TLS still verifies and sends SNI for the
URL's hostname. Redirects are not followed unless the caller asks, and then
every hop's connection goes through the same check. Proxies from the
environment are ignored, because a proxy would make the checked address
irrelevant.
"""

import ipaddress
import os
import socket
import ssl
from urllib.parse import urlparse

import anyio
import httpcore
import httpx

from tfc.utils.ssrf_guard import (
    METADATA_HOSTNAMES,
    HostNotResolved,
    SsrfBlocked,
    _reject_unsafe_ip,
    _resolve_pinned_ip,
    _validated_ips,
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


def pinned_address(host: str, *, allow_private: bool = False) -> str:
    """The address to connect to for ``host``, after every check."""
    if literal := _checked_literal(host, allow_private):
        return literal
    if allow_private:
        return _resolve_pinned_ip(host, True)
    return _resolve_pinned_ip(host)


async def _async_pinned_addresses(host: str, allow_private: bool) -> list[str]:
    if literal := _checked_literal(host, allow_private):
        return [literal]
    try:
        infos = await anyio.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise HostNotResolved(f"Cannot resolve URL host '{host}': {exc}") from None
    return _validated_ips(host, (str(info[4][0]) for info in infos), allow_private)


def check_outbound_url(
    url: str, *, allow_private: bool = False, allow_unresolvable: bool = False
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
        parsed.port  # noqa: B018 - raises ValueError on an invalid port
    except ValueError:
        raise SsrfBlocked("URL port is invalid.") from None
    refuse_internal_name(host, allow_private=allow_private)
    try:
        pinned_address(host, allow_private=allow_private)
    except SsrfBlocked as exc:
        if allow_unresolvable and str(exc).startswith("Cannot resolve URL host"):
            return
        raise


class _PinnedBackend(httpcore.NetworkBackend):
    def __init__(self, allow_private: bool):
        self._inner = httpcore.SyncBackend()
        self._allow_private = allow_private

    def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        address = pinned_address(host, allow_private=self._allow_private)
        return self._inner.connect_tcp(
            address,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise SsrfBlocked("Unix socket connections are not allowed.")

    def sleep(self, seconds):
        self._inner.sleep(seconds)


class _AsyncPinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, allow_private: bool):
        self._inner = httpcore.AnyIOBackend()
        self._allow_private = allow_private

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        try:
            with anyio.fail_after(timeout) as budget:
                addresses = await _async_pinned_addresses(host, self._allow_private)
                for index, address in enumerate(addresses):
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
                    except (httpcore.ConnectError, httpcore.ConnectTimeout):
                        if index == len(addresses) - 1:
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
    *, allow_private: bool = False, follow_redirects: bool = False, **kwargs
) -> httpx.Client:
    """An ``httpx.Client`` that connects only to checked addresses."""
    verify = tls_verify()
    # With a transport given, httpx uses the transport's verify setting.
    transport = httpx.HTTPTransport(verify=verify)
    _install_backend(transport, _PinnedBackend(allow_private))
    return httpx.Client(
        transport=transport,
        follow_redirects=follow_redirects,
        trust_env=False,
        verify=verify,
        **kwargs,
    )


def pinned_async_client(
    *, allow_private: bool = False, follow_redirects: bool = False, **kwargs
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` that connects only to checked addresses."""
    verify = tls_verify()
    transport = httpx.AsyncHTTPTransport(verify=verify)
    _install_backend(transport, _AsyncPinnedBackend(allow_private))
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=follow_redirects,
        trust_env=False,
        verify=verify,
        **kwargs,
    )
