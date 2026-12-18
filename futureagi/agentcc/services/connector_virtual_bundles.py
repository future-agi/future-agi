"""Service logic for listing and persisting multi-connector Virtual MCP bundles."""

from __future__ import annotations

import copy
import logging
import os
import re
import secrets
import time
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.org_config_defaults import (
    default_cost_tracking_config,
    normalize_cost_tracking_config,
)
from agentcc.permissions import may_change_gateway
from agentcc.services.config_push import (
    OrgConfigRejected,
    push_org_config,
    validate_org_config,
)

logger = logging.getLogger(__name__)

VIRTUAL_SERVERS_FLAG = "AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED"
MCP_VIRTUAL_SERVERS_DISABLED_CODE = "mcp_virtual_servers_disabled"
GROUP_PRINCIPAL_PREFIX = "group:"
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


def normalize_allowed_groups(groups: Iterable[Any] | None) -> list[str]:
    """Normalize workspace group/team IDs (stripping any group: prefix, deduplicating)."""
    if groups is None:
        return []
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in groups:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if cleaned.startswith(GROUP_PRINCIPAL_PREFIX):
            cleaned = cleaned[len(GROUP_PRINCIPAL_PREFIX) :].strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        normalized.append(cleaned)
    return normalized


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not value:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, TypeError, AttributeError):
        return None


def _extract_group_principals(entries: Any) -> list[str]:
    if not isinstance(entries, list):
        return []
    groups = [
        entry.strip()[len(GROUP_PRINCIPAL_PREFIX) :].strip()
        for entry in entries
        if isinstance(entry, str) and entry.strip().startswith(GROUP_PRINCIPAL_PREFIX)
    ]
    return normalize_allowed_groups(groups)


def extract_allowed_groups(virtual_server: Mapping[str, Any] | None) -> list[str]:
    """Return workspace group/team IDs persisted under ``access.users``."""
    if not isinstance(virtual_server, Mapping):
        return []
    access = virtual_server.get("access")
    if not isinstance(access, Mapping):
        return []
    return _extract_group_principals(access.get("users"))


def active_user_group_ids(org_id: Any, user_id: Any) -> list[str]:
    """Return active workspace group IDs for ``user_id`` within ``org_id``."""
    org_uuid = _parse_uuid(org_id)
    user_uuid = _parse_uuid(user_id)
    if org_uuid is None or user_uuid is None:
        return []
    from accounts.models.workspace import WorkspaceMembership

    rows = (
        WorkspaceMembership.no_workspace_objects.filter(
            workspace__organization_id=org_uuid,
            workspace__is_active=True,
            workspace__deleted=False,
            user_id=user_uuid,
            is_active=True,
            deleted=False,
            user__is_active=True,
        )
        .filter(
            Q(organization_membership__isnull=True)
            | Q(
                organization_membership__is_active=True,
                organization_membership__deleted=False,
            )
        )
        .values_list("workspace_id", flat=True)
        .distinct()
    )
    return sorted(str(wid) for wid in rows)


def resolve_group_member_user_ids(
    org_id: Any, group_ids: Iterable[str]
) -> dict[str, list[str]]:
    """Resolve active member user IDs per workspace group within ``org_id``."""
    org_uuid = _parse_uuid(org_id)
    normalized = normalize_allowed_groups(group_ids)
    if org_uuid is None or not normalized:
        return {}
    valid_uuids = [u for gid in normalized if (u := _parse_uuid(gid)) is not None]
    if not valid_uuids:
        return {}

    from accounts.models.workspace import WorkspaceMembership

    rows = (
        WorkspaceMembership.no_workspace_objects.filter(
            workspace__organization_id=org_uuid,
            workspace_id__in=valid_uuids,
            workspace__is_active=True,
            workspace__deleted=False,
            is_active=True,
            deleted=False,
            user__is_active=True,
        )
        .filter(
            Q(organization_membership__isnull=True)
            | Q(
                organization_membership__is_active=True,
                organization_membership__deleted=False,
            )
        )
        .values_list("workspace_id", "user_id")
        .distinct()
    )
    members_by_group: dict[str, set[str]] = {}
    for workspace_id, member_user_id in rows:
        members_by_group.setdefault(str(workspace_id), set()).add(str(member_user_id))
    return {gid: sorted(uids) for gid, uids in members_by_group.items()}


