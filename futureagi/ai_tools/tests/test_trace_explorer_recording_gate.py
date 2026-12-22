"""Trace explorer span reads follow trace recording rules across every stored row."""

import json
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from ai_tools.tests.fixtures import make_trace
from ai_tools.tools.web.trace_explorer import (
    SpanReadUnavailable,
    TraceExploreInput,
    TraceExplorerTool,
    _fetch_full_span,
    clear_context_data,
    load_context_data,
)
from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    evidence_execute_for,
)
from tfc.middleware.workspace_context import workspace_context
from tracer.models.observation_span import ObservationSpan
from tracer.services import simulation_recordings
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
    SIMULATION_RUN_ID_KEY,
)
from tracer.tests._ch_seed import _get_ch_client, seed_ch_spans
from tracer.tests.test_simulation_call_recordings import (
    _trace_reader,
    assert_no_recording,
    ch_span,
    linked_call,
    span_row,
)

pytestmark = pytest.mark.django_db

DOCS_URL = "https://docs.example.test/explorer-guide"


def _reader_for(spans):
    by_id = {s.id: s for s in spans}

    class Reader(_trace_reader(spans, spans, [])):
        def newest_trace_project(self, trace_id, project_ids):
            held = [s.project_id for s in spans if s.trace_id == trace_id]
            return next((pid for pid in held if pid in project_ids), None)

        def list_by_trace(self, trace_id, *, project_id, limit):
            return [
                s
                for s in spans
                if s.trace_id == trace_id and s.project_id == project_id
            ][:limit]

        def get(self, span_id, project_ids=None):
            return by_id.get(span_id)

    return Reader


def _clean_span(trace, *, name=None, resource_attrs=""):
    from dataclasses import replace

    span = ch_span(
        str(trace.id),
        str(trace.project_id),
        {"recording_url": RECORDING_URL, "call.status": "ended"},
        json.dumps(
            {
                "recording_url": RECORDING_URL,
                "note": "kept metadata",
                "guide": DOCS_URL,
            }
        ),
    )
    return replace(
        span,
        name=name or f"Heard {RECORDING_URL} kept name",
        input=f"Prompt quoting {RECORDING_URL} and kept input",
        output=f"Answer quoting {DOCS_URL} and kept output",
        status_message=f"Status referencing {RECORDING_URL} kept status",
        resource_attrs=resource_attrs,
    )


def _run_explorer(action, query, tool_context, data=None):
    eval_id = str(uuid.uuid4())
    load_context_data(eval_id, "session", data or {"traces": []})
    try:
        with workspace_context(
            tool_context.workspace, organization=tool_context.organization
        ):
            return TraceExplorerTool().execute(
                TraceExploreInput(
                    eval_id=eval_id, root="session", action=action, query=query
                ),
                tool_context,
            )
    finally:
        clear_context_data(eval_id)


def test_fetch_full_span_withholds_when_unserved_stored_row_carries_resource_mark_without_org_calls(
    tool_context, monkeypatch
):
    """An org with no simulation calls still checks trace evidence across stored rows."""
    trace = make_trace(tool_context)
    span = _clean_span(trace)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))
    marked_resource = {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        SIMULATION_RUN_ID_KEY: str(uuid.uuid4()),
    }
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({str(trace.id): [({}, {}, marked_resource)]}),
    )

    with workspace_context(
        tool_context.workspace, organization=tool_context.organization
    ):
        served = _fetch_full_span(span.id)

    assert served is not None
    assert_no_recording(served)
    assert "://" not in json.dumps(served, default=str)
    assert served["span_attributes"]["call.status"] == "ended"
    assert served["metadata"]["note"] == "kept metadata"
    assert "kept input" in served["input"]


