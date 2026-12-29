"""Outbound destination host policy for external evaluation delivery."""

from __future__ import annotations

from integrations.services.outbound import private_hosts_allowed
from tfc.utils.api_call_policy import is_managed_cloud_deployment
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.ssrf_httpx import check_outbound_url


def langfuse_private_hosts_allowed() -> bool:
    """Return whether external Langfuse evaluations may target private/LAN hosts.

    Defaults to ``False`` (public hosts only). Self-hosted deployments opt in
    via ``INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS`` (``1``, ``t``, or ``true``).
    Managed cloud deployments always refuse private hosts; loopback,
    link-local, metadata, multicast, and unspecified targets stay refused
    regardless.
    """
    if is_managed_cloud_deployment():
        return False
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
