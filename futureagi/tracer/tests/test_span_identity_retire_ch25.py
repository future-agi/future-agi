"""Span identities against a real ClickHouse 25.3 test sidecar.

Trace detail groups a span by ``(project_id, trace_id, id, start_time)``,
while ``spans`` sorts by the hour of ``start_time``. A span that moves inside
its hour therefore keeps its sort key but gets a new identity, and the old
identity stays live until a background merge: trace detail then fails with
``ambiguous_span_identity``. ``test_span_dual_write.py`` covers the writers
with a fake client. This module runs the span mirror, the collector
tombstones and the trace-detail read against a database built from the
repo's v2 schema, with merges stopped, so only what the writers insert (and
ClickHouse's insert-time dedup) decides what the read serves.

It skips when no test ClickHouse is named (``FI_CH_TEST_SIDECAR_*_PORT`` or
``CH25_*_PORT``), like the other live ClickHouse modules.
"""

from __future__ import annotations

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
from tracer.services import trace_tags
from tracer.services.clickhouse.schema import (
    CDC_MODEL_HUB_SCORE,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    project_live_spans,
    span_writer,
    trace_writer,
)
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    adapt,
    row_to_tuple,
)
from tracer.services.clickhouse.v2.query_service import (
    V2AnalyticsQueryService,
    reset_v2_query_client,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailNotFound,
    TraceDetailReadBuilder,
    TraceDetailReadUnavailable,
    read_trace_detail,
)
from tracer.tests._ch_seed import _pg_row_from_django_span

pytestmark = pytest.mark.integration

_BASE = datetime(2026, 11, 2, 10, 15, 0, tzinfo=UTC)
# Bound at import, before the suite's autouse stub replaces them.
deleted_trace_ids = collector_tombstones.deleted_trace_ids
collector_trace_tag_names = trace_tags.collector_trace_tag_names


@pytest.fixture(scope="module")
def ch_database():
    """One owned database with the v2 schema and the CDC score table."""
    with _ch_test_owned_database("test_span_identity_retire_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            client.command(_to_single_node_engine(CDC_MODEL_HUB_SCORE))
            # Keep every inserted row: a background merge would collapse the
            # identities of one sort key and hide what the writers left.
            client.command("SYSTEM STOP MERGES spans")
            yield database, client
        finally:
            client.close()


@pytest.fixture
def clickhouse(ch_database, settings, monkeypatch):
    """The span mirror on, and every reader and writer on the owned database."""
    database, _ = ch_database
    with _ch_test_native_client(database=database) as native:
        connection = native.connection
        host, port = connection.host, connection.port
        user, password = connection.user, connection.password
    reset_v2_query_client()
    trace_writer._reset_client()
    settings.CLICKHOUSE_V2 = {
        "CH25_HOST": host,
        "CH25_TCP_PORT": port,
        "CH25_HTTP_PORT": _ch_test_http_port().port,
        "CH25_DATABASE": database,
        "CH25_USER": user,
        "CH25_PASSWORD": password,
        "CH25_SERVER_ENFORCED_READONLY": False,
    }
    monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "true")
    try:
        yield V2AnalyticsQueryService()
    finally:
        reset_v2_query_client()
        trace_writer._reset_client()


def _pg_row(*, start_time, updated_at, deleted=False, **fields):
    """A stored Postgres span row, as the mirror receives it."""
    return _pg_row_from_django_span(
        SimpleNamespace(
            observation_type="llm",
            # The adapter takes service_name from the OTel resource.
            resource_attributes={"service.name": "svc-live"},
            parent_span_id=None,
            name="span",
            deleted=deleted,
            start_time=start_time,
            created_at=start_time,
            updated_at=updated_at,
            end_time=start_time + timedelta(seconds=1),
            **fields,
        )
    )


def _insert_span(client, *, version, start_time, deleted=False, **fields):
    """Insert one physical span version in its own block."""
    row = adapt(
        _pg_row(start_time=start_time, updated_at=start_time, deleted=deleted, **fields)
    )
    client.insert(
        "spans",
        [(*row_to_tuple(row), version)],
        column_names=[*CH_INSERT_COLUMNS, "_version"],
    )


def _identities(analytics, project_id, trace_id):
    """Trace detail's identity rows: one per ``(span id, start_time)``."""
    builder = TraceDetailReadBuilder(project_ids=[project_id], trace_id=trace_id)
    query, params = builder.build_identity_query()
    return list(analytics.execute_ch_query(query, params).data or [])


def _live_span_ids(analytics, project_id, trace_id):
    return sorted(
        str(row["span_id"])
        for row in _identities(analytics, project_id, trace_id)
        if not row["latest_is_deleted"]
    )


