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
from agentcc.services.approval_store import (
    NO_STORE_CODE,
    NO_STORE_MESSAGE,
    refused_switch_on,
)
from agentcc.services.config_push import (
    OrgConfigRejected,
    lock_org_payload,
    push_org_config,
    validate_org_config,
)
from agentcc.services.org_config_writer import lock_org

logger = logging.getLogger(__name__)

VIRTUAL_SERVERS_FLAG = "AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED"
MCP_VIRTUAL_SERVERS_DISABLED_CODE = "mcp_virtual_servers_disabled"
GROUP_PRINCIPAL_PREFIX = "group:"
BUNDLE_SLUG_INVALID = "bundle_slug_invalid"
BUNDLE_SLUG_CONFLICT = "bundle_slug_conflicts_connector"
BUNDLE_CONNECTORS_INVALID = "bundle_connectors_invalid"
BUNDLE_CONNECTOR_NOT_CONNECTED = "bundle_connector_not_connected"
BUNDLE_APPROVAL_RULE_ON = "bundle_approval_rule_on"

RULE_WOULD_GO_MESSAGE = (
    "This bundle has an approval rule, and this save would take it away. Reload "
    "the page: it shows the rule, and you can switch it off there. An API call "
    'that means to take it away also sends "approval_policy": {"mode": "none"}.'
)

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
# The approval rules, from the one that holds the fewest calls to the one that
# holds the most.
_RULES = ("none", "listed", "destructive", "write")
# What the gateway takes for a rule that does not say (MCPApprovalSettings).
_RULE_TTL_SECONDS = 900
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


class ApprovalStoreMissingError(VirtualBundleConflictError):
    code = NO_STORE_CODE


class ApprovalRuleOnError(VirtualBundleConflictError):
    code = BUNDLE_APPROVAL_RULE_ON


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


def _has_virtual_server(org, slug: str) -> bool:
    config = _active_org_config(org)
    mcp = config.mcp if config and isinstance(config.mcp, Mapping) else {}
    return isinstance((mcp.get("virtual_servers") or {}).get(slug), Mapping)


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


def _approval_rule(virtual_server: Any) -> dict[str, Any]:
    """The approval rule of a virtual server, empty when none is on."""
    approval = (
        virtual_server.get("approval") if isinstance(virtual_server, Mapping) else None
    )
    if not isinstance(approval, Mapping) or approval.get("require") in (
        None,
        "",
        "none",
    ):
        return {}
    return copy.deepcopy(dict(approval))


def _holds_writes(rule: Mapping[str, Any]) -> bool:
    return rule.get("require") in ("write", "destructive")


