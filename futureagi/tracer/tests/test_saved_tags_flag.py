"""FI_SAVED_TAGS_ENABLED, the default-off flag of the saved_tags table (041).

Off (the default): no reader queries or joins ``saved_tags`` and both tag
endpoints run the Postgres-only edit they ran before 041, with the same request
checks. On: point reads treat a missing table (UNKNOWN_TABLE, code 60) as "no
saved tags" and raise every other error; JOIN readers leave the join out while a
cached probe finds no table; a tag edit saves Postgres first, so a failed
saved-tags write answers 500 and keeps the Postgres edit.

Offline: fakes stand in for ClickHouse. The real-table behaviour is covered by
the *_saved_tags*_ch25.py files.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_driver.errors import ServerException

from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.serializers.trace import TraceSerializer
from tracer.services import trace_tags
from tracer.services.clickhouse import filter_value_reads
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    physical_span_detail_reads,
    saved_tags_writer,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.saved_tags_flag import (
    SAVED_TAGS_FLAG,
    saved_tags_enabled,
    saved_tags_joinable,
)
from tracer.services.clickhouse.v2.saved_tags_guard import clear_saved_tags_table_cache
from tracer.services.clickhouse.v2.saved_tags_overlay import parse_ingested_tags
from tracer.services.clickhouse.v2.saved_tags_writer import (
    InvalidTagsError,
    SavedTagsError,
)
from tracer.services.clickhouse.v2.span_reader import CHSpan, CHSpanReader, _ReadScope
from tracer.services.clickhouse.v2.trace_detail_reads import read_saved_tags
from tracer.services.public_query import service as public_service
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.tests._simulation_world import _agent
from tracer.views import observation_span as span_views
from tracer.views import shared_link as shared_link_views
from tracer.views import trace as trace_views

PROJECT = "11111111-1111-4111-8111-111111111111"
TRACE = "33333333-3333-4333-8333-333333333333"
SPAN = "44444444-4444-4444-8444-444444444444"
START = datetime(2026, 11, 1, 12, tzinfo=UTC)
SPAN_TAGS_URL = "/tracer/observation-span/update-tags/"
UNKNOWN_TABLE = (
    "Code: 60. DB::Exception: Table test_tfc.saved_tags does not exist. (UNKNOWN_TABLE)"
)
MEMORY_LIMIT = (
    "Code: 241. DB::Exception: Memory limit exceeded. (MEMORY_LIMIT_EXCEEDED)"
)


@pytest.fixture(autouse=True)
def _fresh_probe_cache():
    clear_saved_tags_table_cache()
    yield
    clear_saved_tags_table_cache()


@pytest.fixture
def flag_off(settings):
    settings.FI_SAVED_TAGS_ENABLED = False


@pytest.fixture
def flag_on(settings):
    settings.FI_SAVED_TAGS_ENABLED = True


class _ProbeClient:
    """The saved-tags writer's client as the existence probe sees it."""

    database = "test_tfc"

    def __init__(self, exists: bool):
        self.exists = exists
        self.probes = 0

    def query(self, sql, parameters=None, settings=None):
        assert "system.tables" in sql
        assert parameters == {"db": "test_tfc", "tbl": "saved_tags"}
        self.probes += 1
        return SimpleNamespace(result_rows=[(1 if self.exists else 0,)])


@pytest.fixture
def table(monkeypatch):
    """Point the probe at a fake client; ``table.exists`` sets the answer."""
    client = _ProbeClient(exists=True)
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: client)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    return client


# ── the flag ──────────────────────────────────────────────────────────────────


def test_flag_is_off_unless_set_and_the_setting_wins_over_the_env(
    settings, monkeypatch
):
    settings.FI_SAVED_TAGS_ENABLED = None
    monkeypatch.delenv(SAVED_TAGS_FLAG, raising=False)
    assert saved_tags_enabled() is False
    for value, expected in [("true", True), ("1", True), ("0", False), ("", False)]:
        monkeypatch.setenv(SAVED_TAGS_FLAG, value)
        assert saved_tags_enabled() is expected
    settings.FI_SAVED_TAGS_ENABLED = False
    monkeypatch.setenv(SAVED_TAGS_FLAG, "true")
    assert saved_tags_enabled() is False
    settings.FI_SAVED_TAGS_ENABLED = True
    monkeypatch.setenv(SAVED_TAGS_FLAG, "false")
    assert saved_tags_enabled() is True


def test_joinable_needs_the_flag_and_the_table_and_caches_the_probe(settings, table):
    settings.FI_SAVED_TAGS_ENABLED = False
    assert saved_tags_joinable() is False
    assert table.probes == 0

    settings.FI_SAVED_TAGS_ENABLED = True
    table.exists = False
    assert saved_tags_joinable() is False
    table.exists = True
    assert saved_tags_joinable() is False  # cached for 60 s
    assert table.probes == 1
    clear_saved_tags_table_cache()
    assert saved_tags_joinable() is True


def test_a_probe_that_cannot_run_keeps_the_ingested_sql(flag_on, monkeypatch):
    def broken():
        raise ConnectionRefusedError("clickhouse down")

    monkeypatch.setattr(saved_tags_writer, "_get_client", broken)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    assert saved_tags_joinable() is False


