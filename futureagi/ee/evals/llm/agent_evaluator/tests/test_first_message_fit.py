"""The first message of an agent evaluation is built once and fitted before it is sent.

The evaluator's client cuts the middle out of any string message over
``PER_MESSAGE_CHARS_CAP``. Reference and feedback examples share the first
user message with the evaluated input, so they used to push that input into
the cut. These tests drive the real evaluator, agent loop and client; only the
upstream model is faked, and each test reads the messages as the model would
receive them, after the client's defence layers.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from structlog.testing import capture_logs

from ai_tools.base import ToolContext, ToolResult
from ee.evals.llm.agent_evaluator.context.client import PER_MESSAGE_CHARS_CAP
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator, GradingError
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.llm_client import FalconLLMClient

VALID = '{"result": "Pass", "explanation": "The answer is right."}'
CUT_MARKER = "chars for context budget"
RULE = "Judge whether this answer is right: {{answer}}"


def answer_of(size, mark="MIDDLE-OF-THE-INPUT"):
    """An input of ``size`` characters whose middle is a findable mark."""
    half = (size - len(mark)) // 2
    return "a" * half + mark + "b" * (size - len(mark) - half)


def ground_truth(sizes):
    """Reference examples shaped as the ground-truth builder makes them."""
    blocks = []
    for i, size in enumerate(sizes, 1):
        blocks.append({"type": "text", "text": f"## Reference example {i}"})
        blocks.append({"type": "text", "text": "Inputs:"})
        blocks.append({"type": "text", "text": f"- answer: GT{i}-" + "g" * size})
        blocks.append({"type": "text", "text": f"Expected output: Pass{i}"})
    return blocks


def few_shots(size, count=1):
    """Feedback examples shaped as the feedback producer makes them.

    One header block, then per example its input and its label line.
    """
    blocks = [{"type": "text", "text": "Learn from these corrected examples."}]
    for i in range(1, count + 1):
        blocks.append({"type": "text", "text": f"FEWSHOT{i}-" + "f" * size})
        blocks.append(
            {"type": "text", "text": "Feedback: wrong, Corrected Label: Fail"}
        )
    return blocks


def first_user(call):
    return next(m for m in call["messages"] if m.get("role") == "user")["content"]


@pytest.fixture
def grade(monkeypatch):
    """Run one grading through the real evaluator; return what the model saw."""
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", AsyncMock())

    def run(*, responses=(VALID,), with_tool=False, **inputs):
        calls = []
        tool = SimpleNamespace(
            name="web_search",
            description="Read synthetic evidence",
            input_schema={"type": "object"},
        )
        evaluator = AgentEvaluator(
            rule_prompt=RULE,
            model="turing_large",
            output_type="Pass/Fail",
            agent_mode="auto" if with_tool else "quick",
            check_internet=with_tool,
        )

        async def upstream(client, messages, tools=None):
            response = responses[min(len(calls), len(responses) - 1)]
            calls.append({"messages": messages, "tools": tools})
            if response == "TOOL":
                yield {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "test-call",
                                        "function": {
                                            "name": "web_search",
                                            "arguments": "{}",
                                        },
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
                return
            yield {
                "choices": [{"delta": {"content": response}, "finish_reason": "stop"}]
            }
            yield {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}

        with (
            patch.object(FalconLLMClient, "stream_completion", upstream),
            patch.object(
                evaluator,
                "_build_tool_context",
                return_value=ToolContext(user=None, organization=None, workspace=None),
            ),
            patch.object(
                evaluator,
                "_build_llm_override",
                return_value={"provider": "openai", "model": "test-model"},
            ),
            patch("ai_tools.registry.registry.get", return_value=tool),
            patch.object(
                AgentLoop,
                "_execute_tool",
                AsyncMock(return_value=ToolResult(content="Some evidence.")),
            ),
        ):
            result = error = None
            try:
                result = evaluator.run(required_keys=["answer"], **inputs)
            except Exception as exc:
                error = exc
        return SimpleNamespace(
            evaluator=evaluator, result=result, error=error, calls=calls
        )

    return run


def dropped(result):
    return json.loads(result.eval_results[0]["metadata"]).get("examples_dropped")


def test_reference_examples_give_way_before_the_input_is_cut(grade):
    answer = answer_of(60_000)
    run = grade(answer=answer, ground_truth_blocks=ground_truth([12_000] * 3))

    assert run.error is None, run.error
    sent = first_user(run.calls[0])
    assert isinstance(sent, str)
    assert CUT_MARKER not in sent
    assert answer in sent
    assert len(sent) <= PER_MESSAGE_CHARS_CAP
    # The closest example is kept; the last retrieved went first.
    assert "GT1-" in sent and "GT3-" not in sent
    assert dropped(run.result) == {
        "feedback": 0,
        "ground_truth": 2,
        "ground_truth_kept": 1,
    }


def test_feedback_examples_give_way_first_as_one_piece(grade):
    answer = answer_of(60_000)
    run = grade(
        answer=answer,
        few_shots=few_shots(25_000),
        ground_truth_blocks=ground_truth([2_000]),
    )

    assert run.error is None, run.error
    sent = first_user(run.calls[0])
    assert CUT_MARKER not in sent
    assert answer in sent
    assert "FEWSHOT-" not in sent
    assert "Corrected Label" not in sent
    assert "GT1-" in sent
    assert dropped(run.result) == {
        "feedback": 1,
        "ground_truth": 0,
        "ground_truth_kept": 1,
    }


def test_the_record_counts_each_feedback_example_that_gave_way(grade):
    run = grade(answer=answer_of(60_000), few_shots=few_shots(8_000, count=3))

    assert run.error is None, run.error
    assert "FEWSHOT" not in first_user(run.calls[0])
    assert dropped(run.result) == {
        "feedback": 3,
        "ground_truth": 0,
        "ground_truth_kept": 0,
    }


def test_both_kinds_give_way_in_one_grading_and_each_is_counted(grade):
    answer = answer_of(70_000)
    # Each reference example alone, with the input, is over the cap.
    run = grade(
        answer=answer,
        few_shots=few_shots(4_000, count=2),
        ground_truth_blocks=ground_truth([10_000, 10_000]),
    )

    assert run.error is None, run.error
    sent = first_user(run.calls[0])
    assert answer in sent and CUT_MARKER not in sent
    assert "FEWSHOT" not in sent and "GT1-" not in sent and "GT2-" not in sent
    assert dropped(run.result) == {
        "feedback": 2,
        "ground_truth": 2,
        "ground_truth_kept": 0,
    }


class _CountedFewShots(list):
    """The producer's list: its blocks, and how many examples it made."""

    def __init__(self, blocks, example_count):
        super().__init__(blocks)
        self.example_count = example_count


