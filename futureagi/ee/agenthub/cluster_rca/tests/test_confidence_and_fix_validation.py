"""Regression tests for submit-time confidence rubric and fix expressibility.

Drives real PostgreSQL ``TraceErrorGroup``, ``ErrorClusterTraces``, and
``CustomEvalConfig`` rows through ``ClusterAnalysisAgent`` and the live eval
mapping grammar in ``tracer.utils.eval`` (``_resolve_trace_path`` /
``_resolve_collection_path``):

  1. High confidence requires (a) >= min(5, ceil(20% of members)) distinct
     traces read at depth, (b) >= 3 distinct conversations/sessions among those
     traces, and (c) at least one falsifying tool call; otherwise capped at M.
  2. Budget-exhaustion forced synthesis (``max_turns`` or ``cost_ceiling``)
     unconditionally caps confidence at L.
  3. Fixes proposing eval-mapping changes are validated against the live
     mapping grammar over sampled traces, rejecting unsatisfiable dotted paths
     and sub-selections from plain-string fields.
  4. Fixes proposing to propagate a runtime field require that field to appear
     in at least one sampled span, and reject session-context dependencies when
     the cluster has zero sessions.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent
from ee.agenthub.cluster_rca.constants import Confidence
from ee.agenthub.cluster_rca.tools import ERROR_CODE_INVALID_ARGS
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)


@pytest.fixture
def project(db):
    """Project with cleared workspace context, matching production workers."""
    user = User.objects.create_user(
        email=f"rca-val-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="x",
        name="RCA Val",
    )
    org = Organization.objects.create(name=f"RCA Val Org {uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(
        name="Default WS",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    proj = Project.objects.create(
        name="RCA Val Project",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    clear_workspace_context()
    return proj


def _make_cluster(
    project: Project,
    label: str,
    *,
    source: str = ClusterSource.EVAL,
    trace_count: int = 25,
    success_trace_id: uuid.UUID | None = None,
) -> tuple[TraceErrorGroup, list[str]]:
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=label,
        error_type=f"{label}-err",
        source=source,
        title=f"{label} issue",
        first_seen=now,
        last_seen=now,
        error_count=trace_count,
        unique_traces=trace_count,
        success_trace_id=success_trace_id,
    )
    trace_ids: list[str] = []
    for _ in range(trace_count):
        tid = str(uuid.uuid4())
        ErrorClusterTraces.objects.create(cluster=cluster, trace_id=tid)
        trace_ids.append(tid)
    return cluster, trace_ids


def _make_agent(cluster: TraceErrorGroup, project: Project) -> ClusterAnalysisAgent:
    with (
        patch(
            "ee.agenthub.cluster_rca.agent.build_project_schema_context",
            return_value="",
        ),
        patch(
            "ee.agenthub.cluster_rca.agent.get_gateway_client",
            return_value=object(),
        ),
    ):
        return ClusterAnalysisAgent(
            cluster_id=cluster.cluster_id,
            project_id=str(project.id),
        )


def _span_row(
    span_id: str,
    *,
    name: str = "agent_root",
    observation_type: str = "AGENT",
    status: str = "OK",
    input_val: object = "hello",
    output_val: object = "world",
    session_id: str | None = None,
    parent_span_id: str | None = None,
) -> dict:
    return {
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "name": name,
        "observation_type": observation_type,
        "status": status,
        "status_message": "failed" if status == "ERROR" else None,
        "latency_ms": 120.0,
        "input": input_val,
        "output": output_val,
        "trace_name": "chat",
        "trace_session_id": session_id,
        "tags": "[]",
    }


def _read_trace_through_agent(
    agent: ClusterAnalysisAgent,
    trace_uuid: str,
    spans: list[dict],
    *,
    depth: str = "summary",
) -> dict:
    label = agent._mint_alias("trace", trace_uuid)
    with (
        patch(
            "ee.agenthub.cluster_rca.agent.spans_for_trace",
            return_value=spans,
        ),
        patch(
            "ee.agenthub.cluster_rca.agent.list_attributes_for_trace",
            return_value=[],
        ),
    ):
        return agent._execute_tool(
            "read",
            {"entity": "trace", "id": label, "depth": depth},
        )


def _tool_reply(
    name: str, args: dict, call_id: str, *, cost_usd: float = 0.0
) -> SimpleNamespace:
    call = SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )
    message = SimpleNamespace(
        content=None,
        tool_calls=[call],
        model_dump=lambda: {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        },
    )
    return SimpleNamespace(
        response=SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="tool_calls")]
        ),
        cost_usd=cost_usd,
    )


def _stop_reply(*, cost_usd: float = 0.0) -> SimpleNamespace:
    message = SimpleNamespace(
        content=None,
        tool_calls=None,
        model_dump=lambda: {"role": "assistant", "content": None},
    )
    return SimpleNamespace(
        response=SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")]
        ),
        cost_usd=cost_usd,
    )


@pytest.mark.django_db
class TestConfidenceRubricEnforcement:
    """Enforce High-confidence clauses (a)+(b)+(c) and budget-exhausted L cap."""

    def test_high_capped_to_medium_when_trace_reads_below_minimum(self, project):
        """30-member cluster requires 5 traces; 3 traces across 3 sessions -> M."""
        cluster, trace_ids = _make_cluster(project, "E-COV01", trace_count=30)
        agent = _make_agent(cluster, project)

        for i in range(3):
            _read_trace_through_agent(
                agent,
                trace_ids[i],
                [_span_row(f"sp-{i}", session_id=f"sess-{i}")],
            )
        with patch(
            "ee.agenthub.cluster_rca.agent.scoped_trace_ids",
            return_value=trace_ids[:2],
        ):
            comp = agent._execute_tool(
                "compare",
                {"set_a": {"status": "ERROR"}, "set_b": {"status": "OK"}},
            )
        assert not comp.get("is_error")

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "Requests fail during tool execution. "
                    "The downstream service times out."
                ),
                "fix": "Increase downstream request timeout.",
                "confidence": "H",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
        assert agent.synthesis.confidence == Confidence.MEDIUM
        assert agent._last_confidence_calibration is not None
        assert agent._last_confidence_calibration.was_capped is True
        assert any(
            "distinct trace" in r for r in agent._last_confidence_calibration.reasons
        )

    def test_high_allowed_via_20_percent_rule_on_small_cluster(self, project):
        """15-member cluster needs min(5, ceil(20%*15)) = 3 traces."""
        cluster, trace_ids = _make_cluster(project, "E-COV02", trace_count=15)
        agent = _make_agent(cluster, project)

        for i in range(3):
            _read_trace_through_agent(
                agent,
                trace_ids[i],
                [_span_row(f"sp-{i}", session_id=f"sess-{i}")],
            )
        with patch(
            "ee.agenthub.cluster_rca.agent.scoped_trace_ids",
            return_value=trace_ids[:2],
        ):
            comp = agent._execute_tool(
                "compare",
                {"set_a": {"status": "ERROR"}, "set_b": {"status": "OK"}},
            )
        assert not comp.get("is_error")

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "Downstream billing calls fail. "
                    "Only error traces hit the expired credential path."
                ),
                "fix": "Rotate the billing service credential.",
                "confidence": "H",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
        assert agent.synthesis.confidence == Confidence.HIGH
        assert agent._last_confidence_calibration is not None
        assert agent._last_confidence_calibration.was_capped is False

    def test_high_capped_to_medium_when_fewer_than_3_sessions(self, project):
        """5 traces read across only 2 sessions fails clause (b) -> capped at M."""
        cluster, trace_ids = _make_cluster(project, "E-SESS01", trace_count=25)
        agent = _make_agent(cluster, project)

        for i in range(5):
            sess = "sess-a" if i < 3 else "sess-b"
            _read_trace_through_agent(
                agent,
                trace_ids[i],
                [_span_row(f"sp-{i}", session_id=sess)],
            )
        with patch(
            "ee.agenthub.cluster_rca.agent.scoped_trace_ids",
            return_value=trace_ids[:2],
        ):
            comp = agent._execute_tool(
                "compare",
                {"set_a": {"status": "ERROR"}, "set_b": {"status": "OK"}},
            )
        assert not comp.get("is_error")

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "Multi-turn retries fail repeatedly. "
                    "The upstream cache returns stale state."
                ),
                "fix": "Invalidate the upstream cache key on retry.",
                "confidence": "H",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
        assert agent.synthesis.confidence == Confidence.MEDIUM
        assert agent._last_confidence_calibration is not None
        assert any(
            "distinct session" in r for r in agent._last_confidence_calibration.reasons
        )

    def test_high_capped_to_medium_without_falsifying_check(self, project):
        """5 traces across 3 sessions with zero falsifying queries fails clause (c)."""
        cluster, trace_ids = _make_cluster(project, "E-FALS01", trace_count=25)
        agent = _make_agent(cluster, project)

        for i in range(5):
            _read_trace_through_agent(
                agent,
                trace_ids[i],
                [_span_row(f"sp-{i}", session_id=f"sess-{i % 3}")],
            )
        # Unfiltered aggregate does NOT satisfy clause (c).
        with patch(
            "ee.agenthub.cluster_rca.agent.aggregate_trace_field",
            return_value=([{"key": "(none)", "count": 25}], 25),
        ):
            agent._execute_tool(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": "version"},
            )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "All five sampled traces fail formatting. "
                    "The prompt lacks an explicit schema instruction."
                ),
                "fix": "Add a strict output schema to the system prompt.",
                "confidence": "H",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
        assert agent.synthesis.confidence == Confidence.MEDIUM
        assert agent._last_confidence_calibration is not None
        assert any(
            "falsifying" in r for r in agent._last_confidence_calibration.reasons
        )

    @pytest.mark.parametrize(
        "falsifier",
        ["compare", "control_trace", "filtered_aggregate", "search", "timeline"],
    )
    def test_high_allowed_when_all_three_clauses_satisfied(self, project, falsifier):
        success_tid = uuid.uuid4()
        cluster, trace_ids = _make_cluster(
            project,
            f"E-OK-{falsifier[:4].upper()}",
            trace_count=25,
            success_trace_id=success_tid,
        )
        agent = _make_agent(cluster, project)

        with patch(
            "ee.agenthub.cluster_rca.agent.aggregate_span_field",
            return_value=([{"key": "ERROR", "count": 25}], 25),
        ):
            agent._execute_tool("read", {"entity": "cluster", "id": cluster.cluster_id})

        for i in range(5):
            _read_trace_through_agent(
                agent,
                trace_ids[i],
                [_span_row(f"sp-{i}", session_id=f"sess-{i % 3}")],
            )

        if falsifier == "compare":
            with patch(
                "ee.agenthub.cluster_rca.agent.scoped_trace_ids",
                return_value=trace_ids[:5],
            ):
                probe = agent._execute_tool(
                    "compare",
                    {"set_a": {"status": "ERROR"}, "set_b": {"status": "OK"}},
                )
            assert not probe.get("is_error")
        elif falsifier == "control_trace":
            probe = _read_trace_through_agent(
                agent,
                str(success_tid),
                [_span_row("sp-ok", status="OK", session_id="sess-ok")],
            )
            assert not probe.get("is_error")
        elif falsifier == "filtered_aggregate":
            with (
                patch(
                    "ee.agenthub.cluster_rca.agent.scoped_trace_ids",
                    return_value=trace_ids[:5],
                ),
                patch(
                    "ee.agenthub.cluster_rca.agent.aggregate_span_field",
                    return_value=([{"key": "ERROR", "count": 5}], 5),
                ),
            ):
                probe = agent._execute_tool(
                    "aggregate",
                    {
                        "metric": "span_count",
                        "filter": {"attr.region": "us-east"},
                        "group_by": "span_status",
                    },
                )
            assert not probe.get("is_error")
        elif falsifier == "search":
            probe = agent._execute_tool(
                "search",
                {"entity": "scan_issues", "query": "ConnectionRefused", "filter": {}},
            )
            assert not probe.get("is_error")
        elif falsifier == "timeline":
            with patch(
                "ee.agenthub.cluster_rca.agent.timeline_trace_counts",
                return_value=[{"bucket_start": "2026-12-12T00:00:00Z", "count": 25}],
            ):
                probe = agent._execute_tool(
                    "timeline",
                    {"bucket": "hour", "filter": {}},
                )
            assert not probe.get("is_error")

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "Regional calls fail with connection timeouts. "
                    "Passing traces route to the healthy cluster."
                ),
                "fix": "Fail over traffic away from the degraded region.",
                "confidence": "H",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
        assert agent.synthesis.confidence == Confidence.HIGH

    @pytest.mark.parametrize(
        ("exhaustion_mode", "requested_conf"),
        [
            ("max_turns", "H"),
            ("max_turns", "M"),
            ("cost_ceiling", "H"),
            ("cost_ceiling", "M"),
        ],
    )
    def test_budget_exhaustion_forced_synthesis_caps_confidence_at_low(
        self, project, exhaustion_mode, requested_conf
    ):
        """Reproduces E-EF4D735B (M) and S-22158DC2 (H) after budget exhaustion."""
        cluster, _ = _make_cluster(project, "E-BUDGET01", trace_count=5)
        agent = _make_agent(cluster, project)
        agent.max_turns = 1 if exhaustion_mode == "max_turns" else 5
        turn_cost = 6.0 if exhaustion_mode == "cost_ceiling" else 0.01

        replies = [
            _tool_reply(
                "list",
                {"dimension": "sessions", "filter": {}},
                "c1",
                cost_usd=turn_cost,
            ),
            _tool_reply(
                "submit_synthesis",
                {
                    "synthesis": (
                        "Evaluated outputs fail completeness checks. "
                        "Investigation budget ended before isolating the cause."
                    ),
                    "fix": "Inspect the failing prompt responses.",
                    "confidence": requested_conf,
                },
                "c-forced",
            ),
        ]

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.call_llm_raw",
                side_effect=lambda _client, **kw: replies.pop(0),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.distinct_sessions",
                return_value=[],
            ),
        ):
            result = agent.run()

        assert result.terminated_reason == "synthesis_forced"
        assert result.synthesis_is_last_resort is False
        assert result.synthesis is not None
        assert result.synthesis.confidence == Confidence.LOW

    def test_voluntary_stop_forced_synthesis_preserves_medium_confidence(self, project):
        """Non-budget forced synthesis (finish='stop') keeps M without L-capping."""
        cluster, _ = _make_cluster(project, "E-STOP01", trace_count=5)
        agent = _make_agent(cluster, project)

        replies = [
            _stop_reply(),
            _tool_reply(
                "submit_synthesis",
                {
                    "synthesis": "Auth pool exhaustion causes timeouts.",
                    "fix": "Enlarge the connection pool.",
                    "confidence": "M",
                },
                "c-forced",
            ),
        ]

        with patch(
            "ee.agenthub.cluster_rca.agent.call_llm_raw",
            side_effect=lambda _client, **kw: replies.pop(0),
        ):
            result = agent.run()

        assert result.terminated_reason == "synthesis_forced"
        assert result.synthesis_is_last_resort is False
        assert result.synthesis is not None
        assert result.synthesis.confidence == Confidence.MEDIUM

    @pytest.mark.parametrize("exit_mode", ["stop", "max_turns"])
    def test_forced_synthesis_keeps_unverified_fix(self, project, exit_mode):
        cluster, trace_ids = _make_cluster(project, "E-FORCED", trace_count=1)
        agent = _make_agent(cluster, project)
        agent.max_turns = 1
        _read_trace_through_agent(agent, trace_ids[0], [_span_row("sp-root")])
        payload = {
            "synthesis": "The order lookup returns a wrapper around the reply.",
            "fix": "Extract the response from the output of lookup_order.",
            "confidence": "M",
        }
        # The same prose can be revised during the loop, but the final call
        # has no retry. Exercise both a voluntary stop and a rejected last turn.
        first = (
            _stop_reply()
            if exit_mode == "stop"
            else _tool_reply("submit_synthesis", payload, "regular")
        )
        with patch(
            "ee.agenthub.cluster_rca.agent.call_llm_raw",
            side_effect=[first, _tool_reply("submit_synthesis", payload, "forced")],
        ):
            result = agent.run()

        assert result.terminated_reason == "synthesis_forced"
        assert result.synthesis_is_last_resort is False
        assert result.synthesis is not None
        assert result.synthesis.synthesis == payload["synthesis"]
        assert result.synthesis.fix == payload["fix"]
        assert result.synthesis.confidence == Confidence.LOW

    @pytest.mark.parametrize("error_type", [TypeError, RuntimeError])
    def test_evidence_failure_preserves_result_and_debounce(self, project, error_type):
        cluster, trace_ids = _make_cluster(project, "E-EVIDENCE", trace_count=1)
        agent = _make_agent(cluster, project)
        spans = [_span_row("sp-root")]
        with patch.object(agent, "_record_validation_evidence", side_effect=error_type):
            result = _read_trace_through_agent(agent, trace_ids[0], spans)
            repeat = _read_trace_through_agent(agent, trace_ids[0], spans)

        assert result["root"]["output"] == "world"
        assert repeat["code"] == "duplicate_call"


@pytest.mark.django_db
class TestEvalMappingFixExpressibility:
    """Reject unsatisfiable eval-mapping fixes using live tracer.utils.eval grammar."""

    @pytest.mark.parametrize(
        "bad_fix",
        [
            "Update the eval mapping to select the final assistant message "
            "from trace.output.",
            "Update the eval mapping to output.messages.last.",
            "Change the eval mapping output path to spans.assistant.output.",
            "Remap the evaluator input from output to messages.last.content.",
        ],
    )
    def test_rejects_unsatisfiable_eval_mapping_fixes(self, project, bad_fix):
        """Reproduces E-F1044543: trace.output is a str, so dotted paths miss."""
        cluster, trace_ids = _make_cluster(project, "E-F1044543", trace_count=5)
        agent = _make_agent(cluster, project)

        _read_trace_through_agent(
            agent,
            trace_ids[0],
            [
                _span_row(
                    "sp-root",
                    name="root",
                    input_val="Book a table for two",
                    output_val="Your table for two is booked for 7pm.",
                ),
                _span_row(
                    "sp-llm",
                    name="llm_reply",
                    observation_type="LLM",
                    parent_span_id="sp-root",
                    input_val="Book a table for two",
                    output_val="Your table for two is booked for 7pm.",
                ),
            ],
        )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "The evaluator reads a flat trace output string. "
                    "It evaluates the full payload instead of one turn."
                ),
                "fix": bad_fix,
                "confidence": "M",
            },
        )
        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_INVALID_ARGS
        assert agent.synthesis is None
        assert agent._investigation_complete is False

    def test_accepts_satisfiable_mapping_paths_under_live_eval_resolver(self, project):
        """Valid replacement path (spans.last.output) resolves cleanly and passes."""
        cluster, trace_ids = _make_cluster(project, "E-MAPOK1", trace_count=5)
        agent = _make_agent(cluster, project)

        _read_trace_through_agent(
            agent,
            trace_ids[0],
            [
                _span_row(
                    "sp-root",
                    name="root",
                    output_val="Plain text root output",
                ),
                _span_row(
                    "sp-last",
                    name="final_llm",
                    observation_type="LLM",
                    parent_span_id="sp-root",
                    output_val="Final assistant reply",
                ),
            ],
        )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "The eval mapping reads the concatenated root output. "
                    "The final LLM span holds the reply separately."
                ),
                "fix": (
                    "Update the eval mapping from output.messages.last to "
                    "spans.last.output."
                ),
                "confidence": "M",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
        assert agent._investigation_complete is True

    def test_accepts_dotted_output_path_when_trace_output_is_structured_dict(
        self, project
    ):
        cluster, trace_ids = _make_cluster(project, "E-MAPOK2", trace_count=5)
        agent = _make_agent(cluster, project)

        _read_trace_through_agent(
            agent,
            trace_ids[0],
            [
                _span_row(
                    "sp-root",
                    name="root",
                    output_val=json.dumps(
                        {"messages": [{"role": "assistant", "content": "Booked."}]}
                    ),
                ),
            ],
        )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "The eval maps the entire response wrapper object. "
                    "The assistant reply lives at output.messages.0.content."
                ),
                "fix": "Update the eval mapping to output.messages.0.content.",
                "confidence": "M",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None

    def test_decodes_sampled_fields_once_and_preserves_opaque_text(self, project):
        cluster, trace_ids = _make_cluster(project, "E-DECODE", trace_count=1)
        agent = _make_agent(cluster, project)
        root = _span_row(
            "sp-root",
            input_val=json.dumps([{"text": "hello"}]),
            output_val=json.dumps({"value": "world"}),
            status="ERROR",
        )
        root["status_message"] = json.dumps({"code": 42})
        root["metadata"] = json.dumps({"attempt": 1})
        child = _span_row(
            "sp-child",
            parent_span_id="sp-root",
            input_val="plain text",
            output_val=json.dumps("123"),
        )
        _read_trace_through_agent(agent, trace_ids[0], [root, child])

        sampled = agent._get_validation_tracker().sampled_traces[trace_ids[0]]
        assert sampled.input == [{"text": "hello"}]
        assert sampled.output == {"value": "world"}
        assert sampled.metadata == {"attempt": 1}
        assert sampled.error == {"code": 42}
        assert sampled.spans[0]["output"] == sampled.output
        assert sampled.spans[1]["input"] == "plain text"
        assert sampled.spans[1]["output"] == "123"
        assert root["output"] == json.dumps({"value": "world"})
        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": "The evaluator receives a list of messages.",
                "fix": "Select the first message from trace.input.",
                "confidence": "M",
            },
        )
        assert res["status"] == "accepted"


@pytest.mark.django_db
class TestPropagatedValueFixExpressibility:
    """Reject fixes propagating values absent from spans or missing sessions."""

    def test_rejects_propagating_order_id_from_absent_session_context(self, project):
        """Reproduces S-22158DC2: members_with_session=0 and no span has order_id."""
        cluster, trace_ids = _make_cluster(
            project, "S-22158DC2", source=ClusterSource.SCANNER, trace_count=5
        )
        agent = _make_agent(cluster, project)

        with patch(
            "ee.agenthub.cluster_rca.agent.distinct_sessions",
            return_value=[],
        ):
            agent._execute_tool("list", {"dimension": "sessions", "filter": {}})

        _read_trace_through_agent(
            agent,
            trace_ids[0],
            [
                _span_row(
                    "sp-tool",
                    name="lookup_order",
                    observation_type="TOOL",
                    status="ERROR",
                    input_val='{"query": "where is my package"}',
                    output_val='{"error": "missing required identifier"}',
                    session_id=None,
                )
            ],
        )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "The lookup_order tool fails with a missing identifier error. "
                    "No order identifier is supplied in the tool call."
                ),
                "fix": (
                    "Pass the active order_id from the current session context "
                    "into lookup_order."
                ),
                "confidence": "M",
            },
        )
        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_INVALID_ARGS
        assert "order_id" in res["message"]
        assert "session context" in res["message"]
        assert agent.synthesis is None
        assert agent._investigation_complete is False

    def test_rejects_propagating_unobserved_field_even_with_sessions(self, project):
        cluster, trace_ids = _make_cluster(
            project, "S-PROP02", source=ClusterSource.SCANNER, trace_count=5
        )
        agent = _make_agent(cluster, project)

        _read_trace_through_agent(
            agent,
            trace_ids[0],
            [
                _span_row(
                    "sp-router",
                    name="router",
                    input_val='{"query": "refund please"}',
                    output_val='{"route": "billing"}',
                    session_id="sess-1",
                )
            ],
        )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "Billing tool calls lack customer tier classification. "
                    "The router span only forwards the route label."
                ),
                "fix": (
                    "Propagate customer_tier from the router span into the "
                    "billing tool."
                ),
                "confidence": "M",
            },
        )
        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_INVALID_ARGS
        assert "customer_tier" in res["message"]
        assert agent.synthesis is None

    def test_accepts_propagating_field_present_in_sampled_span(self, project):
        """Matches snake_case order_id when sampled span emits camelCase orderId."""
        cluster, trace_ids = _make_cluster(
            project, "S-PROP03", source=ClusterSource.SCANNER, trace_count=5
        )
        agent = _make_agent(cluster, project)

        _read_trace_through_agent(
            agent,
            trace_ids[0],
            [
                _span_row(
                    "sp-intake",
                    name="intake",
                    input_val='{"orderId": "ORD-9941", "action": "status"}',
                    output_val='{"intent": "lookup"}',
                    session_id="sess-1",
                ),
                _span_row(
                    "sp-tool",
                    name="lookup_order",
                    observation_type="TOOL",
                    parent_span_id="sp-intake",
                    status="ERROR",
                    input_val="{}",
                    output_val='{"error": "order_id required"}',
                    session_id="sess-1",
                ),
            ],
        )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "The lookup_order tool fails with an empty argument object. "
                    "The intake span receives orderId but drops it before the call."
                ),
                "fix": (
                    "Pass the active order_id from the intake span into lookup_order."
                ),
                "confidence": "M",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
        assert agent._investigation_complete is True

    def test_accepts_collection_and_general_fixes_without_false_positives(
        self, project
    ):
        cluster, trace_ids = _make_cluster(
            project, "S-PROP04", source=ClusterSource.SCANNER, trace_count=5
        )
        agent = _make_agent(cluster, project)

        _read_trace_through_agent(
            agent,
            trace_ids[0],
            [_span_row("sp-1", input_val='{"query": "check status"}')],
        )

        res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "Tool calls omit an order identifier. "
                    "None of the sampled spans collect an order identifier first."
                ),
                "fix": (
                    "Ask the user for their order_id before calling lookup_order "
                    "and emit order_id on the intake span."
                ),
                "confidence": "M",
            },
        )
        assert res["status"] == "accepted"
        assert agent.synthesis is not None