def _collect_mcp_group_ids(mcp: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(mcp, Mapping):
        return []
    vservers = mcp.get("virtual_servers")
    if not isinstance(vservers, Mapping):
        return []
    collected: list[str] = []
    for vs in vservers.values():
        if not isinstance(vs, Mapping):
            continue
        access = vs.get("access")
        if not isinstance(access, Mapping):
            continue
        collected.extend(_extract_group_principals(access.get("users")))
        rules = access.get("rules")
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, Mapping):
                    continue
                match = rule.get("match")
                if isinstance(match, Mapping):
                    collected.extend(_extract_group_principals(match.get("user_ids")))
    return normalize_allowed_groups(collected)


def has_virtual_server_group_principals(mcp: Mapping[str, Any] | None) -> bool:
    """Return True when any virtual server references ``group:<id>`` principals."""
    return bool(_collect_mcp_group_ids(mcp))


def _expand_principal_list(
    entries: list[Any], members_by_group: Mapping[str, list[str]]
) -> list[Any]:
    expanded: list[Any] = []
    seen: set[str] = set()
    for raw in entries:
        if not isinstance(raw, str):
            expanded.append(raw)
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            expanded.append(cleaned)
    for gid in _extract_group_principals(entries):
        for uid in members_by_group.get(gid, ()):
            if uid not in seen:
                seen.add(uid)
                expanded.append(uid)
    return expanded


