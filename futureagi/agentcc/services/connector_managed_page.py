"""Dedicated Managed MCP Page read service.

Returns the live, secret-free view of a configured connector for
``GET /agentcc/connectors/apps/<app_id>/managed/``, deriving trust posture
deterministically and computing per-tool access strictly from the saved
virtual server policy.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any

from accounts.models import Organization, User
from agentcc import mcp_features
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPRegistrationHost
from agentcc.permissions import may_change_gateway
from agentcc.services import (
    connector_catalog,
    connector_icon,
    connector_oauth_clients,
)
from agentcc.services.connector_catalog_filter import (
    _provider_auth_kind,
    _provider_supports_dcr_or_cimd,
    resolve_app_alias,
)
from agentcc.services.connector_oauth_readiness import (
    candidate_client_groups,
    provider_platform_client_installed,
)
from agentcc.services.connector_quick_connect import (
    _active_org_mcp,
    _find_existing_server,
    _normalize_tool_item_for_policy,
    _virtual_server_mcp_url,
    is_server_gateway_synced,
)
from agentcc.services.managed_connector_catalog import is_managed_vendor_provider

_WILDCARD_CHARS = frozenset("*?[")


class ManagedConnectorNotConnected(Exception):
    """Raised when the requested connector app is not configured for the org."""

    code = "not_connected"
    status = 404


def _parse_catalog_ref_provider(server_entry: Mapping[str, Any]) -> str:
    raw_ref = server_entry.get("catalog_ref") or server_entry.get("catalogRef")
    if isinstance(raw_ref, Mapping):
        return str(raw_ref.get("provider") or raw_ref.get("provider_id") or "").strip()
    if isinstance(raw_ref, str) and "/" in raw_ref:
        _, rest = raw_ref.split("/", 1)
        return rest.split("@", 1)[0].strip()
    return ""


def _resolve_provider(
    app_card: Mapping[str, Any] | None, server_entry: Mapping[str, Any]
) -> tuple[str, Mapping[str, Any] | None]:
    ref_provider_id = _parse_catalog_ref_provider(server_entry)
    providers = app_card.get("providers") if isinstance(app_card, Mapping) else None
    if not isinstance(providers, Sequence) or isinstance(providers, (str, bytes)):
        return ref_provider_id, None

    valid_providers = [p for p in providers if isinstance(p, Mapping)]
    if ref_provider_id:
        for prov in valid_providers:
            if str(prov.get("id") or "") == ref_provider_id:
                return ref_provider_id, prov

    default_id = str(
        (app_card.get("defaultProvider") or app_card.get("default_provider") or "")
        if isinstance(app_card, Mapping)
        else ""
    ).strip()
    if default_id:
        for prov in valid_providers:
            if str(prov.get("id") or "") == default_id:
                return default_id, prov

    if valid_providers:
        first = valid_providers[0]
        return str(first.get("id") or ref_provider_id), first
    return ref_provider_id, None


def _find_virtual_server(
    mcp: Mapping[str, Any], server_id: str
) -> tuple[str, Mapping[str, Any] | None]:
    raw_vs = mcp.get("virtual_servers")
    if not isinstance(raw_vs, Mapping):
        raw_vs = mcp.get("virtualServers")
    if not isinstance(raw_vs, Mapping):
        return server_id, None

    direct = raw_vs.get(server_id)
    if isinstance(direct, Mapping):
        return server_id, direct

    for slug, entry in raw_vs.items():
        if not isinstance(slug, str) or not isinstance(entry, Mapping):
            continue
        members = entry.get("members")
        if not isinstance(members, list):
            continue
        for member in members:
            member_id = (
                member
                if isinstance(member, str)
                else member.get("server")
                if isinstance(member, Mapping)
                else None
            )
            if member_id == server_id:
                return slug, entry
    return server_id, None


def _org_oauth_client_exists(
    org: Organization,
    server_id: str,
    canonical_app_id: str,
    provider: Mapping[str, Any] | None,
) -> bool:
    slot_keys: list[str] = []
    try:
        slot_keys.append(connector_oauth_clients.org_client_key(server_id=server_id))
    except connector_oauth_clients.ConnectorOAuthClientError:
        pass

    candidate_groups = (
        list(candidate_client_groups(provider, app_id=canonical_app_id))
        if provider is not None
        else [canonical_app_id]
    )
    if canonical_app_id not in candidate_groups:
        candidate_groups.append(canonical_app_id)

    for group in candidate_groups:
        try:
            slot_keys.append(connector_oauth_clients.org_client_key(client_group=group))
        except connector_oauth_clients.ConnectorOAuthClientError:
            continue

    if not slot_keys:
        return False

    return AgentccMCPCredential.objects.filter(
        organization=org,
        server_id__in=slot_keys,
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
        scope=AgentccMCPCredential.Scope.SHARED,
        user__isnull=True,
        account_label="",
        status=AgentccMCPCredential.Status.ACTIVE,
    ).exists()


def _derive_posture(
    org: Organization,
    server_id: str,
    server_entry: Mapping[str, Any],
    canonical_app_id: str,
    provider: Mapping[str, Any] | None,
) -> str:
    """Deterministically derive the connector trust posture."""
    raw_credential = server_entry.get("credential")
    cred: Mapping[str, Any] = (
        raw_credential if isinstance(raw_credential, Mapping) else {}
    )
    cred_mode = str(cred.get("mode") or "").strip().lower()
    cred_kind = str(cred.get("kind") or "").strip().lower()
    cred_ref = str(cred.get("ref") or "").strip()
    auth_kind = _provider_auth_kind(provider) if provider is not None else ""

    managed_flag = bool(
        server_entry.get("managed_by_platform")
        or server_entry.get("managedByPlatform")
        or str(
            server_entry.get("billing_mode") or server_entry.get("billingMode") or ""
        )
        .strip()
        .lower()
        == "managed"
    )
    if auth_kind == "none" and not managed_flag:
        return "no_auth"

    if managed_flag:
        return "platform_key"

    if (
        provider is not None
        and is_managed_vendor_provider(provider)
        and cred_mode in ("", "none")
        and not cred_ref
    ):
        return "platform_key"

    is_static_cred = (
        cred_mode == "shared" and cred_kind in ("bearer", "api_key", "header", "basic")
    ) or (bool(cred_ref) and cred_kind not in ("oauth", "oauth2", "mcp_oauth"))
    if is_static_cred:
        return "api_key"

    is_oauth = (
        cred_mode == "per_user"
        or cred_kind in ("oauth", "oauth2", "mcp_oauth")
        or (cred_mode != "none" and auth_kind in ("oauth2", "mcp_oauth"))
    )
    if is_oauth:
        if _org_oauth_client_exists(org, server_id, canonical_app_id, provider):
            return "org_oauth"
        if AgentccMCPCredential.objects.filter(
            organization=org,
            server_id=server_id,
            kind=AgentccMCPCredential.Kind.OAUTH,
            status=AgentccMCPCredential.Status.ACTIVE,
            oauth_org_only=True,
        ).exists():
            return "org_oauth"

        has_dcr_host = AgentccMCPRegistrationHost.objects.filter(
            organization=org, server_id=server_id
        ).exists()
        if has_dcr_host:
            return "dcr"

        platform_installed = (
            provider is not None
            and provider_platform_client_installed(provider, app_id=canonical_app_id)
        )
        if _provider_supports_dcr_or_cimd(provider) and not platform_installed:
            return "dcr"

        if platform_installed:
            return "platform_oauth"

        if _provider_supports_dcr_or_cimd(provider):
            return "dcr"

        return "org_oauth"

    if cred_mode == "none" or (not cred and auth_kind == "none"):
        return "no_auth"

    if cred_mode == "shared" or cred_kind in ("bearer", "api_key", "header", "basic"):
        return "api_key"

    return "no_auth" if auth_kind == "none" else "api_key"


def _resolve_connection(
    org: Organization,
    user: User,
    server_id: str,
    server_entry: Mapping[str, Any],
    posture: str,
    gateway_synced: bool,
) -> dict[str, Any]:
    """Compute live secret-free connection state, scope, and permissions."""
    raw_credential = server_entry.get("credential")
    cred: Mapping[str, Any] = (
        raw_credential if isinstance(raw_credential, Mapping) else {}
    )
    cred_mode = str(cred.get("mode") or "").strip().lower()
    scope = "personal" if cred_mode == "per_user" else "workspace"
    is_admin = may_change_gateway(user, org)
    enabled = server_entry.get("enabled", True) is not False

    cred_row: AgentccMCPCredential | None = None
    has_credential = True

    if posture in ("platform_oauth", "dcr", "org_oauth"):
        if scope == "personal":
            cred_row = (
                AgentccMCPCredential.objects.filter(
                    organization=org,
                    server_id=server_id,
                    scope=AgentccMCPCredential.Scope.USER,
                    user=user,
                    kind=AgentccMCPCredential.Kind.OAUTH,
                    status=AgentccMCPCredential.Status.ACTIVE,
                )
                .only("id", "account_label", "created_at", "rotated_at")
                .first()
            )
        else:
            cred_row = (
                AgentccMCPCredential.objects.filter(
                    organization=org,
                    server_id=server_id,
                    scope=AgentccMCPCredential.Scope.SHARED,
                    user__isnull=True,
                    kind=AgentccMCPCredential.Kind.OAUTH,
                    status=AgentccMCPCredential.Status.ACTIVE,
                )
                .only("id", "account_label", "created_at", "rotated_at")
                .first()
            )
        has_credential = cred_row is not None
    elif posture == "api_key":
        cred_row = (
            AgentccMCPCredential.objects.filter(
                organization=org,
                server_id=server_id,
                scope=AgentccMCPCredential.Scope.SHARED,
                user__isnull=True,
                status=AgentccMCPCredential.Status.ACTIVE,
            )
            .exclude(
                kind__in=(
                    AgentccMCPCredential.Kind.OAUTH,
                    AgentccMCPCredential.Kind.OAUTH_CLIENT,
                )
            )
            .only("id", "account_label", "created_at", "rotated_at")
            .first()
        )
        has_credential = cred_row is not None or bool(
            str(cred.get("ref") or "").strip()
        )

    if not enabled:
        state = "disabled"
    elif not has_credential:
        state = "needs_sign_in"
    elif not gateway_synced:
        state = "not_synced"
    else:
        state = "connected"

    account_label = (cred_row.account_label or None) if cred_row is not None else None
    ts = (cred_row.rotated_at or cred_row.created_at) if cred_row is not None else None
    connected_at = ts.isoformat() if ts is not None else None

    if posture in ("platform_oauth", "dcr", "org_oauth"):
        can_reconnect = True if scope == "personal" else is_admin
        can_disconnect = (
            bool(cred_row is not None or is_admin) if scope == "personal" else is_admin
        )
    elif posture == "api_key":
        can_reconnect = is_admin
        can_disconnect = is_admin
    else:
        can_reconnect = False
        can_disconnect = is_admin

    return {
        "state": state,
        "scope": scope,
        "account_label": account_label,
        "connected_at": connected_at,
        "can_reconnect": can_reconnect,
        "can_disconnect": can_disconnect,
    }


def _resolve_requested_scopes(
    server_entry: Mapping[str, Any], provider: Mapping[str, Any] | None
) -> list[str]:
    scopes = list(connector_catalog.requested_scopes(server_entry))
    if scopes:
        return scopes
    if not isinstance(provider, Mapping):
        return []
    auth = provider.get("auth")
    if not isinstance(auth, Mapping):
        return []
    oauth2 = auth.get("oauth2")
    raw_scopes = (
        oauth2.get("scopes") if isinstance(oauth2, Mapping) else auth.get("scopes")
    )
    if not isinstance(raw_scopes, list):
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for scope in raw_scopes:
        if isinstance(scope, str) and scope.strip() and scope not in seen:
            seen.add(scope)
            ordered.append(scope)
    return ordered


def _bare_tool_name(server_id: str, pattern: str) -> str | None:
    if not isinstance(pattern, str) or not pattern:
        return None
    if any(ch in pattern for ch in _WILDCARD_CHARS):
        return None
    prefix = f"{server_id}/"
    if pattern.startswith(prefix):
        bare = pattern[len(prefix) :]
        return bare or None
    if "/" in pattern:
        return None
    return pattern


def _matches_any(server_id: str, bare_name: str, patterns: Sequence[str]) -> bool:
    qualified = f"{server_id}/{bare_name}"
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern:
            continue
        if pattern == qualified or pattern == bare_name:
            return True
        if any(ch in pattern for ch in _WILDCARD_CHARS):
            if fnmatchcase(qualified, pattern) or fnmatchcase(bare_name, pattern):
                return True
    return False


def _string_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def _resolve_tools(
    server_id: str,
    vs_entry: Mapping[str, Any] | None,
    provider: Mapping[str, Any] | None,
) -> list[dict[str, str]]:
    """Compute tool list with effective ``allow``/``ask``/``deny`` from saved VS policy."""
    catalog_items: dict[str, dict[str, Any]] = {}
    ordered_names: list[str] = []
    default_posture = "ask"

    raw_tools = provider.get("tools") if isinstance(provider, Mapping) else None
    raw_items: list[Any] = []
    if isinstance(raw_tools, Mapping):
        default_posture = str(raw_tools.get("defaultPosture") or "ask")
        items_candidate = raw_tools.get("items")
        if isinstance(items_candidate, list):
            raw_items = items_candidate
    elif isinstance(raw_tools, list):
        raw_items = raw_tools

    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        if name not in catalog_items:
            ordered_names.append(name)
        catalog_items[name] = dict(item)

    if not isinstance(vs_entry, Mapping):
        fallback_tools: list[dict[str, str]] = []
        for name in ordered_names:
            item = catalog_items[name]
            policy = connector_catalog.tool_policy(
                _normalize_tool_item_for_policy(item), default_posture
            )
            if policy.gateway_posture != connector_catalog.ALLOW:
                access = "deny"
            elif policy.needs_approval:
                access = "ask"
            else:
                access = "allow"
            fallback_tools.append(
                {
                    "name": name,
                    "title": str(item.get("title") or name),
                    "description": str(item.get("description") or ""),
                    "access": access,
                }
            )
        return fallback_tools

    tools_cfg = vs_entry.get("tools")
    include_list = (
        _string_list(tools_cfg.get("include")) if isinstance(tools_cfg, Mapping) else []
    )
    exclude_list = (
        _string_list(tools_cfg.get("exclude")) if isinstance(tools_cfg, Mapping) else []
    )

    approval_cfg = vs_entry.get("approval")
    approval_require = ""
    approval_tools: list[str] = []
    also_tools: list[str] = []
    if isinstance(approval_cfg, Mapping):
        approval_require = str(approval_cfg.get("require") or "").strip().lower()
        approval_tools = _string_list(approval_cfg.get("tools"))
        also_tools = _string_list(
            approval_cfg.get("also_tools") or approval_cfg.get("alsoTools")
        )

    deny_list: list[str] = []
    access_cfg = vs_entry.get("access")
    rules = access_cfg.get("rules") if isinstance(access_cfg, Mapping) else None
    if isinstance(rules, list):
        for rule in rules:
            if not isinstance(rule, Mapping):
                continue
            match = rule.get("match")
            if isinstance(match, Mapping) and any(match.values()):
                continue
            deny_list.extend(_string_list(rule.get("deny")))

    for pattern in (
        *include_list,
        *exclude_list,
        *approval_tools,
        *also_tools,
        *deny_list,
    ):
        bare = _bare_tool_name(server_id, pattern)
        if bare and bare not in catalog_items:
            ordered_names.append(bare)
            catalog_items[bare] = {"name": bare}

    resolved: list[dict[str, str]] = []
    for name in ordered_names:
        item = catalog_items[name]
        if _matches_any(server_id, name, deny_list) or _matches_any(
            server_id, name, exclude_list
        ):
            access = "deny"
        elif include_list and not _matches_any(server_id, name, include_list):
            access = "deny"
        elif approval_require == "all":
            access = "ask"
        elif approval_require == "listed" and (
            _matches_any(server_id, name, approval_tools)
            or _matches_any(server_id, name, also_tools)
        ):
            access = "ask"
        elif approval_require == "write":
            if _matches_any(server_id, name, also_tools):
                access = "ask"
            else:
                annotations = (
                    item.get("annotations")
                    if isinstance(item.get("annotations"), Mapping)
                    else {}
                )
                is_read_only = (
                    annotations.get("readOnlyHint") is True
                    and annotations.get("destructiveHint") is not True
                ) or (
                    not annotations
                    and str(item.get("posture") or "").strip().lower() == "auto"
                )
                access = "allow" if is_read_only else "ask"
        elif approval_require == "destructive":
            if _matches_any(server_id, name, also_tools):
                access = "ask"
            else:
                annotations = (
                    item.get("annotations")
                    if isinstance(item.get("annotations"), Mapping)
                    else {}
                )
                access = (
                    "allow" if annotations.get("destructiveHint") is False else "ask"
                )
        elif _matches_any(server_id, name, also_tools):
            access = "ask"
        else:
            access = "allow"

        resolved.append(
            {
                "name": name,
                "title": str(item.get("title") or name),
                "description": str(item.get("description") or ""),
                "access": access,
            }
        )
    return resolved


def _build_app_payload(
    canonical_app_id: str,
    app_card: Mapping[str, Any] | None,
    server_entry: Mapping[str, Any],
) -> dict[str, Any]:
    if isinstance(app_card, Mapping):
        raw_vendor = app_card.get("vendor")
        if isinstance(raw_vendor, Mapping):
            vendor = str(raw_vendor.get("name") or "").strip()
        elif isinstance(raw_vendor, str):
            vendor = raw_vendor.strip()
        else:
            vendor = ""

        icon_url = str(
            app_card.get("icon_url") or app_card.get("iconUrl") or ""
        ).strip()
        raw_icon = app_card.get("icon")
        icon_payload: dict[str, Any] | None = None
        if isinstance(raw_icon, Mapping):
            light = raw_icon.get("light")
            dark = raw_icon.get("dark", light)
            if (
                isinstance(light, str)
                and isinstance(dark, str)
                and connector_icon.valid_svg(light)
                and connector_icon.valid_svg(dark)
            ):
                icon_payload = {
                    "light": light,
                    "dark": dark,
                    "color": raw_icon.get("color"),
                }
        payload: dict[str, Any] = {
            "id": canonical_app_id,
            "name": str(app_card.get("name") or canonical_app_id),
            "vendor": vendor,
            "icon_url": icon_url,
            "description": str(app_card.get("description") or ""),
        }
        if icon_payload is not None:
            payload["icon"] = icon_payload
        return payload

    return {
        "id": canonical_app_id,
        "name": str(
            server_entry.get("title") or server_entry.get("name") or canonical_app_id
        ),
        "vendor": "",
        "icon_url": "",
        "description": str(server_entry.get("description") or ""),
    }


def get_managed_connector_page(
    org: Organization,
    user: User,
    app_id: str,
    *,
    catalog_bundle: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the secret-free Dedicated Managed MCP Page payload for ``app_id``.

    Raises ``ManagedConnectorNotConnected`` (HTTP 404, ``code="not_connected"``)
    when the organization has no configured server for ``app_id``.
    """
    raw_apps = catalog_bundle.get("apps") or []
    apps_by_id = {
        str(app["id"]): app
        for app in raw_apps
        if isinstance(app, Mapping) and isinstance(app.get("id"), str)
    }
    app_card, _ = resolve_app_alias(app_id, apps_by_id)
    canonical_app_id = str(app_card["id"]) if isinstance(app_card, Mapping) else app_id

    mcp = _active_org_mcp(org)
    server_id, server_entry = _find_existing_server(mcp, canonical_app_id, app_id)
    if (
        server_id is None
        or server_entry is None
        or not mcp_features.server_visible(server_entry)
    ):
        raise ManagedConnectorNotConnected(
            f"Connector '{canonical_app_id}' is not connected for this organization."
        )

    provider_id, provider = _resolve_provider(app_card, server_entry)
    vs_slug, vs_entry = _find_virtual_server(mcp, server_id)
    vs_id = str(vs_entry.get("id") or "") if isinstance(vs_entry, Mapping) else ""

    posture = _derive_posture(org, server_id, server_entry, canonical_app_id, provider)
    gateway_synced = is_server_gateway_synced(org, server_id)
    connection = _resolve_connection(
        org, user, server_id, server_entry, posture, gateway_synced
    )
    requested_scopes = _resolve_requested_scopes(server_entry, provider)
    tools = _resolve_tools(server_id, vs_entry, provider)
    app_payload = _build_app_payload(canonical_app_id, app_card, server_entry)

    return {
        "app": app_payload,
        "posture": posture,
        "server_id": server_id,
        "provider_id": provider_id,
        "endpoint": {
            "url": _virtual_server_mcp_url(vs_slug),
            "slug": vs_slug,
            "virtual_server_id": vs_id or vs_slug,
            "client_oauth_enabled": mcp_features.enabled(mcp_features.CLIENT_OAUTH),
        },
        "connection": connection,
        "requested_scopes": requested_scopes,
        "tools": tools,
        "gateway_synced": gateway_synced,
    }
