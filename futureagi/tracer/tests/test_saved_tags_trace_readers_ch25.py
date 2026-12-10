"""Trace readers on saved tags: list column, tag filter and trace detail.

Each reader shows (and matches on) the tags saved through Observe when a saved
row exists for the project's trace, and the ingested tags otherwise. A cleared
list is a saved value and shows no tags. A private ClickHouse database gets the
complete v2 schema, so the list and filter SQL and the saved-tags lookups run
against real tables.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from tracer.models.project import Project
from tracer.services.clickhouse.v2 import saved_tags_writer
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    retrieve_trace_detail_ch,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_SPAN,
    ENTITY_TRACE,
    write_saved_tags,
)
from tracer.tests._ch_seed import _TRACES_COLUMNS, seed_ch_spans
from tracer.tests.test_ch25_trace_detail_v2 import (
    _FakeAnalytics,
    _FakeResult,
    _patch_v2_pg,
    _root_span_row,
)

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
ORGANIZATION_ID = str(uuid4())


@pytest.fixture(scope="module")
def ch():
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
        _open_ch_test_native_client,
    )

    with _ch_test_owned_database("test_saved_tags_readers_") as database:
        _ch_test_apply_v2_schema(database)
        http = _open_ch_test_http_client(database=database)
        native = _open_ch_test_native_client(database=database, owned_database=database)
        try:
            yield SimpleNamespace(http=http, native=native)
        finally:
            http.close()
            native.disconnect()


@pytest.fixture
def saved_ch(ch, monkeypatch):
    """Point the saved-tags writer at the private database."""
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: ch.http)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    return ch


def _seed_trace(ch, project_id, *, ingested=None):
    """A collector trace: one root span and a ``traces`` row with ``ingested``
    tags. Returns the trace id."""
    trace_id = str(uuid4())
    seed_ch_spans(
        [
            {
                "project_id": project_id,
                "trace_id": trace_id,
                "id": uuid4().hex[:16],
                "parent_span_id": "",
                "name": "collector span",
                "status": "OK",
                "observation_type": "unknown",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": [],
            }
        ],
        client=ch.http,
        version_from_created_at=True,
    )
    ch.http.insert(
        "traces",
        [
            (
                trace_id,
                project_id,
                None,
                "collector trace",
                None,
                None,
                json.dumps(ingested or []),
                "{}",
                "",
                "",
                "",
                "PENDING",
                START,
                START,
                0,
                10,
            )
        ],
        column_names=[*_TRACES_COLUMNS, "_version"],
    )
    return trace_id


def _save(project_id, trace_id, tags, entity_type=ENTITY_TRACE):
    write_saved_tags(
        project_id=project_id,
        entity_type=entity_type,
        entity_id=trace_id,
        tags=tags,
        organization_id=ORGANIZATION_ID,
    )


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


def _root_identity(ch, project_id, trace_id):
    rows = ch.native.execute(
        "SELECT id, toUnixTimestamp64Micro(start_time), observation_type,"
        " service_name, max(_version) FROM spans"
        " WHERE project_id = %(project_id)s AND trace_id = %(trace_id)s"
        " GROUP BY id, start_time, observation_type, service_name",
        {"project_id": project_id, "trace_id": trace_id},
    )
    span_id, start_us, observation_type, service_name, version = rows[0]
    return (
        project_id,
        trace_id,
        span_id,
        start_us,
        observation_type,
        service_name,
        start_us // 3_600_000_000 * 3_600_000_000,
        version,
    )


def _list_tags(ch, project_id, trace_ids):
    """The tags column the v2 trace list returns for each of ``trace_ids``."""
    builder = TraceListQueryBuilderV2(project_id=project_id, filters=[_time_filter()])
    sql, params = builder.build_content_query(
        list(trace_ids),
        root_identities=[_root_identity(ch, project_id, t) for t in trace_ids],
        include_trace_rollup=False,
    )
    rows, columns = ch.native.execute(sql, params, with_column_types=True)
    names = [name for name, _type in columns]
    by_trace = {
        row[names.index("trace_id")]: json.loads(row[names.index("trace_tags")])
        for row in rows
    }
    assert set(by_trace) == set(trace_ids)
    return by_trace


def _filter_matches(ch, project_id, op, values):
    """Ids of the project's traces the native trace tag filter keeps."""
    builder = ClickHouseFilterBuilderV2(project_id=project_id)
    condition = builder._build_native_trace_tags_condition("array", op, values)
    rows = ch.native.execute(
        "SELECT DISTINCT trace_id FROM spans"
        f" WHERE project_id = %(project_id)s AND {condition}",
        {**builder._params, "project_id": project_id},
    )
    return {row[0] for row in rows}


# --------------------------------------------------------------------------- #
# Trace list column
# --------------------------------------------------------------------------- #
def test_list_shows_saved_tags_over_ingested(saved_ch):
    project_id = str(uuid4())
    saved = _seed_trace(saved_ch, project_id, ingested=["ingested"])
    unsaved = _seed_trace(saved_ch, project_id, ingested=["ingested"])
    _save(project_id, saved, ["first"])
    _save(project_id, saved, ["second", "third"])

    tags = _list_tags(saved_ch, project_id, [saved, unsaved])

    assert tags[saved] == ["second", "third"]
    assert tags[unsaved] == ["ingested"]


