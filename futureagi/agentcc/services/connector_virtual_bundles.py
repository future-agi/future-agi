"""Service logic for listing and persisting multi-connector Virtual MCP bundles."""

from __future__ import annotations

import copy
import os
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Max

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.org_config_defaults import (
    default_cost_tracking_config,
    normalize_cost_tracking_config,
)
from agentcc.services.config_push import (
    OrgConfigRejected,
    push_org_config,
    validate_org_config,
)

VIRTUAL_SERVERS_FLAG = "AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED"
MCP_VIRTUAL_SERVERS_DISABLED_CODE = "mcp_virtual_servers_disabled"
BUNDLE_SLUG_INVALID = "bundle_slug_invalid"
BUNDLE_SLUG_CONFLICT = "bundle_slug_conflicts_connector"
BUNDLE_CONNECTORS_INVALID = "bundle_connectors_invalid"
BUNDLE_CONNECTOR_NOT_CONNECTED = "bundle_connector_not_connected"

GATEWAY_SYNC_FAILED_MESSAGE = (
    "Config saved but gateway sync failed. A gateway connected to this app "
    "retries fetching saved configs during its periodic sync."
)

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_VIRTUAL_SERVER_ID_RE = re.compile(r"^vs_[0-9A-HJKMNP-TV-Z]{26}$")
# Matches agentcc-admin.schema.json MCPOrgConfig.virtual_servers propertyNames
_BUNDLE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
_RAW_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_BUNDLE_MODES = ("search", "direct")
_MISSING = object()


class VirtualBundleError(ValueError):
    """Domain error raised while validating or persisting a Virtual MCP bundle."""

    status_code = 400
    code = "virtual_bundle_error"

    def __init__(
        self, message: str, *, code: str | None = None, status_code: int | None = None
    ):
        if code:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        super().__init__(message)


class VirtualServersDisabledError(VirtualBundleError):
    status_code = 400
    code = MCP_VIRTUAL_SERVERS_DISABLED_CODE


class VirtualBundleInvalidError(VirtualBundleError):
    status_code = 400


class VirtualBundleConflictError(VirtualBundleError):
    status_code = 409


def virtual_servers_enabled() -> bool:
    """Return True unless Virtual MCP servers are explicitly disabled."""
    configured = getattr(settings, VIRTUAL_SERVERS_FLAG, _MISSING)
    if configured is not _MISSING and configured is not None:
        if isinstance(configured, bool):
            return configured
        return str(configured).strip().lower() in {"true", "1", "yes", "on"}

    env_val = os.environ.get(VIRTUAL_SERVERS_FLAG)
    if env_val is not None:
        return env_val.strip().lower() in {"true", "1", "yes", "on"}
    return True


def _new_virtual_server_id() -> str:
    """Return a Crockford base32 ``vs_<ULID>`` identifier matching gateway contracts."""
    value = (time.time_ns() // 1_000_000) << 80 | secrets.randbits(80)
    return "vs_" + "".join(
        _CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5)
    )


def _qualify_tool_name(member: str, name: str) -> str:
    if name.startswith(f"{member}__") or name.startswith(f"{member}/") or "*" in name:
        return name
    return f"{member}__{name}"


def _active_org_config(org) -> AgentccOrgConfig | None:
    return (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .order_by("-version")
        .first()
    )


def _canonical_slug(raw_slug: str) -> str:
    stripped = (raw_slug or "").strip().lower()
    if not _RAW_SLUG_RE.fullmatch(stripped):
        raise VirtualBundleInvalidError(
            "Bundle slug must be 2-48 lowercase letters, digits, hyphens, or underscores.",
            code=BUNDLE_SLUG_INVALID,
        )
    # Schema propertyNames require hyphens rather than underscores.
    normalized = stripped.replace("_", "-").strip("-")
    if not _BUNDLE_SLUG_RE.fullmatch(normalized):
        raise VirtualBundleInvalidError(
            "Bundle slug must start with a letter or digit and use lowercase letters, digits, or hyphens.",
            code=BUNDLE_SLUG_INVALID,
        )
    return normalized


def _normalize_members(connectors: list[str] | tuple[str, ...] | None) -> list[str]:
    members: list[str] = []
    seen: set[str] = set()
    for raw in connectors or []:
        cid = str(raw or "").strip()
        if cid and cid not in seen:
            seen.add(cid)
            members.append(cid)
    if not members or len(members) > 32:
        raise VirtualBundleInvalidError(
            "Select between 1 and 32 connected connectors for a Virtual MCP bundle.",
            code=BUNDLE_CONNECTORS_INVALID,
        )
    return members