def test_the_record_takes_the_feedback_count_from_its_producer(grade):
    # Each example's input starts like a label line: read from the blocks,
    # three examples would count as six.
    blocks = [{"type": "text", "text": "Learn from these corrected examples."}]
    for i in range(1, 4):
        blocks.append({"type": "text", "text": f"Feedback: FEWSHOT{i}-" + "f" * 8_000})
        blocks.append({"type": "text", "text": "Feedback: wrong"})
    run = grade(
        answer=answer_of(60_000), few_shots=_CountedFewShots(blocks, example_count=3)
    )

    assert run.error is None, run.error
    assert dropped(run.result)["feedback"] == 3


def test_a_message_exactly_at_the_cap_is_sent_whole_once_its_example_goes(grade):
    # The input data section repeats each value up to 500 characters, so the
    # overhead is measured with a value past that.
    probe = grade(answer="x" * 1_000)
    overhead = len(first_user(probe.calls[0])) - 1_000
    answer = answer_of(PER_MESSAGE_CHARS_CAP - overhead)

    run = grade(answer=answer, ground_truth_blocks=ground_truth([100]))

    assert run.error is None, run.error
    sent = first_user(run.calls[0])
    assert isinstance(sent, str)
    assert len(sent) == PER_MESSAGE_CHARS_CAP
    assert answer in sent and "GT1-" not in sent
    assert dropped(run.result) == {
        "feedback": 0,
        "ground_truth": 1,
        "ground_truth_kept": 0,
    }
    one_over = grade(answer=answer + "y")
    assert one_over.calls == []
    assert one_over.error.code == "input_too_large_not_sent"


def test_the_system_prompt_announces_reference_examples_only_when_one_is_sent(
    grade,
):
    from model_hub.utils.ground_truth_retrieval import GT_CALIBRATION_INSTRUCTION

    def system_of(run):
        return next(m for m in run.calls[0]["messages"] if m.get("role") == "system")[
            "content"
        ]

    kept = grade(answer=answer_of(1_000), ground_truth_blocks=ground_truth([100]))
    all_gone = grade(
        answer=answer_of(75_000), ground_truth_blocks=ground_truth([10_000])
    )

    assert GT_CALIBRATION_INSTRUCTION in system_of(kept)
    assert all_gone.error is None, all_gone.error
    assert "GT1-" not in first_user(all_gone.calls[0])
    assert GT_CALIBRATION_INSTRUCTION not in system_of(all_gone)