def test_fetch_full_span_withholds_when_pg_trace_row_metadata_links_not_served_call(
    tool_context, organization, workspace, monkeypatch
):
    """A PostgreSQL Trace.metadata call link withholds recordings even when ClickHouse rows are clean."""
    call = linked_call(organization, workspace, "traces")
    trace = make_trace(tool_context)
    trace.metadata = {SIMULATION_MARK_KEY: str(call.id)}
    trace.save(update_fields=["metadata"])
    span = _clean_span(trace)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({str(trace.id): [({}, {})]}),
    )

    with workspace_context(workspace, organization=organization):
        served = _fetch_full_span(span.id)

    assert served is not None
    assert_no_recording(served)
    assert "://" not in json.dumps(served, default=str)
    assert served["metadata"]["note"] == "kept metadata"


def test_fetch_full_span_withholds_when_pg_only_sibling_span_carries_mark(
    tool_context, organization, workspace, monkeypatch
):
    """A PostgreSQL-only sibling ObservationSpan carrying a resource mark withholds the trace."""
    trace = make_trace(tool_context)
    ObservationSpan.objects.create(
        id=f"pg-sib-{uuid.uuid4().hex[:10]}",
        project=trace.project,
        trace=trace,
        name="PG sibling",
        observation_type="tool",
        start_time=timezone.now() - timedelta(seconds=2),
        end_time=timezone.now(),
        resource_attributes={
            RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
            SIMULATION_RUN_ID_KEY: str(uuid.uuid4()),
        },
    )
    span = _clean_span(trace)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({str(trace.id): [({}, {})]}),
    )

    with workspace_context(workspace, organization=organization):
        served = _fetch_full_span(span.id)

    assert served is not None
    assert_no_recording(served)
    assert "://" not in json.dumps(served, default=str)


def test_fetch_full_span_serves_recordings_for_kept_trace(
    tool_context, organization, workspace, monkeypatch
):
    """A trace whose linked call keeps recordings is served with its URLs."""
    kept_call = linked_call(organization, workspace, "full")
    trace = make_trace(tool_context)
    span = _clean_span(trace)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for(
            {str(trace.id): [({SIMULATION_MARK_KEY: str(kept_call.id)}, {})]}
        ),
    )

    with workspace_context(workspace, organization=organization):
        served = _fetch_full_span(span.id)

    assert served is not None
    assert served["span_attributes"]["recording_url"] == RECORDING_URL
    assert RECORDING_URL in served["input"]
    assert served["metadata"]["recording_url"] == RECORDING_URL

    result = _run_explorer("span_detail", span.id, tool_context)
    assert not result.is_error, result.content
    assert RECORDING_URL in result.content


def _watch_bounded_lookups(monkeypatch, *, fail_on_span_scan=False):
    """Wrap ``recording_visibility._bounded_lookup``: record the SQL each
    bounded lookup ran and the statement timeout it ran under, and, with
    ``fail_on_span_scan``, raise a statement timeout from the lookup that
    scanned the Postgres span rows."""
    from contextlib import contextmanager

    from django.db import OperationalError, connection
    from django.test.utils import CaptureQueriesContext

    from simulate.utils import recording_visibility

    bounded = recording_visibility._bounded_lookup
    seen: list[tuple[list[str], str]] = []

    @contextmanager
    def watched():
        with bounded(), CaptureQueriesContext(connection) as captured:
            yield
            sqls = [query["sql"] for query in captured.captured_queries]
            with connection.cursor() as cursor:
                cursor.execute("SHOW statement_timeout")
                timeout = cursor.fetchone()[0]
            seen.append((sqls, timeout))
            if fail_on_span_scan and any(
                "tracer_observation_span" in sql for sql in sqls
            ):
                raise OperationalError("canceling statement due to statement timeout")

    monkeypatch.setattr(recording_visibility, "_bounded_lookup", watched)
    return seen


