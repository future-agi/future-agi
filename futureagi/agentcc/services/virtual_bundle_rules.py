"""What a save of a Virtual MCP bundle stores.

A function of three things: the bundle as it is stored, what the request names,
and the own virtual servers of the bundle's connectors. No database, no gateway.

- What the request does not name stays, also a field this version does not know.
- At every save, of every connector: what its own server hides or denies now, and
  the tools its own approval rule lists, hold in the bundle too. Only added.
- When a connector comes in, it also brings its rule for writes, its list of shown
  tools, its lists of allowed tools and its limits, for its own tools only.

So no tool can be called through a bundle that was refused or waited for a yes
before the save, or that the connector's own server refuses or holds, unless the
request says so. tests/test_virtual_bundle_histories.py tries that at random.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, get_args

from pydantic import AliasChoices, BaseModel

from agentcc.contracts.gateway_admin import MCPVirtualServerConfig

# The approval rules, from the one that holds the fewest calls to the one that
# holds the most. "listed" holds the tools in `tools`. The two for writes hold those
# in `also_tools` too; a `tools` list beside them has no effect.
_RULES = ("none", "listed", "destructive", "write")
_FOR_WRITES = ("destructive", "write")
# What the gateway takes for a rule that does not say (MCPApprovalSettings).
_RULE_TTL_SECONDS = 900
# The keys under these are names of tools and steps, not of settings.
_KEYED = frozenset({"overrides", "per_tool", "step_profiles"})
# Signs that no name a client sees has. A star is one of a list, not of a name.
_NOT_IN_A_NAME = re.compile("[^A-Za-z0-9_.*-]")


def _spellings(model: type[BaseModel]) -> dict[str, tuple[str, ...]]:
    """Each other spelling the contract takes for a setting, and the ones that count
    before it when both are there. The first of them is the setting's name."""
    found: dict[str, tuple[str, ...]] = {}
    for one in model.model_fields.values():
        if isinstance(one.validation_alias, AliasChoices):
            names = [str(name) for name in one.validation_alias.choices]
            found |= {name: tuple(names[:at]) for at, name in enumerate(names) if at}
        kinds = [one.annotation]
        while kinds:
            kind = kinds.pop()
            if isinstance(kind, type) and issubclass(kind, BaseModel):
                found |= _spellings(kind)
            else:
                kinds += get_args(kind)
    return found


_SPELLED = _spellings(MCPVirtualServerConfig)


class RuleWouldGo(Exception):
    """The request would drop the rule for writes without saying so."""


class ConnectorTwice(Exception):
    """A connector would come in beside itself with an account."""

    def __init__(self, connector: str, with_account: str):
        self.connector = connector
        self.with_account = with_account
        super().__init__(connector)


@dataclass(frozen=True)
class BundleRequest:
    """What a save names. Empty or None: not named."""

    members: list[str]
    title: str = ""
    description: str = ""
    mode: str = ""
    # Whether writes shall need approval, and whether the rule may go.
    asked: bool | None = None
    take_away: bool = False


@dataclass(frozen=True)
class _Save:
    bundle: dict[str, Any]
    members: list[str]
    # Those the bundle has, and those that come in with this save.
    had: list[str]
    coming: list[str]
    # The own virtual server of each connector.
    own: dict[str, dict[str, Any]] = field(default_factory=dict)


def asks_for_writes(rule: Any) -> bool:
    """Whether every write needs a yes. Destructive tools alone are less."""
    return isinstance(rule, Mapping) and rule.get("require") == "write"


def is_new_bundle(stored: Any, connected: Collection[str]) -> bool:
    """Whether a save makes a bundle: none is stored, or all its connectors are
    gone."""
    members = _items(stored.get("members")) if isinstance(stored, Mapping) else []
    return not any(
        _server(member) in connected or member.startswith("fagi.")
        for member in members
        if isinstance(member, str)
    )


