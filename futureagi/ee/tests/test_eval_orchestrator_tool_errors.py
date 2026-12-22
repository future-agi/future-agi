"""Regression tests ensuring EvalOrchestrator returns fixed tool error messages."""

import copy
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ee.agenthub.eval_orchestrator import orchestrator as orch_module
from ee.agenthub.eval_orchestrator.orchestrator import (
    _TOOL_CALL_ERROR_MESSAGE,
    EvalConfig,
    EvalOrchestrator,
)

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]

_CONNECTED_KB_ID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"


def _make_orchestrator(**config_overrides) -> EvalOrchestrator:
    defaults = {
        "criteria": "Is the response polite?",
        "input_scope": "span",
        "source_id": "span-abc",
        "eval_template_id": "tmpl-1",
        "choices": ["Passed", "Failed"],
        "organization_id": "org-1",
    }
    defaults.update(config_overrides)
    brief = {
        "complexity": "simple",
        "recommended_model": "small",
        "criteria_needs_formalization": False,
        "data_plan": {
            "sufficient": True,
            "needs_drill_down": [],
            "relevant_areas": [],
        },
        "resource_plan": {
            "use_kb": False,
            "kb_query_hints": [],
            "use_feedback": False,
            "use_mcp_tools": [],
        },
        "reasoning": "Simple check.",
        "available_resources": {},
    }
    return EvalOrchestrator(
        eval_config=EvalConfig(**defaults),
        scout_brief={
            **brief,
            "available_resources": {
                **(defaults.get("available_resources") or {}),
                **(
                    {"knowledge_bases": [{"id": defaults["kb_id"]}]}
                    if defaults.get("kb_id")
                    else {}
                ),
            },
        },
    )


def _run_two_turn_loop(
    orch: EvalOrchestrator,
    first_tool_call: dict,
) -> list[dict]:
    """Drive EvalOrchestrator.run() through a failing tool call and submit."""
    captured_messages_per_turn: list[list[dict]] = []
    submit_payload = {
        "tool": "submit_result",
        "params": {
            "result": "Passed",
            "confidence": 0.9,
            "explanation": "Completed after tool error.",
        },
    }
    responses = [
        f"<tool_call>\n{json.dumps(first_tool_call)}\n</tool_call>",
        f"<tool_call>\n{json.dumps(submit_payload)}\n</tool_call>",
    ]

    def fake_chat_completion(model, messages, **kwargs):
        idx = len(captured_messages_per_turn)
        captured_messages_per_turn.append(copy.deepcopy(messages))
        return responses[idx] if idx < len(responses) else "done"

    orch.turing_client = MagicMock()
    orch.turing_client.chat_completion.side_effect = fake_chat_completion
    orch.turing_client.token_usage = {"prompt_tokens": 50, "completion_tokens": 25}

    orch.run()
    assert len(captured_messages_per_turn) >= 2
    return captured_messages_per_turn[1]


def test_mcp_tool_exception_sends_fixed_message_to_model_and_logs_detail():
    marker = "SENSITIVE_MCP_BACKEND_MARKER_8d4f"
    orch = _make_orchestrator(
        user=SimpleNamespace(pk="user-1"),
        workspace=SimpleNamespace(id="ws-1", organization_id="org-1"),
        available_resources={
            "mcp_tools": [{"name": "lookup_policy", "description": "Lookup"}]
        },
    )
    fake_connector = SimpleNamespace(
        id="conn-1",
        organization_id="org-1",
        server_url="https://mcp.example.test",
        transport="streamable_http",
        discovered_tools=[{"name": "lookup_policy"}],
        enabled_tool_names=["lookup_policy"],
    )

    connector_qs = MagicMock()
    connector_qs.__iter__.return_value = iter([fake_connector])
    connector_qs.select_related.return_value = connector_qs

    with (
        patch(
            "ee.falcon_ai.models.MCPConnector.no_workspace_objects.filter",
            return_value=connector_qs,
        ),
        patch(
            "ee.falcon_ai.mcp_tools._caller_has_connector_access",
            return_value=True,
        ),
        patch(
            "ee.falcon_ai.mcp_tools._caller_may_run_tool",
            return_value=True,
        ),
        patch(
            "ee.falcon_ai.mcp_proxy.MCPConnectorProxy.execute_tool_sync",
            side_effect=RuntimeError(f"internal upstream failure: {marker}"),
        ),
        patch.object(orch_module.logger, "error") as error_log,
    ):
        model_messages = _run_two_turn_loop(
            orch,
            {
                "tool": "call_mcp_tool",
                "params": {"tool_name": "lookup_policy", "params": {"q": "pii"}},
            },
        )

    serialized_to_model = json.dumps(model_messages)
    assert marker not in serialized_to_model
    assert _TOOL_CALL_ERROR_MESSAGE in serialized_to_model
    assert any(
        marker in str(call.kwargs.get("error", "")) for call in error_log.call_args_list
    )