# ── the span reader ───────────────────────────────────────────────────────────


class _SpanClient:
    """Records every query. A ``saved_tags`` query raises ``saved_error`` when
    set, else answers ``saved_rows``; any other query answers no rows."""

    def __init__(self, saved_rows=(), saved_error=None):
        self.sql: list[str] = []
        self.saved_rows = list(saved_rows)
        self.saved_error = saved_error

    def query(self, sql, parameters=None, settings=None):
        self.sql.append(sql)
        if "FROM saved_tags" in sql:
            if self.saved_error is not None:
                raise self.saved_error
            return SimpleNamespace(result_rows=self.saved_rows)
        return SimpleNamespace(result_rows=[])


def _reader(client) -> CHSpanReader:
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = client
    return reader


def _span(tags='["ingested"]') -> CHSpan:
    return CHSpan(
        id=SPAN,
        project_id=PROJECT,
        trace_id=TRACE,
        parent_span_id="",
        name="llm.call",
        observation_type="llm",
        operation_name="chat",
        start_time=START,
        end_time=START + timedelta(seconds=1),
        latency_ms=1000,
        model="gpt",
        provider="openai",
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost=0.0,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input="hi",
        output="hello",
        tags=tags,
        span_events="",
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
        trace_name="trace",
    )


def _hydrate(client):
    return _reader(client)._hydrate_chspans(
        [_span()], scope=_ReadScope.of(project_id=PROJECT)
    )


def test_flag_off_span_reads_send_no_saved_tags_sql(flag_off):
    client = _SpanClient(saved_error=AssertionError("saved_tags was read"))
    assert _hydrate(client)[0].tags == '["ingested"]'
    reader = _reader(client)
    reader.export_fields_by_ids([SPAN], {"tags"}, project_id=PROJECT)
    reader.child_tree_spans_by_trace_ids([TRACE], project_id=PROJECT)
    assert client.sql, "the export and child-tree reads ran"
    assert not any("saved_tags" in sql for sql in client.sql)


def test_flag_on_span_reads_overlay_the_saved_tags(flag_on):
    client = _SpanClient(saved_rows=[(SPAN, '["saved"]', 0, PROJECT, START)])
    assert _hydrate(client)[0].tags == '["saved"]'
    reader = _reader(client)
    reader.export_fields_by_ids([SPAN], {"tags"}, project_id=PROJECT)
    reader.child_tree_spans_by_trace_ids([TRACE], project_id=PROJECT)
    assert sum("saved_tags_project" in sql for sql in client.sql) == 2


@pytest.mark.parametrize(
    "error",
    [DatabaseError(UNKNOWN_TABLE), ServerException("missing table", code=60)],
    ids=["http-message", "native-code"],
)
def test_flag_on_missing_table_reads_the_ingested_tags(flag_on, error):
    assert _hydrate(_SpanClient(saved_error=error))[0].tags == '["ingested"]'


def test_flag_on_other_saved_tags_errors_are_raised(flag_on):
    with pytest.raises(DatabaseError, match="MEMORY_LIMIT"):
        _hydrate(_SpanClient(saved_error=DatabaseError(MEMORY_LIMIT)))


# ── span detail, trace detail and shared links ───────────────────────────────


def _analytics(error=None, rows=()):
    analytics = MagicMock()
    if error is not None:
        analytics.execute_ch_query.side_effect = error
    else:
        analytics.execute_ch_query.return_value = SimpleNamespace(data=list(rows))
    return analytics


def test_point_reads_send_nothing_with_the_flag_off(flag_off, monkeypatch):
    analytics = _analytics(error=AssertionError("saved_tags was read"))
    row = {"id": SPAN, "project_id": PROJECT, "tags": '["ingested"]'}
    physical_span_detail_reads._overlay_saved_tags(analytics, row)
    assert row["tags"] == '["ingested"]'
    assert (
        read_saved_tags(
            analytics=analytics,
            project_id=PROJECT,
            entity_type="span",
            entity_ids=[SPAN],
        )
        == {}
    )
    analytics.execute_ch_query.assert_not_called()

    from tracer.services.clickhouse.v2 import query_service

    monkeypatch.setattr(
        query_service,
        "V2AnalyticsQueryService",
        MagicMock(side_effect=AssertionError("saved_tags was read")),
    )
    spans = [{"id": SPAN, "tags": ["ingested"]}]
    assert shared_link_views._apply_saved_shared_tags(TRACE, PROJECT, spans) is None
    assert spans == [{"id": SPAN, "tags": ["ingested"]}]