def bundle_after_save(
    stored: Any,
    request: BundleRequest,
    virtual_servers: Mapping[str, Any],
    connected: Collection[str],
) -> dict[str, Any]:
    """The bundle to store. ``virtual_servers`` are all of the organization,
    ``connected`` the ids of its servers. The caller gives it an id and writes who
    may use it."""
    bundle: dict[str, Any] = _one_spelling(_mapping(stored))
    is_new = is_new_bundle(stored, connected)
    had = [] if is_new else _items(bundle.get("members"))
    coming = [member for member in request.members if member not in had]
    for member in coming:
        for other in request.members:
            if other != member and _server(other) == member:
                raise ConnectorTwice(member, other)
    save = _Save(
        bundle=bundle,
        members=request.members,
        had=had,
        coming=coming,
        own={
            server: _one_spelling(_mapping(virtual_servers.get(server)))
            for server in map(_server, request.members)
        },
    )
    approval = _approval(save, request, is_new=is_new)
    _bring_shown_tools(save)
    _bring_allowed_tools(save)
    _bring_limits(save)
    _hide_and_deny(save)

    description = bundle.get("description")
    if description == default_description(had):
        description = None
    bundle.update(
        title=request.title or bundle.get("title") or "",
        description=request.description
        or description
        or default_description(request.members),
        members=list(request.members),
        mode=request.mode or bundle.get("mode") or "search",
        approval=approval,
    )
    bundle.setdefault("naming", "prefixed")
    return bundle


@dataclass(frozen=True)
class SaveEffect:
    """What a save took away: names of tools with their connector, some with a star."""

    # The bundle refuses them now, to everybody or to somebody, and did not before.
    closed: list[str]
    # The bundle's approval list names them now, and did not before.
    waiting: list[str]


def effect_of_save(
    stored: Any, bundle: Mapping[str, Any], virtual_servers: Mapping[str, Any]
) -> SaveEffect:
    """What the bundle refuses and holds now, and did not before: of a connector it had
    the stored bundle says what was before, of one that comes in its own server."""
    before = _one_spelling(_mapping(stored))
    had = _items(before.get("members"))
    closed: list[str] = []
    waiting: list[str] = []
    for member in _items(bundle.get("members")) if had else []:
        stays = member in had
        if stays:
            was, name = before, member
        else:
            name = _server(member)
            was = _one_spelling(_mapping(virtual_servers.get(name)))
        shown = _items(_mapping(was.get("tools")).get("include"))
        shown = [rest for one in shown for rest in _rests(name, one, was, refs=True)]
        shown = [*shown, *map(_plain, shown)]
        refused = _refusals(name, was)
        # What a connector denies to somebody it denies to everybody in a bundle.
        known = refused if stays else [(rest, None) for rest, _ in refused]
        for rest, who in _refusals(member, bundle):
            if any(_fits(p, rest) and whom in (None, who) for p, whom in known) or (
                _mapping(was.get("tools")).get("include")
                and not any(_overlap(rest, one) for one in shown)
            ):
                continue
            closed.append(f"{member}/{rest}")
        listed = _listed(name, was)
        waiting += [
            f"{member}/{rest}"
            for rest in _listed(member, bundle)
            if not any(_fits(one, rest) for one in listed)
            and not any(
                whom is None and _fits(one, rest)
                for one, whom in _refusals(member, bundle)
            )
        ]
    return SaveEffect(closed=_with([], closed), waiting=_with([], waiting))


