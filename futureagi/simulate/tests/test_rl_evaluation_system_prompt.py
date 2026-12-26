"""The system prompt of a held-out policy evaluation: the environment's agent brief leads it when
the sandbox serves one, exactly as agent-learning-kit's trainer adapter builds the training prompt."""

from simulate.services.rl_test_trials import (
    CORPUS_SYSTEM_PROMPT,
    DEFAULT_PROMPT,
    system_prompt_for,
)

BRIEF = "You are the clinic front desk. Verify the patient first.\n\nThe systems' clock reads 2026-10-26T09:00:00Z."
HOW = DEFAULT_PROMPT.format(
    speech_line="Speak to the customer only by calling say. ",
    terminal="end_conversation",
)


def _prompt(agent_prompt=None, listing=None, *, speech="say", terminal_arg=None):
    return system_prompt_for(
        agent_prompt,
        listing or {},
        speech=speech,
        terminal="end_conversation",
        terminal_arg=terminal_arg,
    )


def test_the_agent_brief_leads_the_evaluation_prompt():
    assert _prompt(listing={"agent_brief": BRIEF}) == f"{BRIEF}\n\n{HOW}"


def test_an_environment_without_a_brief_keeps_the_generic_prompt():
    assert _prompt() == HOW
    assert _prompt(listing={"agent_brief": "  "}) == HOW
    assert _prompt(listing={"agent_brief": None}) == HOW


def test_the_callers_own_prompt_is_never_replaced():
    assert _prompt("mine", {"agent_brief": BRIEF}) == "mine"


def test_a_corpus_episode_keeps_its_own_instruction_after_the_brief():
    corpus = _prompt(listing={"agent_brief": BRIEF}, speech=None, terminal_arg="answer")
    assert corpus == f"{BRIEF}\n\n{CORPUS_SYSTEM_PROMPT}"
    assert _prompt(speech=None, terminal_arg="answer") == CORPUS_SYSTEM_PROMPT


def test_the_generic_lines_are_the_ones_the_kit_trains_under():
    """agent-learning-kit pins the same two strings (``DEFAULT_EVAL_SYSTEM_PROMPT`` in its trainer
    adapter, ``CORPUS_SYSTEM_PROMPT`` in its trainer SDK); change them together."""
    assert DEFAULT_PROMPT == (
        "You are an agent helping a customer. Use the tools to act. {speech_line}"
        "When the conversation is over, call {terminal}."
    )
    assert CORPUS_SYSTEM_PROMPT == (
        "Follow the instructions in the prompt carefully and provide your final answer directly."
    )


def test_the_corpus_line_is_chosen_as_the_kit_chooses_it():
    """The kit's ``_tool_use_prompt`` pins the same four cases: the corpus line only for an episode
    that takes its answer in the terminal call and has nobody to speak to."""
    silent = DEFAULT_PROMPT.format(speech_line="", terminal="end_conversation")
    assert _prompt(speech=None, terminal_arg="answer") == CORPUS_SYSTEM_PROMPT
    assert _prompt(speech="say", terminal_arg="answer") == HOW
    assert _prompt(speech="say", terminal_arg=None) == HOW
    assert _prompt(speech=None, terminal_arg=None) == silent