def test_point_reads_treat_a_missing_table_as_no_saved_tags(flag_on, monkeypatch):
    missing = ServerException("missing table", code=60)
    row = {"id": SPAN, "project_id": PROJECT, "tags": '["ingested"]'}
    physical_span_detail_reads._overlay_saved_tags(_analytics(error=missing), row)
    assert row["tags"] == '["ingested"]'
    rows = [{"project_id": PROJECT, "id": SPAN, "tags": '["ingested"]'}]
    span_views._overlay_saved_span_list_tags(
        rows, analytics=_analytics(error=missing), project_id=PROJECT
    )
    assert rows[0]["tags"] == '["ingested"]'
    assert (
        read_saved_tags(
            analytics=_analytics(error=missing),
            project_id=PROJECT,
            entity_type="trace",
            entity_ids=[TRACE],
        )
        == {}
    )

    from tracer.services.clickhouse.v2 import query_service

    service = MagicMock()
    service.return_value.execute_ch_query.side_effect = missing
    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", service)
    spans = [{"id": SPAN, "tags": ["ingested"]}]
    assert shared_link_views._apply_saved_shared_tags(TRACE, PROJECT, spans) is None
    assert spans == [{"id": SPAN, "tags": ["ingested"]}]


def test_point_reads_raise_other_errors_with_the_flag_on(flag_on):
    error = ServerException("memory", code=241)
    row = {"id": SPAN, "project_id": PROJECT, "tags": '["ingested"]'}
    with pytest.raises(ServerException):
        physical_span_detail_reads._overlay_saved_tags(_analytics(error=error), row)
    with pytest.raises(ServerException):
        span_views._overlay_saved_span_list_tags(
            [{"project_id": PROJECT, "id": SPAN, "tags": '["ingested"]'}],
            analytics=_analytics(error=error),
            project_id=PROJECT,
        )
    with pytest.raises(ServerException):
        read_saved_tags(
            analytics=_analytics(error=error),
            project_id=PROJECT,
            entity_type="span",
            entity_ids=[SPAN],
        )


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (ServerException("memory", code=241), "read_budget_exceeded"),
        (ServerException("network", code=210), "clickhouse_query_failed"),
    ],
)
def test_trace_detail_saved_tags_errors_return_503_with_flag_on(
    flag_on, monkeypatch, error, expected_code
):
    from inspect import unwrap

    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        retrieve_trace_detail_ch,
    )

    detail_read = SimpleNamespace(
        project_id=PROJECT,
        spans=[{"id": SPAN}],
        eval_config_ids=(),
        query_count=1,
        elapsed_ms=1.0,
    )
    project_qs = MagicMock()
    project_qs.values_list.return_value = [PROJECT]
    project_mgr = MagicMock()
    project_mgr.filter.return_value = project_qs
    trace_mgr = MagicMock()
    trace_mgr.filter.return_value.first.return_value = None
    monkeypatch.setattr(Project, "no_workspace_objects", project_mgr)
    monkeypatch.setattr(Trace, "objects", trace_mgr)
    monkeypatch.setattr(
        trace_views, "_project_workspace_scope_q", lambda *_a, **_kw: MagicMock()
    )
    monkeypatch.setattr(
        trace_views, "_resolve_recorded_experiment_trace", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        trace_detail_reads, "read_trace_detail", lambda **_kw: detail_read
    )
    analytics = _analytics(error=error)

    with pytest.raises(
        trace_detail_reads.TraceDetailReadUnavailable, match=expected_code
    ):
        retrieve_trace_detail_ch(MagicMock(), SimpleNamespace(), TRACE, analytics)

    monkeypatch.setattr(trace_views, "V2AnalyticsQueryService", lambda: analytics)
    response = unwrap(trace_views.TraceView.retrieve)(
        trace_views.TraceView(), SimpleNamespace(), pk=TRACE
    )
    assert response.status_code == 503


# ── JOIN readers: trace list, trace tag filter, tag suggestions ──────────────

_INGESTED_SELECT = "ifNull(nullIf(latest_trace_tags, ''), '[]') AS trace_tags"


def _time_filter():
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (START - timedelta(days=1)).isoformat(),
                (START + timedelta(days=1)).isoformat(),
            ],
        },
    }


def _trace_list_sql():
    builder = TraceListQueryBuilderV2(project_id=PROJECT, filters=[_time_filter()])
    return builder._trace_tags_select_sql(), builder._trace_tags_join_sql()


def _filter_sql():
    builder = ClickHouseFilterBuilderV2(project_id=PROJECT)
    latest = builder._native_trace_tags_latest_sql()
    condition = builder._build_native_trace_tags_condition("array", "contains", ["a"])
    return builder, latest, condition


_OBJECT_NAME_MATCH = "JSONExtractString(latest_json_item_0, 'name')"


def test_flag_off_join_readers_keep_the_ingested_sql(flag_off, table):
    select, join = _trace_list_sql()
    assert select == _INGESTED_SELECT
    assert "saved_tags" not in join

    builder, latest, condition = _filter_sql()
    assert latest == ClickHouseFilterBuilder._native_trace_tags_latest_sql(builder)
    assert "saved_tags" not in condition and _OBJECT_NAME_MATCH not in condition

    assert "saved_tags" not in filter_value_reads._latest_span_value_cte("tags")
    assert filter_value_reads._system_value_expression("tag") == (
        "arrayJoin(JSONExtract(latest_spans.raw_value, 'Array(String)'))",
        "",
    )
    assert table.probes == 0


def test_flag_on_missing_table_leaves_every_join_out(flag_on, table):
    table.exists = False
    select, join = _trace_list_sql()
    assert select == _INGESTED_SELECT
    assert "saved_tags" not in join

    _, latest, condition = _filter_sql()
    assert "saved_tags" not in latest and "saved_tags" not in condition
    assert "saved_tags" not in filter_value_reads._latest_span_value_cte("tags")
    assert table.probes == 1  # one probe, cached for every reader