def expand_virtual_server_group_access(
    org_id: Any, mcp: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Return a copy of ``mcp`` with ``group:<ws_id>`` expanded to active org member IDs.

    The canonical ``group:<ws_id>`` entries are preserved alongside resolved
    member user IDs so an empty or unknown group remains restricted (never
    falling back to an empty ``access.users`` list that allows the whole org).
    """
    if not isinstance(mcp, Mapping):
        return {}
    result = copy.deepcopy(dict(mcp))
    group_ids = _collect_mcp_group_ids(result)
    if not group_ids:
        return result
    members_by_group = resolve_group_member_user_ids(org_id, group_ids)
    vservers = result.get("virtual_servers")
    if not isinstance(vservers, dict):
        return result
    for vs in vservers.values():
        if not isinstance(vs, dict):
            continue
        access = vs.get("access")
        if not isinstance(access, dict):
            continue
        if isinstance(access.get("users"), list) and _extract_group_principals(
            access.get("users")
        ):
            access["users"] = _expand_principal_list(access["users"], members_by_group)
        rules = access.get("rules")
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                match = rule.get("match")
                if (
                    isinstance(match, dict)
                    and isinstance(match.get("user_ids"), list)
                    and _extract_group_principals(match.get("user_ids"))
                ):
                    match["user_ids"] = _expand_principal_list(
                        match["user_ids"], members_by_group
                    )
    return result


def _extract_direct_users(access: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(access, Mapping):
        return []
    raw_users = access.get("users")
    if not isinstance(raw_users, list):
        return []
    return [
        entry.strip()
        for entry in raw_users
        if isinstance(entry, str)
        and entry.strip()
        and not entry.strip().startswith(GROUP_PRINCIPAL_PREFIX)
    ]


def can_teammate_access_bundle(
    virtual_server: Mapping[str, Any] | None,
    *,
    user_id: str | None = None,
    user_group_ids: Iterable[str] = (),
    key_id: str | None = None,
    agent_id: str | None = None,
) -> bool:
    """Enforce virtual MCP bundle access across keys, agents, direct users, and groups.

    Matches gateway semantics: when ``default_for_org`` is true or no principals
    are configured, every org caller is allowed; otherwise the caller must match
    at least one allowed key, agent, direct user, or workspace group/team.
    """
    if not isinstance(virtual_server, Mapping):
        return False
    access = virtual_server.get("access")
    if not isinstance(access, Mapping):
        return True
    if access.get("default_for_org") is True:
        return True

    allowed_keys = {
        k.strip()
        for k in (access.get("keys") or [])
        if isinstance(k, str) and k.strip()
    }
    allowed_agents = {
        a.strip()
        for a in (access.get("agents") or [])
        if isinstance(a, str) and a.strip()
    }
    allowed_direct_users = set(_extract_direct_users(access))
    allowed_groups = set(extract_allowed_groups(virtual_server))

    if (
        not allowed_keys
        and not allowed_agents
        and not allowed_direct_users
        and not allowed_groups
    ):
        return True

    if key_id and key_id.strip() in allowed_keys:
        return True
    if agent_id and agent_id.strip() in allowed_agents:
        return True
    if user_id and user_id.strip() in allowed_direct_users:
        return True
    caller_groups = set(normalize_allowed_groups(user_group_ids))
    if allowed_groups and (caller_groups & allowed_groups):
        return True
    return False


def list_virtual_bundles(
    org, *, user=None, is_admin: bool | None = None
) -> list[dict[str, Any]]:
    """List persisted multi-connector Virtual MCP bundles for ``org``.

    When ``user`` is provided and is not an organization gateway admin, bundles
    are filtered through ``can_teammate_access_bundle`` against the caller's
    direct user ID and active workspace group memberships in ``org``.
    """
    config = _active_org_config(org)
    mcp = config.mcp if config and isinstance(config.mcp, Mapping) else {}
    raw_servers = mcp.get("servers")
    servers: Mapping[str, Any] = raw_servers if isinstance(raw_servers, Mapping) else {}
    raw_vservers = mcp.get("virtual_servers")
    vservers: Mapping[str, Any] = (
        raw_vservers if isinstance(raw_vservers, Mapping) else {}
    )
    enforce_access = user is not None and not (
        is_admin if is_admin is not None else may_change_gateway(user, org)
    )
    caller_user_id = (
        str(user.pk) if enforce_access and getattr(user, "pk", None) else None
    )
    caller_groups = (
        active_user_group_ids(getattr(org, "id", None), getattr(user, "pk", None))
        if enforce_access
        else []
    )
    bundles: list[dict[str, Any]] = []
    for slug in sorted(vservers):
        if slug in servers:
            continue
        vs = vservers[slug]
        if not isinstance(vs, Mapping):
            continue
        if enforce_access and not can_teammate_access_bundle(
            vs, user_id=caller_user_id, user_group_ids=caller_groups
        ):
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
                "allowed_groups": extract_allowed_groups(vs),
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
    allowed_groups: list[str] | None = None,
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
        raw_existing_access = (
            existing_vs.get("access") if isinstance(existing_vs, Mapping) else None
        )
        existing_access: Mapping[str, Any] = (
            raw_existing_access if isinstance(raw_existing_access, Mapping) else {}
        )
        access_cfg: dict[str, Any] = {}
        if existing_access.get("keys"):
            access_cfg["keys"] = list(existing_access["keys"])
        if existing_access.get("agents"):
            access_cfg["agents"] = list(existing_access["agents"])
        if existing_access.get("default_for_org") is True:
            access_cfg["default_for_org"] = True
        direct_users = _extract_direct_users(existing_access)
        if allowed_groups is not None:
            group_ids = normalize_allowed_groups(allowed_groups)
        else:
            group_ids = extract_allowed_groups(existing_vs)
        combined_users = [
            *direct_users,
            *(f"{GROUP_PRINCIPAL_PREFIX}{gid}" for gid in group_ids),
        ]
        if combined_users:
            access_cfg["users"] = combined_users
        if merged_deny_tools:
            access_cfg["rules"] = [{"match": {}, "deny": sorted(merged_deny_tools)}]
        if access_cfg:
            bundle_vs["access"] = access_cfg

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
        "allowed_groups": extract_allowed_groups(saved_vs),
        "version": new_config.version,
        "gateway_synced": synced,
    }
    if not synced:
        result["gateway_warning"] = GATEWAY_SYNC_FAILED_MESSAGE
    return result


def sync_virtual_bundle_group_access(org_id: Any, *, workspace_id: Any = None) -> bool:
    """Re-push active org gateway config when a referenced workspace group changes."""
    org_uuid = _parse_uuid(org_id)
    if org_uuid is None:
        return False
    active = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization_id=org_uuid, is_active=True, deleted=False
        )
        .order_by("-version")
        .first()
    )
    if active is None or not isinstance(active.mcp, dict):
        return False
    referenced_groups = _collect_mcp_group_ids(active.mcp)
    if not referenced_groups:
        return False
    if workspace_id is not None and str(workspace_id) not in referenced_groups:
        return False
    try:
        return bool(push_org_config(str(org_uuid), active))
    except Exception:
        logger.warning(
            "virtual_bundle_group_resync_failed",
            extra={"org_id": str(org_uuid), "workspace_id": str(workspace_id or "")},
            exc_info=True,
        )
        return False


def _schedule_group_resync(org_id: Any, workspace_id: Any) -> None:
    if not org_id or not workspace_id:
        return
    oid = str(org_id)
    wid = str(workspace_id)

    def _resync() -> None:
        sync_virtual_bundle_group_access(oid, workspace_id=wid)

    transaction.on_commit(_resync)


def _on_workspace_membership_changed(sender, instance, **kwargs) -> None:
    workspace_id = getattr(instance, "workspace_id", None)
    if not workspace_id:
        return
    org_id = None
    workspace_cache = getattr(instance, "_state", None)
    if workspace_cache is not None and "workspace" in getattr(
        workspace_cache, "fields_cache", {}
    ):
        ws_obj = workspace_cache.fields_cache["workspace"]
        org_id = getattr(ws_obj, "organization_id", None)
    if org_id is None:
        from accounts.models.workspace import Workspace

        org_id = (
            Workspace.no_workspace_objects.filter(pk=workspace_id)
            .values_list("organization_id", flat=True)
            .first()
        )
    _schedule_group_resync(org_id, workspace_id)


def _on_workspace_changed(sender, instance, **kwargs) -> None:
    _schedule_group_resync(
        getattr(instance, "organization_id", None),
        getattr(instance, "pk", None),
    )


def register_workspace_group_sync_signals() -> None:
    """Register signal handlers to keep gateway virtual-bundle group access in sync."""
    from django.db.models.signals import post_delete, post_save

    post_save.connect(
        _on_workspace_membership_changed,
        sender="accounts.WorkspaceMembership",
        dispatch_uid="agentcc_virtual_bundle_ws_membership_post_save",
    )
    post_delete.connect(
        _on_workspace_membership_changed,
        sender="accounts.WorkspaceMembership",
        dispatch_uid="agentcc_virtual_bundle_ws_membership_post_delete",
    )
    post_save.connect(
        _on_workspace_changed,
        sender="accounts.Workspace",
        dispatch_uid="agentcc_virtual_bundle_ws_post_save",
    )
    post_delete.connect(
        _on_workspace_changed,
        sender="accounts.Workspace",
        dispatch_uid="agentcc_virtual_bundle_ws_post_delete",
    )


__all__ = [
    "BUNDLE_CONNECTORS_INVALID",
    "BUNDLE_CONNECTOR_NOT_CONNECTED",
    "BUNDLE_SLUG_CONFLICT",
    "BUNDLE_SLUG_INVALID",
    "GATEWAY_SYNC_FAILED_MESSAGE",
    "GROUP_PRINCIPAL_PREFIX",
    "MCP_VIRTUAL_SERVERS_DISABLED_CODE",
    "OrgConfigRejected",
    "VirtualBundleConflictError",
    "VirtualBundleError",
    "VirtualBundleInvalidError",
    "VirtualServersDisabledError",
    "active_user_group_ids",
    "can_teammate_access_bundle",
    "expand_virtual_server_group_access",
    "extract_allowed_groups",
    "has_virtual_server_group_principals",
    "list_virtual_bundles",
    "normalize_allowed_groups",
    "register_workspace_group_sync_signals",
    "resolve_group_member_user_ids",
    "save_virtual_bundle",
    "sync_virtual_bundle_group_access",
    "virtual_servers_enabled",
]
