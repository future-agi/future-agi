"""Platform-managed ("Managed by Future AGI") connector resolution and auth
capability metadata for the Connector Catalog.

Provides:
- Zero-key 1-click resolution of Future AGI platform vendor keys for instant
  search, research, scraping, extraction, and utility connectors (``kind:
  "managed_vendor"``), backed by ``AgentccManagedUpstreamKey`` in the encrypted
  vault or ``MANAGED_VENDOR_KEY_<APP_ID>`` environment/settings variables.
- Structured auth capability summaries (``auth_modes``, ``default_auth_mode``,
  ``supports_platform_oauth``, ``supports_managed_instant``,
  ``supports_custom_oauth``, ``supports_api_key``) for every catalog app so the
  frontend drawer can render 1-click Composio-class connection flows.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from typing import Any

from django.conf import settings

MANAGED_VENDOR_AUTH_KIND = "managed_vendor"
MANAGED_BY_PLATFORM = "futureagi"
MANAGED_BILLING_MODEL = "managed_mcp_credits"
MANAGED_PROVIDER_PREFIX = "managed_vendor:"
MANAGED_RUNTIME_DEFAULT_BASE = "https://connectors.futureagi.com"

_APP_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")


def env_key_name(app_id: str) -> str:
    """Return the environment / settings variable name for a managed vendor key."""
    normalized = app_id.strip().upper().replace("-", "_")
    return f"MANAGED_VENDOR_KEY_{normalized}"


def managed_provider_slot(app_id: str) -> str:
    """Canonical ``provider_id`` stored on ``AgentccManagedUpstreamKey``."""
    return f"{MANAGED_PROVIDER_PREFIX}{app_id.strip().lower()}"


def is_valid_managed_app_id(app_id: Any) -> bool:
    return isinstance(app_id, str) and bool(_APP_ID_RE.fullmatch(app_id))


def resolve_platform_vendor_key(app_id: str) -> tuple[str | None, str]:
    """Resolve Future AGI's platform-managed vendor API key for ``app_id``.

    Lookup order:
    1. Active ``AgentccManagedUpstreamKey`` row for ``managed_vendor:<app_id>``
       (or ``<app_id>``) decrypted via ``CredentialManager``.
    2. Django settings or process environment variable
       ``MANAGED_VENDOR_KEY_<APP_ID>``.

    Returns ``(secret, source)`` where ``source`` is ``"vault"``, ``"env"``,
    or ``"unconfigured"``. Never logs or raises on missing keys.
    """
    if not is_valid_managed_app_id(app_id):
        return None, "unconfigured"

    # 1. Check encrypted DB vault (AgentccManagedUpstreamKey)
    try:
        from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey
        from agentcc.services.credential_manager import decrypt_token

        slot = managed_provider_slot(app_id)
        row = (
            AgentccManagedUpstreamKey.objects.filter(
                provider_id__in=(slot, app_id),
                status=AgentccManagedUpstreamKey.Status.ACTIVE,
            )
            .order_by("-rotated_at", "-created_at")
            .first()
        )
        if row is not None and row.encrypted_key:
            secret = decrypt_token(row.encrypted_key)
            if isinstance(secret, str) and secret.strip():
                return secret.strip(), "vault"
    except Exception:
        # DB may not be migrated/available in pure unit-test contexts; fall back to env.
        pass

    # 2. Check Django settings / environment vault
    var_name = env_key_name(app_id)
    configured = getattr(settings, var_name, None)
    if not configured:
        configured = os.environ.get(var_name, "")
    if isinstance(configured, str) and configured.strip():
        return configured.strip(), "env"

    return None, "unconfigured"


def is_platform_vendor_key_configured(app_id: str) -> bool:
    secret, _ = resolve_platform_vendor_key(app_id)
    return bool(secret)


def managed_vendor_spec(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return normalized managed-vendor metadata if ``record`` uses ``managed_vendor``."""
    if not isinstance(record, Mapping):
        return None
    auth = record.get("auth")
    if not isinstance(auth, Mapping) or auth.get("kind") != MANAGED_VENDOR_AUTH_KIND:
        return None
    return {
        "managed_by": str(auth.get("managedBy") or MANAGED_BY_PLATFORM),
        "billing_model": str(auth.get("billingModel") or MANAGED_BILLING_MODEL),
        "requires_user_key": bool(auth.get("requiresUserKey", False)),
    }


