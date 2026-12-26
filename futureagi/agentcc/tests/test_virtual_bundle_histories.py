"""What a save of a Virtual MCP bundle may change: the rule row by row, and random
histories of settings and saves. No tool may run after a save that was refused or
waited for a yes before it, unless the request says so."""

import copy
import os
import random

import pytest

from agentcc.services.virtual_bundle_rules import (
    BundleRequest,
    ConnectorTwice,
    RuleWouldGo,
    asks_for_writes,
    bundle_after_save,
    closed_by_save,
)
from agentcc.tests.mcp_gateway_model import (
    REFUSED,
    RUNS,
    TOOLS,
    WAITS,
    decide,
)

pytestmark = pytest.mark.unit

SERVERS = ("aa", "bb", "cc")
HISTORIES = int(os.environ.get("BUNDLE_HISTORIES", "400"))
CALLERS = [
    frozenset({"key-1"}),
    frozenset({"key-2"}),
    frozenset({"key-3", "user-1"}),
    frozenset({"key-4", "user-2", "group:ws-1"}),
]


def save(stored, own=None, members=("aa",), **named):
    servers = {
        name: {"members": [name], **(own or {}).get(name, {})} for name in SERVERS
    }
    return bundle_after_save(
        copy.deepcopy(stored),
        BundleRequest(members=list(members), **named),
        copy.deepcopy(servers),
        SERVERS,
    )


def bundle(*members, **settings):
    return {"members": list(members or ("aa",)), **settings}


def rule(require, *tools, **more):
    field = "also_tools" if require in ("write", "destructive") else "tools"
    return {"require": require, **({field: list(tools)} if tools else {}), **more}


def approval(require, *tools, **more):
    return {"approval": rule(require, *tools, **more)}


ONCE = {"validity": "once"}
OFF = {"asked": False, "take_away": True}


@pytest.mark.parametrize(
    ("stored", "own", "members", "named", "after"),
    [
        # Which rule: a new bundle.
        (None, {}, ["aa"], {}, rule("write", **ONCE)),
        (None, {}, ["aa"], {"asked": True}, rule("write", **ONCE)),
        (None, {}, ["aa"], {"asked": False}, rule("none")),
        # Nothing said.
        ("none", {}, ["aa"], {}, rule("none")),
        ("destructive", {}, ["aa"], {}, rule("destructive", **ONCE)),
        # "true" raises, and keeps the list.
        ("none", {}, ["aa"], {"asked": True}, rule("write", **ONCE)),
        ("destructive", {}, ["aa"], {"asked": True}, rule("write", **ONCE)),
        ("listed", {}, ["aa"], {"asked": True}, rule("write", "aa/x", **ONCE)),
        # "false" keeps what is weaker.
        ("destructive", {}, ["aa"], {"asked": False}, rule("destructive", **ONCE)),
        ("listed", {}, ["aa"], {"asked": False}, rule("listed", "aa/x", **ONCE)),
        # Said outright.
        ("write", {}, ["aa"], OFF, rule("none")),
        ("listed", {}, ["aa"], OFF, rule("none")),
        (
            "write",
            {"aa": approval("listed", "aa/drop")},
            ["aa"],
            OFF,
            rule("listed", "aa/drop", **ONCE),
        ),
        # A connector comes in with a rule for writes.
        (
            "destructive",
            {"bb": approval("write")},
            ["aa", "bb"],
            {},
            rule("write", **ONCE),
        ),
        (
            "listed",
            {"bb": approval("write")},
            ["aa", "bb"],
            {},
            rule("listed", "aa/x", "bb/*", **ONCE),
        ),
        (
            "none",
            {"bb": approval("destructive")},
            ["aa", "bb"],
            {"asked": False},
            rule("listed", "bb/*", **ONCE),
        ),
        (
            None,
            {"aa": approval("write"), "bb": approval("destructive")},
            ["aa", "bb"],
            {"asked": False},
            rule("write", **ONCE),
        ),
        # The lists of the connectors, at every save and beside every rule.
        (
            "none",
            {"aa": approval("listed", "aa/drop")},
            ["aa"],
            {},
            rule("listed", "aa/drop", **ONCE),
        ),
        (
            "write",
            {"aa": approval("listed", "aa/read")},
            ["aa"],
            {},
            rule("write", "aa/read", **ONCE),
        ),
        # Switched off there, with a list from before.
        ("none", {"aa": approval("none", "aa/drop")}, ["aa"], {}, rule("none")),
    ],
)
def test_the_approval_rule(stored, own, members, named, after):
    if stored is not None:
        tools = ["aa/x"] if stored == "listed" else []
        stored = bundle(**approval(stored, *tools, **ONCE))
        if stored["approval"]["require"] == "none":
            stored["approval"].pop("validity")
    saved = save(stored, own, members, **named)
    assert saved["approval"] == after
    # The same save again changes nothing.
    named = {} if named else named
    assert save(saved, own, members, **named) == saved


