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
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple, get_args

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
# The most signs of a name that a client sees (MaxNameLen in vserver/names.go).
_LONGEST_NAME = 64
# As many of them stay of a longer one. A checksum of eight signs follows.
_KEPT_OF_A_NAME = _LONGEST_NAME - 9
_SHORTENED = re.compile(f"[A-Za-z0-9_.-]{{{_KEPT_OF_A_NAME}}}_[0-9a-f]{{8}}")
# How many names with a star, or lists, of one kind are compared with each other name
# to say what a save closed. Of more, the answer can name a tool that was closed
# before, and leaves none out.
_MOST_COMPARED = 100
# How often a name with a star is compared with the other names of tools. After that
# it counts for all of them.
_MOST_RENAMED = 200_000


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
    # The own virtual server of each connector, and the names it gives its tools.
    own: dict[str, dict[str, Any]]
    renamed: dict[str, _Renamed]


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
    own = {
        server: _one_spelling(_mapping(virtual_servers.get(server)))
        for server in map(_server, request.members)
    }
    save = _Save(
        bundle=bundle,
        members=request.members,
        had=had,
        coming=coming,
        own=own,
        renamed={server: _Renamed(theirs) for server, theirs in own.items()},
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
    """What a save took away: names of tools with their connector. A name with a star
    stands for tools that it fits, some or all of them."""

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
        server = _server(member)
        own = _one_spelling(_mapping(virtual_servers.get(server)))
        stays = member in had
        name, source = (member, before) if stays else (server, own)
        now = _walls(member, bundle, whole=True)
        looks = [(_walls(name, source), now)]
        if source.get("naming") == "flat":
            # A name without a connector is not about a tool that has another one.
            # So these tools are looked at once more, each by itself.
            exact = _walls(name, {**source, "naming": "prefixed"})
            looks.append((exact, _of_these(now, member, _Renamed(source).all)))
        theirs = _Renamed(own)
        for was, then in looks:
            if not stays:
                # What a connector denies to somebody it denies to everybody in a
                # bundle.
                was.refused = {None: _all(was.refused)}
            closed += [
                f"{member}/{tool.name}"
                for tool in _own_names(_closed(was, then), theirs, _all(now.refused))
            ]
            listed = _Tools(was.listed, was, now)
            refused = _Tools(now.refused.get(None, ()), now, now)
            waiting += [
                f"{member}/{tool.name}"
                for tool in _own_names(then.listed, theirs, now.listed)
                if not listed.fit(tool) and not refused.fit(tool)
            ]
    return SaveEffect(closed=_with([], closed), waiting=_with([], waiting))


class _Tool(NamedTuple):
    """A tool of one connector as a list writes it, or several with a star."""

    name: str
    # Whether it is the name a client sees. The tool's own can have other signs.
    seen: bool = False


@dataclass
class _Walls:
    """What a virtual server refuses and holds of the tools of one connector. The keys
    say to whom: None is everybody."""

    # The tools it refuses.
    refused: dict[str | None, list[_Tool]]
    # Its lists that leave out every other tool.
    only: dict[str | None, list[list[_Tool]]]
    # The tools it holds for approval by name.
    listed: list[_Tool]
    # What the name a client sees begins with.
    begin: str


def _walls(
    member: str, virtual_server: Mapping[str, Any], *, whole: bool = False
) -> _Walls:
    """With ``whole`` a list that is too long to compare counts for more tools and not
    for fewer."""
    renamed = _Renamed(virtual_server)
    flat = virtual_server.get("naming") == "flat"
    members = _items(virtual_server.get("members"))
    begins = tuple(_exposed(one) for one in members if isinstance(one, str))

    def refs(names: Iterable[Any]) -> list[_Tool]:
        return [tool for name in names for tool in _tools(member, name)]

    def seen(names: Iterable[Any]) -> list[_Tool]:
        found = {
            tool: None
            for name in names
            for tool in _tools(
                member,
                name,
                renamed=renamed,
                # A name that begins with a connector is about that one's tools.
                flat=flat and not str(name).startswith(begins),
            )
        }
        if whole and renamed.left_out():
            found |= {
                tool: None for name in renamed.all for tool in _tools(member, name)
            }
        # A save writes some names in both forms (_written), and one of them is
        # enough here: the one a client sees, and of a long name its own.
        long: list[_Tool] = []
        for tool in [tool for tool in found if not tool.seen]:
            for shown in _as_shown(member, tool.name):
                for rest in _after(_exposed(member), shown):
                    beside = _Tool(rest, seen=True)
                    if rest != _plain(tool.name):
                        long.append(beside)
                    elif rest == tool.name and "*" not in rest and beside in found:
                        found.pop(tool, None)
        for beside in long:
            found.pop(beside, None)
        return list(found)

    tools = _mapping(virtual_server.get("tools"))
    hidden = [
        name
        for name, override in _mapping(virtual_server.get("overrides")).items()
        if _mapping(override).get("hidden") is True
    ]
    refused: dict[str | None, list[_Tool]] = defaultdict(list)
    refused[None] += refs([*_items(tools.get("exclude")), *hidden])
    only: dict[str | None, list[list[_Tool]]] = defaultdict(list)
    if shown := _items(tools.get("include")):
        only[None].append(refs(shown))
    for rule in map(
        _mapping, _items(_mapping(virtual_server.get("access")).get("rules"))
    ):
        match = {k: v for k, v in _mapping(rule.get("match")).items() if v}
        whom = json.dumps(match, sort_keys=True) if match else None
        refused[whom] += seen(_items(rule.get("deny")))
        allowed = _items(rule.get("allow"))
        if allowed:
            # The names a tool gets from an override open nothing.
            only[whom].append(
                [
                    tool
                    for name in allowed
                    for tool in _tools(member, name, renamed=_Renamed({}))
                ]
            )
    budgets = _mapping(virtual_server.get("budgets"))
    # A limit of zero refuses every call.
    if 0 in (budgets.get("rpm_per_key"), budgets.get("max_tool_calls_per_run")):
        refused[None].append(_Tool("*"))
    zero = [
        name
        for name, limit in _mapping(budgets.get("per_tool")).items()
        if 0 in map(_mapping(limit).get, ("rpm", "max_calls_per_run"))
    ]
    refused[None] += seen(zero)
    listed = seen(_by_name(_rule_of(virtual_server)))
    return _Walls(dict(refused), dict(only), listed, _exposed(member))


def _all(refused: Mapping[str | None, list[_Tool]]) -> list[_Tool]:
    return [tool for part in refused.values() for tool in part]


def _of_these(walls: _Walls, member: str, tools: list[str]) -> _Walls:
    """The same for these tools alone, with their own names."""
    alone = [_Tool(rest.name) for tool in tools for rest in _tools(member, tool)]
    few = len(alone) * (len(walls.refused) + 1) <= _MOST_RENAMED

    def those(held: list[_Tool]) -> list[_Tool]:
        names = _Tools(held, walls, walls)
        return [tool for tool in alone if not few or names.fit(tool)]

    refused = {whom: those(held) for whom, held in walls.refused.items() if held}
    return _Walls(refused, {}, those(walls.listed), walls.begin)


def _own_names(
    tools: Iterable[_Tool], theirs: _Renamed, named: Iterable[_Tool]
) -> list[_Tool]:
    """Without a name that only the own server of the connector has for a tool, when
    the tool is ``named`` by the one it has here."""
    here = {tool.name for tool in named}
    return [
        tool
        for tool in tools
        if not any(
            one.split("/", 1)[-1] in here for one in theirs.tools.get(tool.name, ())
        )
    ]


def _closed(was: _Walls, now: _Walls) -> Iterable[_Tool]:
    """The tools that are refused to somebody now and were not before."""
    # What holds for everybody is prepared once, not for each person.
    to_all = was.only.get(None, [])
    known_to_all = set(map(tuple, to_all))
    to_all = to_all[:_MOST_COMPARED]
    shown_to_all = [_Tools(tools, was, now) for tools in to_all]
    refused_to_all = _Tools(was.refused.get(None, ()), was, now)
    for whom in dict.fromkeys([*now.refused, *now.only]):
        to_them = was.only.get(whom, []) if whom is not None else []
        known_to_them = set(map(tuple, to_them))
        to_them = to_them[:_MOST_COMPARED]
        lists = (to_them + to_all)[:_MOST_COMPARED]
        shown = [_Tools(tools, was, now) for tools in to_them]
        shown = (shown + shown_to_all)[:_MOST_COMPARED]
        refused = [refused_to_all]
        if whom is not None:
            refused.append(_Tools(was.refused.get(whom, ()), was, now))
        closed = list(now.refused.get(whom, ()))
        for allowed in dict.fromkeys(map(tuple, now.only.get(whom, ()))):
            if allowed not in known_to_all and allowed not in known_to_them:
                left = _Tools(allowed, now, was)
                # What each list of before opened and this one leaves out.
                out = [
                    [tool for tool in tools if not left.fit(tool)]
                    for tools in lists or [[_Tool("*")]]
                ]
                least = min(out, key=len)
                closed += least
        for tool in closed:
            if not any(one.fit(tool) for one in refused) and all(
                one.overlap(tool) for one in shown
            ):
                yield tool


class _Names:
    """Names, to ask which one fits. One without a star is looked up, so that a list
    of thousands costs no more than a short one."""

    def __init__(self, names: Iterable[str]) -> None:
        self.names = dict.fromkeys(names)
        stars = [name for name in self.names if "*" in name]
        self.stars = stars[:_MOST_COMPARED]
        self.left_out = len(stars) > _MOST_COMPARED
        self.overlaps: dict[str, bool] = {}

    def fit(self, name: str) -> bool:
        """Whether one of them fits all that ``name`` stands for."""
        return name in self.names or any(_fits(star, name) for star in self.stars)

    def overlap(self, name: str) -> bool:
        """Whether something can have a name that one of them fits, and ``name`` too."""
        if "*" not in name:
            return self.fit(name) or self.left_out
        if name not in self.overlaps:
            if len(self.overlaps) >= _MOST_COMPARED:
                return True
            self.overlaps[name] = any(_overlap(one, name) for one in self.names)
        return self.overlaps[name]


class _Tools:
    """The tools of a list. Two tools of a connector that a client would see by one
    name cannot be called both, so the name it sees stands for one of them."""

    def __init__(self, tools: Iterable[_Tool], theirs: _Walls, asked: _Walls) -> None:
        """``theirs`` has the list, ``asked`` the tools that are compared with it."""
        tools = list(tools)
        own = [tool.name for tool in tools if not tool.seen]
        self.begin, self.asked = theirs.begin, asked.begin
        self.own = _Names(own)
        self.own_as_seen = _Names(
            seen for name in own for seen in _seen_rests(asked.begin, name)
        )
        self.seen = _Names(tool.name for tool in tools if tool.seen)
        self.short = _Names(
            begins for tool in tools if (begins := _beginning(self.begin, tool))
        )

    def _ask(self, tool: _Tool) -> Iterable[tuple[_Names, str]]:
        if tool.seen:
            yield self.seen, tool.name
            yield self.own_as_seen, tool.name
        else:
            yield self.own, tool.name
            for name in _seen_rests(self.begin, tool.name):
                yield self.seen, name

    def fit(self, tool: _Tool) -> bool:
        return any(names.fit(name) for names, name in self._ask(tool))

    def overlap(self, tool: _Tool) -> bool:
        if any(names.overlap(name) for names, name in self._ask(tool)):
            return True
        begins = _beginning(self.asked, tool)
        if begins is None:
            return "*" in tool.name and self.short.overlap(_plain(tool.name))
        return any(
            names.overlap(begins) for names in (self.own_as_seen, self.seen, self.short)
        )


def _beginning(begin: str, tool: _Tool) -> str | None:
    """Of a long name in its short form nothing but the beginning says something."""
    for before in (begin, "") if tool.seen else ():
        name = f"{before}{tool.name}"
        if _SHORTENED.fullmatch(name):
            return f"{name[len(before) : _KEPT_OF_A_NAME]}*"
    return None


class _Renamed:
    """The tools that a virtual server gives another name, by what a client sees."""

    def __init__(self, virtual_server: Mapping[str, Any]) -> None:
        self.tools: dict[str, list[str]] = {}
        self.all: list[str] = []
        self.compared = 0
        self.missed = False
        for tool, override in _mapping(virtual_server.get("overrides")).items():
            name = _mapping(override).get("name")
            if isinstance(name, str) and name:
                self.tools.setdefault(_seen(name), []).append(tool)
                self.all.append(tool)

    def fit(self, name: str) -> list[str]:
        if "*" not in name:
            return self.tools.get(name, [])
        self.compared += len(self.tools)
        if self.compared > _MOST_RENAMED:
            self.missed = True
            return []
        return [
            tool
            for seen, tools in self.tools.items()
            if _fits(name, seen)
            for tool in tools
        ]

    def left_out(self) -> bool:
        """Whether a name was not compared since the last time this was asked. It then
        counts for all these tools."""
        missed, self.missed = self.missed, False
        return missed


def _tools(
    member: str, name: Any, *, renamed: _Renamed | None = None, flat: bool = False
) -> list[_Tool]:
    """The tools of ``member`` that a name in a list of a virtual server fits. Without
    ``renamed`` the list goes by ``server/tool`` alone, with it by the names a client
    sees too."""
    if not isinstance(name, str):
        return []
    server = _server(member)
    own = _after(f"{member}/", name) + _after(f"{server}/", name)
    seen: list[str] = []
    if renamed is not None:
        if _can_be_seen(name):
            seen = _after_seen(_exposed(member), name)
        if not seen:
            own += _after(f"{server}_", name)
        if flat and _can_be_seen(name):
            seen.append(name)
        for tool in renamed.fit(name):
            own += _after(f"{member}/", tool) + _after(f"{server}/", tool)
    if "*" in own or "*" in seen:
        return [_Tool("*")]
    found = [_Tool(tool) for tool in own] + [_Tool(tool, seen=True) for tool in seen]
    return list(dict.fromkeys(found))


def _overlap(one: str, other: str) -> bool:
    """Whether some name fits both."""
    if "*" not in one:
        return _fits(other, one)
    if "*" not in other:
        return _fits(one, other)
    # What stands between two stars has room in a star of the other one.
    begin, longer = sorted((name.split("*", 1)[0] for name in (one, other)), key=len)
    if not longer.startswith(begin):
        return False
    end, longer = sorted((name.rsplit("*", 1)[1] for name in (one, other)), key=len)
    return longer.endswith(end)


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
        tools += _held(member, _by_name(theirs), own, save.renamed[_server(member)])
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
        denied = [
            name
            for rule in _items(_mapping(own.get("access")).get("rules"))
            for name in _items(_mapping(rule).get("deny"))
        ]
        deny += _held(member, denied, own, save.renamed[_server(member)])
    if exclude:
        tools = _mapping(save.bundle.get("tools"))
        tools["exclude"] = _with(tools.get("exclude"), exclude)
        save.bundle["tools"] = tools
    if not deny:
        return
    access = _mapping(save.bundle.get("access"))
    rules = [copy.deepcopy(rule) for rule in _items(access.get("rules"))]
    for rule in map(_mapping, rules):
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
    if not save.coming:
        return
    access = _mapping(save.bundle.get("access"))
    rules = list(_items(access.get("rules")))
    before = copy.deepcopy(rules)
    stored = {_as_text(rule) for rule in rules}
    made: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rule in map(_mapping, rules):
        if not rule.get("deny"):
            made[_kind(rule)].append(rule)
    for member in save.members:
        beside = [f"{other}/*" for other in save.had if other != member]
        others = [f"{other}/*" for other in save.members if other != member]
        own_rules = {
            _as_text(own_rule): own_rule
            for own_rule in map(
                _mapping,
                _items(_mapping(save.own[_server(member)].get("access")).get("rules")),
            )
        }
        for own_rule in own_rules.values():
            allow = _shown(member, own_rule.get("allow"), allowed=True)
            if not allow:
                continue
            match = _mapping(own_rule.get("match"))
            if member in save.coming:
                # What somebody may use of this one; of the others, everything.
                rule = {"match": match, "allow": allow + others}
                if _as_text(rule) not in stored:
                    stored.add(_as_text(rule))
                    rules.append(rule)
            elif beside:
                # What an earlier save made of this rule opens the connectors the
                # bundle has beside this one. One that comes in now is open like
                # them. Without any other nothing tells it from a rule somebody
                # wrote, and it stays as it is. So does one that is not compared.
                names = set(allow + beside)
                alike = made.get(_kind({"match": match, "allow": allow}), [])
                for rule in alike[:_MOST_COMPARED]:
                    if names.issubset(filter(_is_text, _items(rule.get("allow")))):
                        more = (f"{new}/*" for new in save.coming)
                        rule["allow"] = _with(rule["allow"], more)
    if rules != before:
        save.bundle["access"] = {**access, "rules": rules}


def _kind(rule: Mapping[str, Any]) -> str:
    """For whom a rule is, and what it allows but for whole connectors. A rule that a
    save made of a connector's own has that in common with it, and can still open
    connectors that have left since."""
    names = {str(name) for name in _items(rule.get("allow"))}
    single = sorted(name for name in names if not name.endswith("/*"))
    return _as_text([_mapping(rule.get("match")), single])


def _is_text(value: Any) -> bool:
    return isinstance(value, str)


def _as_text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _bring_limits(save: _Save) -> None:
    budgets = _mapping(save.bundle.get("budgets"))
    per_tool = _mapping(budgets.get("per_tool"))
    before = copy.deepcopy(per_tool)
    for member in save.coming:
        own = save.own[_server(member)]
        renamed = save.renamed[_server(member)]
        budget = _mapping(own.get("budgets"))
        # A limit of the whole server holds for all tools of this connector
        # together in a run, and for each of them in a minute.
        whole = {
            "max_calls_per_run": budget.get("max_tool_calls_per_run"),
            "rpm": budget.get("rpm_per_key"),
        }
        limits = [([f"{member}/*"], _numbers(whole))]
        for_all: dict[str, Any] = {}
        for name, limit in _mapping(budget.get("per_tool")).items():
            limits.append((_written_for(member, name, own, renamed), _numbers(limit)))
            if renamed.left_out():
                for_all = _lower(for_all, _numbers(limit))
        for names, limit in [*limits, (renamed.all, for_all)]:
            for name in names if limit else []:
                per_tool[name] = _lower(per_tool.get(name), limit)
    if per_tool != before:
        save.bundle["budgets"] = {**budgets, "per_tool": per_tool}


def _numbers(limit: Any) -> dict[str, Any]:
    return {k: v for k, v in _mapping(limit).items() if isinstance(v, (int, float))}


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


def _seen(name: str) -> str:
    """What a client sees of a name that an override gives (Normalize in
    vserver/names.go)."""
    seen = _plain(name).replace("*", "_")
    if len(seen) <= _LONGEST_NAME:
        return seen
    checksum = hashlib.sha256(seen.encode()).hexdigest()[:8]
    return f"{seen[:_KEPT_OF_A_NAME]}_{checksum}"


def _seen_rests(begin: str, tool: str) -> list[str]:
    """What a client sees of a tool, without the ``begin`` where every tool has one. Of
    a long name that is not the same with it and without."""
    if "*" in tool or len(begin) + len(tool) <= _LONGEST_NAME:
        return [_plain(tool)]
    return [_seen(f"{begin}{tool}")[len(begin) :], _seen(tool)]


def _as_shown(member: str, rest: str) -> list[str]:
    """What a client sees of a tool of ``member``, or of several with a star. Of a long
    name it sees the beginning only."""
    begin, star, end = f"{_exposed(member)}{rest}".partition("*")
    if not star:
        return [_seen(begin)]
    shown = [f"{begin}*{end}"]
    if len(begin) > _KEPT_OF_A_NAME:
        shown.append(f"{begin[:_KEPT_OF_A_NAME]}_*")
    return shown


def _can_be_seen(name: str) -> bool:
    """Whether a client can see such a name. A list that writes one with another sign,
    or a longer one, and without ``server/`` fits no tool by it."""
    if "*" not in name and len(name) > _LONGEST_NAME:
        return False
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
    shown = _after_seen(f"{server}__", name) if exposed and _can_be_seen(name) else []
    rests = _after(f"{server}/", name) + shown
    if exposed and not shown:
        rests += _after(f"{server}_", name)
    if "*" in rests:
        return [f"{server}/*"]
    names = [f"{server}/{rest}" for rest in rests]
    for rest in shown:
        names += _as_shown(member, rest) if "_" in rest else []
    return _with([], names)


def _held(
    member: str, value: Any, own: Mapping[str, Any], renamed: _Renamed
) -> list[str]:
    """The names of a list on a connector's own server that refuses or holds tools. A
    name without its server is about this server's tools only, and the bundle's list
    holds no fewer of them than the own one."""
    names: list[str] = []
    for name in _items(value):
        names += _written_for(member, name, own, renamed)
    return names + renamed.all if renamed.left_out() else names


def _written_for(
    member: str, name: Any, own: Mapping[str, Any], renamed: _Renamed
) -> list[str]:
    if not isinstance(name, str) or not name:
        return []
    # The list may use the name a tool has there. Here it has its own.
    names = list(renamed.fit(name))
    known = bool(names) or ("*" in name and renamed.missed)
    if not known and _SHORTENED.fullmatch(name) and not _is_shown_here(member, name):
        # The checksum says nothing here. The tool begins like this.
        name = f"{name[:_KEPT_OF_A_NAME]}*"
    written = _written(member, name, exposed=True)
    # Where every tool has its connector in front, only another name has none.
    if (
        not written
        and _can_be_seen(name)
        and (own.get("naming") == "flat" or not known)
    ):
        written = [f"{_server(member)}/{name}"]
        written += _as_shown(member, name) if "_" in name else []
    return names + written


def _is_shown_here(member: str, name: str) -> bool:
    """Whether a client of the bundle sees the same name as one of the own server."""
    return _exposed(member) == _exposed(_server(member)) and name.startswith(
        _exposed(member)
    )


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
        written
        for name in given
        # The short form of a long name is another one here, and opens nothing.
        if not _SHORTENED.fullmatch(name) or _is_shown_here(member, name)
        for written in _written(member, name, exposed=allowed)
    ]
    # No tool has an empty name.
    return names or ([f"{_server(member)}/"] if given else [])


