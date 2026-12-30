"""Trace-detail reads against a real ClickHouse 25.3 test sidecar.

``test_trace_detail_latency_perf.py`` and ``test_ch25_trace_detail_v2.py`` run
the trace-detail SQL through recording stubs. This module runs the same
production readers (``read_trace_detail``, ``read_span_detail`` and
``read_physical_span_detail``) through ``V2AnalyticsQueryService`` against a
database built from the repo's v2 schema, so the identity/anchor subqueries,
the ``project_id_str`` alias and the ``label_id IN`` annotation filter are
executed by a real server.

It skips when no test ClickHouse is named (``FI_CH_TEST_SIDECAR_*_PORT`` or
``CH25_*_PORT``), like the other live ClickHouse modules.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_http_port,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.schema import (
    CDC_MODEL_HUB_SCORE,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    adapt,
    row_to_tuple,
)
from tracer.services.clickhouse.v2.physical_span_detail_reads import (
    read_physical_span_detail,
)
from tracer.services.clickhouse.v2.query_service import (
    V2AnalyticsQueryService,
    reset_v2_query_client,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailNotFound,
    TraceDetailReadBuilder,
    TraceDetailReadUnavailable,
    read_span_detail,
    read_trace_detail,
)
from tracer.tests._ch_seed import _SCORE_INSERT_COLUMNS, _pg_row_from_django_span

pytestmark = pytest.mark.integration

_BASE = datetime(2026, 11, 2, 10, 15, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def ch_database():
    """One owned database with the v2 schema and the CDC score table."""
    with _ch_test_owned_database("test_trace_detail_live_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            client.command(_to_single_node_engine(CDC_MODEL_HUB_SCORE))
            # Keep every inserted version as its own row: a background merge
            # would collapse superseded/deleted versions and hide the
            # ``argMax`` paths this module exists to run.
            client.command("SYSTEM STOP MERGES spans")
            client.command("SYSTEM STOP MERGES model_hub_score")
            yield database, client
        finally:
            client.close()


@pytest.fixture
def analytics(ch_database, settings):
    """The production analytics service, pointed at the owned database."""
    database, _ = ch_database
    with _ch_test_native_client(database=database) as native:
        connection = native.connection
        host, port = connection.host, connection.port
        user, password = connection.user, connection.password
    reset_v2_query_client()
    settings.CLICKHOUSE_V2 = {
        "CH25_HOST": host,
        "CH25_TCP_PORT": port,
        "CH25_HTTP_PORT": _ch_test_http_port().port,
        "CH25_DATABASE": database,
        "CH25_USER": user,
        "CH25_PASSWORD": password,
        "CH25_SERVER_ENFORCED_READONLY": False,
    }
    try:
        yield V2AnalyticsQueryService()
    finally:
        reset_v2_query_client()


def _insert_span(client, *, version, deleted=False, **fields):
    """Insert one physical span version in its own block."""
    row = adapt(
        _pg_row_from_django_span(
            SimpleNamespace(
                observation_type="llm",
                # The adapter takes service_name from the OTel resource.
                resource_attributes={"service.name": "svc-live"},
                deleted=deleted,
                created_at=fields["start_time"],
                updated_at=fields["start_time"],
                end_time=fields["start_time"] + timedelta(seconds=1),
                **fields,
            )
        )
    )
    client.insert(
        "spans",
        [(*row_to_tuple(row), version)],
        column_names=[*CH_INSERT_COLUMNS, "_version"],
    )


def _insert_score(
    client,
    *,
    score_id,
    version,
    trace_id,
    span_id,
    tracer_project_id,
    label_id,
    organization_id,
    value,
    deleted=0,
):
    """Insert one CDC score version in its own block."""
    created = _BASE + timedelta(minutes=5)
    row = {
        "id": score_id,
        "source_type": "observation_span",
        "trace_id": uuid.UUID(trace_id),
        "observation_span_id": span_id,
        "trace_session_id": None,
        "call_execution_id": None,
        "dataset_row_id": None,
        "prototype_run_id": None,
        "queue_item_id": None,
        "project_id": None,
        "tracer_project_id": tracer_project_id,
        "label_id": label_id,
        "value": json.dumps(value),
        "annotator_id": None,
        "score_source": "HUMAN",
        "notes": None,
        "organization_id": organization_id,
        "workspace_id": None,
        "deleted": deleted,
        "deleted_at": None,
        "created_at": created,
        "updated_at": created,
        "_peerdb_synced_at": created,
        "_peerdb_is_deleted": 0,
        "_peerdb_version": version,
    }
    client.insert(
        "model_hub_score",
        [tuple(row[column] for column in _SCORE_INSERT_COLUMNS)],
        column_names=list(_SCORE_INSERT_COLUMNS),
    )


@pytest.fixture
def seeded_trace(ch_database):
    """One trace with a superseded root, a live child and a deleted child.

    Scores: an in-org label on the root (served), an in-org label on the live
    child that was later deleted (never served), and a label outside the
    organization's list on the live child (served only without the filter).
    """
    _, client = ch_database
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    trace_id = str(uuid.uuid4())
    root_id = f"root-{uuid.uuid4().hex[:12]}"
    child_id = f"child-{uuid.uuid4().hex[:12]}"
    deleted_id = f"gone-{uuid.uuid4().hex[:12]}"
    org_label = uuid.uuid4()
    foreign_label = uuid.uuid4()

    common = {"project_id": project_id, "trace_id": trace_id}
    _insert_span(
        client,
        version=1,
        id=root_id,
        parent_span_id=None,
        name="root-v1",
        start_time=_BASE,
        **common,
    )
    _insert_span(
        client,
        version=2,
        id=root_id,
        parent_span_id=None,
        name="root-v2",
        start_time=_BASE,
        **common,
    )
    _insert_span(
        client,
        version=1,
        id=child_id,
        parent_span_id=root_id,
        name="child",
        start_time=_BASE + timedelta(milliseconds=5),
        **common,
    )
    _insert_span(
        client,
        version=1,
        id=deleted_id,
        parent_span_id=root_id,
        name="gone",
        start_time=_BASE + timedelta(milliseconds=9),
        **common,
    )
    _insert_span(
        client,
        version=2,
        deleted=True,
        id=deleted_id,
        parent_span_id=root_id,
        name="gone",
        start_time=_BASE + timedelta(milliseconds=9),
        **common,
    )

    score_common = {
        "trace_id": trace_id,
        "tracer_project_id": project_id,
        "organization_id": organization_id,
    }
    served_score = uuid.uuid4()
    _insert_score(
        client,
        score_id=served_score,
        version=1,
        span_id=root_id,
        label_id=org_label,
        value={"rating": 1},
        **score_common,
    )
    _insert_score(
        client,
        score_id=served_score,
        version=2,
        span_id=root_id,
        label_id=org_label,
        value={"rating": 5},
        **score_common,
    )
    deleted_score = uuid.uuid4()
    _insert_score(
        client,
        score_id=deleted_score,
        version=1,
        span_id=child_id,
        label_id=org_label,
        value={"rating": 2},
        **score_common,
    )
    _insert_score(
        client,
        score_id=deleted_score,
        version=2,
        span_id=child_id,
        label_id=org_label,
        value={"rating": 2},
        deleted=1,
        **score_common,
    )
    _insert_score(
        client,
        score_id=uuid.uuid4(),
        version=1,
        span_id=child_id,
        label_id=foreign_label,
        value={"rating": 3},
        **score_common,
    )
    return SimpleNamespace(
        project_id=str(project_id),
        other_project_id=str(other_project_id),
        trace_id=trace_id,
        root_id=root_id,
        child_id=child_id,
        deleted_id=deleted_id,
        org_label=str(org_label),
        foreign_label=str(foreign_label),
    )


def test_trace_detail_serves_latest_live_spans_and_org_label_scores(
    analytics, seeded_trace
):
    t = seeded_trace
    detail = read_trace_detail(
        analytics=analytics,
        project_ids=[t.other_project_id, t.project_id],
        trace_id=t.trace_id,
        annotation_label_ids_resolver=lambda _project_id: (t.org_label,),
    )

    assert type(detail.project_id) is str
    assert detail.project_id == t.project_id
    spans = {row["id"]: row for row in detail.spans}
    assert set(spans) == {t.root_id, t.child_id}
    assert spans[t.root_id]["name"] == "root-v2"
    assert spans[t.child_id]["parent_span_id"] == t.root_id
    assert all(row["project_id"] == t.project_id for row in detail.spans)
    # The superseded root and the deleted child are stored but not served.
    assert detail.has_unserved_span_rows is True

    # A query failure would also yield no rows; prove the query ran.
    assert detail.annotation_unavailable is False
    assert [
        (row["span_id"], row["label_id"], json.loads(row["value"]))
        for row in detail.annotations
    ] == [(t.root_id, t.org_label, {"rating": 5})]


def test_late_historical_span_matches_threadpool_read(
    analytics, ch_database, seeded_trace, settings
):
    t = seeded_trace
    _, client = ch_database
    # Insert an older partition last, and a stale version after its replacement.
    for project, version, name in (
        (t.other_project_id, 3, "other"),
        (t.project_id, 5, "late"),
        (t.project_id, 4, "stale"),
    ):
        _insert_span(
            client,
            project_id=uuid.UUID(project),
            trace_id=t.trace_id,
            version=version,
            id="historical",
            parent_span_id=None,
            name=name,
            start_time=_BASE - timedelta(days=400),
        )

    def read(threads):
        settings.TRACE_DETAIL_READ_MAX_THREADS = threads
        return read_trace_detail(
            analytics=analytics,
            project_ids=[t.other_project_id, t.project_id],
            trace_id=t.trace_id,
            include_annotations=False,
        )

    reference = read(2)
    detail = read(1)
    assert detail.project_id == reference.project_id == t.project_id
    assert detail.spans == reference.spans
    assert [row["name"] for row in detail.spans] == ["late", "root-v2", "child"]
    assert detail.has_unserved_span_rows is reference.has_unserved_span_rows is True


@pytest.fixture
def large_trace(ch_database):
    """1,205 live spans, a late root among them, 40 deleted ones, and an older
    copy of the trace in another project."""
    _, client = ch_database
    project_id, copy_project_id = uuid.uuid4(), uuid.uuid4()
    trace_id = str(uuid.uuid4())
    columns = [*CH_INSERT_COLUMNS, "_version"]
    rows = []

    def add(span_id, offset_ms, *, project=project_id, version=5, deleted=False):
        started = _BASE + timedelta(milliseconds=offset_ms)
        span = SimpleNamespace(
            id=span_id,
            parent_span_id=None if span_id == "root" else "root",
            name=span_id,
            project_id=project,
            trace_id=trace_id,
            start_time=started,
            end_time=started + timedelta(milliseconds=1),
            observation_type="llm",
            resource_attributes={"service.name": "svc-live"},
            deleted=deleted,
            created_at=started,
            updated_at=started,
        )
        rows.append((*row_to_tuple(adapt(_pg_row_from_django_span(span))), version))

    for index in range(1204):
        add(f"step-{index:04}", index)
    # Another machine's clock: the root starts after its last step.
    add("root", 5000)
    for index in range(40):
        add(f"gone-{index:02}", index)
        add(f"gone-{index:02}", index, version=6, deleted=True)
    for index in range(3):
        add(f"copy-{index}", index, project=copy_project_id, version=1)
    client.insert("spans", rows, column_names=columns)
    return SimpleNamespace(
        project_ids=[str(copy_project_id), str(project_id)],
        project_id=str(project_id),
        trace_id=trace_id,
    )


def test_large_trace_serves_its_root_and_first_live_spans(analytics, large_trace):
    detail = read_trace_detail(
        analytics=analytics,
        project_ids=large_trace.project_ids,
        trace_id=large_trace.trace_id,
        allow_truncated=True,
    )

    assert detail.project_id == large_trace.project_id
    assert detail.truncated_span_count == 1205
    assert detail.has_unserved_span_rows is True
    assert [row["id"] for row in detail.spans] == [
        *(f"step-{index:04}" for index in range(999)),
        "root",
    ]


def test_large_trace_is_refused_where_every_span_is_needed(analytics, large_trace):
    with pytest.raises(TraceDetailReadUnavailable, match="span_limit_exceeded"):
        read_trace_detail(
            analytics=analytics,
            project_ids=large_trace.project_ids,
            trace_id=large_trace.trace_id,
        )


def test_trace_detail_without_label_filter_keeps_the_unfiltered_path(
    analytics, seeded_trace
):
    t = seeded_trace
    detail = read_trace_detail(
        analytics=analytics,
        project_ids=[t.project_id],
        trace_id=t.trace_id,
    )

    assert detail.annotation_unavailable is False
    assert sorted(
        (row["span_id"], row["label_id"]) for row in detail.annotations
    ) == sorted([(t.root_id, t.org_label), (t.child_id, t.foreign_label)])


def test_trace_detail_with_no_org_labels_reads_no_scores(analytics, seeded_trace):
    t = seeded_trace
    detail = read_trace_detail(
        analytics=analytics,
        project_ids=[t.project_id],
        trace_id=t.trace_id,
        annotation_label_ids_resolver=lambda _project_id: (),
    )

    assert detail.annotation_unavailable is False
    assert detail.annotations == ()
    assert {row["id"] for row in detail.spans} == {t.root_id, t.child_id}


def test_trace_outside_the_scope_is_not_found(analytics, seeded_trace):
    with pytest.raises(TraceDetailNotFound):
        read_trace_detail(
            analytics=analytics,
            project_ids=[seeded_trace.other_project_id],
            trace_id=seeded_trace.trace_id,
        )


def test_span_detail_anchors_on_a_live_span(analytics, seeded_trace):
    t = seeded_trace
    detail = read_span_detail(
        analytics=analytics,
        project_ids=[t.other_project_id, t.project_id],
        span_id=t.child_id,
        annotation_label_ids_resolver=lambda _project_id: (t.org_label,),
    )

    assert type(detail.project_id) is str
    assert detail.project_id == t.project_id
    assert {row["id"] for row in detail.spans} == {t.root_id, t.child_id}
    assert detail.annotation_unavailable is False
    assert [(row["span_id"], row["label_id"]) for row in detail.annotations] == [
        (t.root_id, t.org_label)
    ]


def test_span_detail_of_a_deleted_span_is_not_found(analytics, seeded_trace):
    with pytest.raises(TraceDetailNotFound):
        read_span_detail(
            analytics=analytics,
            project_ids=[seeded_trace.project_id],
            span_id=seeded_trace.deleted_id,
        )


def test_physical_span_detail_returns_project_id_as_a_string(analytics, seeded_trace):
    t = seeded_trace
    reference = {
        "project_id": t.project_id,
        "trace_id": t.trace_id,
        "start_hour": _BASE.replace(minute=0, second=0, microsecond=0),
        "observation_type": "llm",
        "service_name": "svc-live",
        "expected_start_time": _BASE,
        "expected_version": "2",
    }
    row = read_physical_span_detail(
        analytics=analytics,
        span_id=t.root_id,
        reference=reference,
        authorized_project_id=t.project_id,
    )

    assert row["project_id"] == t.project_id
    assert type(row["project_id"]) is str
    assert "project_id_str" not in row
    assert row["name"] == "root-v2"


def test_identity_and_anchor_queries_prune_on_the_primary_key(
    ch_database, seeded_trace
):
    """The raw ``project_id`` key must reach the primary-key index.

    Each other project's spans go in their own insert (merges are stopped), so
    they sit in parts the requested project is not in. The plan must skip
    those parts on the primary key. With ``toString(project_id) AS
    project_id`` in the same SELECT, ClickHouse 25.3 shows the key condition
    but still selects every part.
    """
    _, client = ch_database
    for _ in range(2):
        _insert_span(
            client,
            version=1,
            project_id=uuid.uuid4(),
            trace_id=str(uuid.uuid4()),
            id=f"other-{uuid.uuid4().hex[:12]}",
            parent_span_id=None,
            name="other-project",
            start_time=_BASE,
        )
    builder = TraceDetailReadBuilder(
        project_ids=[seeded_trace.project_id], trace_id=seeded_trace.trace_id
    )
    for sql, params in (
        builder.build_identity_query(),
        builder.build_span_anchor_query(seeded_trace.child_id),
    ):
        plan = [
            row[0].strip()
            for row in client.query(
                f"EXPLAIN indexes = 1 {sql}",
                parameters=params,
                settings={"optimize_use_projections": 0},
            ).result_rows
        ]
        text = "\n".join(plan)
        start = plan.index("PrimaryKey")
        assert plan[start + 1] == "Keys:", text
        assert plan[start + 2] == "project_id", text
        assert plan[start + 3].startswith("Condition: (project_id in"), text
        assert plan[start + 4].startswith("Parts: "), text
        selected, total = (
            int(value) for value in plan[start + 4].removeprefix("Parts: ").split("/")
        )
        assert selected < total, text