@pytest.mark.parametrize("require", ["write", "destructive"])
def test_a_list_that_another_rule_left_has_no_effect(require):
    """Pages and saves of before leave such lists, and no gateway heeds them."""
    left = {"require": require, "tools": ["aa/*"], **ONCE}
    trusted = {"aa": True}
    stored = bundle(approval=left)
    assert decide(stored, trusted, "aa", "read") == RUNS
    assert save(stored)["approval"] == left
    # One that counts comes beside it.
    saved = save(stored, {"aa": approval("listed", "aa/get_x")})
    assert saved["approval"] == {**left, "also_tools": ["aa/get_x"]}
    assert decide(saved, trusted, "aa", "read") == RUNS
    assert decide(saved, trusted, "aa", "get_x") == WAITS
    # On a connector's own server it holds nothing in the bundle either.
    saved = save(bundle(**approval("none")), {"aa": {"approval": left}})
    assert saved["approval"] == {"require": "none"}


def test_the_own_tools_of_a_rule_for_writes_come_along():
    saved = save(
        bundle(**approval("write", **ONCE)),
        {"aa": approval("destructive", "aa/get_x", "aa/read")},
    )
    assert saved["approval"] == rule("write", "aa/get_x", "aa/read", **ONCE)


@pytest.mark.parametrize(
    ("own", "part", "wanted"),
    [
        (
            {"tools": {"include": ["aa/read"]}},
            "tools",
            {"include": ["aa/read", "bb/*"]},
        ),
        (
            {"access": {"rules": [{"match": {}, "allow": ["aa/read"]}]}},
            "access",
            {"rules": [{"match": {}, "allow": ["aa/read", "bb/*"]}]},
        ),
        (
            {"budgets": {"rpm_per_key": 3, "per_tool": {"read": {"rpm": 1}}}},
            "budgets",
            {"per_tool": {"aa@work/*": {"rpm": 3}, "aa__read": {"rpm": 1}}},
        ),
    ],
)
def test_a_connector_with_an_account_brings_what_its_server_says(own, part, wanted):
    saved = save(None, {"aa": own}, ["aa@work", "bb"])
    assert saved[part] == wanted


def test_a_connector_that_comes_later_is_open_like_the_others():
    """What an earlier save made of a connector's own rule names the connectors
    of then. A rule somebody wrote on the bundle stays as it is."""
    for match in ({}, {"key_ids": ["key-2"]}):
        own = {"bb": {"access": {"rules": [{"match": match, "allow": ["bb/read"]}]}}}
        first = save(None, own, ["aa", "bb"], asked=False)
        assert first["access"]["rules"][0]["allow"] == ["bb/read", "aa/*"]
        saved = save(first, own, ["aa", "bb", "cc"])
        assert saved["access"]["rules"] == [
            {"match": match, "allow": ["bb/read", "aa/*", "cc/*"]}
        ]
        assert closed_by_save(first, saved) == []
        # Out again and in again.
        assert save(save(saved, own, ["aa", "bb"]), own, ["aa", "bb", "cc"]) == saved
    # The second one is bb's own word for word, and says nothing of aa.
    for allow in (["aa/read", "bb/*"], ["bb/read"]):
        rules = [{"match": match, "allow": allow}]
        written = bundle("aa", "bb", access={"rules": rules})
        saved = save(written, own, ["aa", "bb", "cc"])
        assert saved["access"] == written["access"]
        assert closed_by_save(written, saved) == ["cc/*"]