def _refusals(member: str, virtual_server: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """The tools of ``member`` a virtual server refuses, and to whom: None is
    everybody."""
    hidden = _items(_mapping(virtual_server.get("tools")).get("exclude"))
    for name, override in _mapping(virtual_server.get("overrides")).items():
        if _mapping(override).get("hidden") is True:
            hidden = [*hidden, name]
    found: list[tuple[str, Any]] = [
        (rest, None)
        for name in hidden
        for rest in _rests(member, name, virtual_server, refs=True)
    ]
    for rule in _items(_mapping(virtual_server.get("access")).get("rules")):
        rule = _mapping(rule)
        whom = {k: v for k, v in _mapping(rule.get("match")).items() if v} or None
        for name in _items(rule.get("deny")):
            found += [(rest, whom) for rest in _rests(member, name, virtual_server)]
        allow = _items(rule.get("allow"))
        # The names a tool gets from an override open nothing.
        plain = {"overrides": {}, "naming": ""}
        if allow and not any(_rests(member, name, plain) for name in allow):
            found.append(("*", whom))
    return found


def _listed(member: str, virtual_server: Mapping[str, Any]) -> list[str]:
    names = _by_name(_rule_of(virtual_server))
    return [rest for name in names for rest in _rests(member, name, virtual_server)]


def _rests(
    member: str, name: Any, virtual_server: Mapping[str, Any], *, refs: bool = False
) -> list[str]:
    """The tools of ``member`` that a name in a list of the virtual server fits. With
    ``refs`` the list goes by ``server/tool`` alone."""
    if not isinstance(name, str):
        return []
    server = _server(member)
    found = _after(f"{member}/", name) + _after(f"{server}/", name)
    if not refs:
        shown = _after(_exposed(member), name) if _can_be_seen(name) else []
        found += shown or _after(f"{server}_", name)
        if virtual_server.get("naming") == "flat" and _can_be_seen(name):
            found.append(name)
        for tool, override in _mapping(virtual_server.get("overrides")).items():
            if _fits(name, _mapping(override).get("name")):
                found += _after(f"{member}/", tool) + _after(f"{server}/", tool)
    return ["*"] if "*" in found else _with([], found)


def _overlap(one: str, other: str) -> bool:
    """Whether some name fits both."""
    seen, places = set(), [(0, 0)]
    while places:
        at = places.pop()
        if at in seen:
            continue
        seen.add(at)
        left, right = one[at[0] :], other[at[1] :]
        if not left.strip("*") and not right.strip("*"):
            return True
        if left[:1] == "*" or right[:1] == "*":
            places += [(at[0] + 1, at[1])] if left else []
            places += [(at[0], at[1] + 1)] if right else []
        elif left and right and left[0] == right[0]:
            places.append((at[0] + 1, at[1] + 1))
    return False


def default_description(members: Iterable[str]) -> str:
    return f"Virtual MCP bundle composing {', '.join(map(str, members))}"


# --- Approval ----------------------------------------------------------------


def _approval(save: _Save, request: BundleRequest, *, is_new: bool) -> dict[str, Any]:
    stored = _rule_of(save.bundle)
    if request.asked is False and asks_for_writes(stored) and not request.take_away:
        raise RuleWouldGo
    asked = is_new if request.asked is None else request.asked

    rules = [stored] if stored and not (request.take_away and not asked) else []
    if asked and not any(map(asks_for_writes, rules)):
        rules.append({"require": "write"})
    kind = _strongest(rule["require"] for rule in rules)
    tools = [name for rule in rules for name in _by_name(rule)]
    left = [] if stored.get("require") == "listed" else _items(stored.get("tools"))

    writes: dict[str, str] = {}
    for member in save.members:
        own = save.own[_server(member)]
        theirs = _rule_of(own)
        tools += _held(member, _by_name(theirs), own)
        if theirs and member in save.coming:
            rules.append(theirs)
            if theirs["require"] != "listed":
                writes[member] = theirs["require"]
    if writes:
        whole = kind == "none" and len(writes) == len(save.members)
        if whole or kind not in ("none", "listed"):
            kind = _strongest([kind, *writes.values()])
        else:
            # One rule is for the whole bundle, and the other connectors go on
            # as they do: so all tools of these, by name.
            tools += [f"{member}/*" for member in writes]
    if kind == "none" and tools:
        kind = "listed"
    if kind == "none":
        return {"require": "none"}

    rule = {"validity": "once", **rules[0]} if len(rules) == 1 else _how_long(rules)
    rule["require"] = kind
    rule.pop("tools", None)
    rule.pop("also_tools", None)
    if tools:
        rule["tools" if kind == "listed" else "also_tools"] = _with([], tools)
    if left and stored in rules:
        # It had no effect and has none now.
        rule["tools"] = left
    return rule


def _by_name(rule: Mapping[str, Any]) -> list[Any]:
    """The tools a rule holds by their name. A list that another rule left there
    holds nothing."""
    kind = rule.get("require")
    return _items(rule.get("tools" if kind == "listed" else "also_tools"))


def _rule_of(virtual_server: Mapping[str, Any]) -> dict[str, Any]:
    """Its approval rule, empty when none is on."""
    rule = _mapping(virtual_server.get("approval"))
    return {} if rule.get("require") in (None, "", "none") else rule


def _strongest(kinds: Iterable[str]) -> str:
    # One the contract does not know wins, and the check of the save names it.
    return max(
        kinds,
        key=lambda kind: _RULES.index(kind) if kind in _RULES else len(_RULES),
        default="none",
    )


def _how_long(rules: list[dict[str, Any]]) -> dict[str, Any]:
    """For how long a yes holds, out of several rules: the strictest."""
    if not rules or any(rule.get("validity") != "ttl" for rule in rules):
        held: dict[str, Any] = {"validity": "once"}
    else:
        held = {"validity": "ttl"}
    if any(rule.get("ttl_seconds") for rule in rules):
        held["ttl_seconds"] = min(
            rule.get("ttl_seconds") or _RULE_TTL_SECONDS for rule in rules
        )
    return held


# --- Tools and limits --------------------------------------------------------


def _hide_and_deny(save: _Save) -> None:
    """What the own servers hide and deny now, for every connector. Denied to
    somebody there is denied to everybody here: nobody whom a connector refuses
    gets the tool through the bundle."""
    exclude: list[str] = []
    deny: list[str] = []
    for member in save.members:
        own = save.own[_server(member)]
        exclude += _hidden(member, own)
        for rule in _items(_mapping(own.get("access")).get("rules")):
            deny += _held(member, _mapping(rule).get("deny"), own)
    if exclude:
        tools = _mapping(save.bundle.get("tools"))
        tools["exclude"] = _with(tools.get("exclude"), exclude)
        save.bundle["tools"] = tools
    if not deny:
        return
    access = _mapping(save.bundle.get("access"))
    rules = [copy.deepcopy(rule) for rule in _items(access.get("rules"))]
    for rule in map(_mapping_itself, rules):
        if not rule.get("match") and rule.get("deny") and not rule.get("allow"):
            # One list for all of it, however often it grows.
            rule["deny"] = _with(rule["deny"], deny)
            break
    else:
        rules.append({"match": {}, "deny": _with([], deny)})
    save.bundle["access"] = {**access, "rules": rules}


def _bring_shown_tools(save: _Save) -> None:
    lists = {
        member: _shown(
            member, _mapping(save.own[_server(member)].get("tools")).get("include")
        )
        for member in save.coming
    }
    tools = _mapping(save.bundle.get("tools"))
    stored = _items(tools.get("include"))
    if not stored and not any(lists.values()):
        return
    # Without a list every tool is shown, so the first one names the rest.
    stay = [member for member in save.members if member in save.had]
    include = stored or [f"{member}/*" for member in stay]
    if any(lists.values()):
        # A star that stands for connectors means those that were there, or it
        # opens what the new one's list leaves out.
        include = _with([], _for_those(save.had, include))
    for member, shown in lists.items():
        # The bundle says already which tools of this connector it shows.
        if not any(_names_server(_server(member), name) for name in stored):
            include = _with(include, shown or [f"{member}/*"])
    # An empty list would show every tool. This name is no tool's.
    save.bundle["tools"] = {**tools, "include": include or ["/"]}


def _bring_allowed_tools(save: _Save) -> None:
    access = _mapping(save.bundle.get("access"))
    rules = list(_items(access.get("rules")))
    before = copy.deepcopy(rules)
    for member in save.members:
        for own_rule in _items(
            _mapping(save.own[_server(member)].get("access")).get("rules")
        ):
            allow = _shown(member, _mapping(own_rule).get("allow"), allowed=True)
            if not allow:
                continue
            match = _mapping(_mapping(own_rule).get("match"))
            if member not in save.coming:
                # What an earlier save made of this rule opens the connectors the
                # bundle has beside this one. One that comes in now is open like
                # them. Without any other nothing tells it from a rule somebody
                # wrote, and it stays as it is.
                beside = [f"{other}/*" for other in save.had if other != member]
                for rule in map(_mapping_itself, rules) if beside else ():
                    if rule.get("match") == match and _came_from(rule, allow + beside):
                        more = (f"{new}/*" for new in save.coming)
                        rule["allow"] = _with(rule["allow"], more)
                continue
            # What somebody may use of this one; of the others, everything.
            allow += [f"{other}/*" for other in save.members if other != member]
            rule = {"match": match, "allow": allow}
            if rule not in rules:
                rules.append(rule)
    if rules != before:
        save.bundle["access"] = {**access, "rules": rules}


def _came_from(rule: Mapping[str, Any], made: list[str]) -> bool:
    """Whether a rule of the bundle is ``made``, the one a save makes of a
    connector's own. It can still open connectors that have left since."""
    names = _items(rule.get("allow"))
    left = [name for name in names if name not in made]
    return (
        not rule.get("deny")
        and all(name in names for name in made)
        and all(isinstance(name, str) and name.endswith("/*") for name in left)
    )


def _bring_limits(save: _Save) -> None:
    budgets = _mapping(save.bundle.get("budgets"))
    per_tool = _mapping(budgets.get("per_tool"))
    before = copy.deepcopy(per_tool)
    for member in save.coming:
        mine = save.own[_server(member)]
        own = _mapping(mine.get("budgets"))
        # A limit of the whole server holds for all tools of this connector
        # together in a run, and for each of them in a minute.
        limits = [
            (
                [f"{member}/*"],
                {
                    "max_calls_per_run": own.get("max_tool_calls_per_run"),
                    "rpm": own.get("rpm_per_key"),
                },
            ),
            *(
                (_held(member, [name], mine), _mapping(limit))
                for name, limit in _mapping(own.get("per_tool")).items()
            ),
        ]
        for names, limit in limits:
            limit = {k: v for k, v in limit.items() if isinstance(v, (int, float))}
            for name in names if limit else []:
                per_tool[name] = _lower(per_tool.get(name), limit)
    if per_tool != before:
        save.bundle["budgets"] = {**budgets, "per_tool": per_tool}


def _lower(one: Any, other: Mapping[str, Any]) -> dict[str, Any]:
    """Of two sets of limits, the lower one for each kind."""
    limits = _mapping(one)
    for kind, limit in other.items():
        have = limits.get(kind)
        limits[kind] = min(have, limit) if isinstance(have, (int, float)) else limit
    return limits


# --- Names of tools ----------------------------------------------------------


def _server(member: str) -> str:
    """``github`` of ``github@work``, a connector with the label of an account."""
    return member.split("@", 1)[0]


def _names_server(server: str, name: str) -> bool:
    return name.startswith((f"{server}/", f"{server}__", f"{server}@"))


def _exposed(member: str) -> str:
    """What the name a client sees of a tool of ``member`` begins with."""
    return f"{_plain(member.replace('@', '_', 1))}__"


def _plain(name: str) -> str:
    """A name as the gateway shows it, without the signs clients do not take."""
    return _NOT_IN_A_NAME.sub("_", name)


def _can_be_seen(name: str) -> bool:
    """Whether a client can see such a name. A list that writes one with another sign
    and without ``server/`` fits no tool by it."""
    return not _NOT_IN_A_NAME.search(name)


def _written(member: str, name: str, *, exposed: bool) -> list[str]:
    """A name of a list on a connector's own server, as a bundle has to write it:
    ``server/tool``, which fits the connector with an account too. With ``exposed``
    the list also goes by the names ``server_tool`` and ``server__tool``. The last
    one is written beside it where it can stand for a tool with other signs in its
    name. Empty: the name fits no tool of this server."""
    server = _server(member)
    if name.startswith((f"{server}/", f"{server}@")):
        return [name]
    shown = _after(f"{server}__", name) if exposed and _can_be_seen(name) else []
    rests = _after(f"{server}/", name) + shown
    if exposed and not shown:
        rests += _after(f"{server}_", name)
    if "*" in rests:
        return [f"{server}/*"]
    names = [f"{server}/{rest}" for rest in rests]
    names += [f"{_exposed(member)}{rest}" for rest in shown if "_" in rest]
    return _with([], names)


def _held(member: str, value: Any, own: Mapping[str, Any]) -> list[str]:
    """The names of a list on the server ``own`` that refuses or holds tools. A name
    without its server is about this server's tools only, and the bundle's list holds
    no fewer of them than the own one."""
    server = _server(member)
    names: list[str] = []
    for name in _items(value):
        if not isinstance(name, str) or not name:
            continue
        for tool, override in _mapping(own.get("overrides")).items():
            # The list may use the name a tool has there. Here it has its own.
            if _fits(name, _mapping(override).get("name")):
                names.append(tool)
        written = _written(member, name, exposed=True)
        if not written and _can_be_seen(name):
            written = [f"{server}/{name}"]
            written += [f"{_exposed(member)}{name}"] if "_" in name else []
        names += written
    return names


def _hidden(member: str, own: Mapping[str, Any]) -> list[str]:
    """What the server ``own`` hides. Hiding goes by ``server/tool`` alone: a name in
    another form hides nothing there, and nothing here."""
    names = _items(_mapping(own.get("tools")).get("exclude"))
    for name, override in _mapping(own.get("overrides")).items():
        if _mapping(override).get("hidden") is True:
            names = [*names, name]
    return [
        written
        for name in names
        if isinstance(name, str)
        for written in _written(member, name, exposed=False)
    ]


def _shown(member: str, value: Any, *, allowed: bool = False) -> list[str]:
    """The names of an own list that shows or allows tools: they open tools of this
    server only. A list that opens nothing there opens nothing here."""
    given = [name for name in _items(value) if isinstance(name, str) and name]
    names = [
        written for name in given for written in _written(member, name, exposed=allowed)
    ]
    # No tool has an empty name.
    return names or ([f"{_server(member)}/"] if given else [])


def _fits(pattern: str, name: Any) -> bool:
    parts = map(re.escape, pattern.split("*"))
    return isinstance(name, str) and bool(re.fullmatch(".*".join(parts), name))


def _for_those(members: list[str], names: list[str]) -> Iterable[str]:
    for name in names:
        if "*" in name.split("/", 1)[0]:
            for member in members:
                yield from (f"{member}/{rest}" for rest in _after(f"{member}/", name))
        else:
            yield name


def _after(prefix: str, name: str) -> list[str]:
    """What a name with stars means for the names that begin with ``prefix``, without
    it: ``*/get_*`` is ``get_*`` after ``github/``. Nothing when it fits none."""
    rests = {name}
    for sign in prefix:
        following = set()
        for rest in rests:
            # A star takes any number of signs.
            after_star = rest.lstrip("*")
            if after_star != rest:
                following.add(f"*{after_star}")
            if after_star[:1] == sign:
                following.add(after_star[1:])
        rests = following
    return sorted(rest for rest in rests if rest)


# --- Reading what is stored --------------------------------------------------


def _mapping(value: Any) -> dict[str, Any]:
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}


def _mapping_itself(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _with(value: Any, more: Iterable[str]) -> list[str]:
    """The list as it is, and what it does not have yet."""
    kept = _items(value)
    return [*kept, *(name for name in dict.fromkeys(more) if name not in kept)]


def _one_spelling(value: Any, *, keyed: bool = False) -> Any:
    """The same settings with one spelling of each name."""
    if isinstance(value, list):
        return [_one_spelling(item) for item in value]
    if not isinstance(value, dict):
        return value
    settings = {}
    for key, item in value.items():
        before = () if keyed else _SPELLED.get(key, ())
        if any(name in value for name in before):
            continue
        name = before[0] if before else key
        settings[name] = _one_spelling(item, keyed=name in _KEYED and not keyed)
    return settings
