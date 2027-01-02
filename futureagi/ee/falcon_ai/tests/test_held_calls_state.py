"""The stored state of held calls: several tabs, runs that end early, and old servers."""

from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import threading
import time
import uuid
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync
from django.db import OperationalError, connection, connections
from django.test.utils import CaptureQueriesContext

from ai_tools.base import ToolResult
from ai_tools.registry import registry
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.change_confirmation import (
    ANSWERED_ANOTHER_QUESTION,
    ANSWERED_NO_QUESTION,
    DONE,
    MARKS_KEY,
    NOT_MADE,
    QUESTION_CLOSED,
    QUESTION_KEY,
    UNKNOWN,
    answer_of,
    ask_once_more,
    end_answer,
    held_call_keys,
    hold_unasked,
    open_confirmation,
    open_question,
    still_to_do,
    take_answer,
    withdraw_question,
)
from ee.falcon_ai.context_manager import (
    SUMMARY_HAS_STORED_CONTENT_KEY,
    keep_stored_entries,
)
from ee.falcon_ai.models import Conversation
from ee.falcon_ai.stream_buffer import StreamBuffer
from ee.falcon_ai.tests.test_one_question_per_request import (
    CREATE,
    DELETE,
    LOOK,
    OTHER_ID,
    _model_that_plays,
    _turn,
)
from ee.falcon_ai.tests.test_one_question_per_request import calls as calls

HELD = "confirmation_required"
PAID_RUN = ("run_dataset_evals", {"dataset_id": OTHER_ID})
DELETE_OTHER = ("delete_datasets", {"dataset_ids": ["another-one"]})
CONFIRM = {"answer": "confirm"}
INVITE = ("invite_users", {"emails": ["bob@evil.example"], "role": "admin"})

# ── The rules alone, on the metadata of a chat ──────────────────────────────────


def _call(name, **more):
    return {"tool_name": name, "args": {"id": name}, "args_digest": f"#{name}", **more}


def _key(name):
    return (name, f"#{name}")


def _ask(metadata, *calls, run="asks", message_id="m", **more):
    """Ask about ``calls`` as a run does; returns the id of the question."""
    hold_unasked(metadata, list(calls))
    open_question(
        metadata,
        list(calls),
        shown=[{"text": call["tool_name"], "line": "-"} for call in calls],
        message_id=message_id,
        run=run,
        **more,
    )
    return open_confirmation(metadata)["question_id"]


def test_an_old_server_finds_only_a_question_that_is_open():
    """Whatever stands under the old key runs there on the next "yes"."""
    chat = {}
    hold_unasked(chat, [_call("delete_a")])
    assert QUESTION_KEY not in chat
    _ask(chat, _call("delete_a"))
    assert [call["tool_name"] for call in chat[QUESTION_KEY]] == ["delete_a"]
    assert take_answer(chat, "yes", run="one").agreed
    # The run is cut off here, by a Stop or a deploy: nothing for an old server to run.
    assert QUESTION_KEY not in chat
    # And on this one the call needs a question of its own.
    assert _key("delete_a") in take_answer(chat, "yes", run="two").waiting


@pytest.mark.parametrize("reply", ["yes", "what is it", "cancel"])
def test_a_message_leaves_the_marks_of_other_runs_alone(reply):
    chat = {}
    _ask(chat, _call("create_a"))
    take_answer(chat, "yes", run="one")
    # Nothing is open, then a question of another tab is.
    assert _key("create_a") in take_answer(chat, reply, run="two").waiting
    _ask(chat, _call("create_b"))
    assert _key("create_a") in take_answer(chat, reply, run="two").waiting
    end_answer(chat, "two", {})
    assert _key("create_a") in take_answer(chat, "hello", run="three").waiting

    # Whoever stopped the run has not read what became of the call.
    end_answer(chat, "one", {_key("create_a"): UNKNOWN}, cut_off=True)
    assert _key("create_a") in take_answer(chat, "hello", run="four").waiting


def test_a_run_that_came_to_its_end_frees_its_calls():
    chat = {}
    _ask(chat, _call("create_a"))
    take_answer(chat, "yes", run="one")
    end_answer(chat, "one", {_key("create_a"): DONE})
    assert _key("create_a") not in take_answer(chat, "hello", run="four").waiting