def test_a_save_says_what_it_closed():
    stored = bundle("aa", tools={"exclude": ["aa/write"]})
    own = {
        "aa": {
            "tools": {"exclude": ["aa/write", "aa/drop"]},
            "overrides": {"aa/get_x": {"hidden": True}},
            "access": {"rules": [{"match": {"key_ids": ["key-1"]}, "deny": ["*ad"]}]},
        },
        # Hidden there and not here before: it was never open in the bundle.
        "bb": {"tools": {"exclude": ["bb/drop"]}},
    }
    saved = save(stored, own, ["aa", "bb"])
    assert closed_by_save(stored, saved) == ["aa/drop", "aa/get_x", "aa/*ad"]
    assert closed_by_save(saved, save(saved, own, ["aa", "bb"])) == []
    assert closed_by_save(None, save(None, own, ["aa", "bb"])) == []


def test_a_rule_for_writes_does_not_go_without_a_word():
    with pytest.raises(RuleWouldGo):
        save(bundle(**approval("write")), asked=False)


@pytest.mark.parametrize(
    ("stored", "theirs", "after"),
    [
        ({"validity": "ttl", "ttl_seconds": 60}, None, ("ttl", 60)),
        (
            {"validity": "ttl", "ttl_seconds": 60},
            {"validity": "ttl", "ttl_seconds": 600},
            ("ttl", 60),
        ),
        # The gateway's own 900 seconds count for the rule that does not say.
        ({"validity": "ttl", "ttl_seconds": 3600}, {}, ("once", 900)),
    ],
)
def test_how_long_a_yes_holds(stored, theirs, after):
    own = {} if theirs is None else {"bb": approval("write", **theirs)}
    members = ["aa"] if theirs is None else ["aa", "bb"]
    saved = save(bundle(**approval("write", **stored)), own, members)["approval"]
    assert (saved["validity"], saved["ttl_seconds"]) == after


@pytest.mark.parametrize(
    ("stored", "own", "members", "include"),
    [
        (bundle(), {}, ["aa", "bb"], None),
        (bundle(), {"bb": ["bb/read"]}, ["aa", "bb"], ["aa/*", "bb/read"]),
        (
            None,
            {"aa": ["aa/read"], "bb": ["bb/read"]},
            ["aa", "bb"],
            ["aa/read", "bb/read"],
        ),
        (None, {"aa": ["aa/read"]}, ["aa", "bb"], ["aa/read", "bb/*"]),
        (["aa/read"], {}, ["aa", "bb"], ["aa/read", "bb/*"]),
        (["aa/read"], {"bb": ["bb/read"]}, ["aa", "bb"], ["aa/read", "bb/read"]),
        # Out and in again: the list says already what it shows of bb.
        (["aa/*", "bb/read"], {"bb": ["bb/drop"]}, ["aa", "bb"], ["aa/*", "bb/read"]),
        # Names without their server are about the server they stand on.
        (["aa/read"], {"bb": ["*"]}, ["aa", "bb"], ["aa/read", "bb/*"]),
        (["aa/read"], {"bb": ["*/r*"]}, ["aa", "bb"], ["aa/read", "bb/*/r*", "bb/r*"]),
        # A list of names that show nothing does not become a list that is empty.
        (["bb__*"], {"bb": ["bb/read"]}, ["aa", "bb"], ["/"]),
        # A star for all meant those that were there.
        (["a*"], {"bb": ["bb/read"]}, ["aa", "bb"], ["aa/*", "bb/read"]),
        (["*"], {"bb": ["bb/read"]}, ["aa", "bb"], ["aa/*", "bb/read"]),
        (["*"], {}, ["aa", "bb"], ["*", "bb/*"]),
        # A list that shows nothing there shows nothing here.
        (["aa/read"], {"bb": ["read"]}, ["aa", "bb"], ["aa/read", "bb/"]),
    ],
)
def test_the_list_of_shown_tools(stored, own, members, include):
    if isinstance(stored, list):
        stored = bundle(tools={"include": stored})
    own = {name: {"tools": {"include": shown}} for name, shown in own.items()}
    saved = save(stored, own, members, asked=False)
    assert (saved.get("tools") or {}).get("include") == include


