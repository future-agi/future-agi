"""Run one evaluation through the real evaluator and loop with a scripted model."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from ai_tools.base import ToolContext
from ee.agent_runtime.contracts import EngineChoice
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.llm_client import FalconLLMClient

ORG = "0b0e4d5e-0000-4000-8000-000000000001"
LEGACY = EngineChoice()
V2 = EngineChoice(name="python_v2", reason="setting")
PASS = '{"explanation": "It holds.", "result": "Pass"}'
HANG = object()  # a model that never answers
FAIL = '{"explanation": "It does not hold.", "result": "Fail"}'


def tool_call(name="explore_trace", *, finish="tool_calls", **arguments):
    """A model reply that calls one tool. ``eval_id`` is filled in when it is sent."""
    return {"name": name, "arguments": arguments, "finish": finish}


def text_of(message) -> str:
    content = message.get("content") or ""
    if isinstance(content, str):
        return content
    return "\n".join(block.get("text", "") for block in content)


def sent_text(call) -> str:
    """Everything one request says, as text."""
    return "\n".join(text_of(message) for message in call.messages)


def judge(
    replies, *, engine=V2, inputs=None, tool_context=None, usage=(10, 2), **config
):
    """``replies``: texts, texts with how they ended, ``tool_call(...)`` values, lists of them (called
    together), ``HANG`` or exceptions; the last one repeats. ``engine``: a choice, or what to ask for one.
    Returns result, error and the requests."""
    config = {
        "rule_prompt": "Is {{output}} right?",
        "model": "turing_large",
        "output_type": "Pass/Fail",
        "organization_id": ORG,
        **config,
    }
    evaluator = AgentEvaluator(**config)
    calls: list[SimpleNamespace] = []

    async def upstream(client, messages, tools=None, *, tool_choice=None):
        reply = replies[min(len(calls), len(replies) - 1)]
        calls.append(
            SimpleNamespace(
                messages=json.loads(json.dumps(messages)),
                tools=[tool["function"]["name"] for tool in tools or []],
                tool_choice=tool_choice,
                client=client,
            )
        )
        if isinstance(reply, Exception):
            raise reply
        if reply is HANG:
            await asyncio.Event().wait()
        finish = "stop"
        if isinstance(reply, tuple):
            reply, finish = reply
        if isinstance(reply, str):
            yield {"choices": [{"delta": {"content": reply}, "finish_reason": finish}]}
        else:
            together = reply if isinstance(reply, list) else [reply]
            yield {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "id": f"call-{len(calls)}-{index}",
                                    "function": {
                                        "name": one["name"],
                                        "arguments": json.dumps(
                                            {
                                                **(
                                                    {
                                                        "eval_id": evaluator._current_eval_id
                                                    }
                                                    if one["name"] == "explore_trace"
                                                    else {}
                                                ),
                                                **one["arguments"],
                                            }
                                        ),
                                    },
                                }
                                for index, one in enumerate(together)
                            ]
                        },
                        "finish_reason": together[0]["finish"],
                    }
                ]
            }
        yield {
            "choices": [],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
        }

    engine_for_eval = engine if callable(engine) else lambda organization_id: engine

    with (
        patch.object(FalconLLMClient, "stream_completion", upstream),
        patch(
            "model_hub.services.agent_engine_groups.engine_for_eval", engine_for_eval
        ),
        patch.object(
            evaluator,
            "_build_tool_context",
            return_value=tool_context or ToolContext.unauthenticated(),
        ),
    ):
        result = error = None
        try:
            result = evaluator.run(
                **(inputs or {"output": "4", "required_keys": ["output"]})
            )
        except Exception as exc:  # noqa: BLE001 - the test looks at it
            error = exc
    verdict = result.eval_results[0] if result else None
    metadata = json.loads(verdict["metadata"]) if verdict else {}
    return SimpleNamespace(
        evaluator=evaluator,
        error=error,
        calls=calls,
        verdict=verdict and verdict["data"]["result"],
        failure=verdict and verdict["failure"],
        reason=verdict and verdict["reason"],
        metadata=metadata,
        record=metadata.get("agent_metadata", {}),
    )