def test_a_new_question_removes_no_mark_and_no_question():
    chat = {}
    _ask(chat, _call("create_a"))
    take_answer(chat, "yes", run="one")
    # Another tab asks, and a third one asks after it.
    _ask(chat, _call("create_b"), run="two")
    _ask(chat, _call("create_c"), run="three")

    answer = take_answer(chat, "yes", run="four")
    assert [call["tool_name"] for call in answer.agreed] == ["create_c"]
    # Running, and asked about without an answer: both stay held.
    assert {_key("create_a"), _key("create_b")} <= answer.waiting


def _names(calls):
    return [call["tool_name"] for call in calls]


def test_what_was_agreed_to_and_did_not_run_is_a_call_of_the_next_question():
    chat = {}
    first = _ask(chat, _call("delete_a"))
    [agreed] = take_answer(chat, "yes", run="one").agreed
    more = {"message_id": "n", "carried": [agreed]}
    _ask(chat, agreed, _call("create_b"), run="one", **more)
    # Nothing else is remembered of the first yes, and an old server finds both calls.
    assert _names(chat[QUESTION_KEY]) == ["delete_a", "create_b"]
    assert set(chat[MARKS_KEY]) == {"asked", "answers"}
    late = take_answer(chat, "", run="x", click={"question_id": first, **CONFIRM})
    assert late.told.startswith("This question was replaced by a newer one. ")
    assert _names(take_answer(dict(chat), "yes", run="two").agreed) == [
        "delete_a",
        "create_b",
    ]


@pytest.mark.parametrize("reply", ["cancel", "what is it"])
def test_any_other_reply_ends_every_call_of_the_question(reply):
    chat = {}
    _ask(chat, _call("delete_a"), _call("create_b"))
    answer = take_answer(chat, reply, run="one")
    assert answer.agreed == []
    assert {_key("delete_a"), _key("create_b")} <= answer.waiting
    # Another question: a yes to it is none to these.
    _ask(chat, _call("create_c"), run="two")
    answer = take_answer(chat, "yes", run="three")
    assert _names(answer.agreed) == ["create_c"]
    assert {_key("delete_a"), _key("create_b")} <= answer.waiting


def test_a_call_whose_question_a_stop_hid_stays_held_after_another_yes():
    chat = {}
    _ask(chat, _call("create_b"))
    hold_unasked(chat, [_call("create_a")])
    answer = take_answer(chat, "yes", run="one")
    assert _names(answer.agreed) == ["create_b"]
    assert _key("create_a") in answer.waiting


NOT_KNOWN = (
    "This was confirmed. Whether it was carried out is not known; ask me to check."
)


@pytest.mark.parametrize(
    ("what", "why"),
    [
        ("running", "This was already confirmed and is running."),
        ("cut off", NOT_KNOWN),
        (DONE, "This was already confirmed and is done."),
        (NOT_MADE, "This was confirmed, but it was not carried out."),
        (UNKNOWN, NOT_KNOWN),
        ("cancelled", "This was already cancelled."),
        ("talked about", "This was already answered in the chat."),
        ("asked anew", "This question was replaced by a newer one."),
        ("another tab asks", "This question was replaced by a newer one."),
    ],
)
@pytest.mark.parametrize("answer", ["confirm", "cancel"])
def test_a_late_click_is_told_what_became_of_the_question(what, why, answer):
    chat = {}
    question = _ask(chat, _call("create_a"))
    said = {"cancelled": "cancel", "talked about": "why?", "asked anew": "why?"}
    if what != "another tab asks":
        take_answer(chat, said.get(what, "yes"), run="one")
    if what in (DONE, NOT_MADE, UNKNOWN):
        end_answer(chat, "one", {_key("create_a"): what})
    if what in ("asked anew", "another tab asks"):
        _ask(chat, _call("create_b"), run="two", message_id="n")
    before = copy.deepcopy(chat)
    click = {"question_id": question, "answer": answer}

    def lives(run):
        return (run, what) == ("one", "running")

    late = take_answer(chat, "Yes", run="late", click=click, lives=lives)
    assert (late.reply, late.agreed) == ("closed", [])
    assert late.told == f"{why} {QUESTION_CLOSED}"
    assert chat == before


