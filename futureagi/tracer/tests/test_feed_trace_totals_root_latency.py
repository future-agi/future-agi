"""Per-trace feed totals use the root span's newest latency and summed tokens.

Error Feed trace rows, latency percentiles, and single-trace fallbacks all read
through ``CHSpanReader.totals_by_trace_ids``. Latency comes from the newest
live root span (matching the Observe trace list), while prompt and completion
tokens are summed over the newest version of each live span of the trace.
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
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.tests._ch_seed import _get_ch_client, seed_ch_spans, truncate_ch_spans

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
    cost: float = 0.0,
    observation_type: str = "llm",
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
        "observation_type": observation_type,
        "status": "ok",
        "start_time": now,
        "end_time": now + timedelta(milliseconds=latency_ms or 0),
        "latency_ms": latency_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "cost": cost,
        "created_at": now,
        "updated_at": now,
        "deleted": deleted,
    }


def _trace_list_latency_by_id(project_id: str) -> dict[str, int | None]:
    sql, params = TraceListQueryBuilderV2(project_id=project_id).build()
    client = _get_ch_client()
    try:
        res = client.query(sql, parameters=params)
    finally:
        client.close()
    cols = list(res.column_names)
    out: dict[str, int | None] = {}
    for row in res.result_rows:
        rec = dict(zip(cols, row, strict=False))
        lat = rec.get("latency_ms")
        out[str(rec["trace_id"])] = int(lat) if lat is not None else None
    return out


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


def test_totals_uses_root_latency_and_sums_tokens(ch_seed):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())

    ch_seed(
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


def test_totals_root_with_empty_string_parent_span_id(ch_seed):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())

    ch_seed(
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


def test_totals_child_only_trace_returns_none_latency_and_tokens(ch_seed):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())

    ch_seed(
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


def test_totals_two_child_levels_uses_root_latency(ch_seed):
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    child_id = str(uuid.uuid4())

    ch_seed(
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


def test_totals_unmerged_root_versions_picks_newest():
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    t0 = timezone.now() - timedelta(minutes=5)
    t1 = t0 + timedelta(seconds=10)

    try:
        seed_ch_spans(
            [
                _span_row(
                    span_id=root_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=5000,
                    created_at=t0,
                ),
                _span_row(
                    span_id=root_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=2000,
                    created_at=t1,
                ),
            ],
            version_from_created_at=True,
        )
        with get_reader() as reader:
            totals = reader.totals_by_trace_ids([tid], [pid])
        assert totals[tid][0] == 2000
    finally:
        truncate_ch_spans()


def test_totals_unmerged_soft_deleted_root_returns_none_latency():
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    t0 = timezone.now() - timedelta(minutes=5)
    t1 = t0 + timedelta(seconds=10)

    try:
        seed_ch_spans(
            [
                _span_row(
                    span_id=root_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=2000,
                    created_at=t0,
                    deleted=False,
                ),
                _span_row(
                    span_id=root_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=2000,
                    created_at=t1,
                    deleted=True,
                ),
                _span_row(
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id=root_id,
                    latency_ms=1500,
                    prompt_tokens=12,
                    completion_tokens=4,
                    created_at=t0,
                ),
            ],
            version_from_created_at=True,
        )
        with get_reader() as reader:
            totals = reader.totals_by_trace_ids([tid], [pid])
        assert totals[tid][0] is None
    finally:
        truncate_ch_spans()


def test_totals_reparented_span_excluded_from_root_latency():
    pid = str(uuid.uuid4())
    oid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    reparented_id = str(uuid.uuid4())
    t0 = timezone.now() - timedelta(minutes=5)
    t1 = t0 + timedelta(seconds=10)

    try:
        seed_ch_spans(
            [
                _span_row(
                    span_id=root_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=2000,
                    created_at=t0,
                ),
                _span_row(
                    span_id=reparented_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=9000,
                    created_at=t0,
                ),
                _span_row(
                    span_id=reparented_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id=root_id,
                    latency_ms=9000,
                    created_at=t1,
                ),
            ],
            version_from_created_at=True,
        )
        with get_reader() as reader:
            totals = reader.totals_by_trace_ids([tid], [pid])
        assert totals[tid][0] == 2000
    finally:
        truncate_ch_spans()


def test_feed_rows_and_aggregates_match_trace_list_single_version(ch_seed):
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    cluster_id = f"E-ROOT-LAT-{uuid.uuid4().hex[:6]}"
    org, project = _make_project_and_cluster(cluster_id, tid)
    pid = str(project.id)
    oid = str(org.id)
    t0 = timezone.now() - timedelta(minutes=5)

    ch_seed(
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
                created_at=t0,
            ),
            _span_row(
                trace_id=tid,
                project_id=pid,
                org_id=oid,
                parent_span_id=root_id,
                latency_ms=1500,
                prompt_tokens=20,
                completion_tokens=7,
                created_at=t0,
            ),
        ]
    )

    rows, total, _ = feed._fetch_trace_rows(
        cluster_id, pid, limit=50, offset=0, organization=org
    )
    agg = feed._fetch_traces_aggregates(cluster_id, pid)
    list_latencies = _trace_list_latency_by_id(pid)

    assert total == 1
    assert rows[0].latency_ms == 2000
    assert agg.p50_latency == 2000
    assert rows[0].latency_ms == list_latencies[tid]


def test_feed_rows_and_aggregates_match_trace_list_multi_version():
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    cluster_id = f"E-ROOT-VER-{uuid.uuid4().hex[:6]}"
    org, project = _make_project_and_cluster(cluster_id, tid)
    pid = str(project.id)
    oid = str(org.id)
    t0 = timezone.now() - timedelta(minutes=5)
    t1 = t0 + timedelta(seconds=10)

    try:
        seed_ch_spans(
            [
                _span_row(
                    span_id=root_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=5000,
                    created_at=t0,
                ),
                _span_row(
                    span_id=root_id,
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id="",
                    latency_ms=2000,
                    created_at=t1,
                ),
                _span_row(
                    trace_id=tid,
                    project_id=pid,
                    org_id=oid,
                    parent_span_id=root_id,
                    latency_ms=1500,
                    created_at=t0,
                ),
            ],
            version_from_created_at=True,
        )

        rows, total, _ = feed._fetch_trace_rows(
            cluster_id, pid, limit=50, offset=0, organization=org
        )
        agg = feed._fetch_traces_aggregates(cluster_id, pid)
        list_latencies = _trace_list_latency_by_id(pid)

        assert total == 1
        assert rows[0].latency_ms == 2000
        assert agg.p50_latency == 2000
        assert rows[0].latency_ms == list_latencies[tid]
    finally:
        truncate_ch_spans()


def test_feed_row_tokens_and_cost_count_each_span_once():
    tid = str(uuid.uuid4())
    root_id = str(uuid.uuid4())
    child_id = str(uuid.uuid4())
    deleted_id = str(uuid.uuid4())
    cluster_id = f"E-SPAN-VER-{uuid.uuid4().hex[:6]}"
    org, project = _make_project_and_cluster(cluster_id, tid)
    ids = {"trace_id": tid, "project_id": str(project.id), "org_id": str(org.id)}
    t0 = timezone.now() - timedelta(minutes=5)
    t1 = t0 + timedelta(seconds=10)
    first = {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.1}
    updated = {"prompt_tokens": 20, "completion_tokens": 8, "cost": 0.2}

    try:
        # Each second version has another type, so it has another sorting key
        # and stays stored beside the first whatever merges run.
        seed_ch_spans(
            [
                _span_row(span_id=root_id, **ids, **first, created_at=t0),
                _span_row(
                    span_id=child_id,
                    parent_span_id=root_id,
                    **ids,
                    **first,
                    created_at=t0,
                ),
                _span_row(
                    span_id=child_id,
                    parent_span_id=root_id,
                    observation_type="tool",
                    **ids,
                    **updated,
                    created_at=t1,
                ),
                _span_row(
                    span_id=deleted_id,
                    parent_span_id=root_id,
                    **ids,
                    **first,
                    created_at=t0,
                ),
                _span_row(
                    span_id=deleted_id,
                    parent_span_id=root_id,
                    observation_type="tool",
                    **ids,
                    **first,
                    created_at=t1,
                    deleted=True,
                ),
            ],
            version_from_created_at=True,
        )

        rows, total, _ = feed._fetch_trace_rows(
            cluster_id, str(project.id), limit=50, offset=0, organization=org
        )

        assert total == 1
        assert rows[0].tokens == 43
        assert rows[0].cost == pytest.approx(0.3)
    finally:
        truncate_ch_spans()


def test_representative_trace_fallback_scopes_totals_by_project(ch_seed):
    tid = str(uuid.uuid4())
    pid_a = str(uuid.uuid4())
    pid_b = str(uuid.uuid4())
    oid_a = str(uuid.uuid4())
    oid_b = str(uuid.uuid4())

    ch_seed(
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
