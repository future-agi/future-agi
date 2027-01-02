"""Contract tests for the cluster-RCA agent->bridge->WebSocket event stream.

``ClusterAnalysisAgent`` emits a fixed union of frozen ``Agent*Event``
dataclasses (defined in ``types.py``) over ``on_event`` via ``to_payload()``
(backed by ``asdict``). ``falcon_bridge.run_cluster_rca`` consumes those
payloads and streams typed ``Rca*Event`` frames to the Analyze tab.

These tests pin:
1. Every ``Agent*Event`` discriminator, exact payload key set, JSON
   serializability, immutability, and union/registry completeness.
2. End-to-end delivery of all typed agent events through the real
   ``falcon_bridge.run_cluster_rca`` pipeline into streamed ``Rca*Event`` WS
   frames and the persisted trace — so renaming any field on either side fails
   here immediately.
3. All emit paths in the real ``ClusterAnalysisAgent`` (normal run, finding,
   synthesis, error, forced synthesis, fallback synthesis, and completion) plus
   an AST guard verifying ``ClusterAnalysisAgent`` never bypasses ``_emit``.
"""

import ast
import json
from dataclasses import FrozenInstanceError, asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import patch

import pytest

from ee.agenthub.cluster_rca import falcon_bridge
from ee.agenthub.cluster_rca.agent import MODEL_FAILED, ClusterAnalysisAgent
from ee.agenthub.cluster_rca.constants import Confidence, FindingType
from ee.agenthub.cluster_rca.types import (
    AGENT_EVENT_TYPES,
    WS_EVENT_TYPES,
    AgentDoneEvent,
    AgentErrorEvent,
    AgentEvent,
    AgentFindingEvent,
    AgentReasoningEvent,
    AgentStatusEvent,
    AgentSynthesisEvent,
    AgentToolCallEvent,
    AgentToolResultEvent,
    ClusterAnalysisResult,
    ClusterFinding,
    ClusterSynthesis,
    WsEvent,
)

CLUSTER_UUID = "11111111-1111-1111-1111-111111111111"
PROJECT_UUID = "22222222-2222-2222-2222-222222222222"
TRACE_UUID = "33333333-3333-3333-3333-333333333333"
SPAN_UUID = "44444444-4444-4444-4444-444444444444"
CONTEXT_INFO = {"entity_type": "error_cluster", "entity_id": "E-CONTRACT"}

EXPECTED_AGENT_KEYS: dict[str, set[str]] = {
    "status": {"phase", "detail"},
    "reasoning": {"turn", "reasoning", "content"},
    "tool_call": {"tool", "args", "turn"},
    "tool_result": {"tool", "result", "turn"},
    "finding": {
        "finding_id",
        "finding_type",
        "title",
        "description",
        "confidence",
        "evidence_trace_ids",
        "evidence_span_ids",
        "metadata",
    },
    "synthesis": {
        "synthesis",
        "fix",
        "confidence",
        "evidence_trace_ids",
        "suggested_questions",
    },
    "done": {
        "turn_count",
        "terminated_reason",
        "error",
        "finding_count",
        "has_synthesis",
    },
    "error": {"message", "turn"},
}

EXPECTED_WS_KEYS: dict[str, set[str]] = {
    "rca_status": {"message_id", "phase", "detail"},
    "rca_reasoning": {"message_id", "turn", "reasoning", "content"},
    "rca_step_start": {"message_id", "call_id", "tool", "args", "turn"},
    "rca_step_result": {"message_id", "call_id", "tool", "result", "turn"},
    "rca_synthesis": {
        "message_id",
        "synthesis",
        "fix",
        "confidence",
        "evidence_trace_ids",
        "suggested_questions",
    },
    "error": {"message_id", "error"},
}


def _sample_finding() -> ClusterFinding:
    return ClusterFinding(
        finding_type=FindingType.FAILURE_MODE,
        title="Auth client timeout spike",
        description="Upstream auth requests exceed the 5s socket deadline.",
        confidence=Confidence.HIGH,
        evidence_trace_ids=[TRACE_UUID],
        evidence_span_ids=[SPAN_UUID],
        metadata={"service": "auth-edge"},
    )