def _collect_member_policies(
    members: list[str], vservers: Mapping[str, Any]
) -> tuple[set[str], set[str], set[str]]:
    """Preserve per-member exclusions, listed approvals, and tool denies."""
    merged_excludes: set[str] = set()
    merged_approval_tools: set[str] = set()
    merged_deny_tools: set[str] = set()
    for member in members:
        own_vs = vservers.get(member)
        if not isinstance(own_vs, Mapping):
            continue
        tools_cfg = own_vs.get("tools")
        if isinstance(tools_cfg, Mapping):
            for pat in tools_cfg.get("exclude") or []:
                if isinstance(pat, str) and pat:
                    merged_excludes.add(_qualify_tool_name(member, pat))
        appr_cfg = own_vs.get("approval")
        if isinstance(appr_cfg, Mapping):
            for tname in appr_cfg.get("tools") or []:
                if isinstance(tname, str) and tname:
                    merged_approval_tools.add(_qualify_tool_name(member, tname))
        access_cfg = own_vs.get("access")
        if isinstance(access_cfg, Mapping):
            for rule in access_cfg.get("rules") or []:
                if not isinstance(rule, Mapping):
                    continue
                for tname in rule.get("deny") or []:
                    if isinstance(tname, str) and tname:
                        merged_deny_tools.add(_qualify_tool_name(member, tname))
    return merged_excludes, merged_approval_tools, merged_deny_tools


def list_virtual_bundles(org) -> list[dict[str, Any]]:
    """List persisted multi-connector Virtual MCP bundles for ``org``."""
    config = _active_org_config(org)
    mcp = config.mcp if config and isinstance(config.mcp, Mapping) else {}
    raw_servers = mcp.get("servers")
    servers: Mapping[str, Any] = raw_servers if isinstance(raw_servers, Mapping) else {}
    raw_vservers = mcp.get("virtual_servers")
    vservers: Mapping[str, Any] = (
        raw_vservers if isinstance(raw_vservers, Mapping) else {}
    )
    bundles: list[dict[str, Any]] = []
    for slug in sorted(vservers):
        if slug in servers:
            continue
        vs = vservers[slug]
        if not isinstance(vs, Mapping):
            continue
        members = [m for m in (vs.get("members") or []) if isinstance(m, str) and m]
        if not members:
            continue
        raw_approval = vs.get("approval")
        approval: Mapping[str, Any] = (
            raw_approval if isinstance(raw_approval, Mapping) else {}
        )
        req_write = approval.get("require") in ("write", "destructive")
        bundles.append(
            {
                "slug": slug,
                "virtual_server_id": vs.get("id"),
                "endpoint_path": f"/mcp/v/{slug}",
                "title": str(vs.get("title") or slug),
                "description": str(vs.get("description") or ""),
                "members": members,
                "mode": str(vs.get("mode") or "direct"),
                "require_approval_for_write": req_write,
                "approval": dict(approval),
            }
        )
    return bundles


