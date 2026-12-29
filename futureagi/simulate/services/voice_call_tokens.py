"""Per-call credentials for the voice agent worker.

A token names one call execution, its organization and the workflow the call
was dispatched for, and carries its own expiry. Tokens exist only while
``VOICE_CALL_TOKEN_KEY`` is set: it signs them, and keys in
``VOICE_CALL_TOKEN_KEY_FALLBACKS`` still verify. With no key, none is minted
and none verifies.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from collections.abc import Iterable
from typing import Any, NamedTuple
from urllib.parse import urlparse

from aiohttp import ThreadedResolver, TraceConfig, TraceRequestRedirectParams
from aiohttp.abc import AbstractResolver, ResolveResult
from django.conf import settings
from django.core import signing

CALL_TOKEN_PREFIX = "vct1."
# Minted tokens are about 300 characters; longer input is refused unread.
MAX_CALL_TOKEN_LENGTH = 1024
_SALT = "voice-call-token"
# A token lives for the call's maximum length (capped at the longest call the
# workflow monitors) plus a buffer for closing requests. A call with no
# usable maximum length gets the default.
_DEFAULT_SECONDS = 2 * 60 * 60
_MAX_CALL_SECONDS = 4 * 60 * 60
_BUFFER_SECONDS = 30 * 60


class CallTokenError(Exception):
    """The token is malformed, wrongly signed or expired."""


class InsecureDispatchUrlError(CallTokenError):
    """The LiveKit URL would carry a call token in clear text over a public
    network. The message never names the URL."""


class CallToken(NamedTuple):
    """What a verified token names."""

    call_id: str
    organization_id: str
    # The workflow the call was dispatched for; "" when it had none.
    workflow_id: str = ""


def _key() -> str:
    key = getattr(settings, "VOICE_CALL_TOKEN_KEY", "")
    return key.strip() if isinstance(key, str) else ""


def _fallback_keys() -> list[str]:
    keys = getattr(settings, "VOICE_CALL_TOKEN_KEY_FALLBACKS", ())
    return [key.strip() for key in keys if isinstance(key, str) and key.strip()]


def call_tokens_enabled() -> bool:
    """Whether per-call tokens are on: only while VOICE_CALL_TOKEN_KEY is set."""
    return bool(_key())


def assert_dispatch_url_safe(url: str) -> None:
    """Refuse a LiveKit URL that would send a call token in clear text.

    https and wss pass. http and ws pass only when every address the host
    resolves to is loopback or private. Anything else, including a host that
    does not resolve, raises ``InsecureDispatchUrlError``. The URL is never
    included in the error.
    """
    try:
        parsed = urlparse(url or "")
        scheme = parsed.scheme.lower()
        host = parsed.hostname
    except ValueError as exc:
        raise InsecureDispatchUrlError("livekit url is not usable") from exc
    if scheme in ("https", "wss") and host:
        return
    if scheme not in ("http", "ws") or not host:
        raise InsecureDispatchUrlError("livekit url is not usable")
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise InsecureDispatchUrlError("livekit host does not resolve") from exc
    assert_private_addresses(str(info[4][0]) for info in infos)


def is_plaintext_url(url: str) -> bool:
    """Whether ``url`` uses ws or http, which carry a token in clear text."""
    try:
        return urlparse(url or "").scheme.lower() in ("http", "ws")
    except ValueError:
        return False


# The networks a plaintext LiveKit connection may reach: loopback, the
# RFC 1918 private ranges and IPv6 unique local addresses. Anything else,
# link-local and cloud metadata addresses included, is refused.
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::1/128",
        "fc00::/7",
    )
)


def is_private_address(raw: str) -> bool:
    """Whether ``raw`` is an address in ``PRIVATE_NETWORKS``."""
    try:
        address = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(
        address.version == network.version and address in network
        for network in PRIVATE_NETWORKS
    )


def assert_private_addresses(addresses: Iterable[str]) -> None:
    """Raise ``InsecureDispatchUrlError`` unless there is at least one address
    and every one is loopback or private (``PRIVATE_NETWORKS``).

    Plaintext dispatch checks the addresses before the request, and checks the
    addresses it connects to again (``PrivateAddressResolver``), so a name that
    resolves differently the second time is still refused.
    """
    seen = False
    for raw in addresses:
        seen = True
        if not is_private_address(raw):
            raise InsecureDispatchUrlError("plaintext livekit url to a public address")
    if not seen:
        raise InsecureDispatchUrlError("livekit host does not resolve")


async def _refuse_redirect(
    session: Any, trace_config_ctx: Any, params: TraceRequestRedirectParams
) -> None:
    params.response.close()
    raise InsecureDispatchUrlError("livekit answered with a redirect")


def refuse_redirects() -> TraceConfig:
    """A trace that stops a request at any redirect, before it is followed, so
    a request carrying a call token is never sent on to another address."""
    trace = TraceConfig()
    trace.on_request_redirect.append(_refuse_redirect)
    return trace


class PrivateAddressResolver(AbstractResolver):
    """aiohttp's threaded resolver that refuses any public address, for a
    plaintext LiveKit connection that may carry a call token. The addresses it
    returns are the ones the connection uses."""

    def __init__(self) -> None:
        # Created on first use: the threaded resolver binds the running loop.
        self._resolver: AbstractResolver | None = None

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        if self._resolver is None:
            self._resolver = ThreadedResolver()
        results = await self._resolver.resolve(host, port, family)
        assert_private_addresses(result["host"] for result in results)
        return results

    async def close(self) -> None:
        if self._resolver is not None:
            await self._resolver.close()


def _now() -> int:
    return int(time.time())


def call_token_ttl(voice_settings: dict[str, Any] | None) -> int:
    """Seconds a call's token stays valid, from its voice settings."""
    minutes = (voice_settings or {}).get("max_call_duration_in_minutes")
    if minutes is None:
        return _DEFAULT_SECONDS
    try:
        seconds = int(float(minutes) * 60)
    except (TypeError, ValueError, OverflowError):
        return _DEFAULT_SECONDS
    if isinstance(minutes, bool) or seconds <= 0:
        return _DEFAULT_SECONDS
    return min(seconds, _MAX_CALL_SECONDS) + _BUFFER_SECONDS