def _member_rules(
    members: Iterable[str], vservers: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The approval rules of the members' own virtual servers, with the names
    their listed tools have in a bundle."""
    rules = []
    for member in members:
        rule = _approval_rule(vservers.get(member))
        if not rule:
            continue
        tools = [t for t in rule.pop("tools", None) or [] if isinstance(t, str) and t]
        if tools:
            rule["tools"] = sorted({_qualify_tool_name(member, tool) for tool in tools})
        rules.append(rule)
    return rules


def _one_rule(rules: list[dict[str, Any]]) -> dict[str, Any]:
    """One approval rule for a bundle, out of those that ask for one.

    A virtual server has one rule for all its members, so this is the one that
    holds the most calls: also calls of a member that had no rule. What no
    single rule can say: a listed tool that only reads, on a server with
    trusted annotations, is not held next to a "write" rule.
    """
    if not rules:
        return {"require": "none"}
    if len(rules) == 1:
        return {"validity": "once", **rules[0]}
    asked = {rule["require"] for rule in rules}
    require = max(asked, key=_RULES.index)
    if asked == {"listed", "destructive"}:
        # "destructive" ignores a list, and a listed tool may be a plain write.
        require = "write"
    joined: dict[str, Any] = {
        "require": require,
        "validity": "ttl" if all(r.get("validity") == "ttl" for r in rules) else "once",
    }
    if any(rule.get("ttl_seconds") for rule in rules):
        joined["ttl_seconds"] = min(
            rule.get("ttl_seconds") or _RULE_TTL_SECONDS for rule in rules
        )
    tools = {tool for rule in rules for tool in rule.get("tools") or []}
    if tools:
        joined["tools"] = sorted(tools)
    return joined


def _bundle_rule(
    existing: Any,
    members: list[str],
    vservers: Mapping[str, Any],
    *,
    asked: bool | None,
    take_away: bool,
) -> dict[str, Any]:
    """The approval rule a save gives a bundle.

    The rule the bundle has stays as it is. It goes only when the request says
    so (``take_away``), so a save that is about something else, or a page that
    does not know the rule, never lets a held call through. A member that comes
    in brings the rule of its own virtual server along.
    """
    stored = _approval_rule(existing)
    if asked is False and _holds_writes(stored) and not take_away:
        raise ApprovalRuleOnError(RULE_WOULD_GO_MESSAGE)
    is_new = not isinstance(existing, Mapping)
    if asked is None:
        asked = is_new
    rules = [] if not stored or (take_away and not asked) else [stored]
    if asked and not _holds_writes(stored):
        rules.append({"require": "write", "validity": "once"})
    had = [] if is_new else existing.get("members") or []
    rules += _member_rules([m for m in members if m not in had], vservers)
    return _one_rule(rules)


def _mapping(value: Any) -> dict[str, Any]:
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}


def _tool_names(member: str, value: Any) -> list[str]:
    """The tools a list of the member's own virtual server names, as a bundle
    names them."""
    names = value if isinstance(value, list) else []
    return [_qualify_tool_name(member, n) for n in names if isinstance(n, str) and n]


def _with(value: Any, more: Iterable[str]) -> list[str]:
    """The list as it is, and what it does not have yet."""
    kept = value if isinstance(value, list) else []
    return [*kept, *(name for name in dict.fromkeys(more) if name not in kept)]


def _lower(one: Any, other: Mapping[str, Any]) -> dict[str, Any]:
    """Of two sets of limits, the lower one for each kind."""
    limits = _mapping(one)
    for kind, limit in other.items():
        have = limits.get(kind)
        limits[kind] = limit if have is None else min(have, limit)
    return limits


def _hide_and_deny(bundle: dict[str, Any], server: str, own: Any) -> None:
    """Add to ``bundle`` what the own virtual server ``own`` of a connector
    hides and denies now. At every save, for every member: a tool somebody hides
    there after the bundle was made is hidden here from the next save on. Only
    added: what the bundle hides and denies by itself stays. What is denied to
    some people there is denied to everybody here: no person whom the connector
    refuses gets the tool through the bundle."""
    own = _mapping(own)
    exclude = _tool_names(server, _mapping(own.get("tools")).get("exclude"))
    for name, override in _mapping(own.get("overrides")).items():
        if name.startswith(f"{server}/") and _mapping(override).get("hidden") is True:
            exclude.append(name)
    if exclude:
        tools = _mapping(bundle.get("tools"))
        tools["exclude"] = _with(tools.get("exclude"), exclude)
        bundle["tools"] = tools

    deny = [
        name
        for rule in _mapping(own.get("access")).get("rules") or []
        for name in _tool_names(server, _mapping(rule).get("deny"))
    ]
    if deny:
        access = _mapping(bundle.get("access"))
        rules = [_mapping(rule) for rule in access.get("rules") or []]
        # One list for all of it, however often it grows.
        for rule in rules:
            if not rule.get("match") and rule.get("deny") and "allow" not in rule:
                rule["deny"] = _with(rule["deny"], deny)
                break
        else:
            rules.append({"match": {}, "deny": _with([], deny)})
        bundle["access"] = {**access, "rules": rules}


def _bring_member(
    bundle: dict[str, Any], member: str, own: Any, others: list[str]
) -> None:
    """Add to ``bundle`` what else holds for the tools of ``member``, which
    comes in, on its own virtual server ``own``: which tools it shows, who may
    use which, and its limits. ``others`` are the other members of the bundle.
    Its approval rule is ``_bundle_rule``'s."""
    own = _mapping(own)
    every = f"{member}/*"

    shown = _mapping(own.get("tools"))
    tools = _mapping(bundle.get("tools"))
    include = _tool_names(member, shown.get("include"))
    if include or tools.get("include"):
        # Without a list every tool is shown, so the first one names the rest.
        before = tools.get("include") or [f"{other}/*" for other in others]
        tools["include"] = _with(before, include or [every])
        bundle["tools"] = tools

    access = _mapping(bundle.get("access"))
    rules = list(access.get("rules") or [])
    for rule in _mapping(own.get("access")).get("rules") or []:
        if allow := _tool_names(member, _mapping(rule).get("allow")):
            # What somebody may use of this member; of the others, everything.
            allow += [f"{other}/*" for other in others]
            brought = {"match": _mapping(_mapping(rule).get("match")), "allow": allow}
            if brought not in rules:
                rules.append(brought)
    if rules:
        bundle["access"] = {**access, "rules": rules}

    limits = _mapping(own.get("budgets"))
    per_tool = {
        _qualify_tool_name(member, name): _mapping(limit)
        for name, limit in _mapping(limits.get("per_tool")).items()
    }
    # A limit of the whole server holds for all tools of this member together
    # in a run, and for each of them in a minute.
    whole = {
        "max_calls_per_run": limits.get("max_tool_calls_per_run"),
        "rpm": limits.get("rpm_per_key"),
    }
    whole = {kind: limit for kind, limit in whole.items() if limit is not None}
    if whole:
        per_tool[every] = _lower(per_tool.get(every), whole)
    if per_tool:
        budgets = _mapping(bundle.get("budgets"))
        have = _mapping(budgets.get("per_tool"))
        budgets["per_tool"] = {
            **have,
            **{name: _lower(have.get(name), limit) for name, limit in per_tool.items()},
        }
        bundle["budgets"] = budgets


def _default_description(members: list[str]) -> str:
    return f"Virtual MCP bundle composing {', '.join(members)}"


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
        bundles.append(
            {
                "slug": slug,
                "virtual_server_id": vs.get("id"),
                "endpoint_path": f"/mcp/v/{slug}",
                "title": str(vs.get("title") or slug),
                "description": str(vs.get("description") or ""),
                "members": members,
                "mode": str(vs.get("mode") or "direct"),
                "require_approval_for_write": _holds_writes(approval),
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
    mode: str | None = None,
    require_approval_for_write: bool | None = None,
    take_approval_away: bool = False,
    allowed_groups: list[str] | None = None,
    actor=None,
) -> dict[str, Any]:
    """Persist a Virtual MCP bundle at ``mcp.virtual_servers[slug]`` and sync to gateway.

    A bundle that is there keeps everything the caller does not name, whatever
    was set on it elsewhere. A member that comes in brings what holds for its
    tools along (``_bring_member``), and what the own server of any member hides
    or denies now is hidden and denied here too (``_hide_and_deny``).

    ``require_approval_for_write`` None: not named, so a bundle that is there
    keeps its rule and a new one asks for approval. False does not take a rule
    away that the bundle has: only ``take_approval_away`` with it does.
    """
    if not virtual_servers_enabled():
        raise VirtualServersDisabledError(
            "Virtual MCP servers are disabled on this deployment.",
            code=MCP_VIRTUAL_SERVERS_DISABLED_CODE,
        )

    clean_slug = _canonical_slug(slug)
    clean_mode = (mode or "").strip().lower()
    if clean_mode == "router":
        clean_mode = "search"
    if clean_mode and clean_mode not in _BUNDLE_MODES:
        raise VirtualBundleInvalidError(
            f"Unsupported bundle mode {mode!r}; use 'search' or 'direct'.",
            code=BUNDLE_CONNECTORS_INVALID,
        )
    members = _normalize_members(connectors)
    clean_title = (title or "").strip()[:120]
    clean_desc = (description or "").strip()[:300]

    # Only what the caller asks for: a rule that a member brings along (see
    # _bundle_rule) is not refused, so that its calls do not run unasked.
    asks_for_approval = require_approval_for_write
    if asks_for_approval is None:
        asks_for_approval = not _has_virtual_server(org, clean_slug)
    if asks_for_approval and refused_switch_on(
        org, {"virtual_servers": {clean_slug: {"approval": {"require": "write"}}}}
    ):
        raise ApprovalStoreMissingError(NO_STORE_MESSAGE)

    with transaction.atomic():
        # In the order of the other saves that take more than one of these.
        lock_org(org.pk)
        lock_org_payload(org.pk)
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
                managed_models=active_config.managed_models,
                tools=active_config.tools,
                identity=active_config.identity,
                is_active=True,
                created_by=actor,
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
        existing_vs = vservers.get(clean_slug)
        bundle_vs = _mapping(existing_vs)
        had = bundle_vs.get("members") or []
        # A member the bundle has already may be written in another way there,
        # with the label of an account.
        missing = [m for m in members if m not in servers and m not in had]
        if missing:
            raise VirtualBundleConflictError(
                f"Connect {', '.join(missing)} before adding them to a Virtual MCP bundle.",
                code=BUNDLE_CONNECTOR_NOT_CONNECTED,
            )

        rule = _bundle_rule(
            existing_vs,
            members,
            vservers,
            asked=require_approval_for_write,
            take_away=take_approval_away,
        )
        existing_id = bundle_vs.get("id")
        if not isinstance(existing_id, str) or not _VIRTUAL_SERVER_ID_RE.fullmatch(
            existing_id
        ):
            existing_id = None
        vs_id = existing_id or _new_virtual_server_id()

        stored_desc = bundle_vs.get("description")
        if stored_desc == _default_description(had):
            stored_desc = None
        bundle_vs.update(
            id=vs_id,
            title=clean_title or bundle_vs.get("title") or clean_slug,
            description=clean_desc or stored_desc or _default_description(members),
            members=members,
            mode=clean_mode or bundle_vs.get("mode") or "search",
            approval=rule,
        )
        bundle_vs.setdefault("naming", "prefixed")
        for member in members:
            if member not in had:
                others = [other for other in members if other != member]
                _bring_member(bundle_vs, member, vservers.get(member), others)
            # With the label of an account it is still that server's tool.
            server = member.split("@", 1)[0]
            _hide_and_deny(bundle_vs, server, vservers.get(server))
        if allowed_groups is not None:
            access = _mapping(bundle_vs.get("access"))
            access["users"] = [
                *_extract_direct_users(access),
                *(
                    f"{GROUP_PRINCIPAL_PREFIX}{gid}"
                    for gid in normalize_allowed_groups(allowed_groups)
                ),
            ]
            if not access["users"]:
                del access["users"]
            bundle_vs["access"] = access
        if not bundle_vs.get("access"):
            bundle_vs.pop("access", None)

        mcp["enabled"] = True
        mcp["virtual_servers"] = {**vservers, clean_slug: bundle_vs}
        new_config.mcp = mcp
        new_config.change_description = (
            f"Save Virtual MCP bundle {clean_slug} "
            f"({len(members)} connectors, mode={bundle_vs['mode']}, "
            f"write_approval={_holds_writes(rule)})"
        )

        validate_org_config(new_config)
        new_config.save()

    synced = bool(push_org_config(str(org.id), new_config))

    saved_vs = (new_config.mcp or {}).get("virtual_servers", {}).get(clean_slug, {})
    result: dict[str, Any] = {
        "slug": clean_slug,
        "virtual_server_id": saved_vs.get("id") or vs_id,
        "endpoint_path": f"/mcp/v/{clean_slug}",
        "title": saved_vs.get("title", clean_slug),
        "description": saved_vs.get("description", ""),
        "members": list(saved_vs.get("members") or members),
        "mode": saved_vs.get("mode", "search"),
        "require_approval_for_write": _holds_writes(saved_vs.get("approval") or {}),
        "approval": dict(saved_vs.get("approval") or {}),
        "allowed_groups": extract_allowed_groups(saved_vs),
        "version": new_config.version,
        "gateway_synced": synced,
    }
    if not synced:
        result["gateway_warning"] = GATEWAY_SYNC_FAILED_MESSAGE
    return result


def sync_virtual_bundle_group_access(
    org_id: Any,
    *,
    workspace_id: Any = None,
    workspace_ids: Iterable[Any] | None = None,
) -> bool:
    """Re-push active org gateway config when referenced workspace groups change."""
    org_uuid = _parse_uuid(org_id)
    if org_uuid is None:
        return False
    filter_ids: set[str] | None = None
    if workspace_id is not None or workspace_ids is not None:
        filter_ids = set()
        if workspace_id is not None:
            wid_str = str(workspace_id).strip()
            if wid_str:
                filter_ids.add(wid_str)
        if workspace_ids is not None:
            for wid in workspace_ids:
                if wid is not None:
                    wid_str = str(wid).strip()
                    if wid_str:
                        filter_ids.add(wid_str)
        if not filter_ids:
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
    if filter_ids is not None and filter_ids.isdisjoint(referenced_groups):
        return False
    try:
        return bool(push_org_config(str(org_uuid), active))
    except Exception:
        logger.warning(
            "virtual_bundle_group_resync_failed",
            extra={
                "org_id": str(org_uuid),
                "workspace_id": str(workspace_id or ""),
                "workspace_ids": sorted(filter_ids) if filter_ids is not None else [],
            },
            exc_info=True,
        )
        return False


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
    "resolve_group_member_user_ids",
    "save_virtual_bundle",
    "sync_virtual_bundle_group_access",
    "virtual_servers_enabled",
]
