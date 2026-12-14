"""Address policy for customer-supplied LiveKit server URLs.

Applies the same host, scheme, port, and IP rules across agent-definition save
boundaries and voice-bridge call execution:

- ``wss://`` and ``https://`` URLs to public hosts are accepted.
- When private provider URLs are enabled (``AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS``),
  private/LAN hosts are accepted too, over ``ws://`` and ``http://`` as well.
- Loopback, link-local, cloud metadata, unspecified, multicast, blocked ports,
  userinfo, control characters, and redirects are always refused.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import idna
from aiohttp import (
    ClientSession,
    ClientTimeout,
    TCPConnector,
    ThreadedResolver,
    TraceConfig,
    TraceRequestRedirectParams,
)
from aiohttp.abc import AbstractResolver, ResolveResult

from agentcc.services.url_safety import BLOCKED_PORTS, private_provider_urls_allowed
from tfc.utils.ssrf_guard import (
    METADATA_HOSTNAMES,
    IPClass,
    SsrfBlocked,
    classify_ip,
    run_before_deadline,
)

_LIVEKIT_DNS_SECONDS = 5.0
_LIVEKIT_HTTP_SCHEMES = {
    "wss": "https",
    "https": "https",
    "ws": "http",
    "http": "http",
}
_LIVEKIT_WS_SCHEMES = {
    "wss": "wss",
    "https": "wss",
    "ws": "ws",
    "http": "ws",
}
_LIVEKIT_PLAIN_SCHEMES = frozenset({"ws", "http"})

LIVEKIT_URL_FORMAT_ERROR = (
    "LiveKit URL must be a wss:// or https:// address with a host."
)
LIVEKIT_URL_USERINFO_ERROR = (
    "LiveKit URL must be a wss:// or https:// address without credentials."
)
LIVEKIT_URL_PORT_ERROR = "LiveKit URL has an invalid port."
LIVEKIT_URL_PORT_REFUSED_ERROR = "LiveKit URL uses a port that is not allowed."
LIVEKIT_URL_SECURE_ERROR = "LiveKit URL must use wss:// (or https://)."
LIVEKIT_URL_PUBLIC_ERROR = "LiveKit URL must be a public wss:// or https:// address."
LIVEKIT_URL_ADDRESS_ERROR = (
    "LiveKit URL must not point to a loopback, link-local, or cloud metadata address."
)
LIVEKIT_URL_NOT_FOUND_ERROR = "LiveKit URL host could not be resolved."
LIVEKIT_LOOKUP_TIMEOUT_ERROR = "LiveKit URL host lookup timed out."
LIVEKIT_REDIRECT_REFUSED_ERROR = "LiveKit server redirect is not allowed."


class LiveKitUrlRefused(SsrfBlocked):
    """A LiveKit URL failed address, scheme, port, or redirect policy."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class LiveKitTarget:
    """Validated LiveKit server endpoints for one connection attempt."""

    http_base: str
    ws_url: str
    scheme: str
    host: str
    port: int | None
    plain: bool
    addresses: tuple[str, ...]


def _lookup(host: str) -> list[Any]:
    return socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    stripped = host.strip("[]").rstrip(".")
    if "%" in stripped:
        stripped = stripped.split("%", 1)[0]
    try:
        return ipaddress.ip_address(stripped)
    except ValueError:
        pass
    if ":" not in stripped and stripped.isascii():
        try:
            packed = socket.inet_aton(stripped)
        except OSError:
            return None
        return ipaddress.IPv4Address(packed)
    return None