def _fits(pattern: str, name: str) -> bool:
    """Compares from left to right, as the gateway does (globMatch in
    vserver/compose.go)."""
    begin, *pieces = pattern.split("*")
    if not pieces:
        return pattern == name
    if not name.startswith(begin):
        return False
    at, end = len(begin), pieces.pop()
    for piece in pieces:
        at = name.find(piece, at)
        if at < 0:
            return False
        at += len(piece)
    return len(name) - at >= len(end) and name.endswith(end)


def _for_those(members: list[str], names: list[str]) -> Iterable[str]:
    for name in names:
        if "*" in name.split("/", 1)[0]:
            for member in members:
                yield from (f"{member}/{rest}" for rest in _after(f"{member}/", name))
        else:
            yield name


def _after_seen(prefix: str, name: str) -> list[str]:
    """The same for the names that a client sees. No name is longer than those."""
    return [
        rest
        for rest in _after(prefix, name)
        if "*" in rest or len(prefix) + len(rest) <= _LONGEST_NAME
    ]


def _after(prefix: str, name: str) -> list[str]:
    """What a name with stars means for the names that begin with ``prefix``, without
    it: ``*/get_*`` is ``get_*`` after ``github/``. Nothing when it fits none."""
    if "*" not in name[: len(prefix)]:
        return (
            [name[len(prefix) :]] if name.startswith(prefix) and name != prefix else []
        )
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
    """The mapping itself, not a copy: what is changed here is a copy already, made by
    _one_spelling."""
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _with(value: Any, more: Iterable[str]) -> list[str]:
    """The list as it is, and what it does not have yet."""
    kept = _items(value)
    have = {name for name in kept if isinstance(name, str)}
    return [*kept, *(name for name in dict.fromkeys(more) if name not in have)]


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