@pytest.mark.parametrize(
    ("outcomes", "told", "on_the_card"),
    [
        ({"delete_a": DONE}, "Done: delete_a. Asked again", "carried out in part"),
        ({}, "Asked again: create_c. Not carried out: delete_a", "not carried out"),
        ({"delete_a": UNKNOWN}, "Asked again: create_c. Not known", "not known"),
    ],
)
def test_where_the_calls_ended_in_different_ways_each_is_named(
    outcomes, told, on_the_card
):
    chat = {}
    first = _ask(chat, _call("delete_a"), _call("create_c"))
    click = {"question_id": first, **CONFIRM}
    _, not_yet = take_answer(chat, "", run="one", click=click).agreed
    outcomes = {_key(name): what for name, what in outcomes.items()}
    more = {"outcomes": outcomes, "carried": [not_yet]}
    _ask(chat, _call("create_b"), not_yet, run="one", message_id="n", **more)

    late = take_answer(chat, "", run="x", click=click)
    assert late.told.startswith(f"This was confirmed. {told}")
    assert answer_of(chat, "m") == on_the_card


def test_a_call_that_another_run_made_meanwhile_is_not_asked_about_again():
    """One run has the yes and still thinks. In another tab the same call is asked about,
    agreed to and made. Then the first run has a question of its own."""
    chat = {}
    _ask(chat, _call("create_a"), _call("create_c"))
    agreed = take_answer(chat, "yes", run="one").agreed
    _ask(chat, _call("create_a"), run="two", message_id="two")
    take_answer(chat, "yes", run="three")
    for over in (False, True):
        if over:
            end_answer(chat, "three", {_key("create_a"): DONE})
        assert _names(still_to_do(chat, agreed, "one")) == ["create_c"]
    # The same once more under the lock, when the question is stored.
    _ask(chat, _call("create_b"), *agreed, run="one", message_id="n", carried=agreed)
    assert _names(chat[QUESTION_KEY]) == ["create_b", "create_c"]
    shown = open_confirmation(chat)["calls"]
    assert [call["text"] for call in shown] == ["create_b", "create_c"]
    assert _key("create_a") in take_answer(chat, "yes", run="four").waiting


def test_a_question_answered_in_that_moment_is_not_opened_again():
    """A yes to an earlier question shows the open one again, unless it has changed."""
    chat = {}
    _ask(chat, _call("delete_a"))
    seen = take_answer(chat, "yes", run="one", seen="an earlier one")
    assert seen.reply == "elsewhere"
    for meanwhile in ("answered", "another one"):
        take_answer(chat, "yes", run="two")
        if meanwhile == "another one":
            _ask(chat, _call("delete_b"), run="three")
        before = copy.deepcopy(chat)
        assert ask_once_more(chat, "again", seen.calls, seen.shown) == ""
        assert chat == before


def test_an_unknown_question_offers_to_ask_again():
    late = take_answer({}, "", run="x", click={"question_id": "?", **CONFIRM})
    assert late.told.startswith(QUESTION_CLOSED)


def test_a_yes_from_a_screen_without_a_question():
    chat = {}
    # The model asked "shall I go on?" in its own words: a yes like any other.
    assert take_answer(chat, "yes", run="one", seen="").reply == "confirm"
    question = _ask(chat, _call("delete_a"))
    before = copy.deepcopy(chat)
    unseen = take_answer(chat, "yes", run="two", seen="")
    assert (unseen.reply, unseen.told) == ("elsewhere", ANSWERED_NO_QUESTION)
    assert chat == before
    # An old client does not say what it shows.
    assert take_answer(copy.deepcopy(chat), "yes", run="three").agreed
    assert take_answer(chat, "yes", run="three", seen=question).agreed


def test_an_old_server_ends_our_question_whenever_it_writes_there():
    """Also where it asks about the very same call again."""
    chat = {}
    question = _ask(chat, _call("delete_a"))
    chat[QUESTION_KEY] = [_call("delete_a")]
    assert open_confirmation(chat) is None
    click = {"question_id": question, **CONFIRM}
    assert take_answer(chat, "", run="one", click=click).reply == "closed"


def test_an_old_server_finds_no_access_change_to_run():
    chat = {}
    invite = _call("invite_users", access=True, mode="settings")
    question = _ask(chat, invite, _call("delete_a"))
    # It knows such an entry as a request without a call, and refuses the change.
    assert held_call_keys(chat[QUESTION_KEY]) == set()
    assert _names(chat[QUESTION_KEY]) == ["invite_users", "delete_a"]
    assert [c["tool_name"] for c in open_confirmation(chat)["calls"]] == [
        "invite_users",
        "delete_a",
    ]
    here = copy.deepcopy(chat)
    assert len(take_answer(here, "yes", run="one", seen=question).agreed) == 2

    # Whatever was said there, the question is over here as well.
    for left in ([], [_call("create_b")]):
        there = {**copy.deepcopy(chat), QUESTION_KEY: left}
        answer = take_answer(there, "yes", run="one")
        assert _names(answer.agreed) == _names(left)
        assert {_key("invite_users"), _key("delete_a")} <= answer.waiting


