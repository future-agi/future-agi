"""Regression tests for the cluster-RCA default model.

Verifies that ClusterAnalysisAgent defaults to an active Vertex Gemini model
routed by the repository's Error Feed and hosted-local gateway configs, and
that the production falcon_bridge caller forwards that default to call_llm_raw
on both the main loop and forced synthesis.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing
from ee.agenthub.cluster_rca import falcon_bridge
from ee.agenthub.cluster_rca.agent import DEFAULT_MODEL, ClusterAnalysisAgent

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[5]
ERROR_FEED_GATEWAY_CONFIG = (
    REPO_ROOT / "agentcc-gateway" / "config.error-feed-vertex.example.yaml"
)
HOSTED_LOCAL_GATEWAY_CONFIG = REPO_ROOT / "agentcc-gateway" / "config.hosted-local.yaml"
GATEWAY_MODELDB = (
    REPO_ROOT / "agentcc-gateway" / "internal" / "modeldb" / "litellm.json"
)

CLUSTER_UUID = "11111111-1111-4111-8111-111111111111"
PROJECT_UUID = "22222222-2222-4222-8222-222222222222"
TRACE_UUID = "33333333-3333-4333-8333-333333333333"
CONTEXT_INFO = {
    "entity_type": "error_cluster",
    "entity_id": "S-0F83313B",
    "project_id": PROJECT_UUID,
}


def _cluster_context(_cluster_ref: str, project_id: str) -> dict[str, str]:
    return {
        "uuid": CLUSTER_UUID,
        "label": "S-0F83313B",
        "project_id": project_id,
    }


def _llm_reply(
    *,
    tool_calls: list[SimpleNamespace] | None = None,
    finish_reason: str = "stop",
    content: str | None = None,
) -> SimpleNamespace:
    dumped_calls = [
        {
            "id": tool_call.id,
            "type": "function",
            "function": {
                "name": tool_call.function.name,
                "arguments": tool_call.function.arguments,
            },
        }
        for tool_call in (tool_calls or [])
    ]
    message_dump: dict[str, Any] = {"role": "assistant", "content": content}
    if dumped_calls:
        message_dump["tool_calls"] = dumped_calls
    message = SimpleNamespace(
        content=content,
        reasoning_content=None,
        tool_calls=tool_calls,
        model_dump=lambda: dict(message_dump),
    )
    return SimpleNamespace(
        response=SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason=finish_reason)]
        ),
        cost_usd=0.0,
    )


def test_default_model_is_routed_by_gateway_configs_and_not_deprecated():
    assert DEFAULT_MODEL == "vertex_ai/gemini-3.8-flash"

    error_feed_config = yaml.safe_load(ERROR_FEED_GATEWAY_CONFIG.read_text())
    error_feed_models = error_feed_config["providers"]["vertex_ai_global"]["models"]
    assert DEFAULT_MODEL in error_feed_models

    hosted_local_config = yaml.safe_load(HOSTED_LOCAL_GATEWAY_CONFIG.read_text())
    hosted_targets = hosted_local_config["routing"]["targets"]
    assert DEFAULT_MODEL in hosted_targets

    modeldb = json.loads(GATEWAY_MODELDB.read_text())
    assert DEFAULT_MODEL in modeldb
    assert not modeldb[DEFAULT_MODEL].get("deprecation_date")

    pricing = get_model_pricing(DEFAULT_MODEL)
    assert pricing is not None
    assert pricing["input_per_1M_tokens"] > 0
    assert pricing["output_per_1M_tokens"] > 0


async def test_falcon_bridge_sends_default_model_on_loop_and_forced_synthesis():
    submit_call = SimpleNamespace(
        id="tc-forced",
        function=SimpleNamespace(
            name="submit_synthesis",
            arguments=json.dumps(
                {
                    "synthesis": "Billing lookup returned no line items.",
                    "fix": "Validate itemized billing rows before responding.",
                    "confidence": "M",
                    "evidence_trace_ids": [TRACE_UUID],
                }
            ),
        ),
    )
    replies = [
        _llm_reply(finish_reason="stop", content="Ending early."),
        _llm_reply(finish_reason="tool_calls", tool_calls=[submit_call]),
    ]
    called_models: list[str] = []

    def _capture_call(_client: Any, **kwargs: Any) -> SimpleNamespace:
        called_models.append(kwargs["model"])
        return replies.pop(0)

    def _execute_tool(
        agent_self: ClusterAnalysisAgent, name: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        if name == "submit_synthesis":
            return agent_self._tool_submit_synthesis(**args)
        return {"items": [], "total_count": 0}

    async def _send_callback(_frame: dict[str, Any]) -> None:
        return None

    tool_context = SimpleNamespace(organization=object(), workspace=object())
    with (
        patch.object(
            falcon_bridge,
            "_resolve_cluster",
            return_value=(CLUSTER_UUID, PROJECT_UUID, 6),
        ),
        patch.object(falcon_bridge, "_can_write_cluster", return_value=True),
        patch.object(falcon_bridge, "persist_run_result", return_value=True),
        patch.object(falcon_bridge, "_bill_cost_from_thread"),
        patch.object(falcon_bridge, "close_old_connections"),
        patch(
            "ee.agenthub.cluster_rca.agent.call_llm_raw",
            side_effect=_capture_call,
        ),
        patch(
            "ee.agenthub.cluster_rca.agent.get_gateway_client",
            return_value=object(),
        ),
        patch(
            "ee.agenthub.cluster_rca.agent.build_project_schema_context",
            return_value="",
        ),
        patch.object(
            ClusterAnalysisAgent,
            "_init_cluster_context",
            side_effect=_cluster_context,
        ),
        patch.object(
            ClusterAnalysisAgent,
            "_initial_messages",
            side_effect=lambda: [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "investigate"},
            ],
        ),
        patch.object(ClusterAnalysisAgent, "_grounding_gate_error", return_value=None),
        patch.object(ClusterAnalysisAgent, "_execute_tool", _execute_tool),
    ):
        reply = await falcon_bridge.run_cluster_rca(
            tool_context=tool_context,
            context_info=CONTEXT_INFO,
            user_message="/cluster-rca",
            send_callback=_send_callback,
        )

    assert reply is not None
    assert called_models == [
        "vertex_ai/gemini-3.8-flash",
        "vertex_ai/gemini-3.8-flash",
    ]


def test_explicit_model_override_is_preserved():
    override = "vertex_ai/gemini-3.7-flash"
    with (
        patch(
            "ee.agenthub.cluster_rca.agent.get_gateway_client",
            return_value=object(),
        ),
        patch(
            "ee.agenthub.cluster_rca.agent.build_project_schema_context",
            return_value="",
        ),
        patch.object(
            ClusterAnalysisAgent,
            "_init_cluster_context",
            side_effect=_cluster_context,
        ),
    ):
        agent = ClusterAnalysisAgent(
            cluster_id=CLUSTER_UUID,
            project_id=PROJECT_UUID,
            model=override,
        )

    assert agent.model == override