def _sample_synthesis() -> ClusterSynthesis:
    return ClusterSynthesis(
        synthesis="All failing spans time out in the auth client on v2.",
        fix="Increase the auth client timeout and roll back v2 retries.",
        confidence=Confidence.HIGH,
        evidence_trace_ids=[TRACE_UUID],
        suggested_questions=["Which deploy introduced v2?"],
    )


def _tool_call(call_id: str, name: str, args: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _llm_reply(
    *,
    tool_calls: list[SimpleNamespace] | None = None,
    finish_reason: str = "tool_calls",
    reasoning: str | None = None,
    content: str | None = None,
    cost_usd: float = 0.0,
) -> SimpleNamespace:
    dumped_calls = [
        {
            "id": tc.id,
            "type": "function",
            "function": {
                "name": tc.function.name,
                "arguments": tc.function.arguments,
            },
        }
        for tc in (tool_calls or [])
    ]
    message_dump: dict[str, Any] = {
        "role": "assistant",
        "content": content,
    }
    if reasoning is not None:
        message_dump["reasoning_content"] = reasoning
    if dumped_calls:
        message_dump["tool_calls"] = dumped_calls
    message = SimpleNamespace(
        content=content,
        reasoning_content=reasoning,
        tool_calls=tool_calls,
        model_dump=lambda: dict(message_dump),
    )
    return SimpleNamespace(
        response=SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason=finish_reason)]
        ),
        cost_usd=cost_usd,
    )


class TestAgentEventRegistryAndShapes:
    def test_unions_and_registries_cover_exact_event_sets(self):
        assert set(get_args(AgentEvent)) == set(AGENT_EVENT_TYPES)
        agent_types = [cls.EVENT_TYPE for cls in AGENT_EVENT_TYPES]
        assert len(agent_types) == len(set(agent_types))
        assert set(agent_types) == set(EXPECTED_AGENT_KEYS)

        assert set(get_args(WsEvent)) == set(WS_EVENT_TYPES)
        ws_types = [cls.TYPE for cls in WS_EVENT_TYPES]
        assert len(ws_types) == len(set(ws_types))
        assert set(ws_types) == set(EXPECTED_WS_KEYS)

    def test_every_agent_event_round_trips_exact_keys_and_json(self):
        finding = _sample_finding()
        synthesis = _sample_synthesis()
        samples: list[AgentEvent] = [
            AgentStatusEvent(
                phase="reading_context",
                detail="Reading cluster context…",
            ),
            AgentReasoningEvent(
                turn=1,
                reasoning="Checking version distribution.",
                content="Let me aggregate by version.",
            ),
            AgentToolCallEvent(
                tool="aggregate",
                args={"metric": "trace_count", "group_by": "version"},
                turn=1,
            ),
            AgentToolResultEvent(
                tool="aggregate",
                result={"buckets": [{"key": "v2", "count": 9}], "total": 10},
                turn=1,
            ),
            AgentFindingEvent.from_finding("F001", finding),
            AgentSynthesisEvent.from_synthesis(synthesis),
            AgentDoneEvent(
                turn_count=2,
                terminated_reason="synthesis_submitted",
                error=None,
                finding_count=1,
                has_synthesis=True,
            ),
            AgentErrorEvent(message="gateway timeout", turn=2),
        ]

        assert {type(evt) for evt in samples} == set(AGENT_EVENT_TYPES)
        for evt in samples:
            payload = evt.to_payload()
            assert "EVENT_TYPE" not in payload
            assert set(payload) == EXPECTED_AGENT_KEYS[evt.EVENT_TYPE]
            decoded = json.loads(json.dumps(payload))
            assert set(decoded) == EXPECTED_AGENT_KEYS[evt.EVENT_TYPE]

    def test_from_finding_and_from_synthesis_match_asdict_and_isolate_copies(self):
        finding = _sample_finding()
        finding_evt = AgentFindingEvent.from_finding("F001", finding)
        finding_payload = finding_evt.to_payload()
        assert finding_payload == {"finding_id": "F001", **asdict(finding)}
        finding_payload["evidence_trace_ids"].append("mutated")
        finding_payload["metadata"]["extra"] = True
        assert finding.evidence_trace_ids == [TRACE_UUID]
        assert finding.metadata == {"service": "auth-edge"}
        assert finding_evt.evidence_trace_ids == [TRACE_UUID]
        assert finding_evt.metadata == {"service": "auth-edge"}

        synthesis = _sample_synthesis()
        synthesis_evt = AgentSynthesisEvent.from_synthesis(synthesis)
        synthesis_payload = synthesis_evt.to_payload()
        assert synthesis_payload == asdict(synthesis)
        synthesis_payload["suggested_questions"].append("mutated")
        assert synthesis.suggested_questions == ["Which deploy introduced v2?"]
        assert synthesis_evt.suggested_questions == ["Which deploy introduced v2?"]

    def test_events_are_frozen_with_independent_default_factories(self):
        evt = AgentStatusEvent(phase="investigating", detail="Working…")
        with pytest.raises(FrozenInstanceError):
            evt.phase = "mutated"

        first = AgentSynthesisEvent(
            synthesis="a",
            fix="b",
            confidence=Confidence.LOW,
        )
        second = AgentSynthesisEvent(
            synthesis="c",
            fix="d",
            confidence=Confidence.LOW,
        )
        assert first.evidence_trace_ids is not second.evidence_trace_ids
        assert first.suggested_questions is not second.suggested_questions