def test_a_tool_is_denied_and_held_by_the_name_it_has_there():
    own = {
        "overrides": {"aa/drop": {"name": "remove"}, "aa/write": {"name": "put"}},
        "access": {"rules": [{"match": {}, "deny": ["remove"]}]},
        **approval("listed", "p*"),
    }
    saved = save(bundle(**approval("none")), {"aa": own})
    trusted = {"aa": True}
    assert decide(saved, trusted, "aa", "drop") == REFUSED
    assert decide(saved, trusted, "aa", "write") == WAITS


def test_a_connector_is_not_there_with_and_without_an_account():
    with pytest.raises(ConnectorTwice) as refused:
        save(bundle("aa@work"), members=["aa@work", "aa"])
    assert (refused.value.connector, refused.value.with_account) == ("aa", "aa@work")
    # One that has both already can be saved.
    save(bundle("aa@work", "aa"), members=["aa", "aa@work"])


def test_both_spellings_of_a_limit_are_one():
    stored = bundle(budgets={"perTool": {"aa/read": {"rpm": 0}}, "rpmPerKey": 9})
    own = {"bb": {"budgets": {"perTool": {"bb/read": {"maxCallsPerRun": 3}}}}}
    saved = save(stored, own, ["aa", "bb"])
    assert saved["budgets"] == {
        "rpm_per_key": 9,
        "per_tool": {"aa/read": {"rpm": 0}, "bb/read": {"max_calls_per_run": 3}},
    }


def test_a_bundle_whose_connectors_are_gone_is_a_new_one():
    left = bundle("old", tools={"exclude": ["aa/drop"]}, access={"keys": ["key-1"]})
    saved = save(left)
    assert asks_for_writes(saved["approval"])
    # What was set there and who may use it still holds.
    assert saved["tools"] == {"exclude": ["aa/drop"]}
    assert saved["access"] == {"keys": ["key-1"]}


