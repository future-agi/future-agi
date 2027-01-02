"""What the agent judge does with the knowledge base of its run.

``evaluations/tests/test_knowledge_rule.py`` has the rule itself. Real evaluator, chat
loop and search tool; the model and the vector store are replaced.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import NO_DOCUMENT_READ
from ai_tools.base import ToolContext
from ee.evals.llm.agent_evaluator.evaluator import (
    KB_DOES_NOT_COVER_IT,
    AgentEvaluator,
    KnowledgeBaseNotReadError,
    _build_eval_system_prompt,
)
from ee.falcon_ai.llm_client import FalconLLMClient
from evaluations.engine.knowledge import RunKnowledge, require_knowledge
from model_hub.services.knowledge_base_search import Contents, Found, Passage

pytestmark = pytest.mark.django_db

BASE = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
VERDICT = '{"result": "Pass", "explanation": "Refunds take five days."}'
SERVICE = "model_hub.services.knowledge_base_search"


@pytest.fixture
def judge():
    """Runs one evaluation. A reply is a text, or the ID of a base to search."""

    def run(replies, *finds, kept=lambda _kb_id, passages: passages):
        calls, replies, finds = [], iter(replies), iter(finds)

        async def model(_client, messages, tools=None):
            calls.append(
                SimpleNamespace(
                    sent=json.dumps(messages, ensure_ascii=False), tools=tools
                )
            )
            reply = next(replies)
            if reply not in (BASE, OTHER):
                yield {
                    "choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]
                }
                return
            call = {
                "index": 0,
                "id": f"call-{len(calls)}",
                "function": {
                    "name": "search_knowledge_base",
                    "arguments": json.dumps({"query": "refund", "kb_id": reply}),
                },
            }
            yield {
                "choices": [
                    {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
                ]
            }

        def search(*_args):
            found = next(finds)
            if isinstance(found, Exception):
                raise found
            return Found([Passage(*passage) for passage in found], Contents(ready=1))

        evaluator = AgentEvaluator(
            rule_prompt="Check the refund.",
            model="turing_large",
            output_type="Pass/Fail",
            agent_mode="auto",
        )
        require_knowledge(evaluator, [BASE], organization_id=None, workspace_id=None)
        nobody = ToolContext.unauthenticated()
        with (
            patch.object(RunKnowledge, "open"),
            patch(f"{SERVICE}.closest_passages", search),
            patch(f"{SERVICE}.still_finished", kept),
            patch.object(FalconLLMClient, "stream_completion", model),
            patch.object(evaluator, "_build_tool_context", return_value=nobody),
            patch.object(
                evaluator,
                "_build_llm_override",
                return_value={"provider": "openai", "model": "test-model"},
            ),
        ):
            try:
                return evaluator.run(), calls
            except Exception as error:
                return error, calls

    return run


OLD, NEW = ("Refunds take nine days.", 0.3, "old"), ("Refunds take five.", 0.2, "new")


def test_the_judge_can_search_for_more(judge):
    result, calls = judge([BASE, VERDICT], [OLD], [NEW])

    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert OLD[0] in calls[0].sent and NEW[0] not in calls[0].sent
    assert [t["function"]["name"] for t in calls[0].tools] == ["search_knowledge_base"]
    assert NEW[0] in calls[1].sent


def test_a_base_that_the_model_made_up_is_refused(judge):
    result, calls = judge([OTHER, VERDICT], [OLD])

    assert "is not one of this evaluation" in calls[1].sent
    assert result.eval_results[0]["data"]["result"] == "Pass"


def test_a_later_search_that_fails_is_told_and_names_no_address(judge):
    """The judge has read passages already, so its verdict counts."""
    result, calls = judge([BASE, VERDICT], [OLD], ConnectionError("http://store:9000"))

    assert "could not be searched just now" in calls[1].sent
    assert "store:9000" not in calls[1].sent
    assert result.eval_results[0]["data"]["result"] == "Pass"


def test_the_second_attempt_keeps_what_was_found_and_drops_what_was_removed(judge):
    """The old file was replaced by the new one while the judge worked."""

    def kept(_kb_id, passages):
        return [passage for passage in passages if passage.document != "old"]

    result, calls = judge([BASE, "no verdict", VERDICT], [OLD], [NEW], kept=kept)

    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert calls[-1].tools is None
    assert NEW[0] in calls[-1].sent
    message = json.loads(calls[-1].sent)[1]["content"]
    assert OLD[0] not in message


def test_a_second_attempt_without_any_document_left_gives_no_verdict(judge):
    error, calls = judge(["no verdict", VERDICT], [OLD], kept=lambda *_: [])

    assert isinstance(error, KnowledgeBaseNotReadError)
    assert error.told == NO_DOCUMENT_READ
    assert len(calls) == 1


def test_an_evaluator_that_did_not_come_through_the_door_reads_nothing():
    evaluator = AgentEvaluator(
        rule_prompt="Check", output_type="Pass/Fail", knowledge_base_id=BASE
    )
    with pytest.raises(KnowledgeBaseNotReadError) as raised:
        evaluator.run()
    assert raised.value.told == NO_DOCUMENT_READ


@pytest.mark.parametrize("told", [{"knowledge_base_ids": [BASE]}, {"has_knowledge": 1}])
def test_the_judge_is_told_to_say_that_the_base_does_not_cover_it(told):
    assert KB_DOES_NOT_COVER_IT in _build_eval_system_prompt("Pass/Fail", **told)
    assert KB_DOES_NOT_COVER_IT not in _build_eval_system_prompt("Pass/Fail")