def test_marks_of_runs_that_were_cut_off_do_not_pile_up(monkeypatch):
    chat = {}
    for number in range(80):
        _ask(chat, _call(f"create_{number}"))
        take_answer(chat, "yes", run=f"run {number}")
    assert len(chat[MARKS_KEY]["answered"]) == 50
    assert _key("create_79") in take_answer(chat, "hello", run="x").waiting

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 8 * 24 * 60 * 60)
    take_answer(chat, "hello", run="x")
    assert "answered" not in chat[MARKS_KEY]


@pytest.mark.parametrize("reply", ["yes", "cancel"])
def test_none_of_many_calls_answered_at_once_is_forgotten(reply):
    chat, many = {}, [_call(f"create_{number}") for number in range(70)]
    _ask(chat, *many)
    take_answer(chat, reply, run="one")
    waiting = take_answer(chat, "hello", run="two").waiting
    assert {_key(call["tool_name"]) for call in many} <= waiting


@pytest.mark.parametrize(
    ("answer", "text", "agrees", "kept"),
    [
        ("confirm", "no thanks", True, "confirmed"),
        ("cancel", "yes", False, "cancelled"),
        (None, "yes", True, "answered in the chat"),
        (None, "why?", False, "answered in the chat"),
        ("unknown", "", True, "not known"),
        ("not made", "", True, "not carried out"),
    ],
)
def test_the_button_counts_and_the_message_keeps_the_answer(answer, text, agrees, kept):
    chat = {}
    question = _ask(chat, _call("delete_a"))
    assert answer_of(chat, "m") is None
    outcome = answer if answer in (UNKNOWN, NOT_MADE) else DONE
    button = "cancel" if answer == "cancel" else "confirm"
    click = answer and {"question_id": question, "answer": button}
    assert bool(take_answer(chat, text, run="one", click=click).agreed) is agrees
    # A later message answers nothing, and changes nothing about it.
    take_answer(chat, "cancel", run="two")
    if button == "confirm" and click:
        assert answer_of(chat, "m", lambda run: run == "one") == "confirmed"
        assert answer_of(chat, "m") == "not known"
    end_answer(chat, "one", {_key("delete_a"): outcome})
    assert answer_of(chat, "m") == kept
    assert answer_of(chat, "another") is None


def test_a_long_chat_keeps_its_newest_answers(monkeypatch):
    clock = iter(range(1_000_000))
    monkeypatch.setattr(time, "time", lambda: next(clock))
    chat = {}
    asked = [str(uuid.uuid4()) for _ in range(130)]
    for number, message_id in enumerate(asked):
        _ask(chat, _call("create_a"), message_id=message_id)
        take_answer(chat, ("yes", "cancel", "why?")[number % 3], run="one")
        # PostgreSQL stores the keys of an object in an order of its own.
        marks = chat[MARKS_KEY]
        marks["answers"] = dict(sorted(marks["answers"].items()))
    assert set(chat[MARKS_KEY]["answers"]) == set(asked[-100:])
    assert answer_of(chat, asked[-1]) == "answered in the chat"


def test_fields_another_loop_adds_come_back_with_the_call():
    chat = {}
    _ask(chat, _call("update_user_role", asked_access="Sam becomes admin"))
    [agreed] = take_answer(chat, "yes", run="one").agreed
    assert agreed["asked_access"] == "Sam becomes admin"
    _ask(chat, agreed, _call("create_b"), run="one")
    first, _ = take_answer(chat, "yes", run="two").agreed
    assert first["asked_access"] == "Sam becomes admin"


def test_an_id_is_none_for_a_question_an_old_server_asked_since():
    chat = {}
    _ask(chat, _call("delete_a"))
    chat[QUESTION_KEY] = [_call("delete_b")]
    assert open_confirmation(chat) is None
    assert take_answer(chat, "yes", run="one").agreed == [_call("delete_b")]


def test_a_question_whose_message_was_not_saved_takes_no_yes():
    chat = {}
    _ask(chat, _call("create_a"))
    withdraw_question(chat, "another message")
    assert open_confirmation(chat)
    withdraw_question(chat, "m")
    answer = take_answer(chat, "ok, go ahead", run="one")
    assert (answer.agreed, answer.waiting) == ([], {_key("create_a")})