def _is_disallowed_hostname(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    return (
        normalized in METADATA_HOSTNAMES
        or normalized == "localhost"
        or normalized.endswith(".localhost")
    )


def validate_livekit_addresses(
    addresses: Iterable[str],
    *,
    plain: bool,
    allow_private: bool,
) -> tuple[str, ...]:
    """Verify every resolved IP address is allowed for this LiveKit target."""
    normalized: list[str] = []
    classes: set[IPClass] = set()
    for raw in addresses:
        candidate = str(raw).split("%", 1)[0]
        try:
            ip_class = classify_ip(candidate)
        except ValueError:
            raise LiveKitUrlRefused(LIVEKIT_URL_ADDRESS_ERROR) from None
        classes.add(ip_class)
        normalized.append(candidate)

    if not normalized:
        raise LiveKitUrlRefused(LIVEKIT_URL_NOT_FOUND_ERROR)
    if IPClass.NEVER in classes:
        raise LiveKitUrlRefused(LIVEKIT_URL_ADDRESS_ERROR)
    if IPClass.PRIVATE in classes and not allow_private:
        raise LiveKitUrlRefused(LIVEKIT_URL_PUBLIC_ERROR)
    if plain and (not allow_private or classes != {IPClass.PRIVATE}):
        raise LiveKitUrlRefused(LIVEKIT_URL_SECURE_ERROR)
    return tuple(sorted(set(normalized)))


def resolve_livekit_target(
    url: str,
    *,
    allow_private: bool | None = None,
    allow_unresolvable: bool = False,
    allow_legacy_schemes: bool = False,
    deadline: float | None = None,
) -> LiveKitTarget:
    """Validate ``url`` and return canonical HTTP and WebSocket targets."""
    raw = str(url or "").strip()
    if (
        not raw
        or "\\" in raw
        or any(ord(char) < 32 or ord(char) == 127 for char in raw)
    ):
        raise LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR)

    try:
        parts = urlsplit(raw)
    except ValueError:
        raise LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR) from None

    try:
        port = parts.port
    except ValueError:
        raise LiveKitUrlRefused(LIVEKIT_URL_PORT_ERROR) from None

    scheme = parts.scheme.lower()
    http_scheme = _LIVEKIT_HTTP_SCHEMES.get(scheme)
    ws_scheme = _LIVEKIT_WS_SCHEMES.get(scheme)
    host = parts.hostname or ""
    if http_scheme is None or ws_scheme is None or not host:
        raise LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR)
    if parts.username is not None or parts.password is not None:
        raise LiveKitUrlRefused(LIVEKIT_URL_USERINFO_ERROR)
    if port == 0:
        raise LiveKitUrlRefused(LIVEKIT_URL_PORT_ERROR)
    if port is not None and port in BLOCKED_PORTS:
        raise LiveKitUrlRefused(LIVEKIT_URL_PORT_REFUSED_ERROR)

    if not host.isascii():
        try:
            host = idna.encode(host, uts46=True).decode("ascii")
        except (idna.IDNAError, UnicodeError, ValueError):
            raise LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR) from None

    if _is_disallowed_hostname(host):
        raise LiveKitUrlRefused(LIVEKIT_URL_ADDRESS_ERROR)

    if allow_private is None:
        allow_private = private_provider_urls_allowed()

    plain = scheme in _LIVEKIT_PLAIN_SCHEMES
    enforce_plain_policy = plain and not allow_legacy_schemes
    if enforce_plain_policy and not allow_private:
        raise LiveKitUrlRefused(LIVEKIT_URL_SECURE_ERROR)

    literal = _ip_literal(host)
    resolved: tuple[str, ...] = ()
    if literal is not None:
        resolved = validate_livekit_addresses(
            (str(literal),),
            plain=enforce_plain_policy,
            allow_private=allow_private,
        )
    else:
        if deadline is None:
            effective_deadline = time.monotonic() + _LIVEKIT_DNS_SECONDS
        else:
            effective_deadline = deadline
        try:
            infos = run_before_deadline(_lookup, (host,), effective_deadline)
        except socket.gaierror:
            if not allow_unresolvable:
                raise LiveKitUrlRefused(LIVEKIT_URL_NOT_FOUND_ERROR) from None
            infos = []
        except UnicodeError:
            raise LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR) from None
        except TimeoutError:
            raise LiveKitUrlRefused(LIVEKIT_LOOKUP_TIMEOUT_ERROR) from None

        raw_addresses = [str(info[4][0]) for info in infos]
        if raw_addresses:
            resolved = validate_livekit_addresses(
                raw_addresses,
                plain=enforce_plain_policy,
                allow_private=allow_private,
            )
        elif not allow_unresolvable:
            raise LiveKitUrlRefused(LIVEKIT_URL_NOT_FOUND_ERROR)
        elif enforce_plain_policy:
            raise LiveKitUrlRefused(LIVEKIT_URL_SECURE_ERROR)

    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    http_base = f"{http_scheme}://{authority}"

    if plain and resolved:
        pinned = resolved[0]
        ws_host = f"[{pinned}]" if ":" in pinned else pinned
        ws_authority = f"{ws_host}:{port}" if port is not None else ws_host
        ws_url = f"{ws_scheme}://{ws_authority}"
    else:
        ws_url = f"{ws_scheme}://{authority}"

    return LiveKitTarget(
        http_base=http_base,
        ws_url=ws_url,
        scheme=scheme,
        host=host,
        port=port,
        plain=plain,
        addresses=resolved,
    )