def test_flag_on_table_present_joins_the_saved_tags(flag_on, table):
    select, join = _trace_list_sql()
    assert "saved_trace_tags_id" in select
    assert "FROM saved_tags" in join

    _, latest, condition = _filter_sql()
    assert "FROM saved_tags" in latest and _OBJECT_NAME_MATCH in condition
    assert "FROM saved_tags" in filter_value_reads._latest_span_value_cte("tags")
    expression, _ = filter_value_reads._system_value_expression("tag")
    assert "JSONExtractString(tag_item, 'name')" in expression


def test_trace_list_select_and_join_agree_when_the_table_appears(flag_on, table):
    table.exists = False
    builder = TraceListQueryBuilderV2(project_id=PROJECT, filters=[_time_filter()])
    select = builder._trace_tags_select_sql()
    table.exists = True
    clear_saved_tags_table_cache()
    # Decided once per builder: the join matches the select built before.
    assert select == _INGESTED_SELECT
    assert "saved_tags" not in builder._trace_tags_join_sql()


# ── trace list row tags ───────────────────────────────────────────────────────


def test_trace_list_row_tags_are_parsed_with_the_flag_off(flag_off):
    assert trace_views._trace_list_row_tags({"trace_tags": '["a"]'}) == ["a"]
    assert trace_views._trace_list_row_tags({"trace_tags": None}) == []


def test_span_list_saved_overlay_preserves_repeated_adds_and_clear(settings):
    from types import SimpleNamespace

    settings.FI_SAVED_TAGS_ENABLED = True
    analytics = MagicMock()
    analytics.execute_ch_query.side_effect = [
        SimpleNamespace(
            data=[{"entity_id": SPAN, "latest_tags": '["real", "sdk", "hot"]'}]
        ),
        SimpleNamespace(
            data=[
                {
                    "entity_id": SPAN,
                    "latest_tags": '["real", "sdk", "hot", "new"]',
                }
            ]
        ),
        SimpleNamespace(data=[{"entity_id": SPAN, "latest_tags": "[]"}]),
    ]
    rows = [{"project_id": PROJECT, "id": SPAN, "tags": '["real", "sdk"]'}]
    span_views._overlay_saved_span_list_tags(
        rows, analytics=analytics, project_id=PROJECT
    )
    assert rows[0]["tags"] == ["real", "sdk", "hot"]
    span_views._overlay_saved_span_list_tags(
        rows, analytics=analytics, project_id=PROJECT
    )
    assert rows[0]["tags"] == ["real", "sdk", "hot", "new"]
    rows[0]["tags"] = '["real", "sdk", "hot", "new"]'
    span_views._overlay_saved_span_list_tags(
        rows, analytics=analytics, project_id=PROJECT
    )
    assert rows[0]["tags"] == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            '["a", {"name": "b", "color": "#abc"}]',
            ["a", {"name": "b", "color": "#abc"}],
        ),
        ('["prod", ""]', ["prod", ""]),
        ('[1, "x"]', [1, "x"]),
        ('{"a": 1}', []),
        ("not json", []),
        (None, []),
    ],
    ids=["tag-items", "blank-name", "number", "object", "not-json", "none"],
)
def test_flag_on_ingested_tags_are_kept_as_ingested(flag_on, raw, expected):
    assert parse_ingested_tags(raw) == expected
    assert trace_views._trace_list_row_tags({"trace_tags": raw}) == expected


# ── serializers and the two tag endpoints ─────────────────────────────────────


@pytest.fixture
def pg_span(db, project, trace):
    """A Postgres span, with no ClickHouse copy (the conftest fixture seeds one)."""
    return ObservationSpan.objects.create(
        id="span_saved_tags_flag",
        project=project,
        trace=trace,
        name="Span",
        observation_type="llm",
        start_time=START,
        end_time=START + timedelta(seconds=1),
        tags=[],
    )


@pytest.fixture
def writes(monkeypatch):
    """Record each saved-tags write with the Postgres tags at that moment."""
    calls: list[dict] = []

    def record(**kwargs):
        model = (
            ObservationSpan if kwargs["entity_type"] == "span" else trace_views.Trace
        )
        manager = getattr(model, "no_workspace_objects", model.objects)
        row = manager.filter(id=kwargs["entity_id"]).first()
        calls.append({**kwargs, "postgres_tags": row.tags if row else None})

    monkeypatch.setattr(span_views, "write_saved_tags", record)
    monkeypatch.setattr(trace_views, "write_saved_tags", record)
    return calls


@pytest.fixture
def failing_writes(monkeypatch):
    def fail(**kwargs):
        raise SavedTagsError("saved tags could not be written")

    monkeypatch.setattr(span_views, "write_saved_tags", fail)
    monkeypatch.setattr(trace_views, "write_saved_tags", fail)