class TestAgentToBridgeToWsContract:
    async def test_all_typed_agent_events_map_cleanly_through_bridge_to_ws_frames(self):
        finding = _sample_finding()
        synthesis = _sample_synthesis()
        scripted_events: list[AgentEvent] = [
            AgentStatusEvent(
                phase="reading_context",
                detail="Reading cluster context…",
            ),
            AgentStatusEvent(
                phase="investigating",
                detail="Investigating the failures…",
            ),
            AgentReasoningEvent(
                turn=1,
                reasoning="Failures cluster on v2.",
                content="Aggregating traces by version.",
            ),
            AgentToolCallEvent(
                tool="aggregate",
                args={"metric": "trace_count", "group_by": "version"},
                turn=1,
            ),
            AgentToolResultEvent(
                tool="aggregate",
                result={"buckets": [{"key": "v2", "count": 9}]},
                turn=1,
            ),
            AgentFindingEvent.from_finding("F001", finding),
            AgentToolCallEvent(
                tool="submit_synthesis",
                args={"confidence": "H", "synthesis": synthesis.synthesis},
                turn=2,
            ),
            AgentSynthesisEvent.from_synthesis(synthesis),
            AgentToolResultEvent(
                tool="submit_synthesis",
                result={"status": "accepted", "investigation_complete": True},
                turn=2,
            ),
            AgentErrorEvent(message="transient upstream issue", turn=2),
            AgentDoneEvent(
                turn_count=2,
                terminated_reason="synthesis_submitted",
                error=None,
                finding_count=1,
                has_synthesis=True,
            ),
        ]
        assert {type(evt) for evt in scripted_events} == set(AGENT_EVENT_TYPES)

        class StubTypedAgent:
            def __init__(self, **kwargs: Any):
                self._on_event = kwargs["on_event"]

            def run(self) -> ClusterAnalysisResult:
                for evt in scripted_events:
                    allowed = self._on_event(evt.EVENT_TYPE, evt.to_payload())
                    if evt.EVENT_TYPE == "tool_call":
                        assert allowed is not False
                return ClusterAnalysisResult(
                    cluster_id="E-CONTRACT",
                    synthesis=synthesis,
                    findings=[finding],
                    turn_count=2,
                    terminated_reason="synthesis_submitted",
                    investigation_complete=True,
                )

        frames: list[dict[str, Any]] = []
        persisted_traces: list[list[dict[str, Any]]] = []

        async def send_callback(frame: dict[str, Any]) -> None:
            frames.append(frame)

        def fake_persist(
            cluster_uuid: str,
            result: Any,
            error_count: int,
            trace: list[dict[str, Any]],
            **kwargs: Any,
        ) -> bool:
            persisted_traces.append(list(trace))
            return True

        ctx = SimpleNamespace(organization=object(), workspace=object())
        with (
            patch.object(
                falcon_bridge,
                "_resolve_cluster",
                return_value=(CLUSTER_UUID, PROJECT_UUID, 12),
            ),
            patch.object(falcon_bridge, "_can_write_cluster", return_value=True),
            patch.object(falcon_bridge, "persist_run_result", side_effect=fake_persist),
            patch.object(falcon_bridge, "_bill_cost_from_thread"),
            patch.object(falcon_bridge, "close_old_connections"),
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                StubTypedAgent,
            ),
        ):
            reply = await falcon_bridge.run_cluster_rca(
                tool_context=ctx,
                context_info=CONTEXT_INFO,
                user_message="/cluster-rca",
                send_callback=send_callback,
            )

        assert reply is not None
        msg_id = reply["id"]
        assert [f["type"] for f in frames] == [
            "rca_status",
            "rca_status",
            "rca_reasoning",
            "rca_step_start",
            "rca_step_result",
            "rca_step_start",
            "rca_synthesis",
            "rca_step_result",
            "error",
        ]
        assert {f["type"] for f in frames} == set(EXPECTED_WS_KEYS)
        for frame in frames:
            assert set(frame) == {"type", "data"}
            assert "TYPE" not in frame["data"]
            assert set(frame["data"]) == EXPECTED_WS_KEYS[frame["type"]]
            assert frame["data"]["message_id"] == msg_id

        assert frames[0]["data"]["phase"] == "reading_context"
        assert frames[0]["data"]["detail"] == "Reading cluster context…"
        assert frames[1]["data"]["phase"] == "investigating"
        assert frames[2]["data"]["turn"] == 1
        assert frames[2]["data"]["reasoning"] == "Failures cluster on v2."
        assert frames[2]["data"]["content"] == "Aggregating traces by version."
        assert frames[3]["data"]["call_id"] == "rca-1"
        assert frames[3]["data"]["tool"] == "aggregate"
        assert frames[3]["data"]["args"] == {
            "metric": "trace_count",
            "group_by": "version",
        }
        assert frames[3]["data"]["turn"] == 1
        assert frames[4]["data"]["call_id"] == "rca-1"
        assert frames[4]["data"]["tool"] == "aggregate"
        assert frames[4]["data"]["result"] == {"buckets": [{"key": "v2", "count": 9}]}
        assert frames[4]["data"]["turn"] == 1
        assert frames[5]["data"]["call_id"] == "rca-2"
        assert frames[5]["data"]["tool"] == "submit_synthesis"
        assert frames[6]["data"]["synthesis"] == synthesis.synthesis
        assert frames[6]["data"]["fix"] == synthesis.fix
        assert frames[6]["data"]["confidence"] == Confidence.HIGH
        assert frames[6]["data"]["evidence_trace_ids"] == [TRACE_UUID]
        assert frames[6]["data"]["suggested_questions"] == [
            "Which deploy introduced v2?"
        ]
        assert frames[7]["data"]["call_id"] == "rca-2"
        assert frames[7]["data"]["tool"] == "submit_synthesis"
        assert frames[8]["data"]["error"] == "transient upstream issue"

        assert len(persisted_traces) == 1
        trace = persisted_traces[0]
        assert [entry["type"] for entry in trace] == [
            "reasoning",
            "step_start",
            "step_result",
            "step_start",
            "synthesis",
            "step_result",
        ]
        assert trace[0]["text"] == "Failures cluster on v2."
        assert trace[1]["call_id"] == "rca-1"
        assert trace[1]["tool"] == "aggregate"
        assert trace[2]["result"] == {"buckets": [{"key": "v2", "count": 9}]}
        assert trace[4]["synthesis"] == synthesis.synthesis
        assert trace[4]["fix"] == synthesis.fix
        assert trace[4]["confidence"] == Confidence.HIGH
        assert trace[4]["suggested_questions"] == ["Which deploy introduced v2?"]
        assert reply["tool_calls"] == [
            {
                "tool_name": "aggregate",
                "params": {"metric": "trace_count", "group_by": "version"},
            },
            {
                "tool_name": "submit_synthesis",
                "params": {"confidence": "H", "synthesis": synthesis.synthesis},
            },
        ]