def validate_livekit_save_url(
    url: str,
    *,
    allow_legacy_schemes: bool = False,
) -> str:
    """Validate a LiveKit URL being saved on an agent definition or version.

    Hosts that do not resolve from the API container pass when they satisfy
    all scheme, port, hostname, and IP rules; call-time resolution checks them
    again before connecting.
    """
    raw = str(url or "").strip()
    resolve_livekit_target(
        raw,
        allow_unresolvable=True,
        allow_legacy_schemes=allow_legacy_schemes,
    )
    return raw


def validate_livekit_call_url(
    url: str,
    *,
    allow_private: bool | None = None,
    deadline: float | None = None,
) -> LiveKitTarget:
    """Validate and resolve a stored LiveKit URL before starting a call."""
    return resolve_livekit_target(
        url,
        allow_private=allow_private,
        allow_unresolvable=False,
        allow_legacy_schemes=False,
        deadline=deadline,
    )


async def _refuse_redirect(
    session: Any,
    trace_config_ctx: Any,
    params: TraceRequestRedirectParams,
) -> None:
    params.response.close()
    raise LiveKitUrlRefused(LIVEKIT_REDIRECT_REFUSED_ERROR)


def refuse_livekit_redirects() -> TraceConfig:
    """Reject any HTTP 3xx redirect before aiohttp follows it."""
    trace = TraceConfig()
    trace.on_request_redirect.append(_refuse_redirect)
    return trace


class LiveKitAddressResolver(AbstractResolver):
    """aiohttp resolver that enforces LiveKit address policy at connect time."""

    def __init__(self, *, allow_private: bool, plain: bool) -> None:
        self._allow_private = allow_private
        self._plain = plain
        self._resolver: AbstractResolver | None = None

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[ResolveResult]:
        if port and port in BLOCKED_PORTS:
            raise LiveKitUrlRefused(LIVEKIT_URL_PORT_REFUSED_ERROR)
        if _is_disallowed_hostname(host):
            raise LiveKitUrlRefused(LIVEKIT_URL_ADDRESS_ERROR)
        if self._resolver is None:
            self._resolver = ThreadedResolver()
        results = await self._resolver.resolve(host, port, family)
        validate_livekit_addresses(
            (str(result["host"]) for result in results),
            plain=self._plain,
            allow_private=self._allow_private,
        )
        return results

    async def close(self) -> None:
        if self._resolver is not None:
            await self._resolver.close()


def create_livekit_aiohttp_session(
    *,
    allow_private: bool,
    plain: bool,
) -> ClientSession:
    """Build an aiohttp session pinned to validated LiveKit addresses."""
    resolver = LiveKitAddressResolver(allow_private=allow_private, plain=plain)
    connector = TCPConnector(
        resolver=resolver,
        ssl=ssl.create_default_context(),
    )
    return ClientSession(
        timeout=ClientTimeout(total=60),
        connector=connector,
        trace_configs=[refuse_livekit_redirects()],
    )
