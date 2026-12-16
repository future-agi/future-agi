"""Framework span rendering: LangGraph, OpenAI Agents, CrewAI and Google ADK.

Each fixture is one trace as the matching traceAI instrumentor emits it
(traceai_langchain 0.2.3, traceai_openai_agents 0.1.8, traceai_crewai 0.1.11
with traceai_litellm, traceai_google_adk 0.1.7), with synthetic values. The
same files are converted by fi-collector's framework_integrations_test.go, so
both ingestion paths are held to one set of expectations.

Pure unit tests: OTLP JSON -> _parse_otel_request -> normalize_span_attributes
-> _convert_single_span. No database, no network; token pricing is patched.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from google.protobuf.json_format import MessageToDict, Parse
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.otel import _convert_single_span
from tracer.utils.trace_ingestion import _parse_otel_request

FIXTURES = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/exporter/clickhouse25exporter/testdata/frameworks"
)
PROJECT_KEY = ("framework-fixtures", "org", "observe")


def _convert_fixture(name):
    request = Parse(
        (FIXTURES / f"{name}_otlp.json").read_text(), ExportTraceServiceRequest()
    )
    spans = _parse_otel_request(
        MessageToDict(request, preserving_proto_field_name=True)
    )
    normalize_span_attributes(spans)
    project = SimpleNamespace(id="project")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        converted = [
            _convert_single_span(span, {PROJECT_KEY: project}, {}, "org")
            for span in spans
        ]
    return {item["observation_span"]["id"]: item for item in converted}


def _rows(name):
    return {
        span_id: item["observation_span"]
        for span_id, item in _convert_fixture(name).items()
    }


def _tree(rows):
    return {
        span_id: (row["name"], row["observation_type"], row["parent_span_id"])
        for span_id, row in rows.items()
    }


# ---------------------------------------------------------------------------
# LangChain / LangGraph
# ---------------------------------------------------------------------------


class TestLangGraph:
    def test_span_kinds_and_tree(self):
        assert _tree(_rows("langgraph")) == {
            "a000000000000001": ("LangGraph", "chain", None),
            "a000000000000002": ("__start__", "chain", "a000000000000001"),
            "a000000000000003": ("agent", "agent", "a000000000000001"),
            "a000000000000004": ("ChatOpenAI", "llm", "a000000000000003"),
            "a000000000000005": ("should_continue", "chain", "a000000000000003"),
            "a000000000000006": ("tools", "chain", "a000000000000001"),
            "a000000000000007": ("get_weather", "tool", "a000000000000006"),
            "a000000000000008": ("agent", "agent", "a000000000000001"),
            "a000000000000009": ("ChatOpenAI", "llm", "a000000000000008"),
            "a00000000000000a": ("should_continue", "chain", "a000000000000008"),
        }

    def test_llm_model_usage_and_provider(self):
        rows = _rows("langgraph")
        first, second = rows["a000000000000004"], rows["a000000000000009"]
        assert first["model"] == second["model"] == "gpt-4o-mini"
        assert (
            first["prompt_tokens"],
            first["completion_tokens"],
            first["total_tokens"],
        ) == (68, 17, 85)
        assert (
            second["prompt_tokens"],
            second["completion_tokens"],
            second["total_tokens"],
        ) == (102, 14, 116)
        # traceai_langchain sends no gen_ai.system / gen_ai.provider.name; the
        # provider is LangChain's own ls_provider run metadata.
        assert first["provider"] == second["provider"] == "openai"

    def test_llm_chat_messages_are_kept_for_the_chat_view(self):
        # input/output keep the producer's input.value / output.value (the
        # LangChain run envelope). The chat view renders the flattened
        # gen_ai.{input,output}.messages.N.message.* attributes, which must
        # reach span_attributes intact.
        rows = _rows("langgraph")
        first, second = rows["a000000000000004"], rows["a000000000000009"]
        assert "generations" in first["output"]
        attrs = first["span_attributes"]
        assert attrs["gen_ai.input.messages.0.message.content"] == (
            "What is the weather in Paris right now?"
        )
        prefix = "gen_ai.output.messages.0.message.tool_calls.0.tool_call."
        assert attrs[prefix + "function.name"] == "get_weather"
        assert attrs[prefix + "id"] == "call_abc123"
        attrs = second["span_attributes"]
        assert attrs["gen_ai.input.messages.2.message.role"] == "tool"
        assert attrs["gen_ai.output.messages.0.message.content"] == (
            "It is currently sunny and 22 C in Paris."
        )

    def test_node_metadata_and_session(self):
        converted = _convert_fixture("langgraph")
        node = converted["a000000000000006"]["observation_span"]
        assert node["metadata"]["langgraph_node"] == "tools"
        assert node["metadata"]["langgraph_step"] == 2
        assert node["span_attributes"]["gen_ai.agent.graph.node_id"] == "tools"
        tool = converted["a000000000000007"]["observation_span"]
        assert tool["span_attributes"]["gen_ai.tool.name"] == "get_weather"
        assert {item["session_name"] for item in converted.values()} == {"thread-42"}


# ---------------------------------------------------------------------------
# OpenAI Agents SDK
# ---------------------------------------------------------------------------


class TestOpenAIAgents:
    def test_span_kinds_and_tree(self):
        assert _tree(_rows("openai_agents")) == {
            "a1b2c3d4e5f60001": ("Agent workflow", "agent", None),
            "a1b2c3d4e5f60002": ("Triage Agent", "agent", "a1b2c3d4e5f60001"),
            "a1b2c3d4e5f60003": ("response", "llm", "a1b2c3d4e5f60002"),
            "a1b2c3d4e5f60004": (
                "handoff to Billing Agent",
                "tool",
                "a1b2c3d4e5f60002",
            ),
            "a1b2c3d4e5f60005": ("Billing Agent", "agent", "a1b2c3d4e5f60001"),
            "a1b2c3d4e5f60006": ("response", "llm", "a1b2c3d4e5f60005"),
            "a1b2c3d4e5f60007": ("get_invoice_status", "tool", "a1b2c3d4e5f60005"),
            "a1b2c3d4e5f60008": ("response", "llm", "a1b2c3d4e5f60005"),
        }

    def test_handoff_keeps_the_agent_graph_keys(self):
        # The handoff is recorded as graph.node.parent_id on the receiving
        # agent; the trace graph reads graph.node.* from span_attributes.
        rows = _rows("openai_agents")
        triage = rows["a1b2c3d4e5f60002"]["span_attributes"]
        billing = rows["a1b2c3d4e5f60005"]["span_attributes"]
        assert triage["graph.node.id"] == "Triage Agent"
        assert billing["graph.node.id"] == "Billing Agent"
        assert billing["graph.node.parent_id"] == "Triage Agent"

    def test_response_spans_render_messages_and_usage(self):
        rows = _rows("openai_agents")
        tool_turn = rows["a1b2c3d4e5f60006"]
        assert (
            tool_turn["prompt_tokens"],
            tool_turn["completion_tokens"],
            tool_turn["total_tokens"],
        ) == (141, 22, 163)
        assert tool_turn["model"] == "gpt-4o-mini"
        assert tool_turn["provider"] == "openai"
        attrs = tool_turn["span_attributes"]
        assert attrs["gen_ai.input.messages.3.message.tool_call_id"] == (
            "call_h4nd0ff0001"
        )
        assert (
            attrs[
                "gen_ai.output.messages.0.message.tool_calls.0.tool_call.function.name"
            ]
            == "get_invoice_status"
        )
        llm_rows = [r for r in rows.values() if r["observation_type"] == "llm"]
        assert sum(r["prompt_tokens"] for r in llm_rows) == 84 + 141 + 196
        assert sum(r["completion_tokens"] for r in llm_rows) == 15 + 22 + 24

    def test_function_tool_span(self):
        tool = _rows("openai_agents")["a1b2c3d4e5f60007"]
        assert tool["input"] == {"invoice_id": "INV-1001"}
        assert tool["span_attributes"]["gen_ai.tool.name"] == "get_invoice_status"


# ---------------------------------------------------------------------------
# CrewAI (with traceai_litellm LLM spans)
# ---------------------------------------------------------------------------


class TestCrewAI:
    def test_span_kinds_and_tree(self):
        assert _tree(_rows("crewai")) == {
            "a1b2c3d4e5f60001": ("Crew.kickoff", "chain", None),
            "a1b2c3d4e5f60002": ("Task._execute_core", "agent", "a1b2c3d4e5f60001"),
            "a1b2c3d4e5f60006": ("Task._execute_core", "agent", "a1b2c3d4e5f60001"),
            "a1b2c3d4e5f60004": ("ToolUsage._use", "tool", "a1b2c3d4e5f60002"),
            "a1b2c3d4e5f60003": ("completion", "llm", "a1b2c3d4e5f60002"),
            "a1b2c3d4e5f60005": ("completion", "llm", "a1b2c3d4e5f60002"),
            "a1b2c3d4e5f60007": ("completion", "llm", "a1b2c3d4e5f60006"),
        }

    def test_kickoff_usage_is_a_summary_not_counted_twice(self):
        rows = _rows("crewai")
        kickoff = rows["a1b2c3d4e5f60001"]
        # Crew.kickoff carries crew.usage_metrics, the sum of the LLM calls
        # below it. Adding it to the children would double the trace totals.
        assert kickoff["prompt_tokens"] is None
        assert kickoff["completion_tokens"] is None
        assert kickoff["total_tokens"] is None
        assert kickoff["cost"] == 0
        attrs = kickoff["span_attributes"]
        assert attrs["fi.usage.contribution"] == "none"
        assert attrs["fi.source.summary.gen_ai.usage.input_tokens"] == 1552
        assert attrs["fi.source.summary.gen_ai.usage.output_tokens"] == 334
        assert sum(r["prompt_tokens"] or 0 for r in rows.values()) == 1552
        assert sum(r["completion_tokens"] or 0 for r in rows.values()) == 334

    def test_llm_span_keeps_the_task_message_for_the_chat_view(self):
        completion = _rows("crewai")["a1b2c3d4e5f60003"]
        attrs = completion["span_attributes"]
        assert attrs["gen_ai.input.messages.1.message.role"] == "user"
        assert (
            "Current Task: Research the latest developments"
            in (attrs["gen_ai.input.messages.1.message.content"])
        )
        assert completion["output"].startswith("Thought:")
        assert completion["model"] == "gpt-4o-mini"
        assert completion["provider"] == "openai"
        assert (completion["prompt_tokens"], completion["completion_tokens"]) == (
            412,
            58,
        )

    def test_tool_span(self):
        tool = _rows("crewai")["a1b2c3d4e5f60004"]
        assert tool["span_attributes"]["gen_ai.tool.name"] == "Search the internet"
        assert tool["input"]["tool_name"] == "Search the internet"


# ---------------------------------------------------------------------------
# Google ADK
# ---------------------------------------------------------------------------


class TestGoogleADK:
    def test_span_kinds_and_tree(self):
        assert _tree(_rows("adk")) == {
            "a000000000000001": ("invocation", "chain", None),
            "a000000000000002": (
                "invoke_agent weather_agent",
                "agent",
                "a000000000000001",
            ),
            "a000000000000003": ("call_llm", "llm", "a000000000000002"),
            "a000000000000004": (
                "execute_tool get_weather",
                "tool",
                "a000000000000003",
            ),
            "a000000000000005": ("call_llm", "llm", "a000000000000002"),
        }

    def test_llm_model_usage_provider_and_content(self):
        rows = _rows("adk")
        call = rows["a000000000000003"]
        assert call["model"] == "gemini-2.0-flash"
        assert (
            call["prompt_tokens"],
            call["completion_tokens"],
            call["total_tokens"],
        ) == (42, 12, 54)
        assert call["provider"] == "google"
        assert call["input"] == [
            {"role": "user", "parts": [{"text": "What is the weather in Paris?"}]}
        ]
        assert call["output"]["parts"][0]["function_call"]["name"] == "get_weather"
        assert (
            rows["a000000000000005"]["prompt_tokens"],
            rows["a000000000000005"]["completion_tokens"],
        ) == (88, 14)

    def test_tool_and_agent_spans(self):
        rows = _rows("adk")
        tool = rows["a000000000000004"]
        assert tool["input"] == {"city": "Paris"}
        assert tool["output"] == {"city": "Paris", "temp_c": 18, "condition": "cloudy"}
        assert tool["span_attributes"]["gen_ai.tool.name"] == "get_weather"
        agent = rows["a000000000000002"]
        assert agent["span_attributes"]["gen_ai.agent.name"] == "weather_agent"


# ---------------------------------------------------------------------------
# OTel GenAI execute_tool content (Go parity: genai_content_test.go)
# ---------------------------------------------------------------------------


def _single(attributes):
    span = {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "project_name": "framework-fixtures",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024601000000000,
        "attributes": dict(attributes),
    }
    normalize_span_attributes([span])
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        return _convert_single_span(
            span, {PROJECT_KEY: SimpleNamespace(id="project")}, {}, "org"
        )["observation_span"]


TOOL_ATTRS = {
    "gen_ai.operation.name": "execute_tool",
    "gen_ai.tool.name": "get_weather",
    "gen_ai.tool.call.arguments": '{"city":"Paris"}',
    "gen_ai.tool.call.result": '{"temp":15}',
}


def test_genai_tool_call_arguments_and_result_fill_content():
    row = _single(TOOL_ATTRS)
    assert row["observation_type"] == "tool"
    assert row["input"] == {"city": "Paris"}
    assert row["output"] == {"temp": 15}


@pytest.mark.parametrize(
    "extra, expected_input, expected_output",
    [
        ({"input.value": "iv", "output.value": "ov"}, "iv", "ov"),
        (
            {
                "gen_ai.input.messages": '[{"role":"user","content":"m"}]',
                "gen_ai.output.messages": '[{"role":"assistant","content":"r"}]',
            },
            [{"role": "user", "content": "m"}],
            [{"role": "assistant", "content": "r"}],
        ),
    ],
)
def test_genai_tool_call_keys_come_after_other_content(
    extra, expected_input, expected_output
):
    row = _single({**TOOL_ATTRS, **extra})
    assert row["input"] == expected_input
    assert row["output"] == expected_output


LLM_ATTRS = {"gen_ai.span.kind": "LLM", "gen_ai.request.model": "gpt-4o-mini"}


@pytest.mark.parametrize(
    "extra, expected",
    [
        # A provider the producer names always wins (fi-collector parity).
        ({"gen_ai.provider.name": "azure", "ls_provider": "openai"}, "azure"),
        ({"llm.system": "vertexai"}, "vertexai"),
        # LangChain's ls_provider beats the model prefix, lowercased.
        ({"ls_provider": "Azure"}, "azure"),
        # An oversized ls_provider is ignored; the model prefix is used.
        ({"ls_provider": "x" * 33}, "openai"),
        ({}, "openai"),
    ],
)
def test_llm_provider_fallback(extra, expected):
    assert _single({**LLM_ATTRS, **extra})["provider"] == expected


def test_llm_provider_fallback_never_overwrites_a_producer_provider():
    row = _single({**LLM_ATTRS, "llm.provider": "azure", "ls_provider": "openai"})
    assert row["span_attributes"]["llm.provider"] == "azure"
    assert "llm.system" not in row["span_attributes"]


def test_crewai_kickoff_without_llm_spans_keeps_its_summary():
    # CrewAI with no LLM instrumentation: the kickoff usage stays visible as
    # the source summary (non-additive, unknown cost), never silently lost.
    request = Parse(
        (FIXTURES / "crewai_otlp.json").read_text(), ExportTraceServiceRequest()
    )
    spans = [
        span
        for span in _parse_otel_request(
            MessageToDict(request, preserving_proto_field_name=True)
        )
        if span["scope"]["name"] == "traceai_crewai"
    ]
    normalize_span_attributes(spans)
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        rows = [
            _convert_single_span(
                span, {PROJECT_KEY: SimpleNamespace(id="project")}, {}, "org"
            )["observation_span"]
            for span in spans
        ]
    kickoff = next(row for row in rows if row["name"] == "Crew.kickoff")
    attrs = kickoff["span_attributes"]
    assert attrs["fi.usage.scope"] == "turn"
    assert attrs["fi.cost.kind"] == "unknown"
    assert attrs["fi.source.summary.gen_ai.usage.total_tokens"] == 1886
    assert all(row["prompt_tokens"] is None for row in rows)