class Settings:
    """Settings as somebody can write them."""

    def __init__(self, chance):
        self.chance = chance

    def name(self, servers):
        chance, server = self.chance, self.chance.choice(servers)
        tool, luck = chance.choice(list(TOOLS)), chance.random()
        if luck < 0.1:
            stars = ["*", f"*{tool}", "*r*", f"{server[0]}*", f"{server}__*"]
            return chance.choice([tool, *stars, f"{server}__{tool}"])
        if luck < 0.85:
            return f"{server}/{tool}"
        return chance.choice([f"{server}/*", f"{server}/r*", f"{server}/*r*"])

    def names(self, servers, most=3):
        count = self.chance.randint(1, most)
        return sorted({self.name(servers) for _ in range(count)})

    def tools(self, servers):
        kinds = self.chance.choice([("include",), ("exclude",), ("include", "exclude")])
        return {kind: self.names(servers, 4) for kind in kinds}

    def overrides(self, servers):
        server, tool = self.chance.choice(servers), self.chance.choice(list(TOOLS))
        setting = self.chance.choice(
            [{"hidden": True}, {"title": "T"}, {"name": "renamed"}]
        )
        return {f"{server}/{tool}": setting}

    def access(self, servers):
        rules = []
        for _ in range(self.chance.randint(1, 2)):
            match = self.chance.choice(
                [
                    {},
                    {"key_ids": ["key-2"]},
                    {"user_ids": ["user-1"]},
                    {"user_ids": ["group:ws-1"]},
                ]
            )
            kinds = self.chance.choice([("deny",), ("allow",), ("allow", "deny")])
            rules.append(
                {"match": match, **{kind: self.names(servers) for kind in kinds}}
            )
        return {"rules": rules}

    def approval(self, servers):
        kind = self.chance.choice(["listed", "listed", "write", "destructive", "none"])
        named = kind == "listed" or self.chance.random() < 0.3
        made = rule(kind, *(self.names(servers) if named else []))
        if self.chance.random() < 0.3:
            # Left there by another rule.
            made.setdefault("tools", self.names(servers))
        return made

    def budgets(self, servers):
        limit = {
            self.chance.choice(["rpm", "max_calls_per_run"]): self.chance.choice([0, 9])
        }
        spelled = self.chance.choice(["per_tool", "perTool"])
        whole = {"rpm_per_key": 0} if self.chance.random() < 0.1 else {}
        return {spelled: {self.name(servers): limit}, **whole}

    def change(self, virtual_server, servers, how_much=0.4):
        for part in ("tools", "overrides", "access", "approval", "budgets"):
            if self.chance.random() >= how_much:
                continue
            if self.chance.random() < 0.25:
                virtual_server.pop(part, None)
            else:
                virtual_server[part] = getattr(self, part)(servers)


def one_spelling(virtual_server):
    """As the gateway reads it."""
    budgets = virtual_server.get("budgets") or {}
    if "perTool" not in budgets:
        return virtual_server
    budgets = {"per_tool": budgets["perTool"], **budgets}
    return {**virtual_server, "budgets": budgets}


def outcomes(virtual_server, members, trusted):
    seen = one_spelling(virtual_server)
    return {
        (member, tool, number): decide(seen, trusted, member, tool, caller)
        for member in members
        for tool in TOOLS
        for number, caller in enumerate(CALLERS)
    }


