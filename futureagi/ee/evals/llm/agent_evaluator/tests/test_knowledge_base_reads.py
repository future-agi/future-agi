"""What an agent evaluation makes of its knowledge base.

Real evaluator, chat loop and bound search tool. Only the model and the search
behind the tool are replaced.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import (
    KB_NOT_SEARCHED,
    KB_WITHOUT_TEXT,
)
from ai_tools.base import ToolContext, ToolResult
from ee.evals.llm.agent_evaluator.evaluator import (
    KB_DOES_NOT_COVER_IT,
    AgentEvaluator,
    KnowledgeBaseNotReadError,
    _build_eval_system_prompt,
    _KnowledgeBaseReads,
)
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.prompt_builder import REPLAYED_BLOCK_NOTICE
from model_hub.services.knowledge_base_search import Contents
from model_hub.views.utils.evals import failed_evaluation_reason

BASE = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
VERDICT = '{"result": "Pass", "explanation": "Refunds take five days."}'
FAILED = ToolResult.error("not searched", error_code="KB_SEARCH_ERROR")
EMPTY = ToolResult(content="no text", data={"results": []})


def _found(*texts, **data):
    results = [{"chunk_text": text} for text in texts]
    return ToolResult(content="\n".join(texts), data={"results": results, **data})


@pytest.fixture
def judge(monkeypatch):
    """Runs one evaluation. A reply is a text, or the IDs of the bases to search."""

    def run(
        replies,
        results,
        *,
        bases=(BASE,),
        visible=lambda *_: True,
        holds=Contents(),
        breaks=False,
        oversized=None,
    ):
        calls, results, replies = [], iter(results), iter(replies)

        async def model(client, messages, tools=None):
            client.last_oversized_attempt = oversized
            calls.append(SimpleNamespace(messages=list(messages), tools=tools))
            reply = next(replies)
            if isinstance(reply, str):
                yield {
                    "choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]
                }
                return
            asked = [
                {
                    "index": n,
                    "id": f"call-{len(calls)}-{n}",
                    "function": {
                        "name": "search_knowledge_base",
                        "arguments": json.dumps(
                            {"query": f"refund {len(calls)}", "kb_id": kb_id}
                        ),
                    },
                }
                for n, kb_id in enumerate(reply)
            ]
            yield {
                "choices": [
                    {"delta": {"tool_calls": asked}, "finish_reason": "tool_calls"}
                ]
            }

        nobody = ToolContext(user=None, organization=None, workspace=None)

        async def execute(_loop, tool, params):
            if breaks:
                return ToolResult.error("An internal error occurred.")
            return tool.execute(tool.input_model.model_validate(params), nobody)

        search = SimpleNamespace(
            description="Search", category="web", execute=lambda *_: next(results)
        )
        evaluator = AgentEvaluator(
            rule_prompt="Check that refunds take five days.",
            model="turing_large",
            output_type="Pass/Fail",
            agent_mode="auto",
            knowledge_bases=list(bases),
        )
        evaluator.kb_binding = {"approved_kb_ids": list(bases)}
        with (
            patch.object(FalconLLMClient, "stream_completion", model),
            patch.object(evaluator, "_build_tool_context", return_value=nobody),
            patch.object(evaluator, "_resolve_bound_kb_context", return_value=nobody),
            patch.object(
                evaluator,
                "_build_llm_override",
                return_value={"provider": "openai", "model": "test-model"},
            ),
            patch("ai_tools.tools.web.kb_search.kb_visible_to_context", visible),
            patch("ai_tools.registry.registry.get", return_value=search),
            patch(
                "model_hub.services.knowledge_base_search.contents_of",
                return_value=(None, holds),
            ),
            patch.object(AgentLoop, "_execute_tool", execute),
        ):
            try:
                return evaluator.run(), calls
            except Exception as error:
                return error, calls

    return run


@pytest.mark.parametrize(
    ("result", "told"), [(FAILED, KB_NOT_SEARCHED), (EMPTY, KB_WITHOUT_TEXT)]
)
@pytest.mark.parametrize("answer", [VERDICT, "no verdict at all"])
def test_a_base_that_gave_nothing_to_read_ends_without_a_verdict(
    judge, result, told, answer
):
    error, calls = judge([[BASE], answer, VERDICT], [result])

    assert isinstance(error, KnowledgeBaseNotReadError)
    assert failed_evaluation_reason(error) == told
    # No second attempt is paid for: it could only guess as well.
    assert len(calls) == 2


def test_no_run_starts_while_the_base_is_still_being_read_in(judge):
    """A right statement would get a sure "Fail". Nothing is sent to the model."""
    error, calls = judge([VERDICT], [], holds=Contents(ready=("a",), in_work=2))

    assert failed_evaluation_reason(error) == (
        "The knowledge base is still being read in: 1 of 3 files is ready. "
        "There is no result yet. Run the evaluation again when it is ready."
    )
    assert calls == []


def test_a_file_added_during_the_run_ends_it_without_a_verdict(judge):
    still = Contents(ready=("a",), in_work=1).still_reading
    error, _ = judge([[BASE], VERDICT], [_found("five days", still_reading=still)])

    assert "1 of 2 files is ready" in failed_evaluation_reason(error)


def test_files_that_could_not_be_read_are_named_in_the_reason(judge):
    missing = Contents(failed=("scan.pdf",)).missing
    result, _ = judge([[BASE], VERDICT], [_found("five days", missing=missing)])
    error, _ = judge([[BASE], VERDICT], [_found(missing=missing)])

    [row] = result.eval_results
    assert row["data"]["result"] == "Pass"
    assert row["reason"] == f"Refunds take five days. {missing}"
    assert failed_evaluation_reason(error) == f"{KB_WITHOUT_TEXT} {missing}"


def test_a_run_that_grew_too_large_ends_without_a_verdict_too(judge):
    """Its answer is taken as it is, and that must not skip the question."""
    error, _ = judge([[BASE], VERDICT], [EMPTY], oversized={"tokens": 1})

    assert failed_evaluation_reason(error) == KB_WITHOUT_TEXT


def test_a_search_that_works_when_it_is_repeated_counts(judge):
    result, _ = judge([[BASE], [BASE], VERDICT], [FAILED, _found("five days")])

    assert result.eval_results[0]["data"]["result"] == "Pass"


def test_a_search_that_fails_after_another_one_worked_ends_without_a_verdict(judge):
    error, _ = judge([[BASE], [BASE], VERDICT], [_found("five days"), FAILED])

    assert failed_evaluation_reason(error) == KB_NOT_SEARCHED


def test_every_searched_base_has_to_be_readable(judge):
    error, _ = judge(
        [[BASE, OTHER], VERDICT], [_found("five days"), EMPTY], bases=(BASE, OTHER)
    )

    assert failed_evaluation_reason(error) == KB_WITHOUT_TEXT


def test_a_base_that_can_no_longer_be_opened_ends_without_a_verdict(judge):
    seen = iter([True])  # when the run starts, and no longer when it searches
    error, _ = judge([[BASE], VERDICT], [], visible=lambda *_: next(seen, False))

    assert failed_evaluation_reason(error) == KB_NOT_SEARCHED


def test_a_base_the_model_made_up_is_refused_and_ends_nothing(judge):
    result, _ = judge([[OTHER], VERDICT], [])

    assert result.eval_results[0]["data"]["result"] == "Pass"


def test_a_call_that_breaks_before_the_search_ends_without_a_verdict(judge):
    """For example when the database connection is lost."""
    error, _ = judge([[BASE], VERDICT], [], breaks=True)

    assert failed_evaluation_reason(error) == KB_NOT_SEARCHED


def test_a_search_nobody_waited_for_counts_as_failed():
    reads = _KnowledgeBaseReads()
    assert reads.told([]) is None
    reads.begin(BASE)
    assert reads.told([]) == KB_NOT_SEARCHED


def test_the_second_attempt_keeps_every_passage_that_was_found(judge):
    """Also the last one of a long result, and each only once."""
    first = [f"passage {n}: " + "x" * 780 for n in range(7)]
    result, calls = judge(
        [[BASE], [BASE], "no verdict at all", VERDICT],
        [_found(*first), _found(first[0], "refunds take five days")],
    )

    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert calls[-1].tools is None
    system, *_, summary, _last = [m["content"] for m in calls[-1].messages]
    for passage in (*first, "refunds take five days"):
        assert summary.count(passage) == 1
    # Text from documents stands in a block that the model takes no orders from.
    assert summary.index("⟦tool_result⟧") < summary.index(first[0])
    assert REPLAYED_BLOCK_NOTICE in system


def test_passages_beyond_the_room_are_left_out_whole_and_counted():
    reads = _KnowledgeBaseReads()
    texts = [f"{n:03}" + "y" * 797 for n in range(40)]
    reads.end(reads.begin(BASE), _found(*texts))

    kept = reads.passages()

    shown = [text for text in texts if text in kept]
    assert shown == texts[: len(shown)] and 25 < len(shown) < 40
    assert kept.endswith(f"({40 - len(shown)} more were left out.)")


def test_a_judge_without_searches_gets_no_block(judge):
    _, calls = judge(["no verdict at all", VERDICT], [])

    assert "Passages found" not in str(calls[-1].messages)


@pytest.mark.parametrize("bases", [[BASE], [BASE, OTHER]])
def test_the_judge_is_told_to_say_that_the_base_does_not_cover_it(bases):
    prompt = _build_eval_system_prompt("Pass/Fail", knowledge_base_ids=bases)

    assert KB_DOES_NOT_COVER_IT in prompt
    assert KB_DOES_NOT_COVER_IT not in _build_eval_system_prompt("Pass/Fail")