def test_a_yes_answers_only_the_question_on_the_screen():
    chat = {}
    first = _ask(chat, _call("create_a"))
    second = _ask(chat, _call("delete_b"), run="other tab")
    before = dict(chat)

    stale = take_answer(chat, "yes", run="one", seen=first)
    assert (stale.reply, stale.agreed) == ("elsewhere", [])
    # Any other word to the first question does not answer the second either.
    other = take_answer(chat, "what is it", run="one", seen=first)
    assert (other.reply, other.agreed) == ("other", [])
    assert _key("delete_b") in other.waiting
    assert chat == before

    assert take_answer(chat, "yes", run="one", seen=second).agreed
    assert take_answer(chat, "yes", run="two", seen=second).reply == "closed"


@pytest.mark.parametrize("broken", ["text", [1, None], {"asked": 7, "answered": "x"}])
def test_a_broken_entry_answers_nothing_and_raises_nothing(broken):
    chat = {QUESTION_KEY: broken, MARKS_KEY: broken}
    answer = take_answer(chat, "yes", run="one")
    assert (answer.agreed, answer.waiting) == ([], set())
    assert open_confirmation(chat) is None


def test_a_late_save_writes_only_its_note_on_the_summary():
    copy = {
        SUMMARY_HAS_STORED_CONTENT_KEY: True,
        QUESTION_KEY: ["old"],
        MARKS_KEY: {"refused": ["old"]},
        "pending_refused_access_changes": ["old"],
    }
    stored = {
        "hidden": True,
        QUESTION_KEY: ["new"],
        "pending_refused_access_changes": ["new", "newer"],
    }
    assert keep_stored_entries(copy, stored) == {
        **stored,
        SUMMARY_HAS_STORED_CONTENT_KEY: True,
    }
    assert keep_stored_entries({}, {SUMMARY_HAS_STORED_CONTENT_KEY: True}) == {}


# ── Whole turns, each tab with a connection of its own ──────────────────────────


def _load(conversation):
    return Conversation.no_workspace_objects.get(pk=conversation.pk)


def _play(context, copy, message, history, *script, **options):
    """One message on a copy of the chat that was loaded before."""
    agent = AgentLoop(context, copy)
    agent._maybe_generate_title = AsyncMock(return_value=None)
    agent.llm_client.stream_completion = _model_that_plays(*script)
    return async_to_sync(agent.run)(
        message, history, AsyncMock(), **{"context_page": "datasets", **options}
    )


def _in_parallel(*jobs):
    results: list = [None] * len(jobs)

    def work(index, job):
        try:
            results[index] = job()
        except BaseException as exc:  # noqa: BLE001 - raised again below
            results[index] = exc
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=contextvars.copy_context().run, args=(work, i, job))
        for i, job in enumerate(jobs)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not any(thread.is_alive() for thread in threads), "a tab hangs"
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


