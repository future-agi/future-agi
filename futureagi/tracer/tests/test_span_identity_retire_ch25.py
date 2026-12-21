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
from tracer.services.clickhouse.schema import (
    CDC_MODEL_HUB_SCORE,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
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
