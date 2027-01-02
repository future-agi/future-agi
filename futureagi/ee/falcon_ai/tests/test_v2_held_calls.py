"""The rules for a yes, played once more on the v2 host.

These are the tests of the legacy loop. Where a v2 run asks more than that loop, its own
rules decide, and ``test_v2_write_holds.py`` tests them.
"""
# The tests and fixtures are imported to be collected here.
# ruff: noqa: F401, F811

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_tools.registry import registry
from ee.falcon_ai import consumers
from ee.falcon_ai.agent import AgentLoop, _outcome
from ee.falcon_ai.models import Message
from ee.falcon_ai.tests.test_a_yes_in_the_users_own_words import (
    calls,
    chat,
    licensed_features,
    played,
    sam,
    scope_no_egress,
    scope_state,
    test_a_built_in_skill_alone_works_without_a_question_as_before,
    test_a_changed_wish_is_asked_about_with_what_it_is_now,
    test_a_click_agrees_whatever_the_text_beside_it_says,
    test_a_click_on_a_question_that_is_not_open_runs_nothing,
    test_a_click_on_cancel_holds_the_call,
    test_a_click_that_cannot_be_read_is_no_typed_yes,
    test_a_delete_waits_for_a_reply_that_is_a_yes,
    test_a_question_that_a_stop_kept_from_the_screen_takes_no_yes,
    test_a_question_that_could_not_be_saved_takes_no_yes,
    test_a_refusal_in_any_words_keeps_every_kind_of_change_held,
    test_a_reply_saved_late_does_not_bring_an_answered_question_back,
    test_a_second_yes_while_the_call_runs_does_not_run_it_again,
    test_a_typed_order_to_search_needs_no_question,
    test_a_typed_yes_names_the_question_on_its_screen,
    test_a_yes_covers_no_other_change_the_turn_begins_with,
    test_a_yes_that_picks_one_of_several_calls_is_asked_again,
    test_a_yes_to_both_is_used_once,
    test_a_yes_to_the_question_makes_the_access_change_once,
    test_after_a_reload_the_message_still_knows_its_answer,
    test_an_access_change_nobody_spoke_of_is_not_offered,
    test_an_order_is_asked_about_and_never_refused,
    test_any_other_reply_ends_both,
    test_connectors_and_spending_read_the_yes_alike,
    test_one_question_answered_in_two_tabs_runs_the_call_once,
    test_one_yes_covers_all_searches_of_the_request,
    test_the_name_of_a_skill_answers_no_question,
    test_the_name_of_a_skill_orders_no_access_change,
    test_the_name_of_a_skill_picks_no_mode_and_no_page,
    test_the_question_comes_with_what_its_buttons_need,
    test_two_clicks_on_one_question_run_the_call_once,
    test_what_ran_is_not_asked_about_again,
    test_what_was_agreed_to_and_did_not_run_is_part_of_the_next_question,
    test_words_of_a_file_lift_no_hold,
)
from ee.falcon_ai.tests.test_held_calls_state import (
    test_a_question_of_an_old_server_counts_as_asked_after_reading,
    test_a_question_of_an_old_server_is_asked_again_in_full,
    test_a_question_of_another_tab_frees_no_call_that_runs,
    test_a_run_that_ends_after_the_change_does_not_make_it_twice,
    test_a_second_change_held_in_the_same_step_frees_no_call_that_runs,
    test_a_typed_yes_in_the_wrong_tab_shows_the_open_question,
    test_tabs_that_say_yes_at_once_run_the_call_once,
    test_two_tabs_that_each_refuse_an_access_change_keep_both,
)
from ee.falcon_ai.tests.test_one_question_per_request import _turn
from ee.falcon_ai.tests.test_v2_turn import V2


@pytest.mark.parametrize(
    ("category", "answer", "is_error", "known"),
    [
        ("datasets", "Created", False, "done"),
        ("datasets", "Write access denied", True, "not made"),
        ("datasets", "Tool 'x' timed out after 30s", True, "unknown"),
        (
            "datasets",
            "The database failed, so its outcome is unknown.",
            True,
            "unknown",
        ),
        # Only our own sentences say that a connected app has done nothing.
        ("mcp_external", "Sent", False, "done"),
        ("mcp_external", "'x' was not run. Access has ended.", True, "not made"),
        ("mcp_external", "Created 5 of 10, over your limit", True, "unknown"),
        ("mcp_external", '{"ok": false, "created": 5}', False, "unknown"),
    ],
)
def test_what_is_known_of_a_call(category, answer, is_error, known):
    call = {"tool_name": "x", "tool": SimpleNamespace(category=category)}
    assert _outcome(call, answer, is_error) == known


@pytest.mark.parametrize(
    ("name", "covered"), [("create_dataset", True), ("save_memory", False)]
)
def test_a_yes_to_another_question_covers_no_memory(name, covered):
    """What a memory replaces must have been shown."""
    loop = AgentLoop.__new__(AgentLoop)
    loop._confirmed_changes = {name}
    turn = SimpleNamespace(host=SimpleNamespace(on_page=lambda tool: True))
    assert loop._answer_covers(turn, registry.get(name), {}) is covered


@pytest.fixture(autouse=True)
def _on_the_v2_host(monkeypatch):
    monkeypatch.setattr(AgentLoop, "engine_choice", V2)
    monkeypatch.setattr(consumers, "resolve_engine", lambda *_: V2)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_these_turns_run_on_the_v2_host(
    falcon_context, conversation, played, chat
):
    reply, _, _ = await _turn(falcon_context, conversation, "Hello", [], ("Hi.", []))
    assert reply["run_info"]["engine"] == V2.name
    await chat.send("Hello", ("Hi.", []))
    said = await Message.no_workspace_objects.filter(
        conversation=chat.harness.conversation, role="assistant"
    ).alast()
    assert said.run_info["engine"] == V2.name