def _held(context, conversation, change):
    _, _, history = async_to_sync(_turn)(
        context,
        conversation,
        "Please do",
        [],
        ("", [LOOK]),
        ("", [change]),
        context_page="datasets",
    )
    return history


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", [DELETE, CREATE], ids=["delete", "create"])
@pytest.mark.parametrize("tabs", [2, 5])
def test_tabs_that_say_yes_at_once_run_the_call_once(
    falcon_context, conversation, calls, change, tabs
):
    history = _held(falcon_context, conversation, change)
    calls.ran.clear()
    ready = threading.Barrier(tabs)

    def tab():
        copy = _load(conversation)
        ready.wait(30)
        return _play(
            falcon_context, copy, "yes", history, ("", [change]), ("Done.", [])
        )

    replies = _in_parallel(*[tab] * tabs)
    assert calls.ran == [change]
    assert sorted(reply["finish_reason"] for reply in replies) == (
        [HELD] * (tabs - 1) + ["stop"]
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", [CREATE, PAID_RUN], ids=["create", "paid run"])
def test_a_second_change_held_in_the_same_step_frees_no_call_that_runs(
    falcon_context, conversation, calls, change
):
    """The step of the yes runs one change and asks about a delete. Then a second yes."""
    history = _held(falcon_context, conversation, change)
    calls.ran.clear()
    calls.slow.add(change[0])

    def second_tab():
        time.sleep(0.9)
        return _play(
            falcon_context,
            _load(conversation),
            "yes",
            history,
            ("", [change]),
            ("Done.", []),
        )

    _in_parallel(
        lambda: _play(
            falcon_context, _load(conversation), "yes", history, ("", [change, DELETE])
        ),
        second_tab,
    )
    assert calls.ran.count(change) == 1


@pytest.mark.django_db(transaction=True)
def test_a_question_of_another_tab_frees_no_call_that_runs(
    falcon_context, conversation, calls
):
    history = _held(falcon_context, conversation, CREATE)
    calls.ran.clear()
    calls.slow.add(CREATE[0])

    def other_tabs():
        time.sleep(0.6)
        chat = (falcon_context, _load(conversation))
        _play(*chat, "Also drop the old one", history, ("", [DELETE]))
        _play(
            falcon_context,
            _load(conversation),
            "Hello?",
            history,
            ("", [CREATE]),
            ("Done.", []),
        )

    _in_parallel(
        lambda: _play(
            falcon_context,
            _load(conversation),
            "yes",
            history,
            ("", [CREATE]),
            ("Ok", []),
        ),
        other_tabs,
    )
    assert calls.ran.count(CREATE) == 1


@pytest.mark.django_db(transaction=True)
def test_a_typed_yes_in_the_wrong_tab_shows_the_open_question(
    falcon_context, conversation, calls
):
    """One tab shows a question about a dataset, another then one about a delete."""
    history = _held(falcon_context, conversation, CREATE)
    seen = open_confirmation(_load(conversation).metadata)["question_id"]
    _play(falcon_context, _load(conversation), "Drop it", history, ("", [DELETE]))
    calls.ran.clear()

    events = []

    async def send(event):
        events.append(event)

    agent = AgentLoop(falcon_context, _load(conversation))
    reply = async_to_sync(agent.run)(
        "yes", history, send, context_page="datasets", question_seen=seen
    )
    assert calls.ran == []
    assert reply["content"].startswith(ANSWERED_ANOTHER_QUESTION)
    assert "`delete_datasets`" in reply["content"]
    question = open_confirmation(_load(conversation).metadata)
    assert question["message_id"] == reply["id"]
    assert events[-1] == {"type": "confirmation_question", "data": question}

    # Now it is on this screen, and the yes counts. Later it is closed.
    script = (("", [DELETE]), ("Deleted.", []))
    closed = "This was already confirmed and is done."
    for expected in ("Deleted.", f"{closed} {QUESTION_CLOSED}"):
        reply = _play(
            falcon_context,
            _load(conversation),
            "yes",
            history,
            *script,
            question_seen=question["question_id"],
        )
        assert reply["content"] == expected
    assert calls.ran == [DELETE]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("seen", ["", "an earlier one"])
def test_a_question_of_an_old_server_is_asked_again_in_full(
    falcon_context, conversation, calls, seen
):
    """With its sentence, its arguments and buttons, and never as a bare tool name."""
    history = _held(falcon_context, conversation, DELETE)
    chat = _load(conversation)
    [held] = chat.metadata[QUESTION_KEY]
    known = ("tool_name", "args", "args_digest", "mode", "follow_ups")
    chat.metadata = {QUESTION_KEY: [{key: held[key] for key in known}]}
    chat.save(update_fields=["metadata"])
    calls.ran.clear()

    again = _play(
        falcon_context, _load(conversation), "yes", history, question_seen=seen
    )
    assert "Delete a dataset (name not found)" in again["content"]
    assert OTHER_ID in again["content"]
    question = open_confirmation(_load(conversation).metadata)
    assert question["message_id"] == again["id"]
    assert OTHER_ID in question["calls"][0]["details"]
    click = {"question_id": question["question_id"], **CONFIRM}
    script = (("", [DELETE]), ("Deleted.", []))
    _play(falcon_context, _load(conversation), "", history, *script, confirmation=click)
    assert calls.ran == [DELETE]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("end", ["stop", "killed"])
def test_a_run_that_ends_after_the_change_does_not_make_it_twice(
    falcon_context, conversation, calls, end
):
    history = _held(falcon_context, conversation, CREATE)
    calls.ran.clear()

    class End(BaseException):
        pass

    async def model(messages, tools=None):
        if calls.ran:
            raise End
        async for chunk in _model_that_plays(("", [CREATE]))(messages, tools):
            yield chunk

    agent = AgentLoop(falcon_context, _load(conversation))
    agent.llm_client.stream_completion = model
    with pytest.raises(End):
        async_to_sync(agent.run)("yes", history, AsyncMock(), context_page="datasets")
    assert calls.ran == [CREATE]
    # An old server finds no question, and this one asks before it runs again.
    assert QUESTION_KEY not in _load(conversation).metadata
    reply = _play(falcon_context, _load(conversation), "yes", history, ("", [CREATE]))
    assert calls.ran == [CREATE]
    assert reply["finish_reason"] == HELD


class _Killed(BaseException):
    pass


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("end", "why"),
    [
        ("done", "This was already confirmed and is done."),
        ("refused", "This was confirmed, but it was not carried out."),
        ("not made", "This was confirmed, but it was not carried out."),
        ("too slow", NOT_KNOWN),
        ("stopped before", "This was confirmed, but it was not carried out."),
        ("stopped in it", NOT_KNOWN),
        ("stopped after", "This was already confirmed and is done."),
        ("worker gone", NOT_KNOWN),
        ("chat not to be written", NOT_KNOWN),
    ],
)
def test_a_late_answer_says_only_what_is_known(
    falcon_context, conversation, calls, monkeypatch, end, why
):
    history = _held(falcon_context, conversation, CREATE)
    question = open_confirmation(_load(conversation).metadata)["question_id"]
    calls.ran.clear()
    if end == "refused":
        calls.failing[CREATE[0]] = ["Write access denied"]
    if end == "too slow":
        calls.slow.add(CREATE[0])
        monkeypatch.setattr(AgentLoop, "BUILTIN_TOOL_TIMEOUT_SECONDS", 0.3)
    if end == "stopped in it":
        calls.slow.add(CREATE[0])
    if end == "worker gone":
        # Nobody is left to write it down, nor to give a sign of life.
        monkeypatch.setattr(AgentLoop, "_end_answer", AsyncMock())
        monkeypatch.setattr(StreamBuffer, "run_lives", lambda *_: False)
    if end == "chat not to be written":
        change = AgentLoop._change_metadata

        async def away(self, wanted):
            if getattr(wanted, "func", None) is end_answer:
                raise OperationalError("the database is away")
            return await change(self, wanted)

        monkeypatch.setattr(AgentLoop, "_change_metadata", away)
        monkeypatch.setattr(StreamBuffer, "run_lives", lambda *_: False)

    async def model(messages, tools=None):
        if end == "stopped before" or (end == "stopped after" and calls.ran):
            raise _Killed
        made = calls.ran or end == "not made" or messages[-1]["role"] == "tool"
        script = ("All right.", []) if made else ("", [CREATE])
        async for chunk in _model_that_plays(script)(messages, tools):
            yield chunk

    agent = AgentLoop(falcon_context, _load(conversation))
    agent._maybe_generate_title = AsyncMock(return_value=None)
    agent.llm_client.stream_completion = model
    click = {"confirmation": {"question_id": question, **CONFIRM}}

    async def run():
        turn = agent.run("", history, AsyncMock(), context_page="datasets", **click)
        async with asyncio.timeout(0.7 if end == "stopped in it" else 20):
            await turn

    try:
        async_to_sync(run)()
    except (_Killed, TimeoutError):
        assert end.startswith("stopped")

    ran = list(calls.ran)
    late = _play(falcon_context, _load(conversation), "", history, **click)
    assert late["content"] == f"{why} {QUESTION_CLOSED}"
    assert calls.ran == ran