@pytest.fixture
def no_clickhouse_lookup(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a ClickHouse tenancy lookup ran")

    monkeypatch.setattr(span_views, "span_project_in_scope", refuse)
    monkeypatch.setattr(trace_views, "trace_project_in_scope", refuse)


def _tag_span(client, span_id, tags, **body):
    return client.post(
        SPAN_TAGS_URL, {"span_id": span_id, "tags": tags, **body}, format="json"
    )


def _tag_trace(client, trace_id, tags, **body):
    return client.patch(
        f"/tracer/trace/{trace_id}/tags/", {"tags": tags, **body}, format="json"
    )


@pytest.mark.django_db
def test_flag_off_serializers_keep_tags_writable(flag_off, trace, pg_span):
    assert TraceSerializer(trace).fields["tags"].read_only is False
    assert ObservationSpanSerializer(pg_span).fields["tags"].read_only is False


@pytest.mark.django_db
def test_flag_on_serializers_take_tags_on_create_only(flag_on, trace, pg_span):
    assert TraceSerializer().fields["tags"].read_only is False
    assert TraceSerializer(trace).fields["tags"].read_only is True
    assert ObservationSpanSerializer(pg_span).fields["tags"].read_only is True


@pytest.mark.django_db
def test_flag_off_endpoints_are_postgres_only_with_the_old_checks(
    flag_off, auth_client, trace, pg_span, writes, no_clickhouse_lookup
):
    # The span endpoint took any list before 041, objects included.
    response = _tag_span(auth_client, pg_span.id, [{"name": "a"}, "b"])
    assert response.status_code == 200, response.content
    pg_span.refresh_from_db()
    assert pg_span.tags == [{"name": "a"}, "b"]
    assert _tag_span(auth_client, pg_span.id, "a").status_code == 400
    # A span with no Postgres row is not found, with no ClickHouse lookup.
    assert _tag_span(auth_client, "span_unknown", ["a"]).status_code == 400

    # The trace endpoint stores non-blank strings (numbers as text) and
    # extracts the name from {name, color} objects sent by the UI.
    response = _tag_trace(auth_client, trace.id, [1, "x"])
    assert response.status_code == 200, response.content
    trace.refresh_from_db()
    assert trace.tags == ["1", "x"]
    response = _tag_trace(auth_client, trace.id, [{"name": "vip", "color": "#7857FC"}])
    assert response.status_code == 200, response.content
    trace.refresh_from_db()
    assert trace.tags == ["vip"]
    assert _tag_trace(auth_client, trace.id, [{"color": "#7857FC"}]).status_code == 400
    assert _tag_trace(auth_client, trace.id, [{"name": 123}]).status_code == 400
    assert _tag_trace(auth_client, trace.id, [{"name": ""}]).status_code == 400
    assert _tag_trace(auth_client, trace.id, [""]).status_code == 400
    assert writes == []


@pytest.mark.django_db
def test_flag_off_collector_trace_updates_clickhouse_traces_and_scrubs_pii(
    flag_off, auth_client, project, writes, monkeypatch
):
    trace_id = str(uuid4())
    scoped_lookups: list[tuple[str, list[object]]] = []
    scrub_projects: list[object] = []
    collector_writes: list[dict] = []

    def fake_scope(lookup_trace_id, project_ids):
        scoped_project_ids = list(project_ids)
        scoped_lookups.append((lookup_trace_id, scoped_project_ids))
        return str(project.id) if project.id in scoped_project_ids else None

    def fake_scrub(rows):
        scrub_projects.append(rows[0]["project"].id)
        rows[0]["tags"] = [
            "[REDACTED_EMAIL_ADDRESS]" if tag == "alice@example.com" else tag
            for tag in rows[0]["tags"]
        ]

    def fake_update(*, trace_id, project_ids, tags):
        collector_writes.append(
            {"trace_id": trace_id, "project_ids": list(project_ids), "tags": list(tags)}
        )
        return {"id": trace_id, "tags": list(tags)}

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(trace_views, "trace_project_in_scope", fake_scope)
    monkeypatch.setattr(trace_views, "scrub_pii_in_trace_rows", fake_scrub)
    monkeypatch.setattr(trace_tags, "update_collector_trace_tags", fake_update)

    response = _tag_trace(
        auth_client,
        trace_id,
        [{"name": "qa-1229-bulk-tag", "color": "#7857FC"}, "alice@example.com"],
    )

    assert response.status_code == 200, response.content
    assert response.json()["result"] == {
        "id": trace_id,
        "tags": ["qa-1229-bulk-tag", "[REDACTED_EMAIL_ADDRESS]"],
    }
    assert scoped_lookups == [(trace_id, [project.id])]
    assert scrub_projects == [project.id]
    assert collector_writes == [
        {
            "trace_id": trace_id,
            "project_ids": [project.id],
            "tags": ["qa-1229-bulk-tag", "[REDACTED_EMAIL_ADDRESS]"],
        }
    ]
    assert writes == []


@pytest.mark.django_db
def test_flag_off_collector_trace_not_found_and_ch_disabled_refuse_with_400(
    flag_off, auth_client, project, writes, monkeypatch
):
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(trace_views, "trace_project_in_scope", lambda *_: None)
    monkeypatch.setattr(
        trace_tags,
        "update_collector_trace_tags",
        MagicMock(side_effect=AssertionError("must not write when not found")),
    )
    missing = _tag_trace(auth_client, uuid4(), ["tag-a"])
    assert missing.status_code == 400, missing.content
    assert b"Trace not found" in missing.content

    monkeypatch.setattr(
        trace_views, "trace_project_in_scope", lambda *_: str(project.id)
    )
    monkeypatch.setattr(
        trace_tags,
        "update_collector_trace_tags",
        MagicMock(side_effect=trace_tags.TraceTagsNotFound),
    )
    raced = _tag_trace(auth_client, uuid4(), ["tag-a"])
    assert raced.status_code == 400, raced.content
    assert b"Trace not found" in raced.content

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: False)
    monkeypatch.setattr(
        trace_views,
        "trace_project_in_scope",
        MagicMock(side_effect=AssertionError("must not query ClickHouse when off")),
    )
    disabled = _tag_trace(auth_client, uuid4(), ["tag-a"])
    assert disabled.status_code == 400, disabled.content
    assert b"Trace not found" in disabled.content
    assert writes == []


