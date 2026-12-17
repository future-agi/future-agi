"""Platform-managed ("Managed by Future AGI") connector resolution and readiness.

Provides:
- Zero-key 1-click resolution of Future AGI platform vendor keys for instant
  search, research, scraping, extraction, and utility connectors (``kind:
  "managed_vendor"``), backed by ``AgentccManagedUpstreamKey`` (when present)
  or ``MANAGED_VENDOR_KEY_<APP_ID>`` settings/environment variables.
- Strict managed-provider readiness checks covering active lifecycle,
  reachable upstream/origin, REST connectors runtime URL (for REST providers),
  the gateway managed-key channel (``mcp.django.base_url`` + internal secret),
  and a configured platform vendor key.
- Structured auth capability summaries for catalog app cards.
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlparse

from django.conf import settings

MANAGED_VENDOR_AUTH_KIND = "managed_vendor"
MANAGED_BY_PLATFORM = "futureagi"
MANAGED_BILLING_MODEL = "managed_mcp_credits"
MANAGED_PROVIDER_PREFIX = "managed_vendor:"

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


def internal_mcp_secret() -> str | None:
    """Return the dedicated Django<->Gateway MCP internal secret if valid.

    Never accepts an empty secret or one equal to ``AGENTCC_ADMIN_TOKEN`` so
    admin credentials cannot impersonate the internal MCP credential channel.
    """
    raw = getattr(settings, "AGENTCC_MCP_DJANGO_SECRET", None)
    if not raw:
        raw = os.environ.get("AGENTCC_MCP_DJANGO_SECRET", "")
    secret = str(raw or "").strip()
    if not secret:
        return None
    admin_token = str(
        getattr(settings, "AGENTCC_ADMIN_TOKEN", None)
        or os.environ.get("AGENTCC_ADMIN_TOKEN", "")
        or ""
    ).strip()
    if admin_token and hmac.compare_digest(secret, admin_token):
        return None
    return secret


def gateway_mcp_django_base_url() -> str | None:
    """Return configured ``mcp.django.base_url`` (``AGENTCC_MCP_DJANGO_BASE_URL``) if valid."""
    raw = getattr(settings, "AGENTCC_MCP_DJANGO_BASE_URL", None)
    if not raw:
        raw = os.environ.get("AGENTCC_MCP_DJANGO_BASE_URL", "")
    value = str(raw or "").strip().rstrip("/")
    if not value:
        return None
    parsed = urlparse(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    return value


def is_gateway_managed_key_channel_configured() -> bool:
    """Return True only when BOTH ``mcp.django.base_url`` and the internal MCP
    secret are configured and valid for gateway->Django managed key fetches."""
    return (
        gateway_mcp_django_base_url() is not None and internal_mcp_secret() is not None
    )


def connectors_runtime_url() -> str | None:
    """Return the configured REST connectors runtime base URL if set."""
    raw = getattr(settings, "AGENTCC_CONNECTORS_RUNTIME_URL", None)
    if not raw:
        raw = os.environ.get("AGENTCC_CONNECTORS_RUNTIME_URL", "")
    value = str(raw or "").strip().rstrip("/")
    return value or None


def resolve_platform_vendor_key(app_id: str) -> tuple[str | None, str]:
    """Resolve Future AGI's platform-managed vendor API key for ``app_id``.

    Lookup order:
    1. Active ``AgentccManagedUpstreamKey`` vault row (when the optional vault
       table is present) decrypted via ``CredentialManager``.
    2. Django settings or process environment variable
       ``MANAGED_VENDOR_KEY_<APP_ID>``.

    Returns ``(secret, source)`` where ``source`` is ``"vault"``, ``"env"``,
    or ``"unconfigured"``. Never logs or raises on missing keys.
    """
    if not is_valid_managed_app_id(app_id):
        return None, "unconfigured"

    try:
        from agentcc.models.managed_upstream_key import (  # type: ignore[import-not-found]
            AgentccManagedUpstreamKey,
        )
        from integrations.services.credentials import CredentialManager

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
            decrypted = CredentialManager.decrypt(bytes(row.encrypted_key))
            secret = (
                decrypted.get("api_key")
                if isinstance(decrypted, Mapping)
                else decrypted
            )
            if isinstance(secret, str) and secret.strip():
                return secret.strip(), "vault"
    except Exception:  # noqa: BLE001, S110 - optional vault table / pure unit context
        pass

    var_name = env_key_name(app_id)
    configured = getattr(settings, var_name, None)
    if not configured:
        configured = os.environ.get(var_name, "")
    if isinstance(configured, str) and configured.strip():
        return configured.strip(), "env"

    return None, "unconfigured"


def active_managed_vault_slots() -> set[str]:
    """Return active ``AgentccManagedUpstreamKey.provider_id`` values in one query."""
    try:
        from agentcc.models.managed_upstream_key import (  # type: ignore[import-not-found]
            AgentccManagedUpstreamKey,
        )

        return {
            str(pid).strip().lower()
            for pid in AgentccManagedUpstreamKey.objects.filter(
                status=AgentccManagedUpstreamKey.Status.ACTIVE,
            )
            .exclude(encrypted_key="")
            .values_list("provider_id", flat=True)
            if isinstance(pid, str) and pid.strip()
        }
    except Exception:  # noqa: BLE001 - optional vault table
        return set()


def is_platform_vendor_key_configured(
    app_id: str, *, active_vault_slots: set[str] | None = None
) -> bool:
    if not is_valid_managed_app_id(app_id):
        return False
    if active_vault_slots is not None:
        slot = managed_provider_slot(app_id)
        if slot in active_vault_slots or app_id.strip().lower() in active_vault_slots:
            return True
        var_name = env_key_name(app_id)
        configured = getattr(settings, var_name, None) or os.environ.get(var_name, "")
        return isinstance(configured, str) and bool(configured.strip())
    secret, _ = resolve_platform_vendor_key(app_id)
    return bool(secret)


def is_managed_vendor_provider(record: Mapping[str, Any] | None) -> bool:
    if not isinstance(record, Mapping):
        return False
    auth = record.get("auth")
    if isinstance(auth, Mapping) and auth.get("kind") == MANAGED_VENDOR_AUTH_KIND:
        return True
    cred = record.get("credential")
    return isinstance(cred, Mapping) and cred.get("kind") == MANAGED_VENDOR_AUTH_KIND


def managed_provider_readiness_problem(
    app_id: str,
    record: Mapping[str, Any] | None,
    *,
    active_vault_slots: set[str] | None = None,
    rest_runtime_configured: bool | None = None,
) -> tuple[str, str] | None:
    """Return ``(code, message)`` explaining why a managed provider is not ready,
    or ``None`` when ready to serve end-to-end."""
    if not isinstance(record, Mapping) or not is_managed_vendor_provider(record):
        return ("not_managed_provider", "Provider is not platform-managed.")
    lifecycle = record.get("lifecycle")
    if isinstance(lifecycle, Mapping) and lifecycle.get("status") == "sunset":
        return ("provider_sunset", "This managed provider has been sunset.")

    from agentcc.services.connector_catalog_filter import (
        has_unreachable_host,
        is_rest_provider,
    )

    if has_unreachable_host(record):
        return ("endpoint_unreachable", "Provider upstream host is unreachable.")

    if is_rest_provider(record):
        if rest_runtime_configured is False or (
            rest_runtime_configured is None and connectors_runtime_url() is None
        ):
            return (
                "connectors_runtime_unavailable",
                "Managed REST connectors require AGENTCC_CONNECTORS_RUNTIME_URL to be configured.",
            )

    if not is_gateway_managed_key_channel_configured():
        return (
            "managed_key_channel_not_configured",
            "Gateway managed-key channel (AGENTCC_MCP_DJANGO_BASE_URL and AGENTCC_MCP_DJANGO_SECRET) is not configured.",
        )

    if not is_platform_vendor_key_configured(
        app_id, active_vault_slots=active_vault_slots
    ):
        return (
            "managed_vendor_key_not_configured",
            f"Platform-managed vendor API key is not configured for {app_id}.",
        )

    return None


def is_managed_provider_ready(
    app_id: str,
    record: Mapping[str, Any] | None,
    *,
    active_vault_slots: set[str] | None = None,
    rest_runtime_configured: bool | None = None,
) -> bool:
    """Return True ONLY when a ``managed_vendor`` provider can actually serve:
    - active ``managed_vendor`` record with reachable transport/origin
    - for REST providers, a configured connectors runtime URL
    - gateway managed-key channel (``mcp.django.base_url`` + internal secret)
    - a real platform vendor API key configured in vault or env.
    """
    return (
        managed_provider_readiness_problem(
            app_id,
            record,
            active_vault_slots=active_vault_slots,
            rest_runtime_configured=rest_runtime_configured,
        )
        is None
    )


def managed_vendor_spec(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(record, Mapping) or not is_managed_vendor_provider(record):
        return None
    auth = record.get("auth") if isinstance(record.get("auth"), Mapping) else {}
    return {
        "managed_by": str(auth.get("managedBy") or MANAGED_BY_PLATFORM),  # type: ignore[union-attr]
        "billing_model": str(auth.get("billingModel") or MANAGED_BILLING_MODEL),  # type: ignore[union-attr]
        "requires_user_key": bool(auth.get("requiresUserKey", False)),  # type: ignore[union-attr]
    }


def normalized_auth_mode(record: Mapping[str, Any] | None) -> str | None:
    if not isinstance(record, Mapping):
        return None
    auth = record.get("auth")
    kind = auth.get("kind") if isinstance(auth, Mapping) else None
    if not kind:
        cred = record.get("credential")
        kind = cred.get("kind") if isinstance(cred, Mapping) else None
    if kind == MANAGED_VENDOR_AUTH_KIND:
        return MANAGED_VENDOR_AUTH_KIND
    if kind in ("api_key", "basic", "service_account"):
        return "api_key"
    if kind in ("oauth2", "mcp_oauth", "none", "local_setup"):
        return str(kind)
    return str(kind) if isinstance(kind, str) and kind else None


def app_auth_capabilities(
    provider_records: Iterable[Mapping[str, Any]],
    default_record: Mapping[str, Any] | None,
    *,
    managed_ready: bool | None = None,
    one_click_oauth_ready: bool | None = None,
) -> dict[str, Any]:
    """Compute structured auth capability metadata for a catalog app card."""
    records = [r for r in provider_records if isinstance(r, Mapping)]
    default_mode = normalized_auth_mode(default_record)

    ordered_modes: list[str] = []
    if default_mode and not (
        default_mode == MANAGED_VENDOR_AUTH_KIND and managed_ready is False
    ):
        ordered_modes.append(default_mode)

    supports_managed_instant = False
    supports_platform_oauth = False
    supports_custom_oauth = False
    supports_api_key = False

    for record in records:
        mode = normalized_auth_mode(record)
        if mode == MANAGED_VENDOR_AUTH_KIND and managed_ready is False:
            continue
        if mode and mode not in ordered_modes:
            ordered_modes.append(mode)

        auth = record.get("auth") if isinstance(record.get("auth"), Mapping) else {}
        kind = auth.get("kind") if isinstance(auth, Mapping) else None
        if not kind:
            cred = record.get("credential")
            kind = cred.get("kind") if isinstance(cred, Mapping) else None
        if kind == MANAGED_VENDOR_AUTH_KIND:
            if managed_ready is not False:
                supports_managed_instant = True
        elif kind in ("api_key", "basic", "service_account"):
            supports_api_key = True
        elif kind == "mcp_oauth":
            if one_click_oauth_ready is not False:
                supports_platform_oauth = True
            supports_custom_oauth = True
        elif kind == "oauth2":
            oauth2 = (
                auth.get("oauth2")
                if isinstance(auth, Mapping) and isinstance(auth.get("oauth2"), Mapping)
                else {}
            )
            client_sources = oauth2.get("clientSources") or []
            registration = oauth2.get("registration") or []
            if one_click_oauth_ready is not False and (
                "platform" in client_sources
                or "dcr" in registration
                or "cimd" in registration
            ):
                supports_platform_oauth = True
            if (
                "org" in client_sources
                or "preregistered" in registration
                or not client_sources
            ):
                supports_custom_oauth = True

    if one_click_oauth_ready is True:
        supports_platform_oauth = True
    elif one_click_oauth_ready is False:
        supports_platform_oauth = False

    if default_mode == MANAGED_VENDOR_AUTH_KIND and managed_ready is False:
        default_mode = ordered_modes[0] if ordered_modes else None

    return {
        "auth_modes": ordered_modes,
        "default_auth_mode": default_mode,
        "supports_managed_instant": supports_managed_instant,
        "supports_platform_oauth": supports_platform_oauth,
        "supports_one_click_oauth": supports_platform_oauth,
        "supports_custom_oauth": supports_custom_oauth,
        "supports_api_key": supports_api_key,
    }


def resolve_gateway_managed_credential(
    body: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """Handle an internal gateway request for a Future AGI platform-managed vendor key.

    Expects ``{"vendor": "futureagi_managed", "app_id": "<app_id>"}`` (optional
    ``org_id``, ``server_id``). Returns ``(payload, http_status)``.
    """
    app_id = body.get("app_id") or body.get("server_id")
    if not is_valid_managed_app_id(app_id):
        return {"error": "invalid_request"}, 400
    secret, source = resolve_platform_vendor_key(app_id)  # type: ignore[arg-type]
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
            "credential_version": 1,
        },
        200,
    )
