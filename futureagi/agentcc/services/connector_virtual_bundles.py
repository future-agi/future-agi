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
from agentcc.services.managed_models_default import initial_managed_models
from agentcc.services.mcp_default_server import serves_org
from agentcc.services.org_config_writer import lock_org
from agentcc.services.virtual_bundle_rules import (
    BundleRequest,
    ConnectorTwice,
    RuleWouldGo,
    asks_for_writes,
    bundle_after_save,
    effect_of_save,
    is_new_bundle,
)

logger = logging.getLogger(__name__)

VIRTUAL_SERVERS_FLAG = "AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED"
MCP_VIRTUAL_SERVERS_DISABLED_CODE = "mcp_virtual_servers_disabled"
GROUP_PRINCIPAL_PREFIX = "group:"
# Settings are stored as they were sent; the gateway contract accepts both.
_USER_IDS_SPELLINGS = ("user_ids", "userIds")
BUNDLE_SLUG_INVALID = "bundle_slug_invalid"
BUNDLE_SLUG_CONFLICT = "bundle_slug_conflicts_connector"
BUNDLE_CONNECTORS_INVALID = "bundle_connectors_invalid"
BUNDLE_CONNECTOR_NOT_CONNECTED = "bundle_connector_not_connected"
BUNDLE_APPROVAL_RULE_ON = "bundle_approval_rule_on"
BUNDLE_CONNECTOR_TWICE = "bundle_connector_twice"

RULE_WOULD_GO_MESSAGE = (
    "This bundle has an approval rule, and this save would take it away. Reload "
    "the page: it shows the rule, and you can switch it off there. An API call "
    'that means to take it away also sends "approval_policy": {"mode": "none"}.'
)
# The code an added connector is refused with for the same reason.
MCP_CONFIG_SPELLING = "connector_mcp_config_spelling"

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


def _active_org_config(org) -> AgentccOrgConfig | None:
    return (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .order_by("-version")
        .first()
    )


def _makes_a_bundle(org, slug: str) -> bool:
    config = _active_org_config(org)
    mcp = config.mcp if config and isinstance(config.mcp, Mapping) else {}
    servers, bundles = mcp.get("servers"), mcp.get("virtual_servers")
    return is_new_bundle(
        bundles.get(slug) if isinstance(bundles, Mapping) else None,
        servers if isinstance(servers, Mapping) else (),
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
    vservers = mcp.get("virtual_servers", mcp.get("virtualServers"))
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
                    for field in _USER_IDS_SPELLINGS:
                        collected.extend(_extract_group_principals(match.get(field)))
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
    vservers = result.get("virtual_servers", result.get("virtualServers"))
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
                if not isinstance(match, dict):
                    continue
                for field in _USER_IDS_SPELLINGS:
                    if _extract_group_principals(match.get(field)):
                        match[field] = _expand_principal_list(
                            match[field], members_by_group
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
    if serves_org(virtual_server):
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
                "require_approval_for_write": asks_for_writes(approval),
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

    What is stored, virtual_bundle_rules says: a bundle that is there keeps
    everything the caller does not name.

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

    # Only what the caller asks for: a rule that a connector brings along is not
    # refused, so that its calls do not run unasked.
    asks_for_approval = require_approval_for_write
    if asks_for_approval is None:
        asks_for_approval = _makes_a_bundle(org, clean_slug)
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
                managed_models=initial_managed_models(org),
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
        # Bundles are written under the snake_case key only, so a section saved
        # under the other spelling is left to its admin.
        if "virtualServers" in mcp:
            raise VirtualBundleConflictError(
                "mcp.virtualServers is saved under another spelling; save it as "
                "mcp.virtual_servers before saving a bundle.",
                code=MCP_CONFIG_SPELLING,
            )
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
        had = existing_vs.get("members") if isinstance(existing_vs, Mapping) else []
        if not isinstance(had, list):
            had = []
        # A member the bundle has already may be written in another way there,
        # with the label of an account. One whose connectors are all gone has none.
        if is_new_bundle(existing_vs, servers):
            had = []
        missing = [m for m in members if m not in servers and m not in had]
        if missing:
            raise VirtualBundleConflictError(
                f"Connect {', '.join(missing)} before adding them to a Virtual MCP bundle.",
                code=BUNDLE_CONNECTOR_NOT_CONNECTED,
            )

        try:
            bundle_vs = bundle_after_save(
                existing_vs,
                BundleRequest(
                    members=members,
                    title=clean_title,
                    description=clean_desc,
                    mode=clean_mode,
                    asked=require_approval_for_write,
                    take_away=take_approval_away,
                ),
                vservers,
                servers,
            )
        except RuleWouldGo as exc:
            raise ApprovalRuleOnError(RULE_WOULD_GO_MESSAGE) from exc
        except ConnectorTwice as exc:
            raise VirtualBundleConflictError(
                f"{exc.connector} is in this bundle with an account already "
                f"({exc.with_account}). Take one of the two out.",
                code=BUNDLE_CONNECTOR_TWICE,
            ) from exc
        other_ids = {
            vs["id"]
            for other_slug, vs in vservers.items()
            if other_slug != clean_slug
            and isinstance(vs, Mapping)
            and isinstance(vs.get("id"), str)
            and vs["id"]
        }
        vs_id = bundle_vs.get("id")
        if (
            not isinstance(vs_id, str)
            or not _VIRTUAL_SERVER_ID_RE.fullmatch(vs_id)
            or vs_id in other_ids
        ):
            vs_id = _new_virtual_server_id()
            while vs_id in other_ids:
                vs_id = _new_virtual_server_id()
        bundle_vs["id"] = vs_id
        bundle_vs["title"] = bundle_vs["title"] or clean_slug
        if allowed_groups is not None:
            access = dict(bundle_vs.get("access") or {})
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
            f"write_approval={asks_for_writes(bundle_vs['approval'])})"
        )

        validate_org_config(new_config)
        new_config.save()

    synced = bool(push_org_config(str(org.id), new_config))

    saved_vs = (new_config.mcp or {}).get("virtual_servers", {}).get(clean_slug, {})
    effect = effect_of_save(existing_vs, saved_vs, vservers)
    result: dict[str, Any] = {
        "slug": clean_slug,
        "virtual_server_id": saved_vs.get("id") or vs_id,
        "endpoint_path": f"/mcp/v/{clean_slug}",
        "title": saved_vs.get("title", clean_slug),
        "description": saved_vs.get("description", ""),
        "members": list(saved_vs.get("members") or members),
        "mode": saved_vs.get("mode", "search"),
        "require_approval_for_write": asks_for_writes(saved_vs.get("approval")),
        "approval": dict(saved_vs.get("approval") or {}),
        "allowed_groups": extract_allowed_groups(saved_vs),
        "closed_tools": effect.closed,
        "waiting_tools": effect.waiting,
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