@pytest.mark.django_db
def test_flag_off_collector_trace_clickhouse_errors_return_500_without_leaking_text(
    flag_off, auth_client, project, writes, monkeypatch
):
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(
        trace_views,
        "trace_project_in_scope",
        MagicMock(side_effect=SavedTagsError("secret-lookup-detail")),
    )
    lookup_error = _tag_trace(auth_client, uuid4(), ["tag-a"])
    assert lookup_error.status_code == 500, lookup_error.content
    assert b"secret-lookup-detail" not in lookup_error.content

    monkeypatch.setattr(
        trace_views, "trace_project_in_scope", lambda *_: str(project.id)
    )
    monkeypatch.setattr(
        trace_tags,
        "update_collector_trace_tags",
        MagicMock(side_effect=RuntimeError("secret-prompt-content")),
    )
    write_error = _tag_trace(auth_client, uuid4(), ["tag-a"])
    assert write_error.status_code == 500, write_error.content
    assert b"secret-prompt-content" not in write_error.content
    assert writes == []


@pytest.mark.django_db
def test_flag_off_collector_trace_pii_scrub_failure_writes_nothing(
    flag_off, auth_client, project, writes, monkeypatch
):
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(
        trace_views, "trace_project_in_scope", lambda *_: str(project.id)
    )
    monkeypatch.setattr(
        trace_views,
        "scrub_pii_in_trace_rows",
        MagicMock(side_effect=RuntimeError("pii-scrub-failed")),
    )
    monkeypatch.setattr(
        trace_tags,
        "update_collector_trace_tags",
        MagicMock(side_effect=AssertionError("must not write on scrub failure")),
    )

    response = _tag_trace(auth_client, uuid4(), ["sensitive"])
    assert response.status_code == 400, response.content
    assert b"pii-scrub-failed" not in response.content
    assert writes == []


class _LookupClient:
    """The tenancy lookup's client: ``holders`` are the projects with a live
    copy, and only those the lookup is scoped to come back."""

    def __init__(self, *holders):
        self.holders = [str(project.id) for project in holders]
        self.scopes: list[set[str]] = []

    def query(self, sql, parameters=None, settings=None):
        assert "SELECT DISTINCT toString(project_id)" in sql
        self.scopes.append(set(parameters["pids"]))
        held = [pid for pid in self.holders if pid in parameters["pids"]]
        return SimpleNamespace(result_rows=[(pid,) for pid in held[:2]])


@pytest.fixture
def collector_edits(monkeypatch):
    """Record each edit of a ClickHouse ``traces`` row."""
    edits: list[dict] = []

    def record(*, trace_id, project_ids, tags):
        edits.append({"project_ids": list(project_ids), "tags": list(tags)})
        return {"id": trace_id, "tags": list(tags)}

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(trace_tags, "update_collector_trace_tags", record)
    return edits


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("kind", "saved_tags_on"),
    [("trace", False), ("trace", True), ("span", True)],
)
def test_a_collector_id_in_two_projects_is_edited_only_in_the_named_one(
    settings,
    auth_client,
    project,
    observe_project,
    writes,
    collector_edits,
    monkeypatch,
    kind,
    saved_tags_on,
):
    settings.FI_SAVED_TAGS_ENABLED = saved_tags_on
    client = _LookupClient(observe_project, project)
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: client)
    send = _tag_span if kind == "span" else _tag_trace
    entity_id = "span_two_projects" if kind == "span" else str(uuid4())

    refused = send(auth_client, entity_id, ["a"])

    assert refused.status_code == 400, refused.content
    assert b"more than one project" in refused.content
    assert client.scopes == [{str(project.id), str(observe_project.id)}]
    assert writes == collector_edits == []

    saved = send(auth_client, entity_id, ["a"], project_id=str(project.id))

    assert saved.status_code == 200, saved.content
    assert client.scopes[1:] == [{str(project.id)}]
    if saved_tags_on:
        assert [write["project_id"] for write in writes] == [project.id]
        assert collector_edits == []
    else:
        assert collector_edits == [{"project_ids": [project.id], "tags": ["a"]}]
        assert writes == []


