"""Which guidance the evaluator gets for a loaded call: the harness parts only for the server-built context of a
hosted call. The same keys in plain JSON from any caller get the root text."""

import pytest

from common.utils.data_injection import HostedCallContext
from ee.evals.llm.agent_evaluator.prompts import (
    CONTEXT_REF_BY_ROOT,
    EXPLICIT_PATH_BY_ROOT,
    HARNESS_CALL_PATH,
    HARNESS_CALL_REF,
    HOSTED_CALL_EXPLICIT_PATH,
    HOSTED_CALL_REF,
    HOSTED_CALL_TRAVERSAL,
    TRAVERSAL_BY_ROOT,
    context_reference,
    explicit_path,
    hosted_reads_context_only,
    traversal,
)

HARNESS_CALL = HostedCallContext(
    {
        "id": "c1",
        "status": "completed",
        "harness": {
            "scenario": {"key": "refund", "expected_outcome": "issues the refund"},
            "sub_goals": ["looks_up_order"],
            "tool_calls": [{"name": "get_order", "ok": True}],
        },
    }
)
# What a request, a dataset row, a span or the SDK can send: the same keys, as plain JSON.
SENT_CALL = dict(HARNESS_CALL)
PLAIN_CALL = {"id": "c2", "status": "completed", "call_summary": "asked about an order"}

BUILDERS = (
    (context_reference, CONTEXT_REF_BY_ROOT, HOSTED_CALL_REF + HARNESS_CALL_REF),
    (traversal, TRAVERSAL_BY_ROOT, HOSTED_CALL_TRAVERSAL + HARNESS_CALL_PATH),
    (
        explicit_path,
        EXPLICIT_PATH_BY_ROOT,
        HOSTED_CALL_EXPLICIT_PATH + HARNESS_CALL_PATH,
    ),
)


@pytest.mark.parametrize("build, table, harness_part", BUILDERS)
def test_harness_call_gets_the_hosted_text(build, table, harness_part):
    assert build("call", HARNESS_CALL) == harness_part


@pytest.mark.parametrize("build, table, harness_part", BUILDERS)
@pytest.mark.parametrize(
    "data",
    [
        PLAIN_CALL,
        SENT_CALL,
        None,
        HostedCallContext({"harness": None}),
        HostedCallContext({"harness": {}}),
        HostedCallContext({"harness": "text"}),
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
    assert CONTEXT_REF_BY_ROOT["call"] not in sent


@pytest.mark.parametrize(
    "rule_prompt",
    ["Judge the reply: {{output}}", "Judge the call: {{call}} and {{output}}"],
)
@pytest.mark.parametrize("call", [PLAIN_CALL, SENT_CALL])
def test_the_evaluator_sends_no_harness_guidance_for_another_call(rule_prompt, call):
    sent = _scaffolding_sent(call, rule_prompt)
    assert HARNESS_CALL_REF not in sent
    assert HARNESS_CALL_PATH not in sent
    assert CONTEXT_REF_BY_ROOT["call"] in sent


def test_harness_parts_are_plain_constants_not_built_from_the_call():
    # The guidance never carries anything read from the call (no verdicts, no values): the same call with
    # different contents gets the same text.
    other = HostedCallContext(
        {
            "harness": {
                "scenario": {"expected_outcome": "something else"},
                "sub_goals": ["x", "y"],
            }
        }
    )
    for build, _table, _ in BUILDERS:
        assert build("call", other) == build("call", HARNESS_CALL)


@pytest.mark.parametrize(
    "roots, context_only",
    [
        (None, False),
        ({"call"}, True),
        ({"call", "row"}, True),
        ({"span"}, False),
        ({"trace"}, False),
        ({"session"}, False),
        ({"call", "trace"}, False),
    ],
)
def test_a_hosted_call_reads_with_keys_and_get_unless_a_span_shaped_root_is_loaded(
    roots, context_only
):
    assert hosted_reads_context_only(roots) is context_only


def _judge_call(**inputs):
    """One eval with call context on that requires ``conversation``."""
    from unittest.mock import patch

    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    evaluator = AgentEvaluator(
        rule_prompt="Was the caller helped? {{conversation}}",
        model="turing_large",
        output_type="Pass/Fail",
        organization_id="org-1",
        workspace_id="ws-1",
        data_injection={"call_context": True},
    )
    with (
        patch.object(AgentEvaluator, "_run_agent", return_value="agent result"),
        patch.object(AgentEvaluator, "_build_result", return_value="built"),
        patch("ai_tools.tools.web.trace_explorer.load_context_data") as loaded,
    ):
        result = evaluator._evaluate(False, required_keys=["conversation"], **inputs)
    return result, loaded


SPOKEN_CALL = {
    **PLAIN_CALL,
    "transcript": [{"speaker": "user", "content": "Where is my order?"}],
}


def test_an_input_nobody_mapped_is_read_from_the_call():
    result, loaded = _judge_call(call_context=SPOKEN_CALL)
    assert result == "built"
    assert [call.args[1:] for call in loaded.call_args_list] == [("call", SPOKEN_CALL)]


@pytest.mark.parametrize(
    "inputs",
    [
        # No call was handed over: there is nothing to read the input from.
        {},
        {"call_context": None},
        # An ordinary simulation's call: it does not say what was said.
        {"call_context": PLAIN_CALL},
        {"call_context": {**PLAIN_CALL, "transcript": []}},
        # Mapped, and empty on this call.
        {"call_context": SPOKEN_CALL, "conversation": ""},
    ],
)
def test_a_missing_input_the_call_cannot_stand_in_for_ends_the_run(inputs):
    with pytest.raises(ValueError, match="Missing required input"):
        _judge_call(**inputs)