def test_a_mirrored_move_inside_the_hour_leaves_one_live_identity(clickhouse):
    project_id, trace_id = uuid.uuid4(), str(uuid.uuid4())
    span_id = f"root-{uuid.uuid4().hex[:12]}"
    common = {"project_id": project_id, "trace_id": trace_id, "id": span_id}
    stored = _pg_row(start_time=_BASE, updated_at=_BASE, **common)
    assert span_writer.mirror_spans_to_clickhouse([stored]) is True
    moved = _pg_row(
        start_time=_BASE + timedelta(seconds=7),
        updated_at=_BASE + timedelta(seconds=8),
        **common,
    )
    assert span_writer.mirror_spans_to_clickhouse([moved], previous_spans=[stored])

    rows = _identities(clickhouse, str(project_id), trace_id)
    # Both identities are stored (merges are stopped): the old one is retired
    # by its tombstone, which the insert-time dedup did not drop.
    assert sorted(int(row["latest_is_deleted"]) for row in rows) == [0, 1]
    assert _live_span_ids(clickhouse, str(project_id), trace_id) == [span_id]
    detail = read_trace_detail(
        analytics=clickhouse, project_ids=[str(project_id)], trace_id=trace_id
    )
    assert [row["id"] for row in detail.spans] == [span_id]


def test_a_trace_delete_retires_every_identity_of_its_spans(ch_database, clickhouse):
    _, client = ch_database
    project_id, trace_id = uuid.uuid4(), str(uuid.uuid4())
    project = str(project_id)
    common = {"project_id": project_id, "trace_id": trace_id}
    # span-a: two live identities inside one hour (one sort key).
    _insert_span(client, version=1, start_time=_BASE, id="span-a", **common)
    _insert_span(
        client,
        version=2,
        start_time=_BASE + timedelta(seconds=7),
        id="span-a",
        **common,
    )
    # span-b: its newest identity is deleted, an older one is still served.
    _insert_span(
        client,
        version=1,
        start_time=_BASE + timedelta(seconds=1),
        id="span-b",
        **common,
    )
    _insert_span(
        client,
        version=2,
        start_time=_BASE + timedelta(seconds=9),
        id="span-b",
        deleted=True,
        **common,
    )
    _insert_span(
        client,
        version=1,
        start_time=_BASE + timedelta(seconds=2),
        id="span-c",
        **common,
    )
    assert _live_span_ids(clickhouse, project, trace_id) == [
        "span-a",
        "span-a",
        "span-b",
        "span-c",
    ]
    # Before the delete, span-a's two identities make trace detail fail closed.
    with pytest.raises(TraceDetailReadUnavailable):
        read_trace_detail(
            analytics=clickhouse, project_ids=[project], trace_id=trace_id
        )

    # The count is in the unit the tombstones are counted in, so a delete
    # whose cap is exactly this count still reaches every span.
    counts = collector_tombstones.live_span_counts(project, [trace_id])
    assert counts == {trace_id: 3}
    written = collector_tombstones.tombstone_spans(
        project, [trace_id], limit=counts[trace_id]
    )
    assert written == 3

    assert _live_span_ids(clickhouse, project, trace_id) == []
    assert collector_tombstones.live_span_counts(project, [trace_id]) == {}
    with pytest.raises(TraceDetailNotFound):
        read_trace_detail(
            analytics=clickhouse, project_ids=[project], trace_id=trace_id
        )


def _insert_trace_row(
    client, *, project, trace_id, version, name="checkout", tags='["vip"]'
):
    """Insert one physical ``traces`` version in its own block."""
    row = {
        "id": trace_id,
        "project_id": project,
        "project_version_id": None,
        "name": name,
        "session_id": None,
        "external_id": "order-1",
        "tags": tags,
        "metadata": '{"plan": "pro"}',
        "input": "",
        "output": "",
        "error": "",
        "error_analysis_status": "PENDING",
        "created_at": _BASE,
        "updated_at": _BASE,
        "is_deleted": 0,
        "_version": version,
    }
    columns = list(trace_writer._TRACE_COLUMNS)
    client.insert("traces", [[row[column] for column in columns]], column_names=columns)


def _live_trace_rows(analytics, project):
    """What the SQL workbench's ``traces`` relation serves for a project."""
    rows = analytics.execute_ch_query(
        "SELECT toString(id) AS trace_id, name FROM traces FINAL"
        " WHERE project_id = %(project_id)s AND is_deleted = 0 ORDER BY trace_id",
        {"project_id": project},
    ).data
    return {row["trace_id"]: row["name"] for row in rows or []}


