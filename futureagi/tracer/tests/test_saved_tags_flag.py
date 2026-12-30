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

import pytest

from tracer.models.observation_span import ObservationSpan
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.serializers.trace import TraceSerializer
from tracer.services import trace_tags
from tracer.services.trajectdb.writers import (
    tags as saved_tags_writer,
)
from tracer.services.trajectdb.query_builders.filters import ClickHouseFilterBuilderV2
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilderV2
from tracer.services.trajectdb.writers.tags import (
    InvalidTagsError,
    SavedTagsError,
    parse_ingested_tags,
)
from tracer.services.trajectdb.span_reader import (
    TrajectDbSpan as CHSpan,
    TrajectDbSpanReader as CHSpanReader,
)
from tracer.services.public_query import service as public_service
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.views import observation_span as span_views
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


# ── span detail, trace detail and shared links ───────────────────────────────


def _analytics(error=None, rows=()):
    analytics = MagicMock()
    if error is not None:
        analytics.execute_ch_query.side_effect = error
    else:
        analytics.execute_ch_query.return_value = SimpleNamespace(data=list(rows))
    return analytics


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


# ── trace list row tags ───────────────────────────────────────────────────────


def test_trace_list_row_tags_are_unchanged_with_the_flag_off(flag_off):
    assert trace_views._trace_list_row_tags({"trace_tags": '["a"]'}) == '["a"]'
    assert trace_views._trace_list_row_tags({"trace_tags": None}) == []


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


def _tag_span(client, span_id, tags):
    return client.post(SPAN_TAGS_URL, {"span_id": span_id, "tags": tags}, format="json")


def _tag_trace(client, trace_id, tags):
    return client.patch(
        f"/tracer/trace/{trace_id}/tags/", {"tags": tags}, format="json"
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


def test_public_tag_edit_refuses_a_name_the_saved_tags_refuse(flag_on, saved_store):
    with pytest.raises(InvalidTagsError):
        trace_tags.tag_traces(MagicMock(), [TRACE], add=["x" * 101], remove=[])
    assert saved_store.batches == []