@pytest.mark.django_db
@pytest.mark.parametrize("saved_tags_on", [False, True])
def test_a_project_id_that_is_not_a_uuid_is_refused(
    settings, auth_client, trace, pg_span, writes, no_clickhouse_lookup, saved_tags_on
):
    settings.FI_SAVED_TAGS_ENABLED = saved_tags_on
    for response in (
        _tag_span(auth_client, pg_span.id, ["a"], project_id="nope"),
        _tag_trace(auth_client, trace.id, ["a"], project_id="nope"),
    ):
        assert response.status_code == 400, response.content
        assert b"valid UUID" in response.content
    assert writes == []


@pytest.mark.django_db
@pytest.mark.parametrize("named", ["unknown", "other_organization"])
@pytest.mark.parametrize("saved_tags_on", [False, True])
def test_a_project_id_outside_the_callers_scope_is_not_found(
    settings,
    auth_client,
    trace,
    pg_span,
    writes,
    no_clickhouse_lookup,
    saved_tags_on,
    named,
):
    settings.FI_SAVED_TAGS_ENABLED = saved_tags_on
    project_id = uuid4()
    if named == "other_organization":
        project_id = Project.objects.create(
            name="Other Org Project",
            organization=Organization.objects.create(name="Other Organization"),
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        ).id
    for response in (
        _tag_span(auth_client, pg_span.id, ["a"], project_id=str(project_id)),
        _tag_trace(auth_client, trace.id, ["a"], project_id=str(project_id)),
    ):
        assert response.status_code == 404, response.content
        assert response.json()["message"] == "Project not found"
    pg_span.refresh_from_db()
    trace.refresh_from_db()
    assert pg_span.tags == trace.tags == []
    assert writes == []


@pytest.mark.django_db
@pytest.mark.parametrize("saved_tags_on", [False, True])
def test_project_id_of_a_simulation_project_edits_its_postgres_rows(
    settings,
    auth_client,
    organization,
    workspace,
    project,
    trace,
    pg_span,
    writes,
    saved_tags_on,
):
    # The project managers hide a simulation project; its rows stay editable.
    settings.FI_SAVED_TAGS_ENABLED = saved_tags_on
    agent = _agent(organization, workspace, "tag agent")
    Project.with_simulation.filter(pk=project.pk).update(simulation_agent=agent)
    for response in (
        _tag_span(auth_client, pg_span.id, ["a"], project_id=str(project.id)),
        _tag_trace(auth_client, trace.id, ["a"], project_id=str(project.id)),
    ):
        assert response.status_code == 200, response.content
    pg_span.refresh_from_db()
    trace.refresh_from_db()
    assert pg_span.tags == trace.tags == ["a"]


@pytest.mark.django_db
def test_flag_off_project_id_must_be_the_postgres_rows_project(
    flag_off, auth_client, project, observe_project, trace, pg_span, monkeypatch
):
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: False)
    for named, status_code, stored in (
        (observe_project, 400, []),
        (project, 200, ["a"]),
    ):
        body = {"project_id": str(named.id)}
        for response in (
            _tag_span(auth_client, pg_span.id, ["a"], **body),
            _tag_trace(auth_client, trace.id, ["a"], **body),
        ):
            assert response.status_code == status_code, response.content
        pg_span.refresh_from_db()
        trace.refresh_from_db()
        assert pg_span.tags == trace.tags == stored


@pytest.mark.django_db
def test_flag_on_edits_save_postgres_first_then_the_saved_tags(
    flag_on, auth_client, trace, pg_span, writes
):
    tags = ["a", {"name": "b", "color": "#abc"}]
    assert _tag_span(auth_client, pg_span.id, tags).status_code == 200
    trace_response = _tag_trace(auth_client, trace.id, tags)
    assert trace_response.status_code == 200
    trace.refresh_from_db()
    assert trace.tags == tags

    span_write, trace_write = writes
    assert span_write["entity_type"] == "span"
    assert span_write["entity_id"] == pg_span.id
    assert span_write["tags"] == span_write["postgres_tags"] == tags
    assert trace_write["entity_type"] == "trace"
    assert trace_write["entity_id"] == str(trace.id)
    assert trace_write["tags"] == trace_write["postgres_tags"] == tags


@pytest.mark.django_db
def test_flag_on_failed_saved_tags_write_is_500_and_keeps_postgres(
    flag_on, auth_client, trace, pg_span, failing_writes
):
    assert _tag_span(auth_client, pg_span.id, ["kept"]).status_code == 500
    pg_span.refresh_from_db()
    assert pg_span.tags == ["kept"]

    assert _tag_trace(auth_client, trace.id, ["kept"]).status_code == 500
    trace.refresh_from_db()
    assert trace.tags == ["kept"]


@pytest.mark.django_db
def test_flag_on_refused_tags_are_400_and_write_nothing(
    flag_on, auth_client, trace, pg_span, writes
):
    assert _tag_span(auth_client, pg_span.id, [1]).status_code == 400
    assert (
        _tag_trace(auth_client, trace.id, [{"name": "a", "size": "s"}]).status_code
        == 400
    )
    pg_span.refresh_from_db()
    trace.refresh_from_db()
    assert pg_span.tags == [] and trace.tags == []
    assert writes == []


# ── the public API ────────────────────────────────────────────────────────────


