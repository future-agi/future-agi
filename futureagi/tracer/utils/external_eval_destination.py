"""Outbound destination host policy for external evaluation delivery."""

from __future__ import annotations

import os

from integrations.services.outbound import ALLOW_PRIVATE_ENV, private_hosts_allowed
from tfc.utils.api_call_policy import is_managed_cloud_deployment
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.ssrf_httpx import check_outbound_url


def langfuse_private_hosts_allowed() -> bool:
    """Return whether external Langfuse evaluations may target private/LAN hosts.

    Managed cloud deployments always refuse private hosts. A self-hosted
    Langfuse usually runs on the install's own network, so self-hosted
    deployments allow them by default. An operator who sets
    ``INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS`` decides: ``1``, ``t`` or ``true``
    allows private hosts, any other value refuses them. Loopback, link-local,
    metadata, multicast, and unspecified targets stay refused regardless.
    """
    if is_managed_cloud_deployment():
        return False
    if not os.environ.get(ALLOW_PRIVATE_ENV, "").strip():
        return True
    return private_hosts_allowed()


def validate_langfuse_host(host: object, *, allow_unresolvable: bool = True) -> bool:
    """Validate a Langfuse ``langfuse_host`` URL and return the effective ``allow_private`` flag."""
    if not isinstance(host, str):
        raise SsrfBlocked("URL must be a string.")
    allow_private = langfuse_private_hosts_allowed()
    check_outbound_url(
        host,
        allow_private=allow_private,
        allow_unresolvable=allow_unresolvable,
    )
    return allow_private
