"""SSRF endpoint-policy and guarded httpx client compatibility layer for Falcon AI.

Delegates dynamically to ``tfc.utils.ssrf_guard`` whenever the platform-level
endpoint policy helpers are present, and provides the equivalent pinned,
policy-checked implementation when running standalone against ``origin/dev``.
"""

from __future__ import annotations

import enum
import functools
import importlib
import ipaddress
import os
import re
import socket
import ssl
import urllib.request
from typing import Any, cast
from urllib.parse import urlsplit

import httpcore
import httpx

from tfc.utils import ssrf_guard as _base_ssrf
from tfc.utils.ssrf_guard import IPClass, SsrfBlocked, classify_ip

_TRUTHY = frozenset({"1", "true", "yes", "on"})
DENY_PRIVATE_MODEL_ENDPOINTS_ENV = "CUSTOM_MODEL_DENY_PRIVATE_ENDPOINTS"
LINK_LOCAL_ALLOWED_ENV = "CUSTOM_MODEL_ALLOWED_LINK_LOCAL_CIDRS"
_MODEL_ENDPOINT_DEFAULT_TIMEOUT = 30.0
_MODEL_ENDPOINT_CONNECT_TIMEOUT_CAP = 10.0
_MODEL_ENDPOINT_MAX_ADDRESSES = 2
_LOCAL_USE_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")

METADATA_HOSTNAMES = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "metadata.azure.internal",
        "metadata.tencentyun.com",
    }
)

_ALWAYS_REFUSED_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "100.100.100.200/32",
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


class _FallbackEndpointPolicy(enum.Enum):
    PUBLIC_ONLY = "public_only"
    PRIVATE_ALLOWED = "private_allowed"


class _FallbackEndpointBlocked(SsrfBlocked):
    def __init__(self, category: str = "blocked"):
        self.category = category
        super().__init__(ENDPOINT_ERROR_MESSAGES[category])


class _FallbackGuardedRequestError(ValueError):
    def __init__(self, category: str = "failed"):
        self.category = category
        super().__init__(ENDPOINT_ERROR_MESSAGES[category])


EndpointPolicy: Any = getattr(_base_ssrf, "EndpointPolicy", _FallbackEndpointPolicy)
EndpointBlocked: Any = getattr(_base_ssrf, "EndpointBlocked", _FallbackEndpointBlocked)
GuardedRequestError: Any = getattr(
    _base_ssrf, "GuardedRequestError", _FallbackGuardedRequestError
)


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


def _fallback_model_endpoint_policy() -> Any:
    if _is_hosted():
        return EndpointPolicy.PUBLIC_ONLY
    raw = os.environ.get(DENY_PRIVATE_MODEL_ENDPOINTS_ENV, "")
    if raw.strip().lower() in _TRUTHY:
        return EndpointPolicy.PUBLIC_ONLY
    if _private_connectors_allowed():
        return EndpointPolicy.PRIVATE_ALLOWED
    return EndpointPolicy.PUBLIC_ONLY


def model_endpoint_policy() -> Any:
    fn = getattr(_base_ssrf, "model_endpoint_policy", None)
    if callable(fn):
        return fn()
    return _fallback_model_endpoint_policy()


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
    fn = getattr(_base_ssrf, "endpoint_address_allowed", None)
    if callable(fn):
        return bool(fn(ip, policy))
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
    fn = getattr(_base_ssrf, "is_metadata_or_forwarding_header", None)
    if callable(fn):
        return bool(fn(name))
    lowered = str(name).strip().lower()
    return lowered in _METADATA_AND_FORWARDING_HEADERS or lowered.startswith(
        _STRIPPED_ENDPOINT_HEADER_PREFIXES
    )


def is_stripped_endpoint_header(name: Any) -> bool:
    fn = getattr(_base_ssrf, "is_stripped_endpoint_header", None)
    if callable(fn):
        return bool(fn(name))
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
    fn = getattr(_base_ssrf, "check_endpoint_url", None)
    if callable(fn):
        fn(url, policy=policy, allow_unresolvable=allow_unresolvable)
        return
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


class _FallbackGuardedHTTPTransport(httpx.HTTPTransport):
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


class _FallbackAsyncGuardedHTTPTransport(httpx.AsyncHTTPTransport):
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


GuardedHTTPTransport: Any = getattr(
    _base_ssrf, "GuardedHTTPTransport", _FallbackGuardedHTTPTransport
)
AsyncGuardedHTTPTransport: Any = getattr(
    _base_ssrf, "AsyncGuardedHTTPTransport", _FallbackAsyncGuardedHTTPTransport
)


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
    fn = getattr(_base_ssrf, "guarded_httpx_client", None)
    if callable(fn):
        return cast(httpx.Client, fn(policy, verify=verify, timeout=timeout))
    return httpx.Client(
        transport=GuardedHTTPTransport(policy, verify=verify),
        **_endpoint_client_kwargs(timeout),
    )


def guarded_async_httpx_client(
    policy: Any = None, *, verify: Any = True, timeout: Any = None
) -> httpx.AsyncClient:
    fn = getattr(_base_ssrf, "guarded_async_httpx_client", None)
    if callable(fn):
        return cast(httpx.AsyncClient, fn(policy, verify=verify, timeout=timeout))
    return httpx.AsyncClient(
        transport=AsyncGuardedHTTPTransport(policy, verify=verify),
        **_endpoint_client_kwargs(timeout),
    )