@pytest.mark.parametrize("part", range(4))
def test_random_histories(part):
    seeds = range(part * HISTORIES // 4, (part + 1) * HISTORIES // 4)
    assert sum(map(one_history, seeds)) > len(seeds)


def one_history(seed):
    """Changes of settings and saves by turns. Gives the number of saves."""
    chance = random.Random(seed)
    settings = Settings(chance)
    trusted = {name: chance.random() < 0.7 for name in SERVERS}
    own = {name: {"members": [name]} for name in SERVERS}
    for name in SERVERS:
        settings.change(own[name], [name])
    stored, saves = None, 0
    for _ in range(chance.randint(2, 6)):
        members = list(stored["members"]) if stored else chance.sample(SERVERS, 2)
        if stored:
            for name in SERVERS:
                if chance.random() < 0.3:
                    settings.change(own[name], [name])
            if chance.random() < 0.4:
                settings.change(stored, members)
            turn = chance.random()
            missing = [name for name in SERVERS if name not in members]
            if turn < 0.3 and missing:
                members.append(missing[0])
            elif turn < 0.45 and len(members) > 1:
                members.pop(chance.randrange(len(members)))
        named = chance.choice([{}, {}, {}, {"asked": True}, {"asked": False}, OFF])
        before = copy.deepcopy(stored)
        try:
            saved = save(stored, own, members, **named)
        except RuleWouldGo:
            assert asks_for_writes(stored["approval"])
            continue
        said = (seed, before, own, members, named, saved)
        check(before, own, members, named, saved, trusted, said)
        assert save(saved, own, members) == saved, said
        stored, saves = saved, saves + 1
    return saves


def check(before, own, members, named, saved, trusted, said):
    after = outcomes(saved, members, trusted)
    had = [m for m in members if before and m in before["members"]]
    # What the stored bundle says about each connector, also about one that was in
    # it once: its list of shown tools may leave out the others only.
    listed = ((before or {}).get("tools") or {}).get("include") or []
    said_about = [
        m for m in members if before and (m in had or not listed or names(listed, m))
    ]
    was = outcomes(before, had, trusted) if before else {}
    coming = [m for m in said_about if m not in had]
    if coming:
        was |= outcomes(open_to(before, had, coming), coming, trusted)
    there = {
        call: result
        for name in members
        for call, result in outcomes(own[name], [name], trusted).items()
    }
    named_here = {
        (member, tool, number): decide(
            one_spelling({**own[member], "tools": without_include(own[member])}),
            trusted,
            member,
            tool,
            caller,
        )
        if names(listed, member)
        else REFUSED
        for member in members
        for tool in TOOLS
        for number, caller in enumerate(CALLERS)
    }
    for call, now in after.items():
        member, tool, _ = call
        if call in was:
            # The request itself takes the yes away.
            allowed = RUNS if named is OFF and was[call] == WAITS else was[call]
            assert now <= allowed, (call, was[call], now, said)
        if member not in had:
            # Never more than the connector's own server gives. A tool of it that
            # the bundle's own list names is shown: somebody wrote it there.
            assert now <= max(there[call], named_here[call]), (
                call,
                there[call],
                now,
                said,
            )
        if closed(own[member], member, tool):
            assert now == REFUSED, (call, now, said)
        if named.get("asked") and not TOOLS[tool][0]:
            assert now <= WAITS, (call, now, said)
        # A tool the own server holds by name for a yes has one here too.
        theirs = own[member].get("approval") or {}
        writes = theirs.get("require") in ("write", "destructive")
        by_name = theirs.get("also_tools" if writes else "tools")
        if there[call] == WAITS and by_name:
            only = rule("listed", *by_name)
            held = outcomes({**own[member], "approval": only}, [member], trusted)
            assert held[call] != WAITS or now <= WAITS, (call, now, said)
        # Nothing closes that nobody closed.
        if member in had and now < was[call] and "asked" not in named:
            stored_rule = (before.get("approval") or {}).get("require")
            raised = stored_rule == "destructive" and asks_for_writes(saved["approval"])
            # A name without its server has no effect there. In the bundle it has:
            # the safe side.
            bare = {**own[member], "naming": "flat"}
            theirs = outcomes(bare, [member], trusted)[call]
            assert (
                raised
                or min(theirs, there[call]) < was[call]
                or closed(own[member], member, tool)
            ), (call, was[call], now, said)


def open_to(before, had, coming):
    """The bundle, with those that come in open where a rule of it allows all of
    each connector but one: such a rule can be the one that connector brought. The
    rules somebody wrote have a test of their own."""
    bundle = copy.deepcopy(before)
    for written in (bundle.get("access") or {}).get("rules") or []:
        allow = written.get("allow") or []
        parts = [member for member in had if f"{member}/*" not in allow]
        if allow and not written.get("deny") and len(parts) < 2:
            allow += [f"{member}/*" for member in coming]
    return bundle


def without_include(own):
    return {"exclude": (own.get("tools") or {}).get("exclude")}


def names(patterns, server):
    return any(name.startswith((f"{server}/", f"{server}__")) for name in patterns)


def closed(own, member, tool):
    """Whether the own server hides the tool now, or denies it to somebody."""
    rules = [
        {"match": {}, "deny": rule.get("deny")}
        for rule in (own.get("access") or {}).get("rules") or []
    ]
    # A list may use the name a tool has there, or its first one.
    named = own.get("overrides") or {}
    first = {tool: {**setting, "name": ""} for tool, setting in named.items()}
    return any(
        decide(
            {
                "tools": without_include(own),
                "overrides": overrides,
                "access": {"rules": rules},
                "naming": "flat",
            },
            dict.fromkeys(SERVERS, True),
            member,
            tool,
        )
        == REFUSED
        for overrides in (named, first)
    )