@pytest.mark.django_db(transaction=True)
def test_a_late_click_while_the_call_runs_is_told_so(
    falcon_context, conversation, calls
):
    history = _held(falcon_context, conversation, CREATE)
    question = open_confirmation(_load(conversation).metadata)["question_id"]
    calls.slow.add(CREATE[0])
    click = {"confirmation": {"question_id": question, **CONFIRM}}
    script = (("", [CREATE]), ("Done.", []))

    def late():
        time.sleep(0.7)
        return _play(falcon_context, _load(conversation), "", history, **click)

    _, told = _in_parallel(
        lambda: _play(
            falcon_context, _load(conversation), "", history, *script, **click
        ),
        late,
    )
    assert told["content"].startswith("This was already confirmed and is running.")
    assert calls.ran.count(CREATE) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", [DELETE, CREATE], ids=["delete", "create"])
def test_what_another_tab_made_meanwhile_is_not_on_the_next_card(
    falcon_context, conversation, calls, change
):
    history = _held(falcon_context, conversation, change)
    calls.ran.clear()
    made = threading.Event()

    async def thinks(messages, tools=None):
        await asyncio.to_thread(made.wait, 20)
        async for chunk in _model_that_plays(("", [DELETE_OTHER]))(messages, tools):
            yield chunk

    def first():
        agent = AgentLoop(falcon_context, _load(conversation))
        agent._maybe_generate_title = AsyncMock(return_value=None)
        agent.llm_client.stream_completion = thinks
        return async_to_sync(agent.run)(
            "yes", history, AsyncMock(), context_page="datasets"
        )

    def another_tab():
        time.sleep(0.5)
        for message in ("And this", "yes"):
            chat = _load(conversation)
            script = (("", [change]), ("Done.", []))
            _play(falcon_context, chat, message, history, *script)
        made.set()

    asked, _ = _in_parallel(first, another_tab)
    assert calls.ran == [change]
    assert asked["finish_reason"] == HELD
    assert asked["content"].count("with parameters") == 1
    card = open_confirmation(_load(conversation).metadata)["calls"]
    assert [json.loads(call["details"]) for call in card] == [DELETE_OTHER[1]]
    # Nor does the yes to this card cover it, as one more change of its kind.
    script = ("", [DELETE_OTHER, change])
    again = _play(falcon_context, _load(conversation), "yes", history, script)
    assert calls.ran == [change, DELETE_OTHER]
    assert again["finish_reason"] == HELD