def mint_call_token(
    call_execution_id, organization_id, ttl_seconds: int, workflow_id: str = ""
) -> str:
    """Return a token for one dispatch of a call, valid for ``ttl_seconds``.

    Raises ``CallTokenError`` while tokens are off (see ``call_tokens_enabled``).
    """
    key = _key()
    if not key:
        raise CallTokenError("call tokens are off")
    ttl = int(ttl_seconds)
    if ttl <= 0:
        raise ValueError("ttl_seconds must be positive")
    if not call_execution_id or not organization_id:
        raise ValueError("call and organization are required")
    payload = {
        "c": str(call_execution_id),
        "o": str(organization_id),
        "w": str(workflow_id or ""),
        "exp": _now() + ttl,
    }
    return CALL_TOKEN_PREFIX + signing.dumps(payload, key=key, salt=_SALT)


def verify_call_token(token: object) -> CallToken:
    """Return what a valid token names.

    Raises ``CallTokenError`` for anything else, and for every token while
    tokens are off. The signature check is the constant-time comparison in
    ``django.core.signing``.
    """
    key = _key()
    if not key:
        raise CallTokenError("call tokens are off")
    if not isinstance(token, str) or not token.startswith(CALL_TOKEN_PREFIX):
        raise CallTokenError("malformed")
    if len(token) > MAX_CALL_TOKEN_LENGTH:
        raise CallTokenError("malformed")
    try:
        payload = signing.loads(
            token[len(CALL_TOKEN_PREFIX) :],
            key=key,
            salt=_SALT,
            # Earlier keys still verify, so a rotation spares calls in flight.
            fallback_keys=[*_fallback_keys()],
        )
    except (signing.BadSignature, ValueError, TypeError) as exc:
        raise CallTokenError("bad signature") from exc
    if not isinstance(payload, dict):
        raise CallTokenError("malformed")
    call_id = payload.get("c")
    org_id = payload.get("o")
    workflow_id = payload.get("w", "")
    expires = payload.get("exp")
    if not (isinstance(call_id, str) and call_id):
        raise CallTokenError("malformed")
    if not (isinstance(org_id, str) and org_id):
        raise CallTokenError("malformed")
    if not isinstance(workflow_id, str):
        raise CallTokenError("malformed")
    if isinstance(expires, bool) or not isinstance(expires, int):
        raise CallTokenError("malformed")
    if expires <= _now():
        raise CallTokenError("expired")
    return CallToken(call_id, org_id, workflow_id)
