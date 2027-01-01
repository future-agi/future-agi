"""True 1-click OAuth & Instant Quick-Connect orchestration for catalog connectors.

Handles all four connector onboarding paths in a single HTTP round-trip:
1. ``no_auth`` / ``managed_vendor`` Instant: atomically enables MCP (if admin),
   provisions server + virtual server with safe write-approval posture, pushes
   to gateway, and returns ``status="connected"``.
2. DCR / CIMD Remote Vendor MCP: atomically enables MCP (if admin), runs
   SSRF-safe ``.well-known`` discovery, automatically registers a shared DCR
   client (zero manual confirmation wizard), provisions server + virtual server
   if absent, starts PKCE S256 OAuth with ``__Host-`` state cookie, and returns
   ``status="redirect"`` (``mode="oauth_dcr"``).
3. Pre-Registered Platform OAuth (e.g. Google, GitHub, Slack, HubSpot,
   Salesforce, Asana, Dropbox, Box, Zoom, Zendesk, etc.): resolves Future AGI's
   installed platform OAuth client (or org's own client), provisions server +
   virtual server if absent, starts PKCE S256 OAuth with ``__Host-`` cookie,
   and returns ``status="redirect"`` (``mode="oauth_platform"``).
4. Structured Fallback: returns ``status="requires_input"`` with exact field
   descriptors (``api_key``, ``own_oauth_app``, or ``url_variables``) so the
   caller never hits a dead end.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import structlog
from django.core import signing
from django.db import transaction

from accounts.models import Organization, User
from agentcc import mcp_features
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.permissions import may_change_gateway
from agentcc.serializers.org_config import (
    allow_server_addition,
    connector_server_addition,
)
from agentcc.services import (
    config_push,
    connector_catalog,
    connector_catalog_oauth,
    connector_k2,
    mcp_oauth_cancellation,
)
from agentcc.services import connector_oauth_clients as oauth_clients
from agentcc.services import connector_oauth_readiness as oauth_readiness
from agentcc.services import managed_connector_catalog as managed_catalog
from agentcc.services import mcp_connect_clients as connect_clients
from agentcc.services import mcp_shared_oauth as shared_account
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import microsoft_connect_gate as microsoft
from agentcc.services.connector_catalog_filter import (
    ONE_CLICK_MODE_PRIORITY,
    _provider_auth_kind,
    _provider_supports_dcr_or_cimd,
    classify_one_click_mode,
    is_local_stdio_provider,
    is_rest_provider,
    is_sunset_app,
    resolve_app_alias,
)
from agentcc.services.org_config_writer import (
    GATEWAY_SYNC_FAILED_MESSAGE,
    is_gateway_synced,
    lock_org,
    write_config_version_with,
)

logger = structlog.get_logger(__name__)

_TEMPLATE_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")
_ALLOWED_ERAS = frozenset(
    {"auto", "2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}
)
_DCR_FALLBACK_CODES = frozenset(
    {
        "app_registration_off",
        "dcr_unavailable",
        "oauth_client_unavailable",
        "registration_failed",
        "registration_refused",
        "discovery_failed",
    }
)


class QuickConnectError(Exception):
    """Typed refusal for quick-connect requests that cannot proceed."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class QuickConnectCookie:
    """``__Host-`` OAuth state cookie to attach on redirect responses."""

    name: str
    value: str
    max_age: int


QUICK_CONNECT_CTX_COOKIE = "__Host-fagi_mcp_qc_ctx"
_QUICK_CONNECT_CTX_SALT = "agentcc.quick_connect.ctx"


@dataclass(frozen=True)
class QuickConnectResult:
    """Structured quick-connect response plus optional OAuth browser cookies."""

    payload: dict[str, Any]
    cookie: QuickConnectCookie | None = None
    context_cookie: QuickConnectCookie | None = None


def _state_hash_from_authorize_url(authorize_url: str) -> str:
    state_vals = parse_qs(urlsplit(authorize_url).query).get("state") or []
    state = state_vals[0] if state_vals else ""
    if not state:
        return ""
    return hashlib.sha256(state.encode("utf-8")).hexdigest()[:32]


def build_quick_connect_context_cookie(
    *,
    authorize_url: str,
    app_id: str,
    app_name: str,
    return_to: str | None,
    max_age: int,
) -> QuickConnectCookie | None:
    """Create a signed HttpOnly/Secure/Lax cookie preserving app/return_to across callback."""
    state_hash = _state_hash_from_authorize_url(authorize_url)
    if not state_hash or not app_id:
        return None
    data: dict[str, str] = {"sh": state_hash, "app_id": app_id, "app_name": app_name}
    if return_to:
        data["return_to"] = return_to
    signer = signing.TimestampSigner(salt=_QUICK_CONNECT_CTX_SALT)
    signed_val = signer.sign(json.dumps(data, separators=(",", ":"), sort_keys=True))
    return QuickConnectCookie(
        name=QUICK_CONNECT_CTX_COOKIE,
        value=signed_val,
        max_age=max_age,
    )


def read_quick_connect_context_cookie(
    cookies: Mapping[str, str],
    state: str | None,
    *,
    max_age: int = 900,
) -> dict[str, str] | None:
    """Verify and decode the signed quick-connect context cookie for ``state``."""
    raw = cookies.get(QUICK_CONNECT_CTX_COOKIE)
    if not isinstance(raw, str) or not raw or not isinstance(state, str) or not state:
        return None
    signer = signing.TimestampSigner(salt=_QUICK_CONNECT_CTX_SALT)
    try:
        unsigned = signer.unsign(raw, max_age=max_age)
        parsed = json.loads(unsigned)
    except (signing.BadSignature, ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    expected_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()[:32]
    if parsed.get("sh") != expected_hash:
        return None
    app_id = parsed.get("app_id")
    if not isinstance(app_id, str) or not app_id:
        return None
    out: dict[str, str] = {
        "app_id": app_id,
        "app_name": str(parsed.get("app_name") or app_id),
    }
    ret = parsed.get("return_to")
    if (
        isinstance(ret, str)
        and ret.startswith("/dashboard/gateway/")
        and "//" not in ret
    ):
        out["return_to"] = ret
    return out


def is_server_gateway_synced(org: Organization, server_id: str) -> bool:
    """Check live gateway MCP status to confirm whether ``server_id`` is synced."""
    from agentcc.services.gateway_client import GatewayClientError, get_gateway_client

    org_id = getattr(org, "pk", None) or getattr(org, "id", None)
    if not org_id:
        return False
    try:
        live = get_gateway_client().mcp_status(org_id=str(org_id))
    except (GatewayClientError, Exception):  # noqa: BLE001 - fail closed on sync check
        return False
    if not isinstance(live, Mapping):
        return False
    servers = live.get("servers")
    if not isinstance(servers, list):
        return False
    for row in servers:
        if not isinstance(row, Mapping):
            continue
        sid = row.get("server_id") or row.get("id")
        if str(sid or "") == server_id:
            return True
    return False


def _validate_return_to(return_to: str | None) -> str | None:
    if return_to is None:
        return None
    cleaned = return_to.strip()
    if not cleaned:
        return None
    if (
        not cleaned.startswith("/")
        or cleaned.startswith("//")
        or "\n" in cleaned
        or "\r" in cleaned
        or "\x00" in cleaned
    ):
        raise QuickConnectError(
            "invalid_return_to",
            "return_to must be a relative path starting with '/'.",
            status=400,
        )
    parts = urlsplit(cleaned)
    if parts.scheme or parts.netloc:
        raise QuickConnectError(
            "invalid_return_to",
            "return_to must not include a scheme or host.",
            status=400,
        )
    return cleaned


def _virtual_server_mcp_url(slug: str) -> str:
    """Return the gateway MCP URL for a connector's virtual server slug."""
    try:
        from agentcc.mcp_oauth import config as mcp_oauth_config

        bases = mcp_oauth_config.resource_bases()
        if bases:
            return f"{bases[0].rstrip('/')}/v/{slug}"
    except (ImportError, AttributeError, ValueError) as exc:
        logger.debug(
            "quick_connect_mcp_url_fallback",
            slug=slug,
            error_type=type(exc).__name__,
        )
    return f"/mcp/v/{slug}"


def _active_org_mcp(org: Organization) -> dict[str, Any]:
    active = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .only("mcp")
        .first()
    )
    if active is None or not isinstance(active.mcp, dict):
        return {}
    return active.mcp