def test_fetch_full_span_scans_pg_spans_under_the_lookup_timeout(
    tool_context, monkeypatch
):
    """The Postgres sibling-span scan runs as every recording lookup does:
    under its own statement timeout."""
    trace = make_trace(tool_context)
    span = _clean_span(trace)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({str(trace.id): [({}, {})]}),
    )
    seen = _watch_bounded_lookups(monkeypatch)

    with workspace_context(
        tool_context.workspace, organization=tool_context.organization
    ):
        served = _fetch_full_span(span.id)

    assert served is not None
    scans = [
        timeout
        for sqls, timeout in seen
        if any(
            "tracer_observation_span" in sql and "resource_attributes" in sql
            for sql in sqls
        )
    ]
    assert scans == ["5s"]


def test_fetch_full_span_fails_closed_when_pg_span_scan_times_out(
    tool_context, monkeypatch
):
    """A Postgres sibling-span scan that times out serves no span."""
    trace = make_trace(tool_context)
    span = _clean_span(trace)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({str(trace.id): [({}, {})]}),
    )
    _watch_bounded_lookups(monkeypatch, fail_on_span_scan=True)

    with workspace_context(
        tool_context.workspace, organization=tool_context.organization
    ):
        assert _fetch_full_span(span.id) is None
        with pytest.raises(SpanReadUnavailable):
            _fetch_full_span(span.id, raise_unavailable=True)

    result = _run_explorer("list_trace_spans", str(trace.id), tool_context)
    assert result.is_error
    assert RECORDING_URL not in result.content


def test_fetch_full_span_fails_closed_when_evidence_fails_without_org_calls(
    tool_context, monkeypatch
):
    """Evidence failure fails closed even when the organization has no simulation calls."""
    trace = make_trace(tool_context)
    span = _clean_span(trace)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))

    def failing(sql, params, settings, timeout_ms):
        raise simulation_recordings.TraceEvidenceUnavailable("evidence unavailable")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", failing)

    with workspace_context(
        tool_context.workspace, organization=tool_context.organization
    ):
        assert _fetch_full_span(span.id) is None
        with pytest.raises(SpanReadUnavailable):
            _fetch_full_span(span.id, raise_unavailable=True)

    result = _run_explorer("span_detail", span.id, tool_context)
    assert result.is_error
    assert RECORDING_URL not in result.content


def test_fetch_full_span_fails_closed_when_pg_sibling_rows_exceed_cap(
    tool_context, monkeypatch
):
    """Exceeding the bounded PostgreSQL sibling-span cap fails closed."""
    from ai_tools.tools.web import trace_explorer

    trace = make_trace(tool_context)
    for idx in range(2):
        ObservationSpan.objects.create(
            id=f"pg-cap-{idx}-{uuid.uuid4().hex[:10]}",
            project=trace.project,
            trace=trace,
            name=f"PG sibling {idx}",
            observation_type="tool",
            start_time=timezone.now() - timedelta(seconds=2),
            end_time=timezone.now(),
            span_attributes={},
        )
    span = _clean_span(trace)
    monkeypatch.setattr(trace_explorer, "_EXPLORER_PG_SPAN_CAP", 1)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({str(trace.id): [({}, {})]}),
    )

    with workspace_context(
        tool_context.workspace, organization=tool_context.organization
    ):
        assert _fetch_full_span(span.id) is None
        with pytest.raises(SpanReadUnavailable):
            _fetch_full_span(span.id, raise_unavailable=True)