class TestRealClusterAnalysisAgentEmitsContract:
    @staticmethod
    def _cluster_context(cluster_ref: str, project_id: str) -> dict[str, str]:
        return {
            "uuid": CLUSTER_UUID,
            "label": "E-CONTRACT",
            "project_id": project_id,
        }

    async def test_real_agent_normal_run_streams_typed_events_through_bridge(self):
        replies = [
            _llm_reply(
                reasoning="Checking traces and logging the timeout pattern.",
                content="Inspecting trace list first.",
                tool_calls=[
                    _tool_call("tc-1", "list", {"dimension": "traces"}),
                    _tool_call(
                        "tc-2",
                        "submit_finding",
                        {
                            "finding_type": "failure_mode",
                            "title": "Auth timeout",
                            "description": "Every span exceeds 5s.",
                            "confidence": "H",
                            "evidence_trace_ids": [TRACE_UUID],
                            "evidence_span_ids": [SPAN_UUID],
                        },
                    ),
                ],
            ),
            _llm_reply(
                reasoning="Root cause confirmed from evidence.",
                tool_calls=[
                    _tool_call(
                        "tc-3",
                        "submit_synthesis",
                        {
                            "synthesis": "Auth calls time out under load.",
                            "fix": "Raise the auth client timeout.",
                            "confidence": "H",
                            "evidence_trace_ids": [TRACE_UUID],
                            "suggested_questions": ["When did timeouts begin?"],
                        },
                    )
                ],
            ),
        ]

        emitted_events: list[AgentEvent] = []
        frames: list[dict[str, Any]] = []
        original_emit = ClusterAnalysisAgent._emit

        def _spy_emit(agent_self: ClusterAnalysisAgent, event: Any) -> bool | None:
            emitted_events.append(event)
            return original_emit(agent_self, event)

        def _execute_tool(
            agent_self: ClusterAnalysisAgent, name: str, args: dict[str, Any]
        ) -> dict[str, Any]:
            if name == "submit_finding":
                return agent_self._tool_submit_finding(**args)
            if name == "submit_synthesis":
                return agent_self._tool_submit_synthesis(**args)
            return {
                "items": [{"trace_id": TRACE_UUID, "span_id": SPAN_UUID}],
                "total_count": 1,
            }

        async def send_callback(frame: dict[str, Any]) -> None:
            frames.append(frame)

        ctx = SimpleNamespace(organization=object(), workspace=object())
        with (
            patch.object(
                falcon_bridge,
                "_resolve_cluster",
                return_value=(CLUSTER_UUID, PROJECT_UUID, 5),
            ),
            patch.object(falcon_bridge, "_can_write_cluster", return_value=True),
            patch.object(falcon_bridge, "persist_run_result", return_value=True),
            patch.object(falcon_bridge, "_bill_cost_from_thread"),
            patch.object(falcon_bridge, "close_old_connections"),
            patch(
                "ee.agenthub.cluster_rca.agent.call_llm_raw",
                side_effect=lambda _client, **kw: replies.pop(0),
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
                side_effect=self._cluster_context,
            ),
            patch.object(
                ClusterAnalysisAgent,
                "_initial_messages",
                side_effect=lambda: [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "investigate"},
                ],
            ),
            patch.object(
                ClusterAnalysisAgent, "_grounding_gate_error", return_value=None
            ),
            patch.object(ClusterAnalysisAgent, "_execute_tool", _execute_tool),
            patch.object(ClusterAnalysisAgent, "_emit", _spy_emit),
        ):
            reply = await falcon_bridge.run_cluster_rca(
                tool_context=ctx,
                context_info=CONTEXT_INFO,
                user_message="/cluster-rca",
                send_callback=send_callback,
            )

        assert reply is not None
        assert all(isinstance(evt, AGENT_EVENT_TYPES) for evt in emitted_events)
        assert {evt.EVENT_TYPE for evt in emitted_events} == {
            "status",
            "reasoning",
            "tool_call",
            "tool_result",
            "finding",
            "synthesis",
            "done",
        }
        finding_evts = [e for e in emitted_events if isinstance(e, AgentFindingEvent)]
        assert len(finding_evts) == 1
        assert finding_evts[0].finding_id == "F001"
        assert finding_evts[0].evidence_trace_ids == [TRACE_UUID]
        assert finding_evts[0].evidence_span_ids == [SPAN_UUID]

        done_evts = [e for e in emitted_events if isinstance(e, AgentDoneEvent)]
        assert len(done_evts) == 1
        assert done_evts[0].terminated_reason == "synthesis_submitted"
        assert done_evts[0].finding_count == 1
        assert done_evts[0].has_synthesis is True

        for frame in frames:
            assert set(frame) == {"type", "data"}
            assert set(frame["data"]) == EXPECTED_WS_KEYS[frame["type"]]
            assert frame["data"]["message_id"] == reply["id"]

        synth_frames = [f for f in frames if f["type"] == "rca_synthesis"]
        assert len(synth_frames) == 1
        assert synth_frames[0]["data"]["synthesis"] == "Auth calls time out under load."
        assert synth_frames[0]["data"]["fix"] == "Raise the auth client timeout."
        assert synth_frames[0]["data"]["confidence"] == Confidence.MEDIUM
        assert synth_frames[0]["data"]["evidence_trace_ids"] == [TRACE_UUID]
        assert synth_frames[0]["data"]["suggested_questions"] == [
            "When did timeouts begin?"
        ]

    def test_real_agent_error_and_fallback_synthesis_emit_typed_events(self):
        call_count = 0

        def _model(_client: Any, **kwargs: Any) -> SimpleNamespace:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("gateway timeout")
            return _llm_reply(finish_reason="stop", content="No conclusion.")

        emitted_events: list[AgentEvent] = []
        callbacks: list[tuple[str, dict[str, Any]]] = []
        original_emit = ClusterAnalysisAgent._emit

        def _spy_emit(agent_self: ClusterAnalysisAgent, event: Any) -> bool | None:
            emitted_events.append(event)
            return original_emit(agent_self, event)

        with (
            patch("ee.agenthub.cluster_rca.agent.call_llm_raw", side_effect=_model),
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
                side_effect=self._cluster_context,
            ),
            patch.object(
                ClusterAnalysisAgent,
                "_initial_messages",
                side_effect=lambda: [{"role": "system", "content": "sys"}],
            ),
            patch.object(ClusterAnalysisAgent, "_emit", _spy_emit),
        ):
            agent = ClusterAnalysisAgent(
                cluster_id=CLUSTER_UUID,
                project_id=PROJECT_UUID,
                on_event=lambda kind, payload: callbacks.append((kind, payload)),
            )
            # An earlier turn answered and found something. Without that a failed run
            # concludes nothing (test_persist_gate.py).
            agent._model_replied = True
            agent.findings = [
                ClusterFinding(
                    finding_type=FindingType.FAILURE_MODE,
                    title="Lookups fail with 410",
                    description="",
                    confidence=Confidence.MEDIUM,
                )
            ]
            result = agent.run()

        assert result.terminated_reason == "error"
        assert result.error == "gateway timeout"
        assert result.synthesis_is_last_resort is True
        assert len(emitted_events) == len(callbacks)
        for evt, (kind, payload) in zip(emitted_events, callbacks, strict=True):
            assert isinstance(evt, AGENT_EVENT_TYPES)
            assert kind == evt.EVENT_TYPE
            assert payload == evt.to_payload()
            assert set(payload) == EXPECTED_AGENT_KEYS[kind]

        error_evts = [e for e in emitted_events if isinstance(e, AgentErrorEvent)]
        assert error_evts == [AgentErrorEvent(message=MODEL_FAILED, turn=1)]
        reasoning_evts = [
            e for e in emitted_events if isinstance(e, AgentReasoningEvent)
        ]
        assert len(reasoning_evts) == 1
        assert reasoning_evts[0].turn == 1
        assert reasoning_evts[0].content is None
        synth_evts = [e for e in emitted_events if isinstance(e, AgentSynthesisEvent)]
        assert len(synth_evts) == 1
        assert synth_evts[0].confidence == Confidence.LOW
        done_evts = [e for e in emitted_events if isinstance(e, AgentDoneEvent)]
        assert done_evts == [
            AgentDoneEvent(
                turn_count=1,
                terminated_reason="error",
                error="gateway timeout",
                finding_count=1,
                has_synthesis=True,
            )
        ]

    def test_real_agent_forced_synthesis_tool_result_emits_typed_event(self):
        replies = [
            _llm_reply(finish_reason="stop", content="Ending early."),
            _llm_reply(
                tool_calls=[
                    _tool_call(
                        "tc-forced",
                        "submit_synthesis",
                        {
                            "synthesis": "Pool saturation causes upstream failures.",
                            "fix": "Increase connection pool capacity.",
                            "confidence": "M",
                            "evidence_trace_ids": [TRACE_UUID],
                        },
                    )
                ]
            ),
        ]

        emitted_events: list[AgentEvent] = []
        original_emit = ClusterAnalysisAgent._emit

        def _spy_emit(agent_self: ClusterAnalysisAgent, event: Any) -> bool | None:
            emitted_events.append(event)
            return original_emit(agent_self, event)

        def _execute_tool(
            agent_self: ClusterAnalysisAgent, name: str, args: dict[str, Any]
        ) -> dict[str, Any]:
            assert name == "submit_synthesis"
            return agent_self._tool_submit_synthesis(**args)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.call_llm_raw",
                side_effect=lambda _client, **kw: replies.pop(0),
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
                side_effect=self._cluster_context,
            ),
            patch.object(
                ClusterAnalysisAgent,
                "_initial_messages",
                side_effect=lambda: [{"role": "system", "content": "sys"}],
            ),
            patch.object(ClusterAnalysisAgent, "_execute_tool", _execute_tool),
            patch.object(ClusterAnalysisAgent, "_emit", _spy_emit),
        ):
            agent = ClusterAnalysisAgent(
                cluster_id=CLUSTER_UUID,
                project_id=PROJECT_UUID,
            )
            result = agent.run()

        assert result.terminated_reason == "synthesis_forced"
        tool_results = [
            e for e in emitted_events if isinstance(e, AgentToolResultEvent)
        ]
        assert len(tool_results) == 1
        assert tool_results[0].tool == "submit_synthesis"
        assert tool_results[0].turn == 1
        assert tool_results[0].result == {
            "status": "accepted",
            "investigation_complete": True,
        }

    def test_agent_emits_only_via_typed_helper_and_covers_all_event_types(self):
        agent_path = Path(__file__).resolve().parent.parent / "agent.py"
        agent_source = agent_path.read_text(encoding="utf-8")
        tree = ast.parse(agent_source)
        agent_cls = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "ClusterAnalysisAgent"
        )

        direct_on_event_methods: list[str] = []
        emitted_event_classes: list[str] = []
        valid_names = {cls.__name__ for cls in AGENT_EVENT_TYPES}

        for member in agent_cls.body:
            if not isinstance(member, ast.FunctionDef):
                continue
            for node in ast.walk(member):
                if not isinstance(node, ast.Call):
                    continue
                if not (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "self"
                ):
                    continue
                if node.func.attr == "on_event":
                    direct_on_event_methods.append(member.name)
                elif node.func.attr == "_emit":
                    assert len(node.args) == 1
                    arg = node.args[0]
                    assert isinstance(arg, ast.Call), (
                        f"{member.name} must pass a typed Agent*Event to _emit"
                    )
                    if isinstance(arg.func, ast.Name):
                        cls_name = arg.func.id
                    elif isinstance(arg.func, ast.Attribute) and isinstance(
                        arg.func.value, ast.Name
                    ):
                        cls_name = arg.func.value.id
                    else:
                        pytest.fail(
                            f"Unexpected _emit expression in {member.name}: "
                            f"{ast.dump(arg)}"
                        )
                    assert cls_name in valid_names, (
                        f"{member.name} emitted unknown event type {cls_name!r}"
                    )
                    emitted_event_classes.append(cls_name)

        assert direct_on_event_methods == ["_emit"]
        assert set(emitted_event_classes) == valid_names