def _find_existing_server(
    mcp: Mapping[str, Any], canonical_app_id: str, raw_app_id: str
) -> tuple[str | None, Mapping[str, Any] | None]:
    servers = mcp.get("servers")
    if not isinstance(servers, Mapping):
        return None, None
    for candidate in (canonical_app_id, raw_app_id):
        entry = servers.get(candidate)
        if isinstance(entry, Mapping):
            return candidate, entry
    for server_id, entry in servers.items():
        if not isinstance(entry, Mapping):
            continue
        ref = entry.get("catalog_ref")
        if isinstance(ref, str) and ref.split("/", 1)[0] in (
            canonical_app_id,
            raw_app_id,
        ):
            return str(server_id), entry
    return None, None


def _missing_url_variable_fields(
    provider: Mapping[str, Any],
    supplied: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Return structured field descriptors for required URL variables missing values."""
    transport = provider.get("transport")
    url_template = ""
    raw_vars: Mapping[str, Any] = {}
    if isinstance(transport, Mapping):
        url_template = str(transport.get("url") or "")
        if isinstance(transport.get("urlVariables"), Mapping):
            raw_vars = transport["urlVariables"]
    auth = provider.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    if not raw_vars and isinstance(oauth2, Mapping):
        if isinstance(oauth2.get("urlVariables"), Mapping):
            raw_vars = oauth2["urlVariables"]

    referenced = {
        name
        for name in _TEMPLATE_VAR_RE.findall(url_template)
        if name.lower() != "connectorshost"
    }
    if isinstance(oauth2, Mapping):
        for ep_key in ("authorizeUrl", "tokenUrl"):
            ep = oauth2.get(ep_key)
            if isinstance(ep, str):
                referenced.update(_TEMPLATE_VAR_RE.findall(ep))
        rev = oauth2.get("revocation")
        if isinstance(rev, Mapping) and isinstance(rev.get("url"), str):
            referenced.update(_TEMPLATE_VAR_RE.findall(rev["url"]))

    names = sorted(referenced | {k for k in raw_vars if k.lower() != "connectorshost"})
    missing: list[dict[str, Any]] = []
    for name in names:
        raw_spec = raw_vars.get(name)
        spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
        default = spec.get("default")
        val = supplied.get(name)
        if isinstance(val, str) and val.strip():
            continue
        if isinstance(default, str) and default.strip():
            continue
        missing.append(
            {
                "name": name,
                "label": str(spec.get("label") or name.replace("_", " ").title()),
                "type": "text",
                "required": True,
                "help": str(spec.get("description") or f"Enter {name}."),
                "help_url": "",
                "default": "",
                "pattern": str(spec.get("pattern") or ""),
            }
        )
    return missing


def _api_key_fields(provider: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_auth = provider.get("auth")
    auth: Mapping[str, Any] = raw_auth if isinstance(raw_auth, Mapping) else {}
    raw_cred = provider.get("credential")
    cred: Mapping[str, Any] = raw_cred if isinstance(raw_cred, Mapping) else {}
    parts = auth.get("credentialParts")
    fields: list[dict[str, Any]] = []
    if isinstance(parts, list):
        for idx, part in enumerate(parts):
            if not isinstance(part, Mapping):
                continue
            if part.get("value") is not None and not part.get("secret"):
                continue  # constant non-secret part
            is_secret = bool(part.get("secret") is True or part.get("kind") == "secret")
            name = str(part.get("name") or f"credential_{idx}")
            fields.append(
                {
                    "name": name,
                    "label": str(
                        part.get("label")
                        or (cred.get("label") if is_secret else "")
                        or name.replace("_", " ").title()
                    ),
                    "type": "secret" if is_secret else "text",
                    "required": True,
                    "help": str(part.get("help") or auth.get("help") or ""),
                    "help_url": str(
                        part.get("helpUrl")
                        or part.get("help_url")
                        or auth.get("helpUrl")
                        or auth.get("help_url")
                        or ""
                    ),
                    "default": str(part.get("default") or ""),
                    "pattern": str(part.get("pattern") or ""),
                }
            )
    if not fields:
        fields.append(
            {
                "name": "api_key",
                "label": str(cred.get("label") or auth.get("label") or "API Key"),
                "type": "secret",
                "required": True,
                "help": str(cred.get("help") or auth.get("help") or ""),
                "help_url": str(
                    cred.get("help_url")
                    or auth.get("helpUrl")
                    or auth.get("help_url")
                    or ""
                ),
                "default": "",
                "pattern": "",
            }
        )
    return fields


def _own_oauth_app_fields(client_group: str) -> list[dict[str, Any]]:
    return [
        {
            "name": "client_id",
            "label": "OAuth Client ID",
            "type": "text",
            "required": True,
            "help": f"Client ID from your organization's {client_group} OAuth app.",
            "help_url": "",
            "default": "",
            "pattern": "",
        },
        {
            "name": "client_secret",
            "label": "OAuth Client Secret",
            "type": "secret",
            "required": True,
            "help": f"Client secret from your organization's {client_group} OAuth app.",
            "help_url": "",
            "default": "",
            "pattern": "",
        },
    ]


def _requires_input_result(
    *,
    mode: str,
    app_id: str,
    provider_id: str | None,
    reason: str,
    message: str,
    fields: list[dict[str, Any]],
    redirect_uri: str | None = None,
    client_group: str | None = None,
) -> QuickConnectResult:
    payload: dict[str, Any] = {
        "status": "requires_input",
        "mode": mode,
        "app_id": app_id,
        "provider_id": provider_id,
        "reason": reason,
        "message": message,
        "fields": fields,
    }
    if redirect_uri:
        payload["redirect_uri"] = redirect_uri
    if client_group:
        payload["client_group"] = client_group
    return QuickConnectResult(payload=payload)


def _select_provider(
    app_id: str,
    card: Mapping[str, Any],
    provider_id: str | None,
    *,
    rest_runtime_configured: bool | None,
) -> Mapping[str, Any] | None:
    providers = [p for p in (card.get("providers") or ()) if isinstance(p, Mapping)]
    if provider_id:
        for prov in providers:
            if str(prov.get("id") or "") == provider_id:
                return prov
        raise QuickConnectError(
            "provider_not_found",
            f"Provider '{provider_id}' not found on connector '{app_id}'.",
            status=404,
        )
    best_provider: Mapping[str, Any] | None = None
    best_rank = 99
    for prov in providers:
        mode = classify_one_click_mode(
            app_id,
            prov,
            rest_runtime_configured=rest_runtime_configured,
        )
        if mode is not None:
            rank = ONE_CLICK_MODE_PRIORITY.get(mode, 98)
            if rank < best_rank:
                best_provider = prov
                best_rank = rank
                if best_rank == 0:
                    break
    if best_provider is not None:
        return best_provider
    default_id = str(card.get("default_provider") or "").strip()
    if default_id:
        for prov in providers:
            if str(prov.get("id") or "") == default_id:
                return prov
    return providers[0] if providers else None


def _api_key_fallback_provider(card: Mapping[str, Any]) -> Mapping[str, Any] | None:
    for prov in card.get("providers") or ():
        if not isinstance(prov, Mapping) or is_local_stdio_provider(prov):
            continue
        if _provider_auth_kind(prov) in (
            "api_key",
            "bearer",
            "basic",
            "service_account",
        ):
            return prov
    return None


def _quick_connect_instant_or_no_auth(
    org: Organization,
    user: User,
    *,
    canonical_app_id: str,
    raw_app_id: str,
    card: Mapping[str, Any],
    provider: Mapping[str, Any],
    explicit_provider: bool,
    url_variables: Mapping[str, str],
) -> QuickConnectResult:
    provider_id = str(provider.get("id") or "")
    auth_kind = _provider_auth_kind(provider)
    is_managed = auth_kind != "none" and managed_catalog.is_managed_vendor_provider(
        provider
    )
    mode = "instant" if is_managed else "no_auth"

    if is_managed:
        problem = managed_catalog.managed_provider_readiness_problem(
            canonical_app_id, provider
        )
        if problem is not None:
            if not explicit_provider:
                fallback = _api_key_fallback_provider(card)
                if fallback is not None:
                    return _requires_input_result(
                        mode="api_key",
                        app_id=canonical_app_id,
                        provider_id=str(fallback.get("id") or ""),
                        reason="api_key_required",
                        message=(
                            f"Instant access is not configured for {canonical_app_id}; "
                            "provide an API key to connect."
                        ),
                        fields=_api_key_fields(fallback),
                    )
            raise QuickConnectError(problem[0], problem[1], status=503)

    missing_vars = _missing_url_variable_fields(provider, url_variables)
    if missing_vars:
        return _requires_input_result(
            mode="url_variables",
            app_id=canonical_app_id,
            provider_id=provider_id,
            reason="url_variables_required",
            message="Supply the required endpoint variables to connect.",
            fields=missing_vars,
        )

    active_mcp = _active_org_mcp(org)
    existing_sid, existing_entry = _find_existing_server(
        active_mcp, canonical_app_id, raw_app_id
    )
    if existing_sid is not None and existing_entry is not None:
        if existing_entry.get("enabled", True) is not False:
            vs_map = active_mcp.get("virtual_servers")
            vs_entry = vs_map.get(existing_sid) if isinstance(vs_map, Mapping) else None
            vs_id = (
                str(vs_entry.get("id") or "") if isinstance(vs_entry, Mapping) else ""
            )
            vs_tools = (
                vs_entry.get("tools", {}).get("include")
                if isinstance(vs_entry, Mapping)
                and isinstance(vs_entry.get("tools"), Mapping)
                else None
            )
            tools_count = len(vs_tools) if isinstance(vs_tools, list) else 0
            live_synced = is_server_gateway_synced(org, existing_sid)
            already_payload: dict[str, Any] = {
                "status": "connected",
                "mode": mode,
                "app_id": canonical_app_id,
                "provider_id": provider_id,
                "server_id": existing_sid,
                "scope": "workspace",
                "tools_count": tools_count,
                "mcp_url": _virtual_server_mcp_url(existing_sid),
                "virtual_server_id": vs_id or None,
                "gateway_synced": live_synced,
                "mcp_enabled": active_mcp.get("enabled") is True,
                "mcp_turned_on": False,
                "already_connected": True,
            }
            if not live_synced:
                already_payload["gateway_warning"] = GATEWAY_SYNC_FAILED_MESSAGE
            return QuickConnectResult(payload=already_payload)

    if not may_change_gateway(user, org):
        raise QuickConnectError(
            "not_admin",
            "Only an Owner or Admin can add a connector to the organization.",
            status=403,
        )

    try:
        added = connector_catalog.add_connector(
            org,
            canonical_app_id,
            provider_id=provider_id,
            mode="agent",
            url_variables=url_variables,
            actor=user,
            credential=None,
        )
    except connector_catalog.ConnectorForbidden as exc:
        raise QuickConnectError(exc.code, str(exc), status=403) from None
    except connector_catalog.ConnectorNotFound as exc:
        raise QuickConnectError(exc.code, str(exc), status=404) from None
    except connector_catalog.ConnectorConflict as exc:
        raise QuickConnectError(exc.code, str(exc), status=409) from None
    except connector_catalog.ConnectorListingFailed as exc:
        raise QuickConnectError(exc.code, str(exc), status=502) from None
    except connector_catalog.CatalogUnavailable as exc:
        raise QuickConnectError(exc.code, str(exc), status=503) from None
    except connector_catalog.ConnectorCatalogError as exc:
        raise QuickConnectError(exc.code, str(exc), status=400) from None

    baseline = added.get("baseline")
    tools_count = (
        int(baseline["tool_count"])
        if isinstance(baseline, Mapping) and isinstance(baseline.get("tool_count"), int)
        else len(added.get("tools") or [])
    )
    vs = added.get("virtual_server")
    slug = (
        str(vs.get("slug") or added.get("server_id") or canonical_app_id)
        if isinstance(vs, Mapping)
        else str(added.get("server_id") or canonical_app_id)
    )
    vs_id = str(vs.get("id") or "") if isinstance(vs, Mapping) else ""
    synced = bool(added.get("gateway_synced", True))
    payload: dict[str, Any] = {
        "status": "connected",
        "mode": mode,
        "app_id": canonical_app_id,
        "provider_id": provider_id,
        "server_id": str(added.get("server_id") or canonical_app_id),
        "scope": "workspace",
        "tools_count": tools_count,
        "mcp_url": _virtual_server_mcp_url(slug),
        "virtual_server_id": vs_id or None,
        "gateway_synced": synced,
        "mcp_enabled": bool(added.get("mcp_enabled", True)),
        "mcp_turned_on": bool(added.get("mcp_turned_on", False)),
        "already_connected": False,
    }
    if not synced:
        payload["gateway_warning"] = str(
            added.get("gateway_warning") or GATEWAY_SYNC_FAILED_MESSAGE
        )
    return QuickConnectResult(payload=payload)


def _provider_declared_scopes(provider: Mapping[str, Any]) -> tuple[str, ...]:
    auth = provider.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    raw = oauth2.get("scopes") if isinstance(oauth2, Mapping) else None
    if isinstance(raw, list):
        return tuple(str(s).strip() for s in raw if isinstance(s, str) and s.strip())
    return ()


def _register_shared_dcr_client(
    found: connect.Discovery, provider: Mapping[str, Any]
) -> None:
    """Register Future AGI's shared DCR client, retrying with PRM/AS/catalog ``scope``
    when the vendor rejects scopeless RFC 7591 registration (e.g. Gong)."""
    if connect.uses_client_document(found, connect.takes_us_by_itself(found)):
        return
    try:
        connect.register_shared_client(found)
        return
    except connect.ConnectRefused:
        scopes = found.scopes or _provider_declared_scopes(provider)
        if not scopes:
            raise
        spec = connect._shared_spec(found)
        if spec.metadata.get("scope"):
            raise
        scoped_meta = {**spec.metadata, "scope": " ".join(scopes)}
        scoped_spec = connect._ClientSpec(spec.redirect_uri, scoped_meta, None)
        connect._registered_client(found, spec=scoped_spec)


def _can_fallback_to_platform_oauth(
    canonical_app_id: str,
    provider: Mapping[str, Any],
) -> bool:
    """Return True when a DCR/CIMD provider also allows ``preregistered`` and
    has an installed Future AGI platform OAuth client."""
    modes = oauth_readiness.oauth2_registration_modes(provider)
    if "preregistered" not in modes:
        return False
    return oauth_readiness.provider_platform_client_installed(
        provider, app_id=canonical_app_id
    )


def _quick_connect_dcr(
    org: Organization,
    user: User,
    *,
    canonical_app_id: str,
    raw_app_id: str,
    app_name: str,
    app_description: str,
    provider: Mapping[str, Any],
    scope: str,
    url_variables: Mapping[str, str],
    return_to: str | None,
    individual_authenticated: bool,
) -> QuickConnectResult:
    provider_id = str(provider.get("id") or "")
    client_group = (
        oauth_readiness.provider_client_group(provider, app_id=canonical_app_id)
        or canonical_app_id
    )

    def _dcr_fallback(
        reason: str,
        message: str,
        *,
        plan_provider_id: str,
        discovered: connect.Discovery | None = None,
    ) -> QuickConnectResult:
        if _can_fallback_to_platform_oauth(canonical_app_id, provider):
            logger.info(
                "quick_connect_dcr_fallback_to_platform_oauth",
                app_id=canonical_app_id,
                provider_id=plan_provider_id,
                reason=reason,
            )
            return _quick_connect_platform_oauth(
                org,
                user,
                canonical_app_id=canonical_app_id,
                raw_app_id=raw_app_id,
                app_name=app_name,
                app_description=app_description,
                provider=provider,
                scope=scope,
                url_variables=url_variables,
                return_to=return_to,
                individual_authenticated=individual_authenticated,
                discovered_fallback=discovered,
            )
        return _requires_input_result(
            mode="own_oauth_app",
            app_id=canonical_app_id,
            provider_id=plan_provider_id,
            reason=reason,
            message=message,
            fields=_own_oauth_app_fields(client_group),
            redirect_uri=connect.callback_url(),
            client_group=client_group,
        )

    if not mcp_features.enabled(mcp_features.UPSTREAM_OAUTH):
        raise QuickConnectError(
            "upstream_oauth_disabled",
            "Upstream OAuth sign-in is not enabled on this deployment.",
            status=409,
        )
    if microsoft.blocked(provider, app_id=canonical_app_id, client_group=client_group):
        raise QuickConnectError(microsoft.CODE, microsoft.MESSAGE, status=409)

    missing_vars = _missing_url_variable_fields(provider, url_variables)
    if missing_vars:
        return _requires_input_result(
            mode="url_variables",
            app_id=canonical_app_id,
            provider_id=provider_id,
            reason="url_variables_required",
            message="Supply the required endpoint variables before signing in.",
            fields=missing_vars,
        )

    try:
        plan = connector_catalog_oauth.resolve_oauth_plan(
            canonical_app_id, provider_id=provider_id or None
        )
        rendered_url, resolved_vars = connector_catalog_oauth.render_url(
            plan.url_template, plan.variables, url_variables
        )
    except connector_catalog_oauth.ConnectorCatalogError as exc:
        raise QuickConnectError(exc.code, str(exc), status=400) from None

    active_mcp = _active_org_mcp(org)
    existing_sid, existing_entry = _find_existing_server(
        active_mcp, canonical_app_id, raw_app_id
    )
    server_id = existing_sid or canonical_app_id
    mcp_turned_on = False
    mcp_enabled = active_mcp.get("enabled") is True
    gateway_synced = True

    if existing_entry is None:
        if not may_change_gateway(user, org):
            raise QuickConnectError(
                "not_admin",
                "Only an Owner or Admin can add a new OAuth connector to the organization.",
                status=403,
            )
        if not mcp_features.app_registration_enabled():
            return _dcr_fallback(
                "app_registration_disabled",
                (
                    "Automatic OAuth registration is disabled on this deployment. "
                    "Configure your organization's OAuth app or enable app registration."
                ),
                plan_provider_id=plan.provider_id,
            )

        found: connect.Discovery | None = None
        try:
            found = connect.discover(rendered_url)
            host = connect.takes_us_by_itself(found)
            if host is None:
                return _dcr_fallback(
                    "dcr_unavailable",
                    (
                        "This vendor does not advertise dynamic client registration "
                        "or CIMD. Configure your organization's OAuth app."
                    ),
                    plan_provider_id=plan.provider_id,
                    discovered=found,
                )
            _register_shared_dcr_client(found, provider)
        except connect.ConnectRefused as refused:
            if refused.code in _DCR_FALLBACK_CODES or refused.status in (
                403,
                404,
                409,
                502,
            ):
                return _dcr_fallback(
                    "dcr_unavailable",
                    str(refused),
                    plan_provider_id=plan.provider_id,
                    discovered=found,
                )
            raise QuickConnectError(
                refused.code, str(refused), status=refused.status
            ) from None

        use_shared = scope == "workspace" and "agent" in plan.modes
        cred_block: dict[str, object] = (
            {"mode": "shared", "kind": "oauth"} if use_shared else {"mode": "per_user"}
        )
        server_def: dict[str, object] = {
            "url": rendered_url,
            "transport": plan.transport,
            "era": plan.era,
            "catalog_ref": plan.catalog_ref,
            "credential": cred_block,
        }
        if resolved_vars:
            server_def["url_variables"] = resolved_vars
        if plan.timeout_ms is not None:
            server_def["timeout_ms"] = plan.timeout_ms
        if plan.forward_headers:
            server_def["forward_headers"] = list(plan.forward_headers)

        outcome = {"turned_on": False}

        def update(config: AgentccOrgConfig) -> None:
            mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
            if server_id not in connector_catalog_oauth.mcp_servers(mcp):
                outcome["turned_on"] = connector_catalog.mcp_turn_on(mcp, org, user)
                if outcome["turned_on"]:
                    mcp["enabled"] = True
                servers_dict = dict(connector_catalog_oauth.mcp_servers(mcp))
                allow_server_addition(server_id, plan.catalog_ref)
                servers_dict[server_id] = server_def
                mcp["servers"] = servers_dict
                virtual_dict = dict(connector_catalog_oauth.mcp_virtual_servers(mcp))
                if server_id not in virtual_dict:
                    virtual_dict[server_id] = _virtual_server_for_oauth_provider(
                        canonical_app_id,
                        app_name,
                        provider,
                        app_description=app_description,
                    )
                mcp["virtual_servers"] = virtual_dict
                config.mcp = mcp

        if found is None:
            raise QuickConnectError(
                "dcr_unavailable",
                "OAuth discovery did not return a registration host.",
                status=502,
            )
        discovered_host = found

        def push(config: AgentccOrgConfig) -> bool:
            connect.confirm_registration_host(
                org, server_id, discovered_host, actor=user
            )
            return bool(config_push.push_org_config(str(org.pk), config))

        with connector_server_addition():
            saved_cfg, warnings = write_config_version_with(
                org,
                update,
                user=user,
                description=f"Quick-connect DCR OAuth app {server_id}",
                push=push,
            )
        mcp_turned_on = outcome["turned_on"]
        mcp_enabled = (
            isinstance(saved_cfg.mcp, dict) and saved_cfg.mcp.get("enabled") is True
        )
        gateway_synced = is_gateway_synced(warnings)
        connect_mode = shared_account.SHARED if use_shared else shared_account.USER
        effective_scope = "workspace" if use_shared else "personal"
    else:
        is_shared = shared_account.is_shared_oauth(existing_entry)
        connect_mode = shared_account.SHARED if is_shared else shared_account.USER
        effective_scope = "workspace" if is_shared else "personal"
        gateway_synced = is_server_gateway_synced(org, server_id)
        if (
            connect.confirmed_host(org, server_id) is None
            and mcp_features.app_registration_enabled()
            and may_change_gateway(user, org)
        ):
            existing_url = str(existing_entry.get("url") or rendered_url)
            try:
                found = connect.discover(existing_url)
                if connect.takes_us_by_itself(found) is not None:
                    _register_shared_dcr_client(found, provider)
                    connect.confirm_registration_host(org, server_id, found, actor=user)
            except connect.ConnectRefused as exc:
                logger.debug(
                    "quick_connect_dcr_reconfirm_skipped",
                    server_id=server_id,
                    code=exc.code,
                )

    try:
        started = connect.start(
            org,
            user,
            server_id,
            None,
            connect_mode,
            individual_authenticated=individual_authenticated,
        )
    except connect.ConnectRefused as refused:
        if refused.code in _DCR_FALLBACK_CODES or refused.status in (
            403,
            404,
            409,
            502,
        ):
            return _dcr_fallback(
                refused.code,
                str(refused),
                plan_provider_id=plan.provider_id,
            )
        raise QuickConnectError(
            refused.code, str(refused), status=refused.status
        ) from None

    payload: dict[str, Any] = {
        "status": "redirect",
        "mode": "oauth_dcr",
        "app_id": canonical_app_id,
        "provider_id": plan.provider_id,
        "server_id": server_id,
        "scope": effective_scope,
        "authorize_url": started.authorize_url,
        "expires_in": started.max_age,
        "mcp_enabled": mcp_enabled,
        "mcp_turned_on": mcp_turned_on,
        "gateway_synced": gateway_synced,
    }
    if not gateway_synced:
        payload["gateway_warning"] = GATEWAY_SYNC_FAILED_MESSAGE
    return QuickConnectResult(
        payload=payload,
        cookie=QuickConnectCookie(
            name=started.cookie_name,
            value=started.cookie_value,
            max_age=started.max_age,
        ),
        context_cookie=build_quick_connect_context_cookie(
            authorize_url=started.authorize_url,
            app_id=canonical_app_id,
            app_name=app_name,
            return_to=return_to,
            max_age=started.max_age,
        ),
    )


def _declared_oauth2_discovery(
    provider: Mapping[str, Any],
    url_variables: Mapping[str, str],
) -> tuple[connect.Discovery, str, str] | None:
    """Build ``(Discovery, raw_token_url, client_auth_method)`` from catalog oauth2 metadata."""
    auth = provider.get("auth")
    if not isinstance(auth, Mapping) or auth.get("kind") != "oauth2":
        return None
    oauth2 = auth.get("oauth2")
    if not isinstance(oauth2, Mapping):
        return None
    raw_authorize = oauth2.get("authorizeUrl")
    raw_token = oauth2.get("tokenUrl")
    if not isinstance(raw_authorize, str) or not isinstance(raw_token, str):
        return None
    raw_vars = oauth2.get("urlVariables")
    declared_vars = raw_vars if isinstance(raw_vars, Mapping) else {}
    resolved_vars = connector_k2.extract_variables(
        {"url_variables": dict(url_variables)}, declared_vars
    )
    if resolved_vars is None:
        return None
    authorize = connector_k2.render_endpoint(raw_authorize, resolved_vars)
    token = connector_k2.render_endpoint(raw_token, resolved_vars)
    revocation = oauth2.get("revocation")
    revoke = ""
    if isinstance(revocation, Mapping) and revocation.get("url"):
        rendered_rev = connector_k2.render_endpoint(
            revocation.get("url"), resolved_vars
        )
        if rendered_rev is None:
            return None
        revoke = rendered_rev
    if not (
        connector_k2.is_reachable_endpoint(authorize)
        and connector_k2.is_reachable_endpoint(token)
    ):
        return None
    if revoke and not connector_k2.is_reachable_endpoint(revoke):
        return None
    assert authorize is not None and token is not None
    raw_params = oauth2.get("extraAuthorizeParams")
    extra_params = connector_k2.authorize_params(
        raw_params if isinstance(raw_params, Mapping) else {}
    )
    if extra_params is None:
        extra_params = ()
    raw_scopes = oauth2.get("scopes")
    scopes = (
        tuple(str(s) for s in raw_scopes if isinstance(s, str) and s)
        if isinstance(raw_scopes, list)
        else ()
    )
    app_id = str(provider.get("app") or "")
    extra_params = connector_k2.oauth_authorize_params(app_id, extra_params, scopes)
    parts = urlsplit(authorize)
    issuer = f"{parts.scheme}://{parts.netloc}"
    client_auth = (
        connect_clients.BASIC
        if str(oauth2.get("clientAuth") or "").lower() == "basic"
        else connect_clients.POST
    )
    found = connect.Discovery(
        issuer=issuer,
        authorization_endpoint=authorize,
        token_endpoint=token,
        registration_endpoint="",
        revocation_endpoint=revoke,
        cimd_supported=False,
        iss_required=False,
        resource="",
        scopes=scopes,
        authorize_params=extra_params,
        pkce=bool(oauth2.get("pkce", True)),
    )
    return found, raw_token, client_auth


def _render_provider_server_url(
    canonical_app_id: str,
    provider: Mapping[str, Any],
    url_variables: Mapping[str, str],
) -> tuple[str, dict[str, str]]:
    transport = provider.get("transport")
    url_template = (
        str(transport.get("url") or "") if isinstance(transport, Mapping) else ""
    )
    if is_rest_provider(provider):
        base = connector_k2.rest_runtime_url() or connector_k2.runtime_url()
        if not base:
            raise QuickConnectError(
                "connectors_runtime_unavailable",
                "REST OAuth connectors require AGENTCC_CONNECTORS_RUNTIME_URL to be configured.",
                status=503,
            )
        if url_template and "{connectorshost}" in url_template.lower():
            rendered = re.sub(
                r"https?://\{connectorsHost\}",
                base.rstrip("/"),
                url_template,
                flags=re.IGNORECASE,
            ).replace("{connectorsHost}", base.rstrip("/"))
        else:
            rendered = f"{base.rstrip('/')}/{canonical_app_id}/mcp"
        return rendered, dict(url_variables)

    raw_vars = (
        transport.get("urlVariables")
        if isinstance(transport, Mapping)
        and isinstance(transport.get("urlVariables"), Mapping)
        else None
    )
    parsed_vars = connector_catalog_oauth.parse_url_variables(url_template, raw_vars)
    auth = provider.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    oauth2_raw_vars = (
        oauth2.get("urlVariables")
        if isinstance(oauth2, Mapping)
        and isinstance(oauth2.get("urlVariables"), Mapping)
        else None
    )
    transport_supplied = {
        k: v
        for k, v in url_variables.items()
        if k in parsed_vars or not (oauth2_raw_vars and k in oauth2_raw_vars)
    }
    try:
        rendered, values = connector_catalog_oauth.render_url(
            url_template, parsed_vars, transport_supplied
        )
    except connector_catalog_oauth.ConnectorCatalogError as exc:
        raise QuickConnectError(exc.code, str(exc), status=400) from None
    if oauth2_raw_vars:
        extracted_oauth_vars = connector_k2.extract_variables(
            {"url_variables": dict(url_variables)}, oauth2_raw_vars
        )
        if extracted_oauth_vars is None:
            raise QuickConnectError(
                "invalid_url_variables",
                "One or more OAuth URL variables are missing or invalid.",
                status=400,
            )
        values = {**values, **extracted_oauth_vars}
    return rendered, values


def _normalize_tool_item_for_policy(item: Mapping[str, Any]) -> dict[str, Any]:
    raw_hints = item.get("annotations")
    hints = dict(raw_hints) if isinstance(raw_hints, Mapping) else {}
    hints.setdefault("readOnlyHint", False)
    hints.setdefault("destructiveHint", not bool(hints.get("readOnlyHint")))
    return {
        **item,
        "name": str(item.get("name") or ""),
        "annotations": hints,
    }


def _virtual_server_for_oauth_provider(
    canonical_app_id: str,
    app_name: str,
    provider: Mapping[str, Any],
    *,
    app_description: str = "",
) -> dict[str, Any]:
    """Build a safe virtual server from ``provider['tools']`` enforcing allow/ask/deny.

    Catalog providers store tools as ``{defaultPosture, items, source}``. Every
    declared item is evaluated through ``connector_catalog.tool_policy`` and
    assembled via ``connector_catalog._virtual_server`` so write tools require
    approval and destructive/deny tools are blocked. When a provider declares
    no tool items (e.g. dynamic remote MCP discovery), writes still require
    approval via ``approval: {"require": "write"}``.
    """
    description = app_description or f"{app_name} connector"
    app_card = {
        "id": canonical_app_id,
        "name": app_name,
        "description": description,
    }
    raw_tools = provider.get("tools")
    default_posture = "ask"
    items: list[Any] = []
    if isinstance(raw_tools, Mapping):
        default_posture = str(raw_tools.get("defaultPosture") or "ask")
        raw_items = raw_tools.get("items")
        if isinstance(raw_items, list):
            items = raw_items
    elif isinstance(raw_tools, list):
        items = raw_tools

    policies: list[connector_catalog.ToolPolicy] = []
    for item in items:
        if (
            isinstance(item, Mapping)
            and isinstance(item.get("name"), str)
            and item.get("name")
        ):
            policies.append(
                connector_catalog.tool_policy(
                    _normalize_tool_item_for_policy(item), default_posture
                )
            )
        elif isinstance(item, str) and item:
            # Bare string name without annotations: conservatively require approval.
            policies.append(
                connector_catalog.ToolPolicy(
                    item,
                    connector_catalog.ALLOW,
                    connector_catalog.APPROVAL_REQUIRED,
                )
            )

    if policies:
        return connector_catalog._virtual_server(app_card, policies)

    return {
        "title": app_name,
        "description": description,
        "members": [canonical_app_id],
        "approval": {"require": "write"},
    }


def _quick_connect_platform_oauth(
    org: Organization,
    user: User,
    *,
    canonical_app_id: str,
    raw_app_id: str,
    app_name: str,
    app_description: str,
    provider: Mapping[str, Any],
    scope: str,
    url_variables: Mapping[str, str],
    return_to: str | None,
    individual_authenticated: bool,
    discovered_fallback: connect.Discovery | None = None,
) -> QuickConnectResult:
    provider_id = str(provider.get("id") or "oauth")
    client_group = (
        oauth_readiness.provider_client_group(provider, app_id=canonical_app_id)
        or canonical_app_id
    )

    if not mcp_features.enabled(mcp_features.UPSTREAM_OAUTH):
        raise QuickConnectError(
            "upstream_oauth_disabled",
            "Upstream OAuth sign-in is not enabled on this deployment.",
            status=409,
        )
    if oauth_clients.is_excluded_oauth_name(
        canonical_app_id
    ) or oauth_clients.is_excluded_oauth_name(client_group):
        raise QuickConnectError(
            "invalid_connector_oauth_client",
            f"{canonical_app_id} is not supported for connector OAuth.",
            status=409,
        )
    if microsoft.blocked(provider, app_id=canonical_app_id, client_group=client_group):
        raise QuickConnectError(microsoft.CODE, microsoft.MESSAGE, status=409)

    missing_vars = _missing_url_variable_fields(provider, url_variables)
    if missing_vars:
        return _requires_input_result(
            mode="url_variables",
            app_id=canonical_app_id,
            provider_id=provider_id,
            reason="url_variables_required",
            message="Supply the required endpoint variables before signing in.",
            fields=missing_vars,
        )

    declared = _declared_oauth2_discovery(provider, url_variables)
    auth = provider.get("auth") if isinstance(provider.get("auth"), Mapping) else {}
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    raw_token_url = (
        str(oauth2.get("tokenUrl") or "") if isinstance(oauth2, Mapping) else ""
    )
    if declared is None and discovered_fallback is not None:
        raw_token_url = raw_token_url or discovered_fallback.token_endpoint
        client_auth_method = (
            connect_clients.auth_method(None, discovered_fallback.auth_methods)
            or connect_clients.POST
        )
        declared = (discovered_fallback, raw_token_url, client_auth_method)
    rev = oauth2.get("revocation") if isinstance(oauth2, Mapping) else None
    raw_rev_url = (
        str(rev.get("url") or "")
        if isinstance(rev, Mapping) and rev.get("url")
        else None
    )

    allow_platform = microsoft.platform_allowed(
        provider, app_id=canonical_app_id, client_group=client_group
    )
    resolved_client = None
    if raw_token_url:
        try:
            resolved_client = oauth_clients.resolve(
                org,
                canonical_app_id,
                client_group,
                token_url=raw_token_url,
                revocation_url=raw_rev_url,
                server_id=canonical_app_id,
                platform=allow_platform,
            )
        except oauth_clients.ConnectorOAuthClientError as exc:
            raise QuickConnectError(exc.code, str(exc), status=409) from None

    if resolved_client is None:
        return _requires_input_result(
            mode="own_oauth_app",
            app_id=canonical_app_id,
            provider_id=provider_id,
            reason="org_oauth_client_required",
            message=(
                f"{app_name} requires an OAuth client for '{client_group}'. "
                "Enter your organization's OAuth Client ID and Secret."
            ),
            fields=_own_oauth_app_fields(client_group),
            redirect_uri=connect.callback_url(),
            client_group=client_group,
        )

    rendered_url, resolved_vars = _render_provider_server_url(
        canonical_app_id, provider, url_variables
    )
    active_mcp = _active_org_mcp(org)
    existing_sid, existing_entry = _find_existing_server(
        active_mcp, canonical_app_id, raw_app_id
    )
    server_id = existing_sid or canonical_app_id
    mcp_turned_on = False
    mcp_enabled = active_mcp.get("enabled") is True
    gateway_synced = True

    raw_modes = provider.get("accountModes") or provider.get("modes") or ["user"]
    modes = tuple(str(m) for m in raw_modes if isinstance(m, str)) or ("user",)

    if existing_entry is None:
        if not may_change_gateway(user, org):
            raise QuickConnectError(
                "not_admin",
                "Only an Owner or Admin can add a new OAuth connector to the organization.",
                status=403,
            )
        use_shared = scope == "workspace" and "agent" in modes
        cred_block: dict[str, object] = (
            {"mode": "shared", "kind": "oauth"} if use_shared else {"mode": "per_user"}
        )
        transport = provider.get("transport")
        variant = transport.get("variant") if isinstance(transport, Mapping) else None
        transport_str = "sse" if variant == "sse" else "http"
        raw_era = provider.get("era")
        era = (
            str(raw_era)
            if isinstance(raw_era, str) and raw_era in _ALLOWED_ERAS
            else "auto"
        )
        version = str(provider.get("version") or "1.0.0")
        catalog_ref = f"{canonical_app_id}/{provider_id}@{version}"

        server_def: dict[str, object] = {
            "url": rendered_url,
            "transport": transport_str,
            "era": era,
            "catalog_ref": catalog_ref,
            "credential": cred_block,
        }
        if resolved_vars:
            server_def["url_variables"] = resolved_vars
        if isinstance(transport, Mapping):
            timeout_raw = transport.get("timeoutMs")
            if isinstance(timeout_raw, int) and timeout_raw > 0:
                server_def["timeout_ms"] = timeout_raw
            fwd = transport.get("forwardHeaders")
            if isinstance(fwd, list) and fwd:
                server_def["forward_headers"] = [
                    str(h) for h in fwd if isinstance(h, str)
                ]

        vs_entry = _virtual_server_for_oauth_provider(
            canonical_app_id,
            app_name,
            provider,
            app_description=app_description,
        )
        outcome = {"turned_on": False}

        def update(config: AgentccOrgConfig) -> None:
            mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
            if server_id not in connector_catalog_oauth.mcp_servers(mcp):
                outcome["turned_on"] = connector_catalog.mcp_turn_on(mcp, org, user)
                if outcome["turned_on"]:
                    mcp["enabled"] = True
                servers_dict = dict(connector_catalog_oauth.mcp_servers(mcp))
                allow_server_addition(server_id, catalog_ref)
                servers_dict[server_id] = server_def
                mcp["servers"] = servers_dict
                virtual_dict = dict(connector_catalog_oauth.mcp_virtual_servers(mcp))
                if server_id not in virtual_dict:
                    virtual_dict[server_id] = vs_entry
                mcp["virtual_servers"] = virtual_dict
                config.mcp = mcp

        with connector_server_addition():
            saved_cfg, warnings = write_config_version_with(
                org,
                update,
                user=user,
                description=f"Quick-connect platform OAuth app {server_id}",
            )
        mcp_turned_on = outcome["turned_on"]
        mcp_enabled = (
            isinstance(saved_cfg.mcp, dict) and saved_cfg.mcp.get("enabled") is True
        )
        gateway_synced = is_gateway_synced(warnings)
        connect_mode = shared_account.SHARED if use_shared else shared_account.USER
        effective_scope = "workspace" if use_shared else "personal"
    else:
        is_shared = shared_account.is_shared_oauth(existing_entry)
        connect_mode = shared_account.SHARED if is_shared else shared_account.USER
        effective_scope = "workspace" if is_shared else "personal"
        gateway_synced = is_server_gateway_synced(org, server_id)

    # Start PKCE S256 OAuth session & mint __Host- browser cookie (works on both
    # standalone dev and stacked after PR-3).
    try:
        if declared is not None:
            found, _raw_tok, client_auth = declared
            if not individual_authenticated or not connect.is_member(user, org):
                raise connect.ConnectRefused(
                    "individual_required",
                    "an authenticated individual is required",
                    403,
                )
            connect._require_usable_sign_in()
            entry = connect.server_entry(org.pk, server_id)
            if entry is None:
                raise connect.ConnectRefused("not_found", "No such MCP server.", 404)
            shared_generation = None
            if connect_mode == shared_account.SHARED:
                server_url = connect._shared_start(org, user, server_id, None)
                with transaction.atomic():
                    lock_org(org.pk)
                    shared_generation = mcp_oauth_cancellation.current_shared(
                        org.pk, server_id
                    )
            else:
                server_url = connect._user_start(org, user, server_id, None)
            client_obj = connect_clients.Client(
                resolved_client.client_id, resolved_client.source, client_auth
            )
            started = connect._begin(
                org,
                user,
                server_id,
                server_url,
                found,
                client_obj,
                connect_mode,
                org_only=(resolved_client.source == "org"),
                shared_generation=shared_generation,
                redirect_uri=connect.callback_url(),
                console_entry=entry,
            )
        else:
            started = connect.start(
                org,
                user,
                server_id,
                None,
                connect_mode,
                individual_authenticated=individual_authenticated,
            )
    except connect.ConnectRefused as refused:
        raise QuickConnectError(
            refused.code, str(refused), status=refused.status
        ) from None

    payload: dict[str, Any] = {
        "status": "redirect",
        "mode": "oauth_platform",
        "app_id": canonical_app_id,
        "provider_id": provider_id,
        "server_id": server_id,
        "scope": effective_scope,
        "authorize_url": started.authorize_url,
        "expires_in": started.max_age,
        "mcp_enabled": mcp_enabled,
        "mcp_turned_on": mcp_turned_on,
        "gateway_synced": gateway_synced,
    }
    if not gateway_synced:
        payload["gateway_warning"] = GATEWAY_SYNC_FAILED_MESSAGE
    return QuickConnectResult(
        payload=payload,
        cookie=QuickConnectCookie(
            name=started.cookie_name,
            value=started.cookie_value,
            max_age=started.max_age,
        ),
        context_cookie=build_quick_connect_context_cookie(
            authorize_url=started.authorize_url,
            app_id=canonical_app_id,
            app_name=app_name,
            return_to=return_to,
            max_age=started.max_age,
        ),
    )


def quick_connect(
    org: Organization,
    user: User,
    app_id: str,
    *,
    provider_id: str | None = None,
    scope: str | None = None,
    url_variables: Mapping[str, str] | None = None,
    return_to: str | None = None,
    individual_authenticated: bool = True,
) -> QuickConnectResult:
    """Execute 1-click Quick-Connect for ``app_id`` across all four paths."""
    if not mcp_features.quick_connect_enabled():
        raise QuickConnectError(
            "quick_connect_disabled",
            "Quick-connect is disabled on this deployment.",
            status=404,
        )

    clean_return_to = _validate_return_to(return_to)
    clean_vars = {
        str(k): str(v)
        for k, v in (url_variables or {}).items()
        if isinstance(k, str) and isinstance(v, str)
    }

    from agentcc.views import connector_catalog as catalog_views

    bundle = catalog_views._load_catalog_bundle()
    apps_by_id = {
        app["id"]: app
        for app in bundle.get("apps") or ()
        if isinstance(app, Mapping) and app.get("id")
    }
    raw_app, _chain = resolve_app_alias(app_id, apps_by_id)
    if raw_app is None or is_sunset_app(raw_app):
        raise QuickConnectError(
            "app_not_found", f"Connector app '{app_id}' not found.", status=404
        )
    canonical_app_id = str(raw_app["id"])
    if not mcp_features.app_visible(canonical_app_id, raw_app):
        raise QuickConnectError("not_found", "Not found.", status=404)

    runtime_flag = catalog_views._rest_runtime_configured()
    card = catalog_views._apply_effective_managed_readiness(
        raw_app, rest_runtime_configured=runtime_flag
    )
    app_name = str(card.get("name") or canonical_app_id)
    app_description = str(card.get("description") or "")
    explicit_provider = bool((provider_id or "").strip())
    provider = _select_provider(
        canonical_app_id,
        card,
        (provider_id or "").strip() or None,
        rest_runtime_configured=runtime_flag,
    )
    if provider is None:
        raise QuickConnectError(
            str(card.get("unavailable_reason") or "provider_unavailable"),
            f"No connectable provider is available for '{canonical_app_id}'.",
            status=503,
        )

    auth_kind = _provider_auth_kind(provider)
    chosen_provider_id = str(provider.get("id") or "")

    # Path 1: Zero-auth or platform-managed Instant
    if auth_kind == "none" or managed_catalog.is_managed_vendor_provider(provider):
        return _quick_connect_instant_or_no_auth(
            org,
            user,
            canonical_app_id=canonical_app_id,
            raw_app_id=app_id,
            card=card,
            provider=provider,
            explicit_provider=explicit_provider,
            url_variables=clean_vars,
        )

    # Path 2 & 3: OAuth (DCR/CIMD or Pre-Registered Platform/Org)
    if auth_kind in ("oauth", "oauth2", "mcp_oauth"):
        effective_scope = scope or "personal"
        oc_mode = classify_one_click_mode(
            canonical_app_id,
            provider,
            rest_runtime_configured=runtime_flag,
        )
        is_dcr = _provider_supports_dcr_or_cimd(provider)

        if oc_mode == "oauth_platform":
            return _quick_connect_platform_oauth(
                org,
                user,
                canonical_app_id=canonical_app_id,
                raw_app_id=app_id,
                app_name=app_name,
                app_description=app_description,
                provider=provider,
                scope=effective_scope,
                url_variables=clean_vars,
                return_to=clean_return_to,
                individual_authenticated=individual_authenticated,
            )

        if is_dcr and not is_rest_provider(provider):
            return _quick_connect_dcr(
                org,
                user,
                canonical_app_id=canonical_app_id,
                raw_app_id=app_id,
                app_name=app_name,
                app_description=app_description,
                provider=provider,
                scope=effective_scope,
                url_variables=clean_vars,
                return_to=clean_return_to,
                individual_authenticated=individual_authenticated,
            )

        # Preregistered OAuth (may still have an org client in the vault!)
        return _quick_connect_platform_oauth(
            org,
            user,
            canonical_app_id=canonical_app_id,
            raw_app_id=app_id,
            app_name=app_name,
            app_description=app_description,
            provider=provider,
            scope=effective_scope,
            url_variables=clean_vars,
            return_to=clean_return_to,
            individual_authenticated=individual_authenticated,
        )

    # Path 4: API key / Bearer / Basic / Service Account fallback
    return _requires_input_result(
        mode="api_key",
        app_id=canonical_app_id,
        provider_id=chosen_provider_id,
        reason="api_key_required",
        message=f"{app_name} requires credentials to connect.",
        fields=_api_key_fields(provider),
    )