def test_a_trace_delete_retires_the_rows_of_the_traces_table(ch_database, clickhouse):
    _, client = ch_database
    project, other = str(uuid.uuid4()), str(uuid.uuid4())
    gone, kept, sent_again = (str(uuid.uuid4()) for _ in range(3))
    deleted_at = datetime.now(UTC)
    later = int((deleted_at + timedelta(minutes=5)).timestamp()) * 1_000_000_000
    _insert_trace_row(client, project=project, trace_id=gone, version=1)
    _insert_trace_row(client, project=project, trace_id=gone, version=2, name="paid")
    _insert_trace_row(client, project=project, trace_id=kept, version=1)
    _insert_trace_row(client, project=project, trace_id=sent_again, version=later)
    # The same client-chosen id in another project is another trace.
    _insert_trace_row(client, project=other, trace_id=gone, version=1)

    ids = [gone, sent_again, str(uuid.uuid4()), "not-a-uuid"]
    written = collector_tombstones.tombstone_trace_rows(
        project, ids, written_before=deleted_at
    )
    assert written == 1
    assert set(_live_trace_rows(clickhouse, project)) == {kept, sent_again}
    assert _live_trace_rows(clickhouse, other) == {gone: "checkout"}
    # A retry finds no live row left and writes nothing.
    assert (
        collector_tombstones.tombstone_trace_rows(
            project, ids, written_before=deleted_at
        )
        == 0
    )


def test_the_saved_tags_of_a_projects_live_traces_are_read(ch_database, clickhouse):
    _, client = ch_database
    project, other = str(uuid.uuid4()), str(uuid.uuid4())
    tagged, cleared, gone, foreign = (str(uuid.uuid4()) for _ in range(4))
    edited = '["late", {"name": "refund", "color": "#abc"}]'
    for trace_id in (tagged, cleared, gone):
        _insert_trace_row(client, project=project, trace_id=trace_id, version=1)
    _insert_trace_row(client, project=project, trace_id=tagged, version=2, tags=edited)
    _insert_trace_row(client, project=project, trace_id=cleared, version=2, tags="[]")
    _insert_trace_row(client, project=other, trace_id=foreign, version=1)
    assert collector_tombstones.tombstone_trace_rows(project, [gone]) == 1

    ids = [tagged, cleared, gone, foreign]
    assert collector_trace_tag_names(project, ids) == {tagged: ["late", "refund"]}
    assert collector_trace_tag_names(project, []) == {}


def test_only_a_trace_with_no_live_span_left_reads_as_deleted(ch_database, clickhouse):
    _, client = ch_database
    project_id, other_id = uuid.uuid4(), uuid.uuid4()
    gone, live, sent_again, never = (str(uuid.uuid4()) for _ in range(4))

    def store(trace_id, version, *, deleted=False, project=project_id):
        _insert_span(
            client,
            version=version,
            start_time=_BASE,
            id="call",
            project_id=project,
            trace_id=trace_id,
            deleted=deleted,
        )

    store(gone, 1)
    store(gone, 2, deleted=True)
    store(live, 1)
    store(sent_again, 1)
    store(sent_again, 2, deleted=True)
    store(sent_again, 3)
    store(live, 2, deleted=True, project=other_id)

    producer = {"observation_type": "llm", "service_name": "svc-live"}
    ids = [gone, live, sent_again, never]
    assert deleted_trace_ids(project_id, ids, **producer) == {gone}
    assert deleted_trace_ids(other_id, ids, **producer) == {live}
    # Another producer's spans say nothing about this one's traces.
    producer["service_name"] = "another-service"
    assert deleted_trace_ids(project_id, ids, **producer) == set()


def test_a_project_whose_traces_were_all_deleted_has_no_live_span(
    ch_database, clickhouse, monkeypatch
):
    _, client = ch_database
    project_id = uuid.uuid4()
    project = str(project_id)

    def read(sql, params):
        return clickhouse.execute_ch_query(sql, params).data

    assert project_live_spans.project_has_live_span(read, project) is False
    trace_ids = [str(uuid.uuid4()) for _ in range(3)]
    for at, trace_id in enumerate(trace_ids):
        _insert_span(
            client,
            version=1,
            start_time=_BASE + timedelta(hours=at, microseconds=at + 1),
            id=f"span-{at}",
            project_id=project_id,
            trace_id=trace_id,
        )
    assert project_live_spans.project_has_live_span(read, project) is True
    collector_tombstones.tombstone_spans(project, trace_ids[:2], limit=10)
    assert project_live_spans.project_has_live_span(read, project) is True
    collector_tombstones.tombstone_spans(project, trace_ids[2:], limit=10)
    # Merges are stopped: the rows as first written are all still there.
    assert project_live_spans.project_has_live_span(read, project) is False
    # A sample that fills up with deleted spans cannot say none is left.
    monkeypatch.setattr(project_live_spans, "SAMPLE_ROWS", 2)
    assert project_live_spans.project_has_live_span(read, project) is None