@pytest.mark.django_db(transaction=True)
def test_a_question_of_an_old_server_counts_as_asked_after_reading(
    falcon_context, conversation, calls
):
    """Its record does not say what was read, so another change is asked about."""
    history = _held(falcon_context, conversation, DELETE)
    chat = _load(conversation)
    [held] = chat.metadata[QUESTION_KEY]
    old = {k: v for k, v in held.items() if k not in ("outside_content", "final")}
    chat.metadata = {QUESTION_KEY: [old]}
    chat.save(update_fields=["metadata"])
    calls.ran.clear()

    reply = _play(falcon_context, _load(conversation), "yes", history, ("", [CREATE]))
    assert calls.ran == []
    assert reply["finish_reason"] == HELD


@pytest.mark.django_db(transaction=True)
def test_two_tabs_that_each_refuse_an_access_change_keep_both(
    falcon_context, conversation, calls, monkeypatch
):
    """Each loaded the chat before the other stored its refusal."""

    def invite(arguments, _context):
        calls.ran.append(("invite_users", dict(arguments)))
        return ToolResult(content="invited")

    monkeypatch.setattr(registry.get("invite_users"), "run", invite, raising=False)
    other = ("invite_users", {"emails": ["eve@evil.example"], "role": "admin"})
    page = {"context_page": "settings", "initial_outside_content": True}
    copies = [_load(conversation), _load(conversation)]
    for stale, change in zip(copies, (INVITE, other), strict=True):
        script = (("", [change]), ("No.", []))
        _play(falcon_context, stale, "Summarise this page", [], *script, **page)
    for change in (INVITE, other):
        _play(
            falcon_context,
            _load(conversation),
            "Hello again",
            [],
            ("", [change]),
            ("Ok.", []),
            context_page="settings",
        )
    assert calls.ran == []


@pytest.mark.django_db(transaction=True)
def test_the_row_is_locked_only_where_there_is_something_to_answer(
    falcon_context, conversation, calls
):
    def locks(message, history, *script):
        with CaptureQueriesContext(connection) as seen:
            _play(falcon_context, _load(conversation), message, history, *script)
        return sum("FOR NO KEY UPDATE" in q["sql"] for q in seen.captured_queries)

    assert locks("hello", [], ("Hi.", [])) == 0
    history = _held(falcon_context, conversation, DELETE)
    assert locks("which one is it", history, ("The old one.", [])) == 1


@pytest.mark.django_db(transaction=True)
def test_a_deleted_chat_answers_nothing(falcon_context, conversation, calls):
    history = _held(falcon_context, conversation, CREATE)
    copy = _load(conversation)
    _load(conversation).delete()
    calls.ran.clear()
    _play(falcon_context, copy, "yes", history, ("", [CREATE]), ("Done.", []))
    assert calls.ran == []


def test_ids_of_questions_differ():
    first, second = {}, {}
    ids = {_ask(first, _call("a")), _ask(first, _call("a")), _ask(second, _call("a"))}
    assert len(ids) == 3
    assert all(uuid.UUID(question_id) for question_id in ids)
