"""SSRF endpoint-policy and guarded httpx client compatibility layer for Falcon AI.

Delegates dynamically to ``tfc.utils.ssrf_guard`` so test patches applied to
``tfc.utils.ssrf_guard`` (such as ``guarded_httpx_client``, ``socket``, and
``endpoint_address_allowed``) apply transparently to all Falcon AI callers.
"""

from __future__ import annotations

from typing import Any

import httpx

from tfc.utils import ssrf_guard as _base_ssrf
from tfc.utils.ssrf_guard import (
    DENY_PRIVATE_MODEL_ENDPOINTS_ENV,
    ENDPOINT_ERROR_MESSAGES,
    LINK_LOCAL_ALLOWED_ENV,
    METADATA_HOSTNAMES,
    AsyncGuardedHTTPTransport,
    EndpointBlocked,
    EndpointPolicy,
    GuardedHTTPTransport,
    GuardedRequestError,
    IPClass,
    SsrfBlocked,
    classify_ip,
)

# Re-export ssrf_guard's socket module so tests patching
# ``ee.falcon_ai._ssrf_compat.socket.getaddrinfo`` intercept guarded lookups.
socket = _base_ssrf.socket


def model_endpoint_policy() -> Any:
    policy = _base_ssrf.model_endpoint_policy()
    if policy is EndpointPolicy.PRIVATE_ALLOWED:
        return EndpointPolicy.PRIVATE_CONNECTOR
    return policy


def endpoint_address_allowed(ip: Any, policy: Any) -> bool:
    return _base_ssrf.endpoint_address_allowed(ip, policy)


def is_metadata_or_forwarding_header(name: Any) -> bool:
    return _base_ssrf.is_metadata_or_forwarding_header(name)


def is_stripped_endpoint_header(name: Any) -> bool:
    return _base_ssrf.is_stripped_endpoint_header(name)


def check_endpoint_url(
    url: Any, *, policy: Any = None, allow_unresolvable: bool = False
) -> None:
    _base_ssrf.check_endpoint_url(
        url,
        policy=policy or model_endpoint_policy(),
        allow_unresolvable=allow_unresolvable,
    )


def guarded_httpx_client(
    policy: Any = None, *, verify: Any = True, timeout: Any = None
) -> httpx.Client:
    return _base_ssrf.guarded_httpx_client(
        policy or model_endpoint_policy(), verify=verify, timeout=timeout
    )


def guarded_async_httpx_client(
    policy: Any = None, *, verify: Any = True, timeout: Any = None
) -> httpx.AsyncClient:
    return _base_ssrf.guarded_async_httpx_client(
        policy or model_endpoint_policy(), verify=verify, timeout=timeout
    )


__all__ = [
    "AsyncGuardedHTTPTransport",
    "DENY_PRIVATE_MODEL_ENDPOINTS_ENV",
    "ENDPOINT_ERROR_MESSAGES",
    "EndpointBlocked",
    "EndpointPolicy",
    "GuardedHTTPTransport",
    "GuardedRequestError",
    "IPClass",
    "LINK_LOCAL_ALLOWED_ENV",
    "METADATA_HOSTNAMES",
    "SsrfBlocked",
    "check_endpoint_url",
    "classify_ip",
    "endpoint_address_allowed",
    "guarded_async_httpx_client",
    "guarded_httpx_client",
    "is_metadata_or_forwarding_header",
    "is_stripped_endpoint_header",
    "model_endpoint_policy",
    "socket",
]