def test_list_cleared_tags_show_nothing(saved_ch):
    project_id = str(uuid4())
    trace_id = _seed_trace(saved_ch, project_id, ingested=["ingested"])
    _save(project_id, trace_id, [])

    assert _list_tags(saved_ch, project_id, [trace_id])[trace_id] == []


def test_list_ignores_saved_tags_of_another_project_and_of_spans(saved_ch):
    project_id = str(uuid4())
    trace_id = _seed_trace(saved_ch, project_id, ingested=["ingested"])
    _save(str(uuid4()), trace_id, ["foreign"])
    _save(project_id, trace_id, ["span-only"], entity_type=ENTITY_SPAN)

    assert _list_tags(saved_ch, project_id, [trace_id])[trace_id] == ["ingested"]


# --------------------------------------------------------------------------- #
# Native trace tag filter
# --------------------------------------------------------------------------- #
def test_filter_matches_saved_tags_and_a_removed_tag_stops_matching(saved_ch):
    project_id = str(uuid4())
    edited = _seed_trace(saved_ch, project_id, ingested=["old"])
    untouched = _seed_trace(saved_ch, project_id, ingested=["old"])
    _save(project_id, edited, ["new"])

    assert _filter_matches(saved_ch, project_id, "contains", ["new"]) == {edited}
    assert _filter_matches(saved_ch, project_id, "contains", ["old"]) == {untouched}

    _save(project_id, edited, ["other"])

    assert _filter_matches(saved_ch, project_id, "contains", ["new"]) == set()


def test_filter_cleared_tags_match_nothing(saved_ch):
    project_id = str(uuid4())
    cleared = _seed_trace(saved_ch, project_id, ingested=["old"])
    _save(project_id, cleared, [])

    assert _filter_matches(saved_ch, project_id, "contains", ["old"]) == set()
    assert _filter_matches(saved_ch, project_id, "not_contains", ["old"]) == {cleared}


def test_filter_ignores_saved_tags_of_another_project(saved_ch):
    project_id = str(uuid4())
    trace_id = _seed_trace(saved_ch, project_id, ingested=["old"])
    _save(str(uuid4()), trace_id, ["foreign"])

    assert _filter_matches(saved_ch, project_id, "contains", ["foreign"]) == set()
    assert _filter_matches(saved_ch, project_id, "contains", ["old"]) == {trace_id}


# --------------------------------------------------------------------------- #
# Trace detail
# --------------------------------------------------------------------------- #
class _DetailAnalytics(_FakeAnalytics):
    """Serves the span reads from the fake and the saved-tags reads from the
    private database."""

    def __init__(self, client, **kwargs):
        super().__init__(**kwargs)
        self.client = client

    def execute_ch_query(self, query, params=None, timeout_ms=None, **kwargs):
        if "saved_entity_type" in (params or {}):
            result = self.client.query(query, parameters=params)
            return _FakeResult(list(result.named_results()))
        return super().execute_ch_query(query, params, timeout_ms, **kwargs)


def _detail(ch, project_id, trace_id, *, pg_tags=None):
    """The v2 trace detail of a trace whose one span carries ingested tags."""
    analytics = _DetailAnalytics(
        ch.http,
        project_rows=[{"project_id": project_id}],
        span_rows=[
            _root_span_row(id="S1", trace_id=trace_id, tags='["ingested"]'),
        ],
    )
    view = MagicMock()
    if pg_tags is not None:
        view.get_serializer.return_value.data = {"id": trace_id, "tags": pg_tags}
    with ExitStack() as stack:
        _patch_v2_pg(
            stack,
            project_accessible=True,
            pg_trace=SimpleNamespace() if pg_tags is not None else None,
        )
        projects = MagicMock()
        scoped = projects.filter.return_value.values_list.return_value
        scoped.__getitem__.return_value = [project_id]
        stack.enter_context(patch.object(Project, "no_workspace_objects", projects))
        return retrieve_trace_detail_ch(view, MagicMock(), trace_id, analytics)


@pytest.mark.parametrize(
    ("saved", "expected"),
    [(None, ["ingested"]), (["saved"], ["saved"]), ([], [])],
)
def test_detail_collector_only_trace(saved_ch, saved, expected):
    project_id, trace_id = str(uuid4()), str(uuid4())
    if saved is not None:
        _save(project_id, trace_id, saved)

    detail = _detail(saved_ch, project_id, trace_id)

    assert detail["trace"]["tags"] == expected
    span = detail["observation_spans"][0]["observation_span"]
    assert span["tags"] == ["ingested"]


@pytest.mark.parametrize(
    ("saved", "expected"),
    [(None, ["pg"]), (["saved"], ["saved"]), ([], [])],
)
def test_detail_postgres_backed_trace(saved_ch, saved, expected):
    project_id, trace_id = str(uuid4()), str(uuid4())
    if saved is not None:
        _save(project_id, trace_id, saved)

    detail = _detail(saved_ch, project_id, trace_id, pg_tags=["pg"])

    assert detail["trace"]["tags"] == expected


def test_detail_span_tags_and_project_scope(saved_ch):
    project_id, trace_id = str(uuid4()), str(uuid4())
    _save(project_id, "S1", ["span-saved"], entity_type=ENTITY_SPAN)
    _save(str(uuid4()), trace_id, ["foreign"])

    detail = _detail(saved_ch, project_id, trace_id)

    span = detail["observation_spans"][0]["observation_span"]
    assert span["tags"] == ["span-saved"]
    assert detail["trace"]["tags"] == ["ingested"]
