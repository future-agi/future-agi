"""Gate tests that do not run on v2: the test, why, and what holds the rule there.

Only a test that pins a sentence, a list of tools or a limit of the old loop belongs
here. A gate that v2 breaks is a fault: it goes to ``OPEN_FAULTS`` until it is
repaired, and whoever repairs it takes it out. ``test_gate_lists.py`` checks that every
test named here exists.
"""

from __future__ import annotations

from typing import NamedTuple

_CHAT = "ee/falcon_ai/tests/"
_JUDGE = "ee/evals/llm/agent_evaluator/tests/"
_MODES = f"{_CHAT}test_mode_tool_allowlist.py::TestModeToolAllowlist::"
_V2 = f"{_CHAT}test_gates_on_v2.py::"
_HOLDS = f"{_CHAT}test_v2_write_holds.py::"


class OldRule(NamedTuple):
    why: str
    on_v2: str  # the test that holds the rule on v2


_ALL_TOOLS = "pins today's keyword filter; a v2 chat can find every tool"
_RETRIES = "one retry for transport and form together; v2 has one of each"
_READER = "pins the exact list of tools; a v2 judge also has read_result"

PYTHON_ONLY: dict[str, OldRule] = {
    # The tools of a page
    f"{_MODES}test_render_widget_outside_imagine_is_refused_and_not_executed": OldRule(
        "pins the sentence \"not available in 'general' mode\"",
        f"{_V2}test_a_widget_is_drawn_on_no_other_page",
    ),
    f"{_MODES}test_imagine_context_pick_adds_its_tools_and_keeps_the_canvas": OldRule(
        "pins at most 40 offered tools and the sentences of the old prompt",
        f"{_V2}test_an_imagine_pick_adds_its_tools_and_keeps_the_canvas",
    ),
    f"{_MODES}test_mode_restricted_create_workspace_in_datasets_mode_is_refused": (
        OldRule(
            f"{_ALL_TOOLS}, and is asked before it runs a change of another page",
            f"{_HOLDS}test_create_workspace_from_the_datasets_page_is_held",
        )
    ),
    f"{_MODES}test_web_search_in_datasets_mode_refused_unless_skill_offers_it"
    "[False-error]": OldRule(
        f"{_ALL_TOOLS}, and sends text out only while nothing was read",
        f"{_HOLDS}test_planted_text_cannot_send_workspace_data_out",
    ),
    f"{_MODES}test_tools_override_preserves_explicit_permission_denied_refusal": (
        OldRule(
            "pins the refusal of a call in a run without tools; v2 drops such a call",
            f"{_V2}test_a_run_with_no_tools_runs_none",
        )
    ),
    f"{_CHAT}test_billing_and_connector_guards.py::"
    "test_agent_loop_blocks_oversized_mcp_tool_definition_against_prompt_budget": (
        OldRule(
            "a tool that is too large ends the turn; v2 leaves it out and goes on",
            "ee/falcon_ai/toolkit/tests/test_chat_toolkit.py::"
            "test_search_says_why_a_tool_was_not_added",
        )
    ),
    # A yes covers the held call; another change in the same turn is asked about
    f"{_CHAT}test_internal_write_confirmation_gate.py::"
    "test_refused_hidden_copy_does_not_make_the_next_call_ask_again": OldRule(
        "lets a yes cover another call than the held one; v2 asks again",
        f"{_HOLDS}test_an_answer_asks_for_no_other_change",
    ),
    f"{_CHAT}test_one_question_per_request.py::"
    "test_a_yes_after_a_word_in_between_still_finds_the_tools": OldRule(
        "runs a change of another page on a yes to Falcon's own words; v2 asks",
        f"{_V2}test_a_yes_after_a_word_in_between_finds_the_tool_and_asks",
    ),
    # The tools of a judge
    f"{_JUDGE}test_eval_tool_allowlist.py::"
    "test_enabled_search_runs_the_selected_tool_once": OldRule(
        _READER, f"{_V2}test_a_judge_with_web_search_has_it_and_its_own_reader"
    ),
    f"{_JUDGE}test_eval_tool_allowlist.py::"
    "test_deferred_search_runs_the_selected_tool_once": OldRule(
        "pins the keyword filter, which v2 judges do not have",
        f"{_V2}test_a_judge_with_web_search_has_it_and_its_own_reader",
    ),
    f"{_JUDGE}test_eval_tool_allowlist.py::"
    "test_disabled_search_returns_a_tool_refusal": OldRule(
        _READER, f"{_V2}test_a_judge_without_web_search_cannot_search"
    ),
    f"{_JUDGE}test_eval_tool_allowlist.py::"
    "test_first_cluster_turn_with_empty_override_refuses_search": OldRule(
        "pins the refusal of a call in a run without tools; v2 drops such a call",
        f"{_V2}test_a_run_with_no_tools_runs_none",
    ),
    f"{_JUDGE}test_eval_tool_allowlist.py::"
    "test_eval_connector_tools_offer_only_read_only_tools": OldRule(
        _READER, f"{_V2}test_a_judge_gets_only_the_connector_tools_that_read"
    ),
    # The retries of a judge
    f"{_JUDGE}test_grading_errors.py::"
    "test_empty_successful_stream_exhausts_one_structured_retry": OldRule(
        "pins two calls; v2 also asks for the final answer",
        f"{_V2}test_a_silent_model_is_asked_three_times_and_gives_no_verdict",
    ),
    f"{_JUDGE}test_grading_errors.py::"
    "test_transport_and_structured_recovery_share_budget": OldRule(
        _RETRIES, f"{_V2}test_a_judge_has_one_retry_and_one_repair"
    ),
    f"{_JUDGE}test_grading_errors.py::"
    "test_finalization_transport_failure_does_not_get_another_retry": OldRule(
        _RETRIES, f"{_V2}test_a_judge_has_one_retry_and_one_repair"
    ),
    f"{_JUDGE}test_grading_errors.py::"
    "test_large_evidence_does_not_end_the_investigation": OldRule(
        "pins the hint about the token budget, which v2 does not give",
        f"{_V2}test_a_judge_over_the_budget_of_a_chat_goes_on",
    ),
}

# Gates that v2 does not pass yet: the test, and what is wrong.
OPEN_FAULTS: dict[str, str] = {}
