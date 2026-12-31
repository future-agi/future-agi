import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ai_tools.base import ToolContext
from ai_tools.tools.tracing.read_trace_span import (
    ReadTraceSpanInput,
    ReadTraceSpanTool,
)
from ai_tools.tools.tracing.submit_trace_finding import (
    SubmitTraceFindingInput,
    SubmitTraceFindingTool,
)
from ee.falcon_ai.context_manager import ContextManager


def _make_context():
    return ToolContext(
        user=SimpleNamespace(id=uuid.uuid4(), email="tester@example.com"),
        organization=SimpleNamespace(id=uuid.uuid4(), name="Org"),
        workspace=SimpleNamespace(id=uuid.uuid4(), name="WS"),
    )


def test_truncate_result_boundary_preserves_budget():
    cm = ContextManager()
    exact_limit = "a" * cm.MAX_RESULT_CHARS
    assert cm.truncate_result(exact_limit) == exact_limit

    just_over = "a" * (cm.MAX_RESULT_CHARS + 1)
    truncated = cm.truncate_result(just_over)
    assert len(truncated) >= 5500
    assert len(truncated) <= cm.MAX_RESULT_CHARS
    assert "[truncated " in truncated

    exact_payload = "x" * 20000
    assert (
        cm.truncate_result(exact_payload, max_chars=cm.MAX_EXACT_RESULT_CHARS)
        == exact_payload
    )


def test_read_trace_span_default_and_exact_preserve_output_for_model():
    trace_id = uuid.uuid4()
    project_id = uuid.uuid4()
    sentinel = "SENTINEL_OUTPUT_MID_2000"
    span_input = "I" * 4000
    span_output = ("O" * 1900) + sentinel + ("Q" * (4000 - 1900 - len(sentinel)))
    span_metadata = '{"k":"' + ("M" * 800) + '"}'
    fake_span = SimpleNamespace(
        id="span-1",
        name="llm_call",
        observation_type="LLM",
        status="OK",
        model="gpt-4o",
        latency_ms=120,
        total_tokens=250,
        parent_span_id=None,
        start_time=datetime(2026, 12, 1, tzinfo=UTC),
        project_id=project_id,
        trace_id=trace_id,
        input=span_input,
        output=span_output,
        metadata=span_metadata,
        span_events="[]",
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        attributes_extra={},
        resource_attrs={},
    )
    fake_trace = SimpleNamespace(id=trace_id, project_id=project_id)
    fake_reader = MagicMock()
    fake_reader.__enter__.return_value.list_by_trace.return_value = [fake_span]

    tool = ReadTraceSpanTool()
    cm = ContextManager()
    ctx = _make_context()

    with (
        patch("tracer.models.trace.Trace.objects.get", return_value=fake_trace),
        patch(
            "tracer.services.trajectdb.span_reader.get_reader", return_value=fake_reader
        ),
        patch(
            "ai_tools.tools.tracing.read_trace_span._span_content_as_served",
            return_value={
                "input": span_input,
                "output": span_output,
                "metadata": span_metadata,
                "span_events": "[]",
            },
        ),
    ):
        default_res = tool.execute(
            ReadTraceSpanInput(trace_id=trace_id, span_id="span-1", exact=False),
            ctx,
        )
        default_for_llm = cm.truncate_result(default_res.content)
        assert "### Output" in default_for_llm
        assert sentinel in default_for_llm

    big_output = ("Z" * 10000) + sentinel + ("Y" * (20000 - 10000 - len(sentinel)))
    with (
        patch("tracer.models.trace.Trace.objects.get", return_value=fake_trace),
        patch(
            "tracer.services.trajectdb.span_reader.get_reader", return_value=fake_reader
        ),
        patch(
            "ai_tools.tools.tracing.read_trace_span._span_content_as_served",
            return_value={
                "input": "short input",
                "output": big_output,
                "metadata": "{}",
                "span_events": "[]",
            },
        ),
    ):
        exact_res = tool.execute(
            ReadTraceSpanInput(trace_id=trace_id, span_id="span-1", exact=True),
            ctx,
        )
        exact_for_llm = cm.truncate_result(
            exact_res.content, max_chars=cm.MAX_EXACT_RESULT_CHARS
        )
        assert exact_res.data["exact"] is True
        assert big_output in exact_for_llm