def test_a_dropped_example_record_reaches_the_engines_result(grade):
    from evaluations.engine.runner import extract_raw_result

    run = grade(answer=answer_of(60_000), ground_truth_blocks=ground_truth([30_000]))
    template = SimpleNamespace(config={"output": "Pass/Fail"}, name="judge")

    metadata = extract_raw_result(run.result, template)["metadata"]
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    assert metadata["examples_dropped"] == {
        "feedback": 0,
        "ground_truth": 1,
        "ground_truth_kept": 0,
    }


def test_an_input_over_the_cap_is_refused_before_any_model_call(grade):
    run = grade(answer=answer_of(PER_MESSAGE_CHARS_CAP + 5_000))

    assert run.result is None
    assert run.calls == []
    assert isinstance(run.error, GradingError)
    # Not today's input_too_large, which is raised after a model call.
    assert run.error.code == "input_too_large_not_sent"
    assert "try again" not in str(run.error).lower()
    assert "too large" in str(run.error).lower()
    assert not run.evaluator.token_usage.get("total_tokens")
    assert not run.evaluator.cost.get("total_cost")


def test_a_refusal_leaves_one_log_line_with_its_code(grade):
    # The evaluation boundary re-raises a configuration error before its
    # GradingError handler logs, so the refusal logs its own code where it
    # is raised.
    with capture_logs() as logs:
        run = grade(answer=answer_of(PER_MESSAGE_CHARS_CAP + 5_000))

    assert run.error.code == "input_too_large_not_sent"
    coded = [e for e in logs if e.get("error_code") == "input_too_large_not_sent"]
    assert [(e["event"], e["log_level"]) for e in coded] == [
        ("agent_eval_input_too_large_not_sent", "warning")
    ]


def test_an_input_over_the_cap_is_refused_even_after_every_example_goes(grade):
    with capture_logs() as logs:
        run = grade(
            answer=answer_of(PER_MESSAGE_CHARS_CAP + 5_000),
            few_shots=few_shots(1_000, count=2),
            ground_truth_blocks=ground_truth([1_000]),
        )

    assert run.calls == []
    assert run.error.code == "input_too_large_not_sent"
    assert run.error.diagnostics["feedback_dropped"] == 2
    assert run.error.diagnostics["ground_truth_dropped"] == 1
    (line,) = [e for e in logs if e["event"] == "agent_eval_input_too_large_not_sent"]
    assert (line["feedback"], line["ground_truth"], line["ground_truth_kept"]) == (
        2,
        1,
        0,
    )


def test_a_message_under_the_cap_is_sent_exactly_as_before(grade):
    answer = "four"
    gt = ground_truth([10])
    shots = few_shots(10)
    run = grade(answer=answer, few_shots=shots, ground_truth_blocks=gt)

    assert run.error is None, run.error
    gt_text = "\n\n".join(b["text"] for b in gt)
    shot_text = "\n\n".join(b["text"] for b in shots) + "\n\n"
    prompt = RULE.replace("{{answer}}", answer)
    sent = first_user(run.calls[0])
    # Ground truth in front, then the prompt and the feedback examples.
    assert sent.startswith(gt_text + "\n\n")
    assert sent[len(gt_text) + 2 :].startswith(prompt)
    assert shot_text in sent
    assert dropped(run.result) is None


