"""Per-trace feed totals use the root span's newest latency and summed tokens.

Error Feed trace rows, latency percentiles, and single-trace fallbacks all read
through ``CHSpanReader.totals_by_trace_ids``. Latency comes from the newest
live root span (matching the Observe trace list), while prompt and completion
tokens stay summed across all live spans of the trace.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.queries import feed
from tracer.services.trajectdb.span_reader import get_reader

pytestmark = pytest.mark.django_db


def _span_row(
    *,
    span_id: str | None = None,
    trace_id: str,
    project_id: str,
    org_id: str,
    parent_span_id: str | None = None,
    latency_ms: int | None = 1000,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    created_at=None,
    deleted: bool = False,
) -> dict:
    now = created_at or timezone.now()
    return {
        "id": span_id or str(uuid.uuid4()),
        "trace_id": trace_id,
        "project_id": project_id,
        "org_id": org_id,
        "parent_span_id": parent_span_id,
        "name": "root" if not parent_span_id else "child",
        "observation_type": "llm",
        "status": "ok",
        "start_time": now,
        "end_time": now + timedelta(milliseconds=latency_ms or 0),
        "latency_ms": latency_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "created_at": now,
        "updated_at": now,
        "deleted": deleted,
    }


def _make_project_and_cluster(
    cluster_id: str, trace_id: str
) -> tuple[Organization, Project]:
    org = Organization.objects.create(name=f"Org {uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="WS", organization=org)
    project = Project.objects.create(
        name=f"Proj {uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    group = TraceErrorGroup.objects.create(
        cluster_id=cluster_id,
        project=project,
        source=ClusterSource.EVAL,
        title="Eval failure",
    )
    ErrorClusterTraces.objects.create(cluster=group, trace_id=trace_id)
    return org, project


def test_totals_uses_root_latency_and_sums_tokens(store_spans):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())

    store_spans(
        [
            _span_row(
                span_id=root_id,
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=None,
                latency_ms=2000,
                prompt_tokens=10,
                completion_tokens=5,
            ),
            _span_row(
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=root_id,
                latency_ms=1500,
                prompt_tokens=20,
                completion_tokens=7,
            ),
        ]
    )

    with get_reader() as reader:
        totals = reader.totals_by_trace_ids([tid], [pid])
    assert totals[tid] == (2000, 30, 12)


def test_totals_root_with_empty_string_parent_span_id(store_spans):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())

    store_spans(
        [
            _span_row(
                span_id=root_id,
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id="",
                latency_ms=2000,
                prompt_tokens=10,
                completion_tokens=5,
            ),
            _span_row(
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=root_id,
                latency_ms=1500,
                prompt_tokens=20,
                completion_tokens=7,
            ),
        ]
    )

    with get_reader() as reader:
        totals = reader.totals_by_trace_ids([tid], [pid])
    assert totals[tid] == (2000, 30, 12)


def test_totals_child_only_trace_returns_none_latency_and_tokens(store_spans):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())

    store_spans(
        [
            _span_row(
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=str(uuid.uuid4()),
                latency_ms=1500,
                prompt_tokens=20,
                completion_tokens=7,
            ),
        ]
    )

    with get_reader() as reader:
        totals = reader.totals_by_trace_ids([tid], [pid])
    assert totals[tid] == (None, 20, 7)


def test_totals_two_child_levels_uses_root_latency(store_spans):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    child_id = str(uuid.uuid4())

    store_spans(
        [
            _span_row(
                span_id=root_id,
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=None,
                latency_ms=2000,
                prompt_tokens=10,
                completion_tokens=5,
            ),
            _span_row(
                span_id=child_id,
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=root_id,
                latency_ms=1500,
                prompt_tokens=20,
                completion_tokens=7,
            ),
            _span_row(
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=child_id,
                latency_ms=800,
                prompt_tokens=5,
                completion_tokens=3,
            ),
        ]
    )

    with get_reader() as reader:
        totals = reader.totals_by_trace_ids([tid], [pid])
    assert totals[tid] == (2000, 35, 15)












def test_representative_trace_fallback_scopes_totals_by_project(store_spans):
    tid = str(uuid.uuid4())
    pid_a = str(uuid.uuid4())
    pid_b = str(uuid.uuid4())
    oid_a = str(uuid.uuid4())
    oid_b = str(uuid.uuid4())

    store_spans(
        [
            _span_row(
                trace_id=tid,
                project_id=pid_a,
                org_id=oid_a,
                parent_span_id="",
                latency_ms=2000,
                prompt_tokens=10,
                completion_tokens=5,
            ),
            _span_row(
                trace_id=tid,
                project_id=pid_b,
                org_id=oid_b,
                parent_span_id="",
                latency_ms=9000,
                prompt_tokens=40,
                completion_tokens=20,
            ),
        ]
    )

    shim = feed._CHTraceShim(tid, timezone.now())
    rep_scoped = feed._build_representative_trace(
        shim, has_issues=True, project_id=pid_a
    )
    assert rep_scoped.summary.latency_ms == 2000
    assert rep_scoped.summary.input_tokens == 10
    assert rep_scoped.summary.output_tokens == 5

    rep_unscoped = feed._build_representative_trace(
        shim, has_issues=True, project_id=None
    )
    assert rep_unscoped.summary.latency_ms is None
    assert rep_unscoped.summary.input_tokens is None
    assert rep_unscoped.summary.output_tokens is None