def test_dispatcher_tool_exception_sends_fixed_message_to_model_and_logs_detail():
    marker = "SENSITIVE_DISPATCH_MARKER_3a7c"
    orch = _make_orchestrator()

    with (
        patch.object(
            orch,
            "_tool_inspect_data",
            side_effect=RuntimeError(f"db connection failed: {marker}"),
        ),
        patch.object(orch_module.logger, "error") as error_log,
    ):
        model_messages = _run_two_turn_loop(
            orch,
            {
                "tool": "inspect_data",
                "params": {
                    "target_type": "span",
                    "target_id": "span-1",
                    "depth": "overview",
                },
            },
        )

    serialized_to_model = json.dumps(model_messages)
    assert marker not in serialized_to_model
    assert _TOOL_CALL_ERROR_MESSAGE in serialized_to_model
    assert any(
        marker in str(call.kwargs.get("error", "")) for call in error_log.call_args_list
    )


def test_search_data_exception_hides_marker_from_model_and_logs_detail():
    marker = "SENSITIVE_SEARCH_DATA_MARKER_1b9e"
    orch = _make_orchestrator()

    with (
        patch(
            "tracer.models.observation_span.ObservationSpan.objects.filter",
            side_effect=RuntimeError(f"sql backend detail: {marker}"),
        ),
        patch.object(orch_module.logger, "error") as error_log,
    ):
        model_messages = _run_two_turn_loop(
            orch,
            {"tool": "search_data", "params": {"keyword": "refund"}},
        )

    serialized_to_model = json.dumps(model_messages)
    assert marker not in serialized_to_model
    assert _TOOL_CALL_ERROR_MESSAGE in serialized_to_model
    assert any(
        marker in str(call.kwargs.get("error", "")) for call in error_log.call_args_list
    )


def test_search_kb_exception_hides_marker_from_model_and_logs_detail():
    marker = "SENSITIVE_SEARCH_KB_MARKER_4e2a"
    orch = _make_orchestrator(kb_id=_CONNECTED_KB_ID)

    with (
        patch(
            "tfc.utils.storage.resolve_owned_kb_id",
            return_value=uuid.UUID(_CONNECTED_KB_ID),
        ),
        patch("model_hub.utils.kb_indexer.KBIndexer") as indexer_cls,
        patch.object(orch_module.logger, "error") as error_log,
    ):
        indexer_cls.return_value.search.side_effect = RuntimeError(
            f"vector store detail: {marker}"
        )
        model_messages = _run_two_turn_loop(
            orch,
            {
                "tool": "search_kb",
                "params": {"query": "policy", "kb_id": _CONNECTED_KB_ID},
            },
        )

    serialized_to_model = json.dumps(model_messages)
    assert marker not in serialized_to_model
    assert _TOOL_CALL_ERROR_MESSAGE in serialized_to_model
    assert any(
        marker in str(call.kwargs.get("error", "")) for call in error_log.call_args_list
    )


def test_formalize_criteria_exception_hides_marker_from_model_and_logs_detail():
    marker = "SENSITIVE_FORMALIZE_MARKER_7c5d"
    orch = _make_orchestrator()

    with (
        patch("ee.agenthub.eval_orchestrator.orchestrator.TuringClient") as client_cls,
        patch.object(orch_module.logger, "error") as error_log,
    ):
        client_cls.return_value.chat_completion.side_effect = RuntimeError(
            f"provider key failure: {marker}"
        )
        model_messages = _run_two_turn_loop(
            orch,
            {
                "tool": "formalize_criteria",
                "params": {
                    "raw_criteria": "Is it helpful?",
                    "data_summary": "a span",
                },
            },
        )

    serialized_to_model = json.dumps(model_messages)
    assert marker not in serialized_to_model
    assert "Formalization failed; using raw criteria." in serialized_to_model
    assert any(
        marker in str(call.kwargs.get("error", "")) for call in error_log.call_args_list
    )


def test_run_eval_exception_hides_marker_from_model_and_logs_detail():
    marker = "SENSITIVE_RUN_EVAL_MARKER_6f0b"
    orch = _make_orchestrator()

    with (
        patch("ee.agenthub.eval_orchestrator.orchestrator.TuringClient") as client_cls,
        patch.object(orch_module.logger, "error") as error_log,
    ):
        client_cls.return_value.chat_completion.side_effect = RuntimeError(
            f"upstream judge timeout: {marker}"
        )
        model_messages = _run_two_turn_loop(
            orch,
            {
                "tool": "run_eval",
                "params": {
                    "criteria": "Is it polite?",
                    "data": "Hello!",
                    "choices": ["Passed", "Failed"],
                    "model": "small",
                },
            },
        )

    serialized_to_model = json.dumps(model_messages)
    assert marker not in serialized_to_model
    assert _TOOL_CALL_ERROR_MESSAGE in serialized_to_model
    assert any(
        marker in str(call.kwargs.get("error", "")) for call in error_log.call_args_list
    )
