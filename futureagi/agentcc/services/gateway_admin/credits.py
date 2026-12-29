"""Gateway admin client for org managed-credit grants and state reads."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

from django.conf import settings

from agentcc.services.gateway_client import (
    GatewayClient,
    resolve_gateway_internal_url,
)


def _resolve_base_url(base_url: str | None = None) -> str:
    if base_url:
        return base_url.rstrip("/")
    configured = getattr(settings, "AGENTCC_GATEWAY_INTERNAL_URL", "") or ""
    if configured:
        return str(configured).rstrip("/")
    return str(resolve_gateway_internal_url()).rstrip("/")


def _resolve_admin_base_url(base_url: str | None = None) -> str | None:
    """The dedicated admin address; ``None`` sends admin routes to the base URL.

    An explicit ``base_url`` serves every route itself.
    """
    if base_url:
        return None
    configured = getattr(settings, "AGENTCC_ADMIN_URL", "") or ""
    return str(configured) or os.environ.get("AGENTCC_ADMIN_URL") or None


def _resolve_admin_token(admin_token: str | None = None) -> str:
    if admin_token is not None:
        return admin_token
    configured = getattr(settings, "AGENTCC_ADMIN_TOKEN", None)
    if configured:
        return str(configured)
    return os.environ.get("AGENTCC_ADMIN_TOKEN", "")


class GatewayAdminClient:
    """Thin HTTP admin client for gateway org credit endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        admin_token: str | None = None,
    ) -> None:
        self.base_url = _resolve_base_url(base_url)
        self.admin_base_url = _resolve_admin_base_url(base_url)
        self.admin_token = _resolve_admin_token(admin_token)

    def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = GatewayClient(
            self.base_url, self.admin_token, admin_base_url=self.admin_base_url
        )
        result = client._request(method, path, params=params, json_body=json)
        return result if isinstance(result, dict) else {}


def put_granted(
    org_id: str,
    *,
    granted_total_micros: int,
    version: int,
    settled_spend_floor_micros: int,
) -> dict[str, Any]:
    """Push an organization's authoritative granted credit ceiling to the gateway."""
    encoded_org = quote(str(org_id), safe="")
    return GatewayAdminClient().request(
        "PUT",
        f"/-/orgs/{encoded_org}/credits/granted",
        json={
            "granted_total_micros": int(granted_total_micros),
            "version": int(version),
            "settled_spend_floor_micros": int(settled_spend_floor_micros),
        },
    )


def get_credits(org_id: str) -> dict[str, Any]:
    """Read an organization's current gateway credit accounting state."""
    encoded_org = quote(str(org_id), safe="")
    return GatewayAdminClient().request("GET", f"/-/orgs/{encoded_org}/credits")
