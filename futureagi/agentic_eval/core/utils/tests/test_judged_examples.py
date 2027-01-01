"""A judged few-shot example reaches both judges with its verdict; a plain one is
sent as it always was."""

import json
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.utils.judged_examples import is_judged_example
from agentic_eval.core.utils.tests.test_eval_judge_and_cpe_failure import _make_cpe
from model_hub.utils.few_shot_examples import expand_static_few_shot_examples

# As FewShotExamplesEditor stores them.
FAILING = {
    "input": "Capital of France? {{not_a_variable}}",
    "output": "Berlin",
    "expected_output": "Paris",
    "verdict": "fail",
    "score": 0,
    "label": "negative",
    "rationale": "Wrong city",
}
REFERENCE_ONLY = {
    "input": "2+2?",
    "output": "",
    "expected_output": "4",
    "verdict": "pass",
    "score": 0.8,
    "label": "positive",
}
PLAIN = {"input": "plain question", "output": "plain answer"}
# A row of a dataset that has a score column.
SCORED_ROW = {"input": "row question", "output": "row answer", "score": "Passed"}


def _llm_messages(examples, system_prompt=None):
    judge = _make_cpe("Pass/Fail")
    judge.system_prompt = system_prompt
    judge._few_shot_examples = expand_static_few_shot_examples(examples)
    reply = json.dumps({"result": "Pass", "explanation": "ok"})
    with patch.object(judge, "call_llm", return_value=reply) as call:
        judge._evaluate()
    return call.call_args.kwargs["prompt"]


@pytest.mark.parametrize("system_prompt", [None, "Judge strictly."])
def test_llm_judge_reads_every_part_and_never_as_its_own_reply(system_prompt):
    messages = _llm_messages([FAILING, REFERENCE_ONLY], system_prompt)
    system = messages[0]["content"]
    for part in (
        "Capital of France? {{not_a_variable}}",
        "Output that was judged:\nBerlin",
        "Expected answer:\nParis",
        "Correct verdict: Fail",
        "Correct score: 0",
        "Why: Wrong city",
        "Expected answer:\n4",
        "Correct verdict: Pass",
        "Correct score: 0.8",
    ):
        assert part in system
    if system_prompt:
        assert system.startswith(system_prompt)
    assert [message["role"] for message in messages] == ["system", "user"]
    assert "Berlin" not in str(messages[1:])


def test_plain_examples_keep_the_prompt_they_had():
    without = _llm_messages([])
    messages = _llm_messages([PLAIN, SCORED_ROW])
    assert messages[0] == without[0]
    assert messages[1:-1] == [
        {"role": "user", "content": "plain question"},
        {"role": "assistant", "content": "plain answer"},
        {"role": "user", "content": "row question"},
        {"role": "assistant", "content": "row answer"},
    ]
    assert messages[-1] == without[-1]


def test_agent_judge_reads_every_part_and_keeps_plain_examples():
    from ee.evals.llm.agent_evaluator.evaluator import (
        AgentEvaluator,
        _format_static_few_shot_examples,
    )

    sent = {}

    def run_agent(prompt, **kwargs):
        sent.update(kwargs)
        return {"verdict": "Pass", "explanation": "ok"}

    judge = AgentEvaluator(
        rule_prompt="Check {{output}}",
        model="turing_small",
        few_shot_examples=[FAILING, SCORED_ROW],
    )
    judge._run_agent = run_agent
    judge._build_result = MagicMock(return_value={"output": "Pass"})
    judge._evaluate(False, output="candidate", required_keys=["output"])

    text = sent["few_shot_text"]
    assert "### Example 1\nInput:\nCapital of France?" in text
    assert "Output that was judged:\nBerlin" in text
    assert "Expected answer:\nParis" in text
    assert "Correct verdict: Fail\nCorrect score: 0\nWhy: Wrong city" in text
    assert "### Example 2\nInput:\nrow question" in text
    assert "Expected Output:\nrow answer\nScore: Passed" in text
    assert sent["few_shot_count"] == 2
    assert _format_static_few_shot_examples([PLAIN]) == (
        "\n\n## Few-Shot Examples\n\n"
        "Use these examples as guidance for evaluating the input:\n\n"
        "### Example 1\nInput:\nplain question\nExpected Output:\nplain answer",
        1,
    )


def test_a_dataset_reference_is_not_a_judged_example():
    assert not is_judged_example({"id": "x", "name": "Golden", "label": "Golden"})
    assert expand_static_few_shot_examples([{"verdict": "fail", "rationale": "r"}]) == [
        {"verdict": "fail", "rationale": "r"}
    ]