def normalized_auth_mode(record: Mapping[str, Any] | None) -> str | None:
    """Map a raw provider record's ``auth.kind`` to a canonical auth mode string."""
    if not isinstance(record, Mapping):
        return None
    auth = record.get("auth")
    if not isinstance(auth, Mapping):
        return None
    kind = auth.get("kind")
    if kind == MANAGED_VENDOR_AUTH_KIND:
        return MANAGED_VENDOR_AUTH_KIND
    if kind in ("api_key", "basic", "service_account"):
        return "api_key"
    if kind == "oauth2":
        return "oauth2"
    if kind == "mcp_oauth":
        return "mcp_oauth"
    if kind == "none":
        return "none"
    if kind == "local_setup":
        return "local_setup"
    return str(kind) if isinstance(kind, str) and kind else None


def app_auth_capabilities(
    provider_records: Iterable[Mapping[str, Any]],
    default_record: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Compute Composio-class auth capability fields for a catalog app card.

    Returned keys:
    - ``auth_modes``: ordered list of available modes (default mode first)
    - ``default_auth_mode``: mode of the default provider
    - ``supports_managed_instant``: True if a ``managed_vendor`` provider exists
    - ``supports_platform_oauth``: True if Future AGI Platform OAuth (or DCR/CIMD) is available
    - ``supports_custom_oauth``: True if org/custom OAuth app registration is supported
    - ``supports_api_key``: True if a BYO API key / PAT / Basic provider exists
    """
    records = [r for r in provider_records if isinstance(r, Mapping)]
    default_mode = normalized_auth_mode(default_record)

    ordered_modes: list[str] = []
    if default_mode:
        ordered_modes.append(default_mode)

    supports_managed_instant = False
    supports_platform_oauth = False
    supports_custom_oauth = False
    supports_api_key = False

    for record in records:
        mode = normalized_auth_mode(record)
        if mode and mode not in ordered_modes:
            ordered_modes.append(mode)

        auth = record.get("auth") if isinstance(record.get("auth"), Mapping) else {}
        kind = auth.get("kind")
        if kind == MANAGED_VENDOR_AUTH_KIND:
            supports_managed_instant = True
        elif kind in ("api_key", "basic", "service_account"):
            supports_api_key = True
        elif kind == "mcp_oauth":
            supports_platform_oauth = True
        elif kind == "oauth2":
            oauth2 = auth.get("oauth2") if isinstance(auth.get("oauth2"), Mapping) else {}
            client_sources = oauth2.get("clientSources") or []
            registration = oauth2.get("registration") or []
            if (
                "platform" in client_sources
                or "dcr" in registration
                or "cimd" in registration
            ):
                supports_platform_oauth = True
            if "org" in client_sources or "preregistered" in registration:
                supports_custom_oauth = True

    return {
        "auth_modes": ordered_modes,
        "default_auth_mode": default_mode,
        "supports_managed_instant": supports_managed_instant,
        "supports_platform_oauth": supports_platform_oauth,
        "supports_custom_oauth": supports_custom_oauth,
        "supports_api_key": supports_api_key,
    }


def resolve_gateway_managed_credential(body: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """Handle an internal gateway request for a Future AGI platform-managed vendor key.

    Expects ``{"vendor": "futureagi_managed", "app_id": "<app_id>"}`` (optional
    ``org_id``, ``server_id``). Returns ``(payload, http_status)``.
    """
    app_id = body.get("app_id") or body.get("server_id")
    if not is_valid_managed_app_id(app_id):
        return {"error": "invalid_request"}, 400
    secret, source = resolve_platform_vendor_key(app_id)
    if not secret:
        return {"error": "vendor_key_not_configured", "app_id": app_id}, 503
    return (
        {
            "vendor": "futureagi_managed",
            "app_id": app_id,
            "api_key": secret,
            "source": source,
            "auth_mode": MANAGED_VENDOR_AUTH_KIND,
            "managed_by_platform": True,
            "billing_model": MANAGED_BILLING_MODEL,
        },
        200,
    )
