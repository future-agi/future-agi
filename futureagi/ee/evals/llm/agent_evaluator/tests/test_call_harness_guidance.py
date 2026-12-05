"""Which guidance the evaluator gets for a loaded call: the harness parts only when the call carries `harness`."""

import pytest

from ee.evals.llm.agent_evaluator import prompts
from ee.evals.llm.agent_evaluator.prompts import (
    CONTEXT_REF_BY_ROOT,
    EXPLICIT_PATH_BY_ROOT,
    HARNESS_CALL_PATH,
    HARNESS_CALL_REF,
    TRAVERSAL_BY_ROOT,
    context_reference,
    explicit_path,
    traversal,
)

HARNESS_CALL = {
    "id": "c1",
    "status": "completed",
    "harness": {
        "scenario": {"key": "refund", "expected_outcome": "issues the refund"},
        "sub_goals": ["looks_up_order"],
        "tool_calls": [{"name": "get_order", "ok": True}],
    },
}
PLAIN_CALL = {"id": "c2", "status": "completed", "call_summary": "asked about an order"}

BUILDERS = (
    (context_reference, CONTEXT_REF_BY_ROOT, HARNESS_CALL_REF),
    (traversal, TRAVERSAL_BY_ROOT, HARNESS_CALL_PATH),
    (explicit_path, EXPLICIT_PATH_BY_ROOT, HARNESS_CALL_PATH),
)


@pytest.mark.parametrize("build, table, harness_part", BUILDERS)
def test_harness_call_gets_the_root_text_then_the_harness_part(
    build, table, harness_part
):
    assert build("call", HARNESS_CALL) == table["call"] + harness_part


@pytest.mark.parametrize("build, table, harness_part", BUILDERS)
@pytest.mark.parametrize(
    "data",
    [
        PLAIN_CALL,
        None,
        {"harness": None},
        {"harness": {}},
        {"harness": "text"},
        ["harness"],
    ],
)
def test_call_without_a_harness_block_gets_only_the_root_text(
    build, table, harness_part, data
):
    assert build("call", data) == table["call"]


@pytest.mark.parametrize("build, table, harness_part", BUILDERS)
@pytest.mark.parametrize("root", ["span", "row"])
def test_other_roots_never_get_the_harness_part_even_with_a_harness_key(
    build, table, harness_part, root
):
    if root not in table:
        pytest.skip(f"{root} has no entry in this table")
    assert build(root, HARNESS_CALL) == table[root]


def test_every_root_the_evaluator_loads_has_a_reference_and_a_traversal():
    from ee.evals.llm.agent_evaluator.evaluator import _AUTO_CONTEXT_ROOTS

    for root in _AUTO_CONTEXT_ROOTS:
        assert context_reference(root, None) == CONTEXT_REF_BY_ROOT[root]
        assert traversal(root, None) == TRAVERSAL_BY_ROOT[root]


def _scaffolding_sent(call_context, rule_prompt="Judge the reply: {{output}}"):
    """The tool scaffolding AgentEvaluator hands its agent for one eval with call_context on."""
    from unittest.mock import patch

    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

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
        sent["scaffolding"] = kwargs["tool_scaffolding"]
        return "agent result"

    with (
        patch.object(AgentEvaluator, "_run_agent", side_effect=capture),
        patch.object(AgentEvaluator, "_build_result", return_value="built"),
        patch("ai_tools.tools.web.trace_explorer.load_context_data"),
    ):
        result = evaluator._evaluate(
            False,
            output="the agent said done",
            required_keys=["output"],
            call_context=call_context,
        )
    assert result == "built"
    return sent["scaffolding"]


@pytest.mark.parametrize(
    "rule_prompt",
    ["Judge the reply: {{output}}", "Judge the call: {{call}} and {{output}}"],
)
def test_the_evaluator_sends_the_harness_guidance_for_a_harness_call(rule_prompt):
    sent = _scaffolding_sent(HARNESS_CALL, rule_prompt)
    assert HARNESS_CALL_REF in sent
    assert HARNESS_CALL_PATH in sent
    assert CONTEXT_REF_BY_ROOT["call"] in sent


@pytest.mark.parametrize(
    "rule_prompt",
    ["Judge the reply: {{output}}", "Judge the call: {{call}} and {{output}}"],
)
def test_the_evaluator_sends_no_harness_guidance_for_another_call(rule_prompt):
    sent = _scaffolding_sent(PLAIN_CALL, rule_prompt)
    assert HARNESS_CALL_REF not in sent
    assert HARNESS_CALL_PATH not in sent
    assert CONTEXT_REF_BY_ROOT["call"] in sent


def test_harness_parts_are_plain_constants_not_built_from_the_call():
    # The guidance never carries anything read from the call (no verdicts, no values): the same call with
    # different contents gets the same text.
    other = {
        "harness": {
            "scenario": {"expected_outcome": "something else"},
            "sub_goals": ["x", "y"],
        }
    }
    for build, _table, _ in BUILDERS:
        assert build("call", other) == build("call", HARNESS_CALL)
    assert isinstance(prompts.HARNESS_CALL_REF, str) and isinstance(
        prompts.HARNESS_CALL_PATH, str
    )


@pytest.mark.parametrize(
    "roots, span_shaped",
    [
        ({"call"}, False),
        ({"row"}, False),
        ({"call", "row"}, False),
        ({"span"}, True),
        ({"trace"}, True),
        ({"session"}, True),
        ({"call", "trace"}, True),
    ],
)
def test_the_tool_header_is_the_span_one_only_when_a_span_shaped_root_is_loaded(
    roots, span_shaped
):
    expected = prompts.SPAN_TOOL_HEADER if span_shaped else prompts.CONTEXT_TOOL_HEADER

    assert prompts.explore_tool_header_template(roots) is expected
    assert prompts.explore_tool_header("e1", roots) == expected.format(eval_id="e1")