def test_a_media_message_is_not_checked_and_is_sent_as_before(grade):
    """The client never cuts a list message, so neither does the check."""
    answer = answer_of(PER_MESSAGE_CHARS_CAP + 5_000)
    gt = [
        {"type": "text", "text": "## Reference example 1"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]
    run = grade(answer=answer, ground_truth_blocks=gt)

    assert run.error is None, run.error
    sent = first_user(run.calls[0])
    assert isinstance(sent, list)
    assert any(answer in (part.get("text") or "") for part in sent)
    assert dropped(run.result) is None


def test_media_that_yields_no_block_is_still_checked(grade):
    answer = answer_of(60_000)
    with patch(
        "ee.evals.llm.agent_evaluator.evaluator._build_openai_media_blocks",
        return_value=[],
    ):
        run = grade(
            answer=answer,
            image_urls=["https://media.example.invalid/gone.png"],
            ground_truth_blocks=ground_truth([12_000] * 3),
        )

    assert run.error is None, run.error
    sent = first_user(run.calls[0])
    assert isinstance(sent, str)
    assert CUT_MARKER not in sent
    assert answer in sent


def test_the_recovery_resends_what_the_first_call_sent(grade):
    answer = answer_of(60_000)
    run = grade(
        answer=answer,
        ground_truth_blocks=ground_truth([12_000] * 3),
        responses=("I think it passed.", VALID),
    )

    assert len(run.calls) >= 2
    first, recovery = first_user(run.calls[0]), first_user(run.calls[-1])
    assert CUT_MARKER not in first
    assert recovery == first


def test_a_later_turn_never_cuts_the_first_message(grade):
    answer = answer_of(60_000)
    run = grade(
        answer=answer,
        ground_truth_blocks=ground_truth([12_000] * 3),
        responses=("TOOL", VALID),
        with_tool=True,
    )

    assert run.error is None, run.error
    assert len(run.calls) >= 2
    for call in run.calls:
        sent = first_user(call)
        assert CUT_MARKER not in sent
        assert answer in sent


def test_the_protect_path_is_not_fitted():
    """Protect returns before the agent runs; the fit must not sit above it."""
    evaluator = AgentEvaluator(
        rule_prompt=RULE, model="protect", output_type="Pass/Fail"
    )
    sentinel = {"name": "protect"}
    with (
        patch.object(evaluator, "_run_protect", return_value=sentinel) as protect,
        patch(
            "ee.evals.llm.agent_evaluator.evaluator.fit_first_message",
            side_effect=AssertionError("fitted on the protect path"),
        ),
    ):
        out = evaluator.run(
            required_keys=["answer"],
            answer=answer_of(PER_MESSAGE_CHARS_CAP + 5_000),
            call_type="protect",
            ground_truth_blocks=ground_truth([12_000] * 3),
        )
    assert out.eval_results[0] is sentinel
    protect.assert_called_once()


# ── The pure pieces ─────────────────────────────────────────────────────────


def test_ground_truth_splits_into_one_group_per_example():
    from ee.evals.llm.agent_evaluator.context.first_message import (
        split_ground_truth_examples,
    )

    groups = split_ground_truth_examples(ground_truth([1, 2, 3]))
    assert [g[0]["text"] for g in groups] == [
        "## Reference example 1",
        "## Reference example 2",
        "## Reference example 3",
    ]
    assert all(len(g) == 4 for g in groups)
    assert split_ground_truth_examples(None) == []


def test_the_fit_uses_the_clients_own_cut_test():
    """At the cap exactly nothing is cut; one character over, the fit acts."""
    from ee.evals.llm.agent_evaluator.context.first_message import fit_first_message

    at_cap = fit_first_message(prompt="p" * PER_MESSAGE_CHARS_CAP)
    assert not at_cap.refused and at_cap.examples_dropped is None
    over = fit_first_message(prompt="p" * (PER_MESSAGE_CHARS_CAP + 1))
    assert over.refused


def test_the_fit_keeps_todays_order_of_prompt_few_shots_and_row_data():
    from ee.evals.llm.agent_evaluator.context.first_message import fit_first_message

    fitted = fit_first_message(
        prompt="PROMPT", few_shot_text="SHOTS", row_data="ROW", ground_truth_blocks=[]
    )
    assert fitted.prompt == "PROMPTSHOTSROW"
    dropped_shots = fit_first_message(
        prompt="P" * (PER_MESSAGE_CHARS_CAP - 10),
        few_shot_text="S" * 100,
        row_data="ROW",
    )
    assert dropped_shots.prompt.endswith("PROW") and "S" not in dropped_shots.prompt
    assert dropped_shots.examples_dropped == {
        "feedback": 1,
        "ground_truth": 0,
        "ground_truth_kept": 0,
    }


def test_feedback_examples_are_counted_by_their_label_lines():
    from ee.evals.llm.agent_evaluator.context.first_message import (
        count_feedback_examples,
    )

    texts = [b["text"] for b in few_shots(5, count=3)]
    assert count_feedback_examples(texts) == 3
    assert count_feedback_examples(["Learn.", "input", "Corrected Label: Pass"]) == 1
    assert count_feedback_examples([]) == 0


def test_the_fit_counts_the_feedback_examples_it_is_told_of():
    from ee.evals.llm.agent_evaluator.context.first_message import fit_first_message

    fitted = fit_first_message(
        prompt="P" * (PER_MESSAGE_CHARS_CAP - 10),
        few_shot_text="S" * 100,
        few_shot_count=4,
    )
    assert fitted.feedback_dropped == 4


def test_the_refusal_is_a_configuration_error_callers_show_as_it_is():
    from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    refusal = InputTooLargeNotSent()
    assert isinstance(refusal, GradingError)
    assert isinstance(refusal, EvalConfigError)
    assert f"{PER_MESSAGE_CHARS_CAP:,}" in str(refusal)
