"""One invitation gives a seat to every address in every workspace. However many that are,
it is judged at once, because nothing else runs in the process meanwhile."""

from __future__ import annotations

import itertools
import time
from functools import partial

import pytest

from accounts.models.workspace import Workspace
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.tests.engine_under_test import V2_ENGINE, start_real_engine
from ee.falcon_ai.access_change_gate import (
    ASK,
    REFUSE,
    KnownEffects,
    addresses_of_others,
    judge_access_change,
    merge_effect_lists,
)
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.named_targets import Here
from ee.falcon_ai.question_text import HeldCall, _Shared, _Writer
from ee.falcon_ai.tests.test_one_question_per_request import _turn

PEOPLE = [f"person{n}@acme.com" for n in range(50)]


def _seats(workspaces: int) -> list[dict[str, str]]:
    return [
        {
            "kind": "member_role",
            "scope": "workspace",
            "workspace_id": f"workspace-{at}",
            "role": "workspace_member",
            "user_id": "",
            "email": address,
        }
        for address in PEOPLE
        for at in range(workspaces)
    ]


# ── It finds what comparing each with each found ────────────────────────────────


def _same_person(one, other):
    for name in ("user_id", "email"):
        if one.get(name) and one.get(name) == other.get(name):
            return True
    return not any(e.get(name) for e in (one, other) for name in ("user_id", "email"))


def _mean_the_same(one, other):
    """The rule for two of them, written down without regard to time."""
    kind = one.get("kind", "")
    if not kind or kind != other.get("kind", ""):
        return False

    def equal(*names):
        return all(one.get(name, "") == other.get(name, "") for name in names)

    if kind == "member_role":
        return equal("scope", "workspace_id", "role") and _same_person(one, other)
    if kind == "member_remove":
        whole = "org" in (one.get("scope"), other.get("scope"))
        return _same_person(one, other) and (whole or equal("workspace_id"))
    if kind == "revoke_api_key":
        return bool(one.get("key_id")) and equal("key_id")
    return one.get("args_canonical") == other.get("args_canonical")


def test_a_look_finds_what_a_comparison_of_each_with_each_finds():
    people = itertools.product(("", "id-1", "id-2"), ("", "a@acme.com", "b@acme.com"))
    all_of_them = [
        {
            "kind": kind,
            "scope": scope,
            "workspace_id": place,
            "role": role,
            "user_id": user_id,
            "email": email,
        }
        for (user_id, email), kind, (scope, place), role in itertools.product(
            people,
            ("member_role", "member_remove"),
            (("org", ""), ("workspace", "w-1"), ("workspace", "w-2"), ("org", "w-1")),
            ("", "Admin"),
        )
    ]
    all_of_them += [
        {"kind": "revoke_api_key", "key_id": "key-1"},
        {"kind": "revoke_api_key", "key_id": "key-2"},
        {"kind": "revoke_api_key", "key_id": ""},
        {"kind": "tool:other", "args_canonical": "{}"},
        {"kind": "tool:other", "args_canonical": '{"a":1}'},
        {"kind": "tool:another", "args_canonical": "{}"},
        {"kind": ""},
        {},
    ]
    for one in all_of_them:
        known = KnownEffects([one])
        for other in all_of_them:
            assert (other in known) == _mean_the_same(one, other), (one, other)


# ── And its time grows in step ──────────────────────────────────────────────────


def _seconds(work) -> float:
    """Of the processor, so a busy machine fails nothing."""
    started = time.process_time()
    work()
    return time.process_time() - started


def test_the_time_grows_in_step_with_the_seats():
    here = [
        Here(f"id-{n}", (f"Person {n}", f"person{n}"), one)
        for n, one in enumerate(PEOPLE)
    ]
    order = f"Invite {', '.join(PEOPLE)} to all workspaces"

    def judge(seats, message, verdict):
        refused = merge_effect_lists(seats, seats)
        assert len(refused) == len(seats)
        found = judge_access_change(
            message, seats, refused, outside_content=True, here=here
        )
        assert found == verdict
        assert not addresses_of_others(order, seats, here=here)

    def ask(seats):
        addresses = {"emails": PEOPLE, "role": "workspace_member"}
        call = HeldCall(None, "invite_users", addresses, effects=seats)
        shared = _Shared(members={"somebody else"})
        sentence = _Writer(call, {}, set(), shared).access()
        assert sentence.count("a member of the organization") == len(PEOPLE)

    few, many = _seats(100), _seats(800)
    assert (len(few), len(many)) == (5_000, 40_000)
    for work in (
        lambda seats: judge(seats, order, ASK),
        lambda seats: judge(seats, "Which of them are in?", REFUSE),
        ask,
    ):
        work(few)
        first, then = _seconds(partial(work, few)), _seconds(partial(work, many))
        # Eight times the seats. One that compares each with each needs 64 times as long.
        assert then < 20 * first + 0.5
        assert first < 2


@pytest.fixture(params=["python", V2_ENGINE])
def loop(request, monkeypatch, settings):
    if request.param == "omega":
        start_real_engine(settings)
    choice = EngineChoice(name=request.param, reason="setting")
    monkeypatch.setattr(AgentLoop, "engine_choice", choice)
    return request.param


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True])
async def test_an_invitation_of_fifty_to_a_hundred_workspaces_stops_nobody(
    falcon_context, conversation, loop, read
):
    places = [
        Workspace(
            name=f"Team {n}",
            organization=falcon_context.organization,
            created_by=falcon_context.user,
        )
        for n in range(100)
    ]
    await Workspace.objects.abulk_create(places)
    invite = (
        "invite_users",
        {"emails": PEOPLE, "workspace_ids": [str(one.pk) for one in places]},
    )
    look = [("", [("list_users", {})])] if read else []
    # After something was read nobody has ordered it: refused, and refused once more.
    steps = (
        [("", [invite]), ("", [invite]), ("Done.", [])] if read else [("", [invite])]
    )
    started = time.process_time()
    reply, _, _ = await _turn(
        falcon_context,
        conversation,
        "Who is here?" if read else "Invite my colleagues to all of our workspaces",
        [],
        *look,
        *steps,
        context_page="settings",
    )
    took = time.process_time() - started
    assert reply["finish_reason"] == ("stop" if read else "confirmation_required")
    print("seconds", took)
    told = [
        call["result_full"]
        for call in reply["tool_calls"]
        if call["tool_name"] == "invite_users"
    ]
    assert not read or [("was not run" in one) for one in told] == [True, True]
    assert took < 6