@pytest.fixture
def public_reads(monkeypatch):
    """The public reads' statements: ``traces`` rows and, apart, saved rows."""
    statements: list[str] = []

    def execute(query, params, deadline=None):
        statements.append(query)
        if "saved_tags" in query:
            return [
                {
                    "entity_id": "edited",
                    "latest_tags": '[{"name": "vip", "color": "#abc"}, "x"]',
                },
                {"entity_id": "cleared", "latest_tags": "[]"},
            ]
        return [
            {"trace_id": trace_id, "tags": '["ingested"]'}
            for trace_id in ("edited", "cleared", "untouched")
        ]

    monkeypatch.setattr(public_service, "_execute", execute)
    return statements


def _public_tags(entity):
    builder = PublicObserveQueryBuilder(project_id=PROJECT)
    ids = ("edited", "cleared", "untouched")
    if entity == "trace":
        rows = [{"trace_id": trace_id} for trace_id in ids]
        tags = public_service._trace_tags(builder, rows, ("tags",))
        return {trace_id: public_service._tags(tags[trace_id]) for trace_id in ids}
    rows = [{"id": span_id, "tags": '["ingested"]'} for span_id in ids]
    rows = public_service._with_saved_run_tags(builder, rows, ("tags",))
    return {row["id"]: public_service._tags(row["tags"]) for row in rows}


@pytest.mark.parametrize("entity", ["trace", "span"])
def test_public_reads_show_the_names_of_the_saved_tags(flag_on, public_reads, entity):
    assert _public_tags(entity) == {
        "edited": ["vip", "x"],
        "cleared": [],
        "untouched": ["ingested"],
    }


@pytest.mark.parametrize("entity", ["trace", "span"])
def test_public_reads_send_no_saved_tags_sql_with_the_flag_off(
    flag_off, public_reads, entity
):
    assert set(map(tuple, _public_tags(entity).values())) == {("ingested",)}
    assert not any("saved_tags" in statement for statement in public_reads)


@pytest.fixture
def saved_store(monkeypatch):
    """The saved rows ``tag_traces`` starts from, and the batches it writes."""
    store = SimpleNamespace(saved={}, batches=[], write_error=None)

    def write(**kwargs):
        if store.write_error is not None:
            raise store.write_error
        store.batches.append(kwargs)

    monkeypatch.setattr(
        trace_tags,
        "_saved_trace_tags",
        lambda project_id, ids: {i: store.saved[i] for i in ids if i in store.saved},
    )
    monkeypatch.setattr(trace_tags, "write_saved_tags_batch", write)
    return store


@pytest.mark.django_db
def test_public_tag_edit_starts_from_the_saved_tags_and_is_saved(
    flag_on, project, trace, saved_store
):
    trace_id = str(trace.id)
    vip = {"name": "vip", "color": "#abc"}
    saved_store.saved[trace_id] = [vip]

    result = trace_tags.tag_traces(
        project, [trace_id], add=["billing"], remove=[], updated_by="user-1"
    )

    assert result.updated == [trace_id]
    trace.refresh_from_db()
    assert trace.tags == [vip, "billing"]
    [batch] = saved_store.batches
    assert batch["entity_type"] == "trace"
    assert batch["tags_by_entity"] == {trace_id: [vip, "billing"]}
    assert batch["updated_by"] == "user-1"


@pytest.mark.django_db
def test_public_tag_edit_that_cannot_be_saved_fails_and_changes_nothing(
    flag_on, project, trace, saved_store
):
    saved_store.write_error = SavedTagsError("saved tags could not be written")

    result = trace_tags.tag_traces(project, [str(trace.id)], add=["lost"], remove=[])

    assert result.failed == [str(trace.id)] and result.updated == []
    trace.refresh_from_db()
    assert trace.tags == []


@pytest.mark.django_db
def test_public_tag_edit_does_not_start_from_an_unread_saved_row(
    flag_on, project, trace, monkeypatch
):
    analytics = MagicMock()
    analytics.execute_ch_query.side_effect = ServerException("memory", code=241)
    monkeypatch.setattr(trace_tags, "V2AnalyticsQueryService", lambda: analytics)

    result = trace_tags.tag_traces(project, [str(trace.id)], add=["x"], remove=[])

    assert result.failed == [str(trace.id)]
    trace.refresh_from_db()
    assert trace.tags == []


def test_public_tag_edit_refuses_a_name_the_saved_tags_refuse(flag_on, saved_store):
    with pytest.raises(InvalidTagsError):
        trace_tags.tag_traces(MagicMock(), [TRACE], add=["x" * 101], remove=[])
    assert saved_store.batches == []


@pytest.mark.django_db
def test_public_tag_edit_is_postgres_only_with_the_flag_off(
    flag_off, project, trace, monkeypatch
):
    for name in ("V2AnalyticsQueryService", "write_saved_tags_batch"):
        monkeypatch.setattr(trace_tags, name, MagicMock(side_effect=AssertionError))

    long_name = "x" * 101
    result = trace_tags.tag_traces(project, [str(trace.id)], add=[long_name], remove=[])

    assert result.updated == [str(trace.id)]
    trace.refresh_from_db()
    assert trace.tags == [long_name]