def test_list_trace_spans_withholds_urls_for_not_served_trace_and_serves_kept_trace(
    tool_context, organization, workspace, monkeypatch
):
    """list_trace_spans applies trace recording rules and preserves served traces."""
    withheld_trace = make_trace(tool_context)
    withheld_span = _clean_span(withheld_trace, name=f"Play {RECORDING_URL} kept label")
    from tracer.models.trace import Trace

    kept_call = linked_call(organization, workspace, "full")
    kept_trace = Trace.objects.create(project=withheld_trace.project, name="Kept Trace")
    kept_span = _clean_span(kept_trace, name=f"Play {RECORDING_URL} kept label")

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        _reader_for([withheld_span, kept_span]),
    )
    marked_resource = {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        SIMULATION_RUN_ID_KEY: str(uuid.uuid4()),
    }
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for(
            {
                str(withheld_trace.id): [({}, {}, marked_resource)],
                str(kept_trace.id): [({SIMULATION_MARK_KEY: str(kept_call.id)}, {})],
            }
        ),
    )

    withheld_res = _run_explorer(
        "list_trace_spans", str(withheld_trace.id), tool_context
    )
    assert not withheld_res.is_error, withheld_res.content
    assert RECORDING_URL not in withheld_res.content
    assert "://" not in withheld_res.content
    assert "kept label" in withheld_res.content

    kept_res = _run_explorer("list_trace_spans", str(kept_trace.id), tool_context)
    assert not kept_res.is_error, kept_res.content
    assert RECORDING_URL in kept_res.content


def test_list_trace_spans_fails_closed_when_evidence_fails(tool_context, monkeypatch):
    """list_trace_spans returns a fixed error when trace evidence cannot be verified."""
    trace = make_trace(tool_context)
    span = _clean_span(trace, name=f"Play {RECORDING_URL} kept label")
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader_for([span]))

    def failing(sql, params, settings, timeout_ms):
        raise simulation_recordings.TraceEvidenceUnavailable("evidence unavailable")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", failing)

    result = _run_explorer("list_trace_spans", str(trace.id), tool_context)
    assert result.is_error
    assert "Failed to fetch spans for this trace." in result.content
    assert RECORDING_URL not in result.content


def test_explorer_gates_live_clickhouse_unserved_span_version(tool_context):
    """End-to-end live ClickHouse test with an earlier marked span version and clean latest row."""
    trace = make_trace(tool_context)
    span_id = f"exp-live-{uuid.uuid4().hex[:12]}"
    trace_id = str(trace.id)
    now = timezone.now()

    earlier_marked = {
        **span_row(trace.project, {}, span_id=span_id, trace_id=trace_id),
        "name": f"Call {RECORDING_URL} kept live",
        "input": f"Input {RECORDING_URL} kept input",
        "output": f"Output {DOCS_URL} kept output",
        "resource_attributes": {
            RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
            SIMULATION_RUN_ID_KEY: str(uuid.uuid4()),
        },
        "created_at": now - timedelta(seconds=5),
    }
    latest_clean = {
        **span_row(trace.project, {}, span_id=span_id, trace_id=trace_id),
        "span_attributes": {"recording_url": RECORDING_URL, "call.status": "ended"},
        "name": f"Call {RECORDING_URL} kept live",
        "input": f"Input {RECORDING_URL} kept input",
        "output": f"Output {DOCS_URL} kept output",
        "metadata": {"recording_url": RECORDING_URL, "note": "kept live meta"},
        "resource_attributes": {},
        "created_at": now,
    }

    with _get_ch_client() as client:
        client.command("SYSTEM STOP MERGES spans")
    try:
        seed_ch_spans([earlier_marked], version_from_created_at=True)
        seed_ch_spans([latest_clean], version_from_created_at=True)

        with workspace_context(
            tool_context.workspace, organization=tool_context.organization
        ):
            served = _fetch_full_span(span_id)
        list_res = _run_explorer("list_trace_spans", trace_id, tool_context)
    finally:
        with _get_ch_client() as client:
            client.command("SYSTEM START MERGES spans")

    assert served is not None
    assert_no_recording(served)
    assert "://" not in json.dumps(served, default=str)
    assert served["span_attributes"]["call.status"] == "ended"
    assert served["metadata"]["note"] == "kept live meta"

    assert not list_res.is_error, list_res.content
    assert RECORDING_URL not in list_res.content
    assert "://" not in list_res.content
    assert "kept live" in list_res.content