def save_virtual_bundle(
    org,
    *,
    slug: str,
    title: str = "",
    description: str = "",
    connectors: list[str],
    mode: str = "search",
    require_approval_for_write: bool = True,
    actor=None,
) -> dict[str, Any]:
    """Persist a Virtual MCP bundle at ``mcp.virtual_servers[slug]`` and sync to gateway."""
    if not virtual_servers_enabled():
        raise VirtualServersDisabledError(
            "Virtual MCP servers are disabled on this deployment.",
            code=MCP_VIRTUAL_SERVERS_DISABLED_CODE,
        )

    clean_slug = _canonical_slug(slug)
    clean_mode = (mode or "search").strip().lower()
    if clean_mode == "router":
        clean_mode = "search"
    if clean_mode not in _BUNDLE_MODES:
        raise VirtualBundleInvalidError(
            f"Unsupported bundle mode {mode!r}; use 'search' or 'direct'.",
            code=BUNDLE_CONNECTORS_INVALID,
        )
    members = _normalize_members(connectors)
    clean_title = (title or "").strip()[:120] or clean_slug
    clean_desc = (description or "").strip()[:300] or (
        f"Virtual MCP bundle composing {', '.join(members)}"
    )

    change_desc = (
        f"Save Virtual MCP bundle {clean_slug} "
        f"({len(members)} connectors, mode={clean_mode}, "
        f"write_approval={bool(require_approval_for_write)})"
    )

    with transaction.atomic():
        active_config = (
            AgentccOrgConfig.no_workspace_objects.select_for_update()
            .filter(organization=org, is_active=True, deleted=False)
            .first()
        )
        max_version = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, deleted=False
            ).aggregate(Max("version"))["version__max"]
            or 0
        )
        next_version = max_version + 1
        if active_config is None:
            new_config = AgentccOrgConfig(
                organization=org,
                version=next_version,
                is_active=True,
                cost_tracking=default_cost_tracking_config(),
                created_by=actor,
                change_description=change_desc,
            )
            previous_mcp: dict[str, Any] = {}
        else:
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).update(is_active=False)
            new_config = AgentccOrgConfig(
                organization=org,
                version=next_version,
                guardrails=active_config.guardrails,
                routing=active_config.routing,
                cache=active_config.cache,
                rate_limiting=active_config.rate_limiting,
                budgets=active_config.budgets,
                cost_tracking=normalize_cost_tracking_config(
                    active_config.cost_tracking
                ),
                ip_acl=active_config.ip_acl,
                alerting=active_config.alerting,
                privacy=active_config.privacy,
                tool_policy=active_config.tool_policy,
                mcp=copy.deepcopy(active_config.mcp)
                if isinstance(active_config.mcp, dict)
                else {},
                a2a=active_config.a2a,
                audit=active_config.audit,
                model_database=active_config.model_database,
                model_map=active_config.model_map,
                is_active=True,
                created_by=actor,
                change_description=change_desc,
            )
            previous_mcp = copy.deepcopy(new_config.mcp)

        mcp = previous_mcp if isinstance(previous_mcp, dict) else {}
        raw_servers = mcp.get("servers")
        servers: dict[str, Any] = raw_servers if isinstance(raw_servers, dict) else {}
        raw_vservers = mcp.get("virtual_servers")
        vservers: dict[str, Any] = (
            raw_vservers if isinstance(raw_vservers, dict) else {}
        )
        if clean_slug in servers:
            raise VirtualBundleConflictError(
                f"{clean_slug!r} is already used by a connected server; pick a distinct bundle slug.",
                code=BUNDLE_SLUG_CONFLICT,
            )
        missing = [m for m in members if m not in servers]
        if missing:
            raise VirtualBundleConflictError(
                f"Connect {', '.join(missing)} before adding them to a Virtual MCP bundle.",
                code=BUNDLE_CONNECTOR_NOT_CONNECTED,
            )

        merged_excludes, merged_approval_tools, merged_deny_tools = (
            _collect_member_policies(members, vservers)
        )
        existing_vs = vservers.get(clean_slug)
        existing_id = (
            existing_vs.get("id")
            if isinstance(existing_vs, Mapping)
            and isinstance(existing_vs.get("id"), str)
            and _VIRTUAL_SERVER_ID_RE.fullmatch(existing_vs["id"])
            else None
        )
        vs_id = existing_id or _new_virtual_server_id()

        bundle_vs: dict[str, Any] = {
            "id": vs_id,
            "title": clean_title,
            "description": clean_desc,
            "members": members,
            "mode": clean_mode,
            "naming": "prefixed",
        }
        if merged_excludes:
            bundle_vs["tools"] = {"exclude": sorted(merged_excludes)}
        if require_approval_for_write:
            bundle_vs["approval"] = {
                "require": "write",
                "validity": "once",
                **(
                    {"tools": sorted(merged_approval_tools)}
                    if merged_approval_tools
                    else {}
                ),
            }
        elif merged_approval_tools:
            bundle_vs["approval"] = {
                "require": "listed",
                "tools": sorted(merged_approval_tools),
                "validity": "once",
            }
        else:
            bundle_vs["approval"] = {"require": "none"}
        if merged_deny_tools:
            bundle_vs["access"] = {
                "rules": [{"match": {}, "deny": sorted(merged_deny_tools)}]
            }

        mcp["enabled"] = True
        mcp["virtual_servers"] = {**vservers, clean_slug: bundle_vs}
        new_config.mcp = mcp

        validate_org_config(new_config)
        new_config.save()

    synced = bool(push_org_config(str(org.id), new_config))

    saved_vs = (new_config.mcp or {}).get("virtual_servers", {}).get(clean_slug, {})
    result: dict[str, Any] = {
        "slug": clean_slug,
        "virtual_server_id": saved_vs.get("id") or vs_id,
        "endpoint_path": f"/mcp/v/{clean_slug}",
        "title": saved_vs.get("title", clean_title),
        "description": saved_vs.get("description", clean_desc),
        "members": list(saved_vs.get("members") or members),
        "mode": saved_vs.get("mode", clean_mode),
        "require_approval_for_write": bool(require_approval_for_write),
        "approval": dict(saved_vs.get("approval") or {}),
        "version": new_config.version,
        "gateway_synced": synced,
    }
    if not synced:
        result["gateway_warning"] = GATEWAY_SYNC_FAILED_MESSAGE
    return result


__all__ = [
    "BUNDLE_CONNECTORS_INVALID",
    "BUNDLE_CONNECTOR_NOT_CONNECTED",
    "BUNDLE_SLUG_CONFLICT",
    "BUNDLE_SLUG_INVALID",
    "GATEWAY_SYNC_FAILED_MESSAGE",
    "MCP_VIRTUAL_SERVERS_DISABLED_CODE",
    "OrgConfigRejected",
    "VirtualBundleConflictError",
    "VirtualBundleError",
    "VirtualBundleInvalidError",
    "VirtualServersDisabledError",
    "list_virtual_bundles",
    "save_virtual_bundle",
    "virtual_servers_enabled",
]
