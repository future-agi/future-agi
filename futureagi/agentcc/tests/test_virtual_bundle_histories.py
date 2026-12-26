"""What a save of a Virtual MCP bundle may change: the rule row by row, and random
histories of settings and saves. No tool may run after a save that was refused or
waited for a yes before it, unless the request says so."""

import copy
import os
import random
import re
import time

import pytest

from agentcc.services import virtual_bundle_rules
from agentcc.services.virtual_bundle_rules import (
    BundleRequest,
    ConnectorTwice,
    RuleWouldGo,
    asks_for_writes,
    bundle_after_save,
    effect_of_save,
)
from agentcc.tests.mcp_gateway_model import (
    REFUSED,
    RUNS,
    TOOLS,
    WAITS,
    decide,
    matches,
    seen_by_a_client,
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
            {"per_tool": {"aa@work/*": {"rpm": 3}, "aa/read": {"rpm": 1}}},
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
        assert effect(first, saved, own).closed == []
        # Out again and in again.
        assert save(save(saved, own, ["aa", "bb"]), own, ["aa", "bb", "cc"]) == saved
    # The second one is bb's own word for word, and says nothing of aa.
    for allow in (["aa/read", "bb/*"], ["bb/read"]):
        rules = [{"match": match, "allow": allow}]
        written = bundle("aa", "bb", access={"rules": rules})
        saved = save(written, own, ["aa", "bb", "cc"])
        assert saved["access"] == written["access"]
        assert effect(written, saved, own).closed == ["cc/*"]


def effect(before, saved, own=None):
    return effect_of_save(before, saved, own or {})


@pytest.mark.parametrize("match", [{}, {"key_ids": ["key-2"]}])
def test_a_rule_somebody_wrote_does_not_open_by_a_swap_or_a_return(match):
    """In the words of the connector's own rule it closes every other connector. Which
    ones the bundle has says so, not which ones the save names."""
    rules = [{"match": match, "allow": ["aa/read"]}]
    own = {"aa": {"access": {"rules": rules}}}
    written = bundle("aa", "bb", access={"rules": rules})
    swapped = save(written, own, ["aa", "cc"])
    assert swapped["access"] == written["access"]
    assert effect(written, swapped, own).closed == ["cc/*"]
    alone = save(written, own, ["aa"])
    back = save(alone, own, ["aa", "bb"])
    assert back["access"] == written["access"]
    assert effect(alone, back, own).closed == ["bb/*"]


ALLOWS = {"allow": ["aa/read", "bb/*"], "match": {}}
TO_ONE = {"match": {"key_ids": ["key-2"]}, "deny": ["aa/write"]}


@pytest.mark.parametrize(
    ("stored", "own", "members", "closed", "waiting"),
    [
        # Hiding goes by server/tool alone, there and here.
        ({}, {"tools": {"exclude": ["aa__drop", "drop"]}}, ["aa"], [], []),
        ({}, {"tools": {"exclude": ["*drop"]}}, ["aa"], ["aa/*drop"], []),
        ({}, {"overrides": {"aa/read": {"hidden": True}}}, ["aa"], ["aa/read"], []),
        # A deny rule goes by the names a client sees too.
        ({}, {"access": {"rules": [{"deny": ["aa__drop"]}]}}, ["aa"], ["aa/drop"], []),
        ({}, {"access": {"rules": [{"deny": ["aa_drop"]}]}}, ["aa"], ["aa/drop"], []),
        (
            {"tools": {"include": ["aa/go:now"]}},
            {"access": {"rules": [{"deny": ["aa__go_now"]}]}},
            ["aa"],
            ["aa/go_now"],
            [],
        ),
        # Without its server such a name fits no tool, there and here.
        ({}, {"access": {"rules": [{"deny": ["go:now"]}]}}, ["aa"], [], []),
        # Denied to one before, to everybody now.
        (
            {"access": {"rules": [TO_ONE]}},
            {"access": {"rules": [{"deny": ["aa/write"]}]}},
            ["aa"],
            ["aa/write"],
            [],
        ),
        # It was closed already.
        (
            {"tools": {"exclude": ["aa/*"]}},
            {"tools": {"exclude": ["aa/drop"]}},
            ["aa"],
            [],
            [],
        ),
        (
            {"tools": {"include": ["aa/read"]}},
            {"tools": {"exclude": ["aa/drop"]}},
            ["aa"],
            [],
            [],
        ),
        # What the bundle still says about one that comes back.
        ({"tools": {"exclude": ["bb/*"]}}, {}, ["aa", "bb"], ["bb/*"], []),
        (
            {"access": {"rules": [{"match": {}, "deny": ["bb/drop"]}]}},
            {},
            ["aa", "bb"],
            ["bb/drop"],
            [],
        ),
        ({"access": {"rules": [ALLOWS]}}, {}, ["aa", "cc"], ["cc/*"], []),
        # The own server lists a tool that ran.
        ({}, approval("listed", "aa/get_x"), ["aa"], [], ["aa/get_x"]),
        (
            approval("write", "aa/*"),
            approval("listed", "aa/get_x"),
            ["aa"],
            [],
            [],
        ),
    ],
)
def test_a_save_says_what_it_closed_and_what_waits(
    stored, own, members, closed, waiting
):
    stored = bundle("aa", **stored)
    saved = save(stored, {"aa": own}, members)
    said = effect(stored, saved, {"aa": own})
    assert (said.closed, said.waiting) == (closed, waiting)
    again = effect(saved, save(saved, {"aa": own}, members), {"aa": own})
    assert (again.closed, again.waiting) == ([], [])


def test_a_connector_that_comes_in_is_closed_in_part():
    """The bundle's own list, a rule for one caller or a limit of zero, all from the
    time when bb was in it before, leave tools of bb out that its own server gives."""
    for left in (
        {"tools": {"include": ["aa/*", "bb/read"]}},
        {"access": {"rules": [{"match": {}, "allow": ["aa/*", "bb/read"]}]}},
        {"access": {"rules": [{**TO_ONE, "deny": [], "allow": ["aa/*", "bb/read"]}]}},
        {"budgets": {"per_tool": {"bb/*": {"rpm": 0}}}},
        {"budgets": {"max_tool_calls_per_run": 0}},
    ):
        stored = bundle("aa", **left)
        said = effect(stored, save(stored, {}, ["aa", "bb"]))
        assert said.closed == ["bb/*"], left
    # Its own server gives no more than that, or less.
    for own in (
        {"tools": {"include": ["bb/read"]}},
        {"access": {"rules": [{"match": {}, "allow": ["bb/read"]}]}},
        {"access": {"rules": [{"match": {}, "deny": ["*"]}]}},
        {"budgets": {"rpm_per_key": 0}},
    ):
        stored = bundle("aa", tools={"include": ["aa/*", "bb/read"]})
        said = effect(stored, save(stored, {"bb": own}, ["aa", "bb"]), {"bb": own})
        assert said.closed == [], own


@pytest.mark.parametrize(
    "stored",
    [
        {"access": {"rules": [{"match": {}, "allow": ["aa/read"]}]}},
        {"budgets": {"per_tool": {"aa__dr*": {"max_calls_per_run": 0}}}},
        {"budgets": {"rpm_per_key": 0}},
    ],
)
def test_what_nobody_could_call_is_not_closed_by_a_save(stored):
    stored = bundle("aa", **stored)
    own = {"aa": {"tools": {"exclude": ["aa/drop"]}}}
    assert effect(stored, save(stored, own), own).closed == []


RENAMED = {
    "aa/drop": "Delete file",
    "aa/write": "löschen",
    "aa/read": "a name that is longer than the sixty-four signs a client gets of it",
}


@pytest.mark.parametrize(
    ("tool", "name"),
    [
        ("drop", "Delete_file"),
        ("drop", "Delete*"),
        ("write", "l_schen"),
        ("read", "a_name_that_is_longer_than_the_sixty-four_signs_a_clien_d555698a"),
        ("read", "a_name_*"),
    ],
)
def test_a_list_uses_the_name_that_a_client_sees(tool, name):
    renamed = {"overrides": {key: {"name": seen} for key, seen in RENAMED.items()}}
    stored = bundle(**approval("none"))
    own = {**renamed, "access": {"rules": [{"match": {}, "deny": [name]}]}}
    saved = save(stored, {"aa": own})
    assert decide(saved, {"aa": True}, "aa", tool) == REFUSED
    assert effect(stored, saved, {"aa": own}).closed[0] == f"aa/{tool}"
    own = {**renamed, **approval("listed", name)}
    saved = save(stored, {"aa": own})
    assert f"aa/{tool}" in saved["approval"]["tools"]
    assert effect(stored, saved, {"aa": own}).waiting[0] == f"aa/{tool}"
    # The bundle can rename a tool too.
    stored = bundle(**renamed, access={"rules": [{"match": {}, "deny": [name]}]})
    own = {"aa": {"tools": {"exclude": [f"aa/{tool}"]}}}
    assert effect(stored, save(stored, own), own).closed == []


LONG = "get_a_report_about_everything_that_happened_here_in_the_last_week_of_it"


@pytest.mark.parametrize("tool", [LONG, LONG.replace("_", " ", 3)])
@pytest.mark.parametrize("member", ["aa", "aa@work"])
@pytest.mark.parametrize(
    ("naming", "flat_name"), [("prefixed", False), ("flat", False), ("flat", True)]
)
def test_a_list_uses_the_short_form_of_a_long_name(
    tool, naming, member, flat_name, monkeypatch
):
    monkeypatch.setitem(TOOLS, tool, (True, None))
    name = seen_by_a_client(tool if flat_name else f"aa__{tool}")
    assert len(name) == 64
    for settings, result in (
        ({"access": {"rules": [{"match": {}, "deny": [name]}]}}, REFUSED),
        (approval("listed", name), WAITS),
        ({"budgets": {"per_tool": {name: {"rpm": 0}}}}, REFUSED),
    ):
        own = {"members": ["aa"], "naming": naming, **settings}
        assert decide(own, {"aa": True}, "aa", tool) == result
        stored = bundle(member, **approval("none"))
        saved = save(stored, {"aa": own}, [member], asked=False)
        if "budgets" not in settings:
            assert decide(saved, {"aa": True}, member, tool) == result
            said = effect(stored, saved, {"aa": own})
            assert len(said.closed) + len(said.waiting) == 1
        # The others go on.
        assert decide(saved, {"aa": True}, member, "get_x") == RUNS
        # The same when the connector comes in.
        saved = save(None, {"aa": own}, [member], asked=False)
        assert decide(saved, {"aa": True}, member, tool) == result


def test_a_save_names_what_one_short_form_allowed_and_the_other_closes():
    short, flat = seen_by_a_client(f"aa__{LONG}"), seen_by_a_client(LONG)
    stored = bundle(access={"rules": [{"match": {}, "allow": [short]}]})
    own = {"naming": "flat", "access": {"rules": [{"match": {}, "deny": [flat]}]}}
    assert decide(stored, {"aa": True}, "aa", LONG) == RUNS
    saved = save(stored, {"aa": own})
    assert decide(saved, {"aa": True}, "aa", LONG) == REFUSED
    assert len(effect(stored, saved, {"aa": own}).closed) == 1


@pytest.mark.parametrize("kind", ["allow", "deny"])
def test_a_name_that_is_longer_than_a_client_can_see_does_nothing(kind):
    own = {"access": {"rules": [{"match": {}, kind: [f"*__{LONG}", "aa/read"]}]}}
    before = decide({"members": ["aa"], **own}, {"aa": True}, "aa", LONG)
    assert before == (REFUSED if kind == "allow" else RUNS)
    saved = save(None, {"aa": own}, asked=False)
    assert decide(saved, {"aa": True}, "aa", LONG) == before


@pytest.mark.parametrize("empty", [{}, {"deny": []}, {"allow": None}, {"allow": []}])
@pytest.mark.parametrize("match", [{}, {"key_ids": ["key-2"]}])
@pytest.mark.parametrize("whole", ["aa/*", "*"])
def test_a_connector_comes_in_beside_a_rule_without_lists(empty, match, whole):
    stored = bundle("aa", "bb", access={"rules": [{"match": match, **empty}]})
    own = {"aa": {"access": {"rules": [{"match": match, "allow": [whole]}]}}}
    saved = save(stored, own, ["aa", "bb", "cc"])
    assert saved["members"] == ["aa", "bb", "cc"]
    assert saved["access"] == stored["access"]


@pytest.mark.parametrize("naming", ["prefixed", "flat"])
def test_a_renamed_tool_is_named_once(naming):
    own = {
        "naming": naming,
        "overrides": {"aa/drop": {"name": "Delete file"}},
        "access": {"rules": [{"match": {}, "deny": ["Delete_file"]}]},
        **approval("listed", "Delete_file"),
    }
    stored = bundle(**approval("none"))
    said = effect(stored, save(stored, {"aa": own}), {"aa": own})
    assert (said.closed, said.waiting) == (["aa/drop"], [])
    # What comes in closes nothing that was open.
    stored = bundle("bb", **approval("none"))
    said = effect(stored, save(stored, {"aa": own}, ["bb", "aa"]), {"aa": own})
    assert said.closed == []
    # Where names have no connector in front, it is not one of another connector.
    stored = bundle("aa", "bb", naming="flat", **approval("none"))
    said = effect(stored, save(stored, {"aa": own}, ["aa", "bb"]), {"aa": own})
    assert said.closed == ["aa/drop"]


def test_a_list_that_is_too_long_to_compare_holds_all_renamed_tools(monkeypatch):
    monkeypatch.setattr(virtual_bundle_rules, "_MOST_RENAMED", 1)
    renamed = {"aa/drop": {"name": "Delete file"}, "aa/write": {"name": "put"}}
    for settings, result in (
        ({"access": {"rules": [{"match": {}, "deny": ["Delete*"]}]}}, REFUSED),
        (approval("listed", "Delete*"), WAITS),
        ({"budgets": {"per_tool": {"Delete*": {"rpm": 0}}}}, REFUSED),
    ):
        own = {"aa": {"overrides": renamed, **settings}}
        stored = bundle(**approval("none"))
        saved = save(stored, own)
        said = effect(stored, saved, own)
        if "budgets" in settings:
            saved = save(None, own, asked=False)
        else:
            assert said.closed + said.waiting == ["aa/drop", "aa/write"]
        for tool in ("drop", "write"):
            assert decide(saved, {"aa": True}, "aa", tool) == result
        assert decide(saved, {"aa": True}, "aa", "read") == RUNS
        # The same in the bundle's own list: the answer names them all.
        stored = bundle(**approval("none"))
        saved = {**stored, "overrides": renamed, **settings}
        said = effect(stored, saved)
        assert {"aa/drop", "aa/write"} <= {*said.closed, *said.waiting}


def test_a_name_with_a_sign_no_client_sees_fits_no_renamed_tool():
    own = {
        "overrides": {"aa/drop": {"name": "Delete file"}},
        "access": {"rules": [{"match": {}, "deny": ["Delete file"]}]},
    }
    assert "access" not in save(bundle(), {"aa": own})


def many(count, name):
    return [name.format(number) for number in range(count)]


@pytest.mark.parametrize(
    ("own", "stored"),
    [
        # Names with stars, and a tool with a long name.
        (
            {"access": {"rules": [{"match": {}, "deny": ["aa/" + "a" * 60]}]}},
            {"access": {"rules": [{**TO_ONE, "deny": ["aa/" + "*a" * 40 + "*b"]}]}},
        ),
        (
            {"tools": {"exclude": ["aa/" + "*a" * 2000 + "*b"]}},
            {"tools": {"include": ["aa/" + "*a" * 2000 + "*c", "aa/" + "a" * 4000]}},
        ),
        # Lists of thousands.
        ({"tools": {"exclude": many(5000, "aa/get_{}")}}, {}),
        (
            {"tools": {"exclude": many(5000, "aa/get_{}")}},
            {"tools": {"include": many(5000, "aa/get_{}")}},
        ),
        (
            {"access": {"rules": [{"match": {}, "deny": many(5000, "get_{}")}]}},
            {"access": {"rules": [{"match": {}, "allow": many(5000, "aa/get_{}")}]}},
        ),
        (approval("listed", *many(5000, "aa/get_{}")), {}),
        (
            {
                "overrides": {
                    f"aa/{name}": {"name": f"my {name}"}
                    for name in many(5000, "get_{}")
                },
                "access": {"rules": [{"match": {}, "deny": many(5000, "my_get_{}")}]},
            },
            {},
        ),
        (
            {"budgets": {"per_tool": dict.fromkeys(many(5000, "get_{}"), {"rpm": 0})}},
            {},
        ),
        # A rule for each of thousands of keys.
        (
            {"access": {"rules": [{"match": {}, "deny": many(2000, "aa/no_{}")}]}},
            {
                "access": {
                    "rules": [
                        {"match": {"key_ids": [key]}, "allow": ["aa/*"], "deny": [key]}
                        for key in many(2000, "aa/get_{}")
                    ]
                }
            },
        ),
        # Rules for everybody beside thousands for one person each.
        *(
            (
                {"access": {"rules": [{"match": {}, "deny": many(50, "aa/no_{}")}]}},
                {
                    "access": {
                        "rules": [
                            *for_all,
                            *(
                                {"match": {"key_ids": [key]}, "allow": ["aa/*", key]}
                                for key in many(persons, "aa/get_{}")
                            ),
                        ]
                    }
                },
            )
            for persons, for_all in (
                (
                    8000,
                    [
                        {"match": {}, "allow": ["aa/*", name]}
                        for name in many(100, "aa/x_{}")
                    ],
                ),
                (2000, [{"match": {}, "allow": ["aa/*", *many(2000, "aa/x_{}")]}]),
            )
        ),
        # Thousands of rules for the same people, of the kind that a save writes.
        *(
            (
                {
                    "access": {
                        "rules": [
                            {"match": {}, "allow": [name, *more]}
                            for name in many(9000, form)
                        ]
                    }
                },
                {
                    "access": {
                        "rules": [
                            {"match": {}, "allow": [name, *more]}
                            for name in many(9000, form)
                        ]
                    }
                },
            )
            for form, more in (("aa/get_{}", []), ("aa/{}/*", ["aa/read"]))
        ),
        # Thousands of renamed tools and of names with a star.
        *(
            (
                {
                    "overrides": {
                        f"aa/{name}": {"name": f"my {name}"}
                        for name in many(10000, "get_{}")
                    },
                    **settings,
                },
                {},
            )
            for settings in (
                {"access": {"rules": [{"deny": many(24000, "*y_get_{}*")}]}},
                approval("listed", *many(24000, "*y_get_{}*")),
                {
                    "budgets": {
                        "per_tool": {
                            name: {"rpm": number}
                            for number, name in enumerate(many(24000, "*y_get_{}*"))
                        }
                    }
                },
            )
        ),
        # The same with stars.
        (
            {"tools": {"exclude": many(5000, "aa/*{}_*x")}},
            {"tools": {"include": many(5000, "aa/*{}_*y"), "exclude": ["*/no*"]}},
        ),
        (
            {"access": {"rules": [{"match": {}, "deny": many(5000, "*{}_*x")}]}},
            {"access": {"rules": [{"match": {}, "deny": many(5000, "*{}_*y")}]}},
        ),
    ],
)
def test_long_lists_take_no_time(own, stored):
    stored = bundle(**stored)
    started = time.perf_counter()
    # A connector comes in, then nothing changes.
    for _ in range(2):
        saved = save(stored, {"aa": own}, ["aa", "bb"], asked=False, take_away=True)
        effect(stored, saved, {"aa": own})
        stored = saved
    # Two saves, on a machine that does other things too.
    assert time.perf_counter() - started < 10


def test_a_new_bundle_closed_nothing():
    own = {"aa": {"tools": {"exclude": ["aa/drop"]}}}
    said = effect(None, save(None, own, ["aa", "bb"]), own)
    assert (said.closed, said.waiting) == ([], [])


@pytest.mark.parametrize("member", ["aa", "aa@work"])
@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize("form", ["aa/{}", "aa_{}", "aa__{}", "a*{}"])
def test_what_an_own_server_denies_or_holds_is_so_with_an_account_too(
    member, tool, form
):
    name = form.format(tool)
    name = seen_by_a_client(name) if "__" in form else name
    trusted = {"aa": True}
    for settings, result in (
        ({"access": {"rules": [{"match": {}, "deny": [name]}]}}, REFUSED),
        (approval("listed", name), WAITS),
        ({"budgets": {"per_tool": {name: {"rpm": 0}}}}, REFUSED),
    ):
        assert decide({"members": ["aa"], **settings}, trusted, "aa", tool) == result
        saved = save(None, {"aa": settings}, [member], asked=False)
        assert decide(saved, trusted, member, tool) == result


@pytest.mark.parametrize("spelled", ["also_tools", "alsoTools"])
def test_a_list_in_the_other_spelling_of_the_contract_stays(spelled):
    rule = {"require": "write", spelled: ["aa/read"], **ONCE}
    saved = save(bundle(approval=rule), {"aa": approval("listed", "aa/get_x")})
    assert saved["approval"]["also_tools"] == ["aa/read", "aa/get_x"]
    assert "alsoTools" not in saved["approval"]
    saved = save(None, {"aa": {"approval": rule}}, asked=False)
    assert saved["approval"]["also_tools"] == ["aa/read"]


def test_every_spelling_of_the_contract_is_known():
    limits = {
        "maxToolUSDPerRun": 1,
        "maxToolCallsPerRun": 2,
        "max_tool_calls_per_run": 3,
    }
    saved = save(bundle(budgets=limits, cacheScope="private"))
    assert saved["budgets"] == {"max_tool_usd_per_run": 1, "max_tool_calls_per_run": 3}
    assert saved["cache_scope"] == "private"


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
        if luck < 0.15:
            stars = ["*", f"*{tool}", "*r*", f"{server[0]}*", f"{server}__*"]
            seen = seen_by_a_client(f"{server}__{tool}")
            flat = seen_by_a_client(tool)
            named = ["renamed", "Delete_file", "gr__er", "Delete*", "*_*er"]
            return chance.choice(
                [tool, *stars, flat, flat, seen, seen, f"{server}_{tool}", *named]
            )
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
            [
                {"hidden": True},
                {"title": "T"},
                {"name": "renamed"},
                {"name": "Delete file"},
                {"name": "größer"},
            ]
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
            kinds = self.chance.choice(
                [("deny",), ("deny",), ("allow",), ("allow",), ("allow", "deny"), ()]
            )
            empty = {} if kinds else self.chance.choice([{}, {"allow": None}])
            rules.append(
                {
                    "match": match,
                    **empty,
                    **{kind: self.names(servers) for kind in kinds},
                }
            )
        return {"rules": rules}

    def approval(self, servers):
        kind = self.chance.choice(["listed", "listed", "write", "destructive", "none"])
        named = kind == "listed" or self.chance.random() < 0.3
        made = rule(kind, *(self.names(servers) if named else []))
        if self.chance.random() < 0.3:
            # Left there by another rule.
            made.setdefault("tools", self.names(servers))
        if "also_tools" in made and self.chance.random() < 0.3:
            made["alsoTools"] = made.pop("also_tools")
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
    seen = dict(virtual_server)
    for part, other, name in (
        ("budgets", "perTool", "per_tool"),
        ("approval", "alsoTools", "also_tools"),
    ):
        settings = seen.get(part) or {}
        if other in settings:
            seen[part] = {name: settings[other], **settings}
    return seen


def server_of(member):
    return member.split("@")[0]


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


def test_random_histories_with_longer_lists_than_are_compared(monkeypatch):
    """The two lists then name more than they have to, and never less."""
    monkeypatch.setattr(virtual_bundle_rules, "_MOST_COMPARED", 0)
    assert sum(map(one_history, range(HISTORIES // 4))) > HISTORIES // 4


def one_history(seed):
    """Changes of settings and saves by turns. Gives the number of saves."""
    chance = random.Random(seed)
    settings = Settings(chance)
    trusted = {name: chance.random() < 0.7 for name in SERVERS}
    own = {
        name: {"members": [name], **({"naming": "flat"} if flat else {})}
        for name in SERVERS
        for flat in [chance.random() < 0.25]
    }
    for name in SERVERS:
        settings.change(own[name], [name])
    stored, saves = None, 0
    # Some connectors stand in the bundle with the label of an account.
    called = {n: f"{n}@work" if chance.random() < 0.25 else n for n in SERVERS}
    for _ in range(chance.randint(2, 6)):
        members = (
            list(stored["members"])
            if stored
            else [called[name] for name in chance.sample(SERVERS, 2)]
        )
        if stored:
            for name in SERVERS:
                if chance.random() < 0.3:
                    settings.change(own[name], [name])
            if chance.random() < 0.4:
                settings.change(stored, members)
            turn = chance.random()
            missing = [name for name in called.values() if name not in members]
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


def at_its_server(settings, member, trusted):
    """What the own server of ``member`` does with each call."""
    server = server_of(member)
    return {
        (member, tool, number): result
        for (_, tool, number), result in outcomes(settings, [server], trusted).items()
    }


def check(before, own, members, named, saved, trusted, said):
    after = outcomes(saved, members, trusted)
    effect = effect_of_save(before, saved, own)
    own = {member: own[server_of(member)] for member in members}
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
        for call, result in at_its_server(own[name], name, trusted).items()
    }
    named_here = {
        (member, tool, number): decide(
            one_spelling({**own[member], "tools": without_include(own[member])}),
            trusted,
            server_of(member),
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
        if closed(own[member], server_of(member), tool):
            assert now == REFUSED, (call, now, said)
        if named.get("asked") and not TOOLS[tool][0]:
            assert now <= WAITS, (call, now, said)
        # A tool the own server holds by name for a yes has one here too.
        theirs = own[member].get("approval") or {}
        writes = theirs.get("require") in ("write", "destructive")
        by_name = theirs.get("also_tools" if writes else "tools")
        if there[call] == WAITS and by_name:
            only = rule("listed", *by_name)
            held = at_its_server({**own[member], "approval": only}, member, trusted)
            assert held[call] != WAITS or now <= WAITS, (call, now, said)
        # Nothing closes that nobody closed.
        if member in had and now < was[call] and "asked" not in named:
            stored_rule = (before.get("approval") or {}).get("require")
            raised = stored_rule == "destructive" and asks_for_writes(saved["approval"])
            # A name without its server has no effect there. In the bundle it has:
            # the safe side.
            bare = {**own[member], "naming": "flat"}
            theirs = min(
                at_its_server(one, member, trusted)[call]
                for one in (bare, {**bare, "overrides": {}})
            )
            assert (
                raised
                or min(theirs, there[call]) < was[call]
                or closed(own[member], server_of(member), tool)
            ), (call, was[call], now, said)
        # The answer names what it closed, also of one that comes in: whom its own
        # server lets call a tool, and the bundle does not. Denied there to somebody
        # is denied here to everybody, which goes without saying. A list can hold a
        # tool by the name a client sees, and then nothing says which signs were in it.
        name = called(member, tool)
        callers = range(len(CALLERS))
        first = was if member in had else there
        if member in had:
            open_before = first[call]
        else:
            open_before = min(first[member, tool, number] for number in callers)
        if had and now == REFUSED < open_before:
            assert matches(effect.closed, name), (call, effect, said)
        kept = (before or {}).get("approval", {}).get("require")
        if member in had and (was[call], now) == (RUNS, WAITS):
            if kept == saved["approval"]["require"]:
                assert matches(effect.waiting, name), (call, effect, said)
        if matches(effect.waiting, name):
            assert now <= WAITS, (call, effect, said)
        # And nothing else. With a star it stands for some of the tools that fit it.
        # Of a name that a client sees in part only it can say too much.
        exact = virtual_bundle_rules._MOST_COMPARED > 0 and tool != LONG
        if exact and set(effect.closed).intersection(name):
            assert any(
                after[member, tool, number] == REFUSED < first[member, tool, number]
                for number in callers
            ), (call, effect, said)


def called(member, tool):
    """The names the answer can have for a tool: its own, and what a client sees."""
    server = server_of(member)
    seen = seen_by_a_client(f"{server}__{tool}").removeprefix(f"{server}__")
    return [
        f"{member}/{tool}",
        f"{member}/{re.sub('[^a-z_]', '_', tool)}",
        f"{member}/{seen}",
    ]


def open_to(before, had, coming):
    """The bundle, with those that come in open where a rule of it allows one of its
    connectors in part and each other one whole: such a rule can be the one that
    connector brought. The rules somebody wrote have tests of their own."""
    bundle = copy.deepcopy(before)
    for written in (bundle.get("access") or {}).get("rules") or []:
        allow = written.get("allow") or []
        parts = [member for member in had if f"{member}/*" not in allow]
        if allow and not written.get("deny") and len(parts) < 2 <= len(had):
            allow += [f"{member}/*" for member in coming]
    return bundle


def without_include(own):
    return {"exclude": (own.get("tools") or {}).get("exclude")}


def names(patterns, member):
    server = server_of(member)
    begins = (f"{server}/", f"{server}__", f"{server}@")
    return any(name.startswith(begins) for name in patterns)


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