def test_submit_trace_finding_reuses_run_analysis_and_rejects_unknown_id():
    trace_id = uuid.uuid4()
    project_id = uuid.uuid4()
    fake_project = SimpleNamespace(id=project_id, name="Proj")
    fake_trace = SimpleNamespace(
        id=trace_id, project_id=project_id, project=fake_project
    )

    created_analyses: list[SimpleNamespace] = []
    created_details: list[dict] = []

    def fake_create_analysis(**kwargs):
        obj = SimpleNamespace(
            id=uuid.uuid4(),
            trace=kwargs["trace"],
            project=kwargs["project"],
            total_errors=kwargs["total_errors"],
            high_impact_errors=kwargs["high_impact_errors"],
            medium_impact_errors=kwargs["medium_impact_errors"],
            low_impact_errors=kwargs["low_impact_errors"],
            recommended_priority=kwargs["recommended_priority"],
            save=MagicMock(),
        )
        created_analyses.append(obj)
        return obj

    def fake_create_detail(**kwargs):
        created_details.append(kwargs)
        return SimpleNamespace(**kwargs)

    class _FakeAnalysisQS:
        def filter(self, **kwargs):
            self._match = [a for a in created_analyses if a.id == kwargs.get("id")]
            return self

        def first(self):
            return self._match[0] if self._match else None

        def get(self, **kwargs):
            for a in created_analyses:
                if a.id == kwargs.get("id"):
                    return a
            raise _FakeDoesNotExist()

    class _FakeDoesNotExist(Exception):
        pass

    fake_analysis_model = SimpleNamespace(
        DoesNotExist=_FakeDoesNotExist,
        objects=SimpleNamespace(
            select_for_update=lambda: _FakeAnalysisQS(),
            create=fake_create_analysis,
        ),
    )
    fake_detail_model = SimpleNamespace(
        objects=SimpleNamespace(
            filter=lambda analysis: SimpleNamespace(
                count=lambda: sum(
                    1 for d in created_details if d["analysis"].id == analysis.id
                )
            ),
            create=fake_create_detail,
        ),
    )
    fake_trace_manager = MagicMock()
    fake_trace_manager.get.return_value = fake_trace
    fake_trace_manager.select_for_update.return_value.get.return_value = fake_trace

    tool = SubmitTraceFindingTool()
    ctx = _make_context()

    def _finding_input(idx: int, analysis_id=None):
        return SubmitTraceFindingInput(
            trace_id=trace_id,
            analysis_id=analysis_id,
            category="Tool Error",
            impact="HIGH" if idx == 1 else "MEDIUM",
            confidence=0.9,
            urgency_to_fix="IMMEDIATE",
            location_spans=[f"span-{idx}"],
            evidence_snippets=[f"snippet-{idx}"],
            description=f"Finding {idx}",
            root_causes=[f"cause-{idx}"],
            recommendation=f"rec-{idx}",
            immediate_fix=f"fix-{idx}",
            trace_impact=f"impact-{idx}",
        )

    fake_atomic = MagicMock()
    fake_atomic.__enter__.return_value = None
    fake_atomic.__exit__.return_value = False

    with (
        patch("tracer.models.trace.Trace.objects", fake_trace_manager),
        patch(
            "tracer.models.trace_error_analysis.TraceErrorAnalysis",
            fake_analysis_model,
        ),
        patch(
            "tracer.models.trace_error_analysis.TraceErrorDetail",
            fake_detail_model,
        ),
        patch(
            "ai_tools.tools.tracing.submit_trace_finding.write_refusal",
            return_value=None,
        ),
        patch("django.db.transaction.atomic", return_value=fake_atomic),
    ):
        for idx in (1, 2, 3):
            res = tool.execute(_finding_input(idx), ctx)
            assert not res.is_error

        assert len(created_analyses) == 1
        assert created_analyses[0].total_errors == 3
        assert [d["error_id"] for d in created_details] == ["E001", "E002", "E003"]

        # Unknown explicit analysis_id must return VALIDATION_ERROR without
        # creating another analysis row.
        bad_res = tool.execute(_finding_input(4, analysis_id=uuid.uuid4()), ctx)
        assert bad_res.is_error
        assert bad_res.error_code == "VALIDATION_ERROR"
        assert len(created_analyses) == 1

        # Deliberate rerun on a fresh ToolContext creates a separate analysis.
        rerun_ctx = _make_context()
        rerun_res = tool.execute(_finding_input(5), rerun_ctx)
        assert not rerun_res.is_error
        assert len(created_analyses) == 2
