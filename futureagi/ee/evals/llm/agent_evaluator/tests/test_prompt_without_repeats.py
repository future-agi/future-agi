"""The evaluator's prompt says each thing once and only names tools the loaded context supports.

A value the template places is not repeated, shortened, in the input data section; a call or row eval is not told
to drill into spans it does not have.
"""

from unittest.mock import patch

import pytest

from ee.evals.llm.agent_evaluator import prompts
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator, _template_shows

DATA_HEADER = "--- Input Data ---"


@pytest.mark.parametrize(
    "template, key, shown",
    [
        ("Judge {{output}}", "output", True),
        ("Judge {{ output }}", "output", True),
        ("Judge {{Field Name}}", "Field Name", True),
        # Uses that may show part of the value, or none of it.
        ("Judge {{output.text}}", "output", False),
        ("Judge {{output | upper}}", "output", False),
        ("Judge {{output|length}}", "output", False),
        ("Judge {{ output[0] }}", "output", False),
        ("{% if output %}Use the provided output.{% endif %}", "output", False),
        ("{% set n = output %}{{n}}", "output", False),
        # A template with blocks may skip a bare placement.
        ("{% if flag %}{{output}}{% endif %}", "output", False),
        ("Judge the reply", "output", False),
        ("Judge {{output_extra}}", "output", False),
        ("Judge {{row.output}}", "output", False),
        ("", "output", False),
    ],
)
def test_template_shows_only_a_bare_whole_placement(template, key, shown):
    assert _template_shows(template, key) is shown


@pytest.mark.parametrize(
    "template",
    [
        "Judge {{output|length}}",
        "{% if output %}Use it.{% endif %}",
        "Judge {{ output.score }}",
    ],
)
def test_a_value_the_template_only_refers_to_is_still_listed(template):
    rendered = _rendered(template, output="the full reply")

    assert DATA_HEADER in rendered
    assert "the full reply" in rendered


def _rendered(template, **values):
    evaluator = AgentEvaluator(rule_prompt=template, model="turing_large")
    return evaluator._render_prompt(list(values), dict(values))


def test_a_value_the_template_places_is_not_repeated():
    rendered = _rendered(
        "Input: {{input}}\nOutput: {{output}}", input="ask " * 300, output="reply"
    )

    assert DATA_HEADER not in rendered
    assert rendered.count("reply") == 1


def test_a_value_the_template_does_not_place_is_still_listed_once():
    rendered = _rendered(
        "Judge the output: {{output}}", input="the question", output="reply"
    )

    assert DATA_HEADER in rendered
    assert rendered.count("the question") == 1
    assert rendered.count("reply") == 1


def test_a_missing_optional_value_is_still_named_as_not_provided():
    evaluator = AgentEvaluator(
        rule_prompt="Judge {{output}} given {{context}}", model="turing_large"
    )
    rendered = evaluator._render_prompt(
        ["output", "context"], {"output": "reply"}, optional_keys=["context"]
    )

    assert DATA_HEADER in rendered
    assert "<context>" in rendered
    assert "<output>" not in rendered


@pytest.mark.parametrize(
    "roots, span_shaped",
    [
        ({"call"}, False),
        ({"row"}, False),
        ({"call", "row"}, False),
        ({"trace"}, True),
        ({"span", "call"}, True),
        ({"session"}, True),
    ],
)
def test_menu_and_mandate_follow_the_loaded_roots(roots, span_shaped):
    menu = prompts.explore_actions_menu(roots)
    mandate = prompts.exploration_mandate(roots)

    assert (menu == prompts.EXPLORE_TRACE_ACTIONS_MENU) is span_shaped
    assert (mandate == prompts.SPAN_EXPLORATION_MANDATE) is span_shaped


def test_unknown_roots_keep_the_span_mandate():
    assert prompts.exploration_mandate(None) == prompts.SPAN_EXPLORATION_MANDATE


CALL = {"id": "c1", "status": "completed", "harness": {"sub_goals": ["looks_up_order"]}}


def _sent(rule_prompt):
    evaluator = AgentEvaluator(
        rule_prompt=rule_prompt,
        model="turing_large",
        output_type="Pass/Fail",
        organization_id="org-1",
        workspace_id="ws-1",
        data_injection={"call_context": True},
    )
    sent = {}

    def capture(*args, **kwargs):
        sent.update(kwargs)
        return "agent result"

    with (
        patch.object(AgentEvaluator, "_run_agent", side_effect=capture),
        patch.object(AgentEvaluator, "_build_result", return_value="built"),
        patch("ai_tools.tools.web.trace_explorer.load_context_data"),
    ):
        evaluator._evaluate(
            False, output="done", required_keys=["output"], call_context=CALL
        )
    sent["eval_id"] = evaluator._current_eval_id
    return sent


@pytest.mark.parametrize(
    "rule_prompt",
    ["Judge the reply: {{output}}", "Judge the call: {{call}} and {{output}}"],
)
def test_a_call_eval_is_never_sent_the_span_menu_and_names_its_roots(rule_prompt):
    sent = _sent(rule_prompt)

    assert sent["context_roots"] == {"call"}
    assert prompts.EXPLORE_TRACE_ACTIONS_MENU not in sent["tool_scaffolding"]
    eval_id = sent["eval_id"]
    assert (
        prompts.SPAN_TOOL_HEADER.format(eval_id=eval_id) not in sent["tool_scaffolding"]
    )
    assert (
        prompts.CONTEXT_ACTIONS_MENU in sent["tool_scaffolding"]
        or prompts.CONTEXT_TOOL_HEADER.format(eval_id=eval_id)
        in sent["tool_scaffolding"]
    )


class _Seen(Exception):
    """Stops the agent loop once the system prompt it was given is recorded."""


@pytest.mark.parametrize(
    "roots, expected",
    [
        ({"call"}, prompts.CONTEXT_EXPLORATION_MANDATE),
        (None, prompts.SPAN_EXPLORATION_MANDATE),
    ],
)
def test_the_mandate_sent_to_the_agent_follows_its_roots(roots, expected):
    from ee.evals.llm.agent_evaluator.evaluator import GradingError
    from ee.falcon_ai.agent import AgentLoop

    seen = {}

    async def fake_run(self, *args, **kwargs):
        seen["system"] = kwargs.get("system_prompt_override")
        raise _Seen

    evaluator = AgentEvaluator(
        rule_prompt="Judge {{output}}", model="gpt-4o", output_type="Pass/Fail"
    )
    evaluator._current_eval_id = "e1"
    with patch.object(AgentLoop, "run", fake_run), pytest.raises(GradingError):
        evaluator._run_agent(
            "Judge done", tool_scaffolding="## scaffold\n", context_roots=roots
        )

    assert seen["system"].endswith(expected)
