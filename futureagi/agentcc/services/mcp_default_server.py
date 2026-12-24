"""The organization's default virtual server, which the gateway serves at /mcp.

With no default virtual server the gateway serves /mcp from the servers added by
hand, as ``mcp.access.default`` allows, and never from a connector. Any default
virtual server replaces that view, for Chat and the console's tool test too. So
the one a connector brings lists the servers added by hand as well
(``default_members``), follows every later config write, and goes with the last
connector (``with_default_server``).

A connector's approvals and denied tools are stored in its own virtual server
only. ``with_connector_policies`` applies them to the default one at each push,
so an edit of either is in force at both addresses. A connector without its own
virtual server has neither, so it is not served at /mcp.
"""

import copy
import re
from collections.abc import Mapping
from typing import Any

DEFAULT_SLUG = "default"
DEFAULT_TITLE = "All MCP servers"
DEFAULT_DESCRIPTION = "Every MCP server and connector of the organization."

# The keys of a default server nobody has configured further. Anything else in
# it is an admin's, so it is never dropped with the last connector.
_OWN_KEYS = frozenset({"id", "title", "description", "members", "access"})

# What the gateway writes as "_" in the name it gives a tool.
_NOT_IN_A_NAME = re.compile(r"[^A-Za-z0-9_.-]")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _strings(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def is_connector(entry: Any) -> bool:
    entry = _mapping(entry)
    return bool(entry.get("catalog_ref") or entry.get("catalogRef"))


def serves_org(virtual_server: Any) -> bool:
    """Whether the gateway may serve this virtual server at /mcp."""
    access = _mapping(_mapping(virtual_server).get("access"))
    # Settings are stored as they were sent; the gateway accepts both spellings.
    return access.get("default_for_org", access.get("defaultForOrg")) is True


def default_members(mcp: Any) -> list[str] | None:
    """The servers /mcp serves through the default virtual server, or None
    when it needs none: the org has no connector to serve there, does not let
    every key use /mcp (``mcp.access.default``), or set another virtual server
    as its default itself. A connector is then reached at its own address,
    /mcp/v/<server id>, and the servers added by hand are served as they were."""
    mcp = _mapping(mcp)
    connectors, by_hand = _servers_by_kind(mcp)
    virtual_servers = _mapping(mcp.get("virtual_servers"))
    connectors = [c for c in connectors if _fits_default(c, virtual_servers)]
    if not connectors and not _outlives_connectors(_default_of(mcp)):
        return None
    if _access_default(mcp) != "allow" or _has_other_default(mcp):
        return None
    return by_hand + connectors


def _has_other_default(mcp: Any) -> bool:
    return any(
        slug != DEFAULT_SLUG and serves_org(entry)
        for slug, entry in _mapping(_mapping(mcp).get("virtual_servers")).items()
    )


def _outlives_connectors(held: Any) -> bool:
    """Whether the default server is the one a connector brought, configured
    further by an admin: it stays without a connector and lists every server."""
    return (
        serves_org(held)
        and not _untouched(held)
        and held.get("description") == DEFAULT_DESCRIPTION
    )


def _servers_by_kind(mcp: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    connectors: list[str] = []
    by_hand: list[str] = []
    for server_id, entry in sorted(_mapping(mcp.get("servers")).items()):
        if isinstance(entry, Mapping):
            (connectors if is_connector(entry) else by_hand).append(server_id)
    return connectors, by_hand


def _access_default(mcp: Mapping[str, Any]) -> Any:
    return _mapping(mcp.get("access")).get("default")


def _with_first_access(mcp: dict[str, Any], previous: Any) -> dict[str, Any]:
    """An org's first connector opens /mcp to its keys, so it works at once,
    only where nobody decided on that and no server added by hand would be
    opened with it."""
    connectors, by_hand = _servers_by_kind(mcp)
    before = _mapping(previous)
    if (
        not connectors
        or by_hand
        or _servers_by_kind(before) != ([], [])
        or _access_default(mcp)
        or _access_default(before)
    ):
        return mcp
    return {**mcp, "access": {**_mapping(mcp.get("access")), "default": "allow"}}


def _default_of(mcp: Any) -> Any:
    return _mapping(_mapping(mcp).get("virtual_servers")).get(DEFAULT_SLUG)


def follows_servers(mcp: Any) -> bool:
    """Whether the default virtual server is as this module keeps it. False
    once an admin deleted it, chose its members, or uses its name for a virtual
    server that is not the org's default."""
    held, expected = _default_of(mcp), default_members(mcp)
    if held is None:
        return expected is None
    if not serves_org(held):
        return False
    if expected is None and (_access_default(mcp) == "allow" or _untouched(held)):
        # Not set aside (_set_aside): one with no member left lost those an
        # admin chose, and must not fill up again with the next connector.
        return False
    return sorted(_strings(held.get("members"))) == sorted(expected or [])


def with_default_server(mcp: Any, previous: Any) -> Any:
    """``mcp``, about to replace ``previous``, with its default virtual server
    brought in line with its servers. Returns ``mcp`` itself when nothing
    changes. A default server whose members an admin chooses with this write, or
    chose before, is left as it is. A new one has no id yet: the caller gives it
    one."""
    if not isinstance(mcp, dict) or "virtualServers" in mcp:
        return mcp
    mcp = _with_first_access(mcp, previous)
    held = _default_of(mcp)
    if _served_by(held) != _served_by(_default_of(previous)):
        return mcp
    if not follows_servers(previous):
        return mcp
    wanted = default_members(mcp)
    if wanted == default_members(previous) and (
        _has_other_default(mcp) == _has_other_default(previous)
    ):
        return mcp
    updated = dict(_mapping(mcp.get("virtual_servers")))
    if wanted is None and held is None:
        return mcp
    if held is None:
        updated[DEFAULT_SLUG] = {
            "title": DEFAULT_TITLE,
            "description": DEFAULT_DESCRIPTION,
            "members": wanted,
            "access": {"default_for_org": True},
        }
    elif wanted is not None:
        updated[DEFAULT_SLUG] = {**held, "members": wanted}
    elif _untouched(held):
        del updated[DEFAULT_SLUG]
    else:
        updated[DEFAULT_SLUG] = _set_aside(held, mcp)
    return {**mcp, "virtual_servers": updated}


def _served_by(held: Any) -> tuple[bool, list[str]] | None:
    if held is None:
        return None
    return serves_org(held), sorted(_strings(_mapping(held).get("members")))


def _set_aside(held: Mapping[str, Any], mcp: Mapping[str, Any]) -> dict[str, Any]:
    """The default server an admin configured, in an org that no longer needs
    one. The gateway serves it whatever ``mcp.access.default`` says, and before
    a virtual server with a later slug. So where keys may not use /mcp it lists
    no server (they come back when it opens), and it gives way to another
    default. It never keeps a connector."""
    _, by_hand = _servers_by_kind(mcp)
    kept = {**held, "members": by_hand if _access_default(mcp) == "allow" else []}
    if _has_other_default(mcp):
        access = held["access"].items()
        kept["access"] = {
            k: v for k, v in access if k not in ("default_for_org", "defaultForOrg")
        }
    elif _access_default(mcp) == "allow":
        # Its last connector left. An admin's own description would hide that it
        # follows the servers (_outlives_connectors), so that one goes.
        kept["description"] = DEFAULT_DESCRIPTION
    return kept


def _untouched(virtual_server: Mapping[str, Any]) -> bool:
    return set(virtual_server) <= _OWN_KEYS and virtual_server.get("access") == {
        "default_for_org": True
    }


def member_server(member: str) -> str:
    """The server a member names: ``<server>@<account>`` is cut at the @."""
    server, at, account = member.partition("@")
    return server if at and server and account else member


def with_connector_policies(mcp: Any) -> Any:
    """``mcp`` as the gateway gets it: each virtual server it serves at /mcp
    with the tools, approvals and rules of its connectors' own virtual servers.
    Returns ``mcp`` itself when there is nothing to add."""
    virtual_servers = _mapping(_mapping(mcp).get("virtual_servers"))
    servers = _mapping(_mapping(mcp).get("servers"))
    composed = {
        slug: _composed(slug, entry, servers, virtual_servers)
        for slug, entry in virtual_servers.items()
        if serves_org(entry)
    }
    if all(virtual_servers[slug] is entry for slug, entry in composed.items()):
        return mcp
    return {**mcp, "virtual_servers": {**virtual_servers, **composed}}


def _composed(
    slug: str,
    virtual_server: Mapping[str, Any],
    servers: Mapping[str, Any],
    virtual_servers: Mapping[str, Any],
) -> Mapping[str, Any]:
    kept: list[str] = []
    policies: dict[str, Mapping[str, Any]] = {}
    members = _strings(virtual_server.get("members"))
    for member in members:
        server_id = member_server(member)
        if server_id != slug and is_connector(servers.get(server_id)):
            if not _fits_default(member, virtual_servers):
                continue
            policies[member] = virtual_servers[server_id]
        kept.append(member)
    if not policies and len(kept) == len(members):
        return virtual_server
    result = copy.deepcopy(dict(virtual_server))
    result["members"] = kept
    for part in (_with_tools, _with_approval, _with_rules, _with_overrides):
        part(result, kept, policies)
    return result


def _fits_default(member: str, virtual_servers: Mapping[str, Any]) -> bool:
    """Whether a connector may be served at /mcp: its own virtual server, which
    has its approvals and denied tools, still lists it and some tool of it, and
    sets no limit on who may use it or how much, which a virtual server shared
    with others cannot say."""
    server_id = member_server(member)
    policy = _mapping(virtual_servers.get(server_id))
    if not {member, server_id} & set(_strings(policy.get("members"))):
        return False
    include = _strings(_mapping(policy.get("tools")).get("include"))
    if include and not _scoped(include, member):
        return False
    access = _mapping(policy.get("access"))
    return not (
        any(access.get(key) for key in ("keys", "agents", "users"))
        or any(policy.get(key) for key in ("budgets", "step_profiles", "stepProfiles"))
    )


def _after(pattern: str, prefix: str) -> set[str]:
    """What is left of a glob past ``prefix``: "*/a" past "docs/" leaves "a"
    and, as its "*" may reach further, "*/a" too. Empty when no name that
    starts with ``prefix`` matches."""
    rests = {pattern}
    for char in prefix:
        rests |= {rest.lstrip("*") for rest in rests if rest.startswith("*")}
        rests = {
            rest if rest.startswith("*") else rest[1:]
            for rest in rests
            if rest[:1] in ("*", char)
        }
    return rests


def _matches(pattern: str, name: str) -> bool:
    return any(not rest.strip("*") for rest in _after(pattern, name))


def _scoped(patterns: Any, member: str, *, rule: bool = False) -> list[str]:
    """The patterns of a connector's own virtual server as they read beside
    other members: each matches the same tools of this server, and no other's.
    Include and exclude lists match <server>/<tool>. A ``rule`` also matches
    <server>__<tool>, as the gateway names a tool to clients."""
    server_id = member_server(member)
    scoped: set[str] = set()
    for pattern in _strings(patterns):
        rests = {""}
        for prefix in (f"{member}/", f"{server_id}/", f"{server_id}__"):
            if prefix.endswith("__") and not rule:
                continue
            found = _after(pattern, prefix) - rests
            scoped |= {prefix + rest for rest in found}
            rests |= found
    return sorted(scoped)


def _refused(patterns: Any, member: str, policy: Mapping[str, Any]) -> list[str]:
    """``_scoped`` for a list that denies or holds tools. The gateway matches
    it against every name a tool has (hook_acl.go names): also
    <server>_<tool>, the name an override gives it and, with flat naming, the
    tool's name alone. None of them may let a tool through at /mcp."""
    server_id = member_server(member)
    refused = set(_scoped(patterns, member, rule=True))
    overrides = _own_overrides(policy, server_id)
    for pattern in _strings(patterns):
        rests = {r for r in _after(pattern, f"{server_id}_") if r[:1] not in ("", "_")}
        if policy.get("naming") == "flat" and "/" not in pattern:
            rests.add(pattern)
        refused |= {f"{server_id}/{rest}" for rest in rests}
        for tool, override in overrides.items():
            name = _mapping(override).get("name")
            if name and _matches(pattern, _NOT_IN_A_NAME.sub("_", str(name))):
                refused.add(tool)
    return sorted(refused)


def _with_tools(result, kept, policies) -> None:
    tools = dict(_mapping(result.get("tools")))
    include = {}
    exclude: set[str] = set()
    for member, policy in policies.items():
        own = _mapping(policy.get("tools"))
        include[member] = _scoped(own.get("include"), member)
        exclude |= set(_scoped(own.get("exclude"), member))
    if any(include.values()):
        served = sorted(
            {
                pattern
                for member in kept
                for pattern in include.get(member) or [f"{member}/*"]
            }
        )
        if tools.get("include"):
            # An admin's own list stays, narrowed: a rule only ever takes away.
            _add_rules(result, [{"match": {}, "allow": served}])
        else:
            tools["include"] = served
    if exclude:
        tools["exclude"] = sorted(exclude | set(_strings(tools.get("exclude"))))
    if tools:
        result["tools"] = tools


def _with_approval(result, _kept, policies) -> None:
    listed: set[str] = set()
    for member, policy in policies.items():
        server_id = member_server(member)
        approval = _mapping(policy.get("approval"))
        require = approval.get("require")
        if require == "listed":
            listed |= set(_refused(approval.get("tools"), member, policy))
        elif require in ("write", "destructive"):
            # One server has one rule kind, so every tool of this one asks.
            listed.add(f"{server_id}/*")
    if not listed:
        return
    approval = dict(_mapping(result.get("approval")))
    require = approval.get("require") or "none"
    if require == "write":
        return
    if require == "destructive":
        approval["require"] = "write"
    else:
        own = _strings(approval.get("tools")) if require == "listed" else []
        approval["require"] = "listed"
        approval["tools"] = sorted(listed | set(own))
    approval.setdefault("validity", "once")
    result["approval"] = approval


def _with_rules(result, kept, policies) -> None:
    added = []
    for member, policy in policies.items():
        server_id = member_server(member)
        others = [f"{m}/*" for m in kept if member_server(m) != server_id]
        rules = _mapping(policy.get("access")).get("rules")
        for rule in rules if isinstance(rules, list) else []:
            rule = _mapping(rule)
            scoped: dict[str, Any] = {
                "match": copy.deepcopy(dict(_mapping(rule.get("match"))))
            }
            deny = _refused(rule.get("deny"), member, policy)
            if rule.get("allow"):
                # An allow list names all a caller may use, the other members'
                # tools included. An empty one would allow everything.
                allow = _scoped(rule["allow"], member, rule=True)
                if allow:
                    scoped["allow"] = allow + others
                else:
                    deny = [f"{server_id}/*"]
            if deny:
                scoped["deny"] = deny
            if len(scoped) > 1:
                added.append(scoped)
    _add_rules(result, added)


def _add_rules(result, added: list[dict[str, Any]]) -> None:
    """Add rules after an admin's own, which the console names by their place."""
    if added:
        access = dict(_mapping(result.get("access")))
        own = access.get("rules")
        access["rules"] = [*(own if isinstance(own, list) else []), *added]
        result["access"] = access


def _own_overrides(policy: Mapping[str, Any], server_id: str) -> dict[str, Any]:
    return {
        key: value
        for key, value in _mapping(policy.get("overrides")).items()
        if str(key).startswith(f"{server_id}/")
    }


def _with_overrides(result, _kept, policies) -> None:
    overrides: dict[str, Any] = {}
    for member, policy in policies.items():
        own = _own_overrides(policy, member_server(member))
        overrides.update(copy.deepcopy(own))
    if overrides:
        result["overrides"] = {**overrides, **_mapping(result.get("overrides"))}


def policy_members(mcp: Any) -> set[tuple[str, str]]:
    """Each (slug, connector) whose policy the push applies: the memberships a
    connector may have beside its own virtual server."""
    virtual_servers = _mapping(_mapping(mcp).get("virtual_servers"))
    servers = _mapping(_mapping(mcp).get("servers"))
    return {
        (slug, member_server(member))
        for slug, entry in virtual_servers.items()
        if serves_org(entry)
        for member in _strings(_mapping(entry).get("members"))
        if is_connector(servers.get(member_server(member)))
    }
