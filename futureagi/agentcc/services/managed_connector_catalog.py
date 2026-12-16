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
    except Exception:  # noqa: BLE001, S110 - boundary exception handling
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


def active_managed_vault_slots() -> set[str]:
    """Return all active ``AgentccManagedUpstreamKey.provider_id`` values in one query.

    Used by catalog listing to avoid N+1 DB lookups across 2,400+ catalog apps.
    """
    try:
        from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey

        return {
            str(pid).strip().lower()
            for pid in AgentccManagedUpstreamKey.objects.filter(
                status=AgentccManagedUpstreamKey.Status.ACTIVE,
            )
            .exclude(encrypted_key="")
            .values_list("provider_id", flat=True)
            if isinstance(pid, str) and pid.strip()
        }
    except Exception:  # noqa: BLE001 - boundary exception handling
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


def is_managed_provider_ready(
    app_id: str,
    record: Mapping[str, Any] | None,
    *,
    active_vault_slots: set[str] | None = None,
) -> bool:
    """Return True ONLY when a managed_vendor provider is actually ready to serve:
    - active managed_vendor record with reachable transport/origin
    - for REST providers, a configured connectors runtime URL
    - a real platform vendor API key configured in vault or env (OME-1440).
    """
    if not isinstance(record, Mapping):
        return False
    auth = record.get("auth")
    if not isinstance(auth, Mapping) or auth.get("kind") != MANAGED_VENDOR_AUTH_KIND:
        return False
    if (record.get("lifecycle") or {}).get("status") == "sunset":
        return False
    try:
        from agentcc.services import unreachable_hosts

        if unreachable_hosts.transport_url_bad_host(record) is not None:
            return False
        if record.get("kind") == "rest":
            if (
                unreachable_hosts.rest_provider_demo_or_placeholder_host(record)
                is not None
            ):
                return False
            if (
                unreachable_hosts.rest_provider_unreachable_origin_host(record)
                is not None
            ):
                return False
            runtime_url = getattr(
                settings, "AGENTCC_CONNECTORS_RUNTIME_URL", None
            ) or os.environ.get("AGENTCC_CONNECTORS_RUNTIME_URL", "")
            if not (isinstance(runtime_url, str) and runtime_url.strip()):
                return False
    except Exception:  # noqa: BLE001 - boundary exception handling
        return False
    return is_platform_vendor_key_configured(
        app_id, active_vault_slots=active_vault_slots
    )


def _dcr_one_click_enabled() -> bool:
    raw = (
        str(os.environ.get("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", "") or "")
        .strip()
        .lower()
    )
    return raw in ("1", "true", "yes", "on")


def is_platform_oauth_client_configured(
    app_id: str, record: Mapping[str, Any] | None
) -> bool:
    """Return True ONLY when an OAuth provider can actually complete 1-click sign-in
    in this deployment without the customer registering their own OAuth app.

    Requirements (OME-1453):
    - Upstream OAuth feature must be enabled (``UPSTREAM_OAUTH``).
    - No pending ``clientApproval``.
    - A real Future AGI platform OAuth client ID + secret is configured in the
      operator clients file (for pre-registered platform apps) or via
      ``AGENTCC_CONNECTOR_CLIENT_<GROUP>_ID`` + ``_SECRET`` (when no URL
      variable selects the token/revocation host); OR the operator explicitly
      opted into dynamic client registration 1-click via
      ``AGENTCC_MCP_DCR_ONE_CLICK_ENABLED=true`` for ``mcp_oauth`` / ``dcr`` /
      ``cimd`` providers.
    """
    if not isinstance(record, Mapping):
        return False
    auth = record.get("auth")
    if not isinstance(auth, Mapping):
        return False
    kind = auth.get("kind")
    if kind not in ("oauth2", "mcp_oauth"):
        return False

    try:
        from agentcc import mcp_features

        if not mcp_features.enabled(mcp_features.UPSTREAM_OAUTH):
            return False
    except Exception:  # noqa: BLE001 - boundary exception handling
        return False

    approval = auth.get("clientApproval")
    if (
        isinstance(approval, Mapping)
        and approval.get("required") is True
        and not approval.get("approvedAt")
    ):
        return False

    if kind == "mcp_oauth":
        if _dcr_one_click_enabled():
            return True
        # Without explicit DCR opt-in, require a configured platform OAuth client.
        try:
            from agentcc.services import connector_oauth_clients as oauth_clients
            from agentcc.services import microsoft_client_identity as ms_identity

            if not oauth_clients.CATALOG_NAME.fullmatch(app_id):
                return False
            id_name, secret_name = oauth_clients.env_names(app_id)
            if (os.environ.get(id_name) or "").strip() and (
                os.environ.get(secret_name) or ""
            ).strip():
                return True
            clients_path = (
                os.environ.get(oauth_clients.CLIENTS_FILE_ENV) or ""
            ).strip()
            if not clients_path:
                return False
            entries, problem = ms_identity.file_metadata(clients_path)
            return problem is None and app_id in entries
        except Exception:  # noqa: BLE001 - boundary exception handling
            return False

    oauth2 = auth.get("oauth2")
    if not isinstance(oauth2, Mapping):
        return False
    registration = oauth2.get("registration") or []
    if ("dcr" in registration or "cimd" in registration) and _dcr_one_click_enabled():
        return True

    client_sources = oauth2.get("clientSources") or []
    if client_sources and "platform" not in client_sources:
        return False

    try:
        from agentcc.services import connector_oauth_clients as oauth_clients
        from agentcc.services import microsoft_client_identity as ms_identity
        from agentcc.services import microsoft_connect_gate as microsoft

        group = str(oauth2.get("clientGroup") or app_id).strip()
        if not oauth_clients.CATALOG_NAME.fullmatch(group):
            return False
        if not microsoft.platform_allowed(app_id=app_id, client_group=group):
            return False

        token_url = str(oauth2.get("tokenUrl") or "")
        rev = oauth2.get("revocation")
        rev_url = str(rev.get("url") or "") if isinstance(rev, Mapping) else None
        if oauth_clients._endpoint_set_by_variable(token_url, rev_url) is not None:
            return False

        if app_id not in oauth_clients.PREREGISTERED_PLATFORM_APPS:
            id_name, secret_name = oauth_clients.env_names(group)
            if (os.environ.get(id_name) or "").strip() and (
                os.environ.get(secret_name) or ""
            ).strip():
                return True

        clients_path = (os.environ.get(oauth_clients.CLIENTS_FILE_ENV) or "").strip()
        if not clients_path:
            return False
        entries, problem = ms_identity.file_metadata(clients_path)
        return problem is None and group in entries
    except Exception:  # noqa: BLE001 - boundary exception handling
        return False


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
    *,
    managed_ready: bool | None = None,
    one_click_oauth_ready: bool | None = None,
) -> dict[str, Any]:
    """Compute Composio-class auth capability fields for a catalog app card.

    When ``managed_ready`` or ``one_click_oauth_ready`` are provided (live API
    rendering), ``supports_managed_instant`` and ``supports_platform_oauth`` /
    ``supports_one_click_oauth`` reflect real deployment readiness instead of
    promising unconfigured platform credentials (OME-1440, OME-1453).
    """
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
        kind = auth.get("kind")  # type: ignore[union-attr]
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
                auth.get("oauth2") if isinstance(auth.get("oauth2"), Mapping) else {}  # type: ignore[union-attr]
            )
            client_sources = oauth2.get("clientSources") or []  # type: ignore[union-attr]
            registration = oauth2.get("registration") or []  # type: ignore[union-attr]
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
