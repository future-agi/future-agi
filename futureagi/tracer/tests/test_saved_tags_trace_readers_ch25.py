"""Trace readers on saved tags: list column, tag filter and trace detail.

Each reader shows (and matches on) the tags saved through Observe when a saved
row exists for the project's trace, and the ingested tags otherwise. A cleared
list is a saved value and shows no tags. A private ClickHouse database gets the
complete v2 schema, so the list and filter SQL and the saved-tags lookups run
against real tables.
"""

from __future__ import annotations

import json
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services import current_tags, trace_tags
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    saved_tags_writer,
    trace_writer,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    retrieve_trace_detail_ch,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.saved_tags_guard import clear_saved_tags_table_cache
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_SPAN,
    ENTITY_TRACE,
    write_saved_tags,
)
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.services.public_query import service as public_service
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.tests._ch_seed import _TRACES_COLUMNS, seed_ch_spans
from tracer.tests.test_ch25_trace_detail_v2 import (
    _FakeAnalytics,
    _FakeResult,
    _patch_v2_pg,
    _root_span_row,
)

# The saved-tags writer reads its version from the Postgres clock.
pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
ORGANIZATION_ID = str(uuid4())


@pytest.fixture(autouse=True)
def _saved_tags_on(settings):
    """These tests read and write the saved tags: FI_SAVED_TAGS_ENABLED on,
    with a fresh saved_tags existence cache."""
    settings.FI_SAVED_TAGS_ENABLED = True
    clear_saved_tags_table_cache()
    yield
    clear_saved_tags_table_cache()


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


def _seed_trace(ch, project_id, *, ingested=None, root_tags=None, trace_id=None):
    """A collector trace: one root span with ``root_tags`` and a ``traces`` row
    with ``ingested`` tags. Returns the trace id."""
    trace_id = trace_id or str(uuid4())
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
                "tags": root_tags or [],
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


def test_filter_matches_the_name_of_either_shape(saved_ch):
    project_id = str(uuid4())
    string_saved = _seed_trace(saved_ch, project_id, ingested=["x"])
    object_saved = _seed_trace(saved_ch, project_id, ingested=["x"])
    mixed_saved = _seed_trace(saved_ch, project_id, ingested=["x"])
    object_ingested = _seed_trace(
        saved_ch, project_id, ingested=[{"name": "ing", "color": "#0000ff"}]
    )
    _save(project_id, string_saved, ["alpha"])
    _save(project_id, object_saved, [{"name": "alpha", "color": "#ff0000"}])
    _save(project_id, mixed_saved, ["beta", {"name": "alpha", "color": "#00ff00"}])

    assert _filter_matches(saved_ch, project_id, "contains", ["alpha"]) == {
        string_saved,
        object_saved,
        mixed_saved,
    }
    assert _filter_matches(saved_ch, project_id, "contains", ["beta"]) == {mixed_saved}
    assert _filter_matches(saved_ch, project_id, "contains", ["ing"]) == {
        object_ingested
    }
    assert _filter_matches(saved_ch, project_id, "not_contains", ["alpha"]) == {
        object_ingested
    }


def test_filter_value_equal_to_a_colour_does_not_match(saved_ch):
    project_id = str(uuid4())
    trace_id = _seed_trace(saved_ch, project_id)
    _save(project_id, trace_id, [{"name": "alpha", "color": "#ff0000"}])

    assert _filter_matches(saved_ch, project_id, "contains", ["#ff0000"]) == set()
    assert _filter_matches(saved_ch, project_id, "contains", ["alpha"]) == {trace_id}


def test_filter_empty_project_scope_reads_no_saved_tags(saved_ch):
    project_id = str(uuid4())
    trace_id = _seed_trace(saved_ch, project_id, ingested=["old"])
    _save(project_id, trace_id, ["new"])
    builder = ClickHouseFilterBuilderV2(project_ids=[])

    sql = builder._native_trace_tags_latest_sql()
    condition = builder._build_native_trace_tags_condition("array", "contains", ["new"])
    rows = saved_ch.native.execute(
        "SELECT DISTINCT trace_id FROM spans"
        f" WHERE project_id = %(project_id)s AND {condition}",
        {**builder._params, "project_id": project_id},
    )

    assert "0 = 1" in sql
    assert rows == []


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
class _NativeAnalytics:
    """Runs the public API's statements on the private database."""

    def __init__(self, client):
        self.client = client

    def execute_ch_query(self, query, params=None, timeout_ms=None, **_):
        rows, columns = self.client.execute(query, params or {}, with_column_types=True)
        names = [name for name, _type in columns]
        return _FakeResult([dict(zip(names, row, strict=True)) for row in rows])


@pytest.fixture
def public_ch(saved_ch, monkeypatch):
    analytics = _NativeAnalytics(saved_ch.native)

    def execute(query, params, deadline=None):
        return analytics.execute_ch_query(query, params).data

    for module in (trace_tags, collector_tombstones):
        monkeypatch.setattr(module, "V2AnalyticsQueryService", lambda: analytics)
    monkeypatch.setattr(public_service, "_execute", execute)
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(trace_writer, "_get_client", lambda: saved_ch.http)
    return saved_ch


def test_public_api_edits_and_shows_the_saved_tags(public_ch, observe_project):
    project_id = str(observe_project.id)
    edited = _seed_trace(public_ch, project_id, ingested=["old"])
    fresh = _seed_trace(public_ch, project_id, ingested=["old"])
    vip = {"name": "vip", "color": "#abc"}
    _save(project_id, edited, [vip])

    result = trace_tags.tag_traces(
        observe_project, [edited, fresh], add=["billing"], remove=["old"]
    )

    assert result.updated == [edited, fresh]
    # The app's trace list and the public filter show the edit.
    assert _list_tags(public_ch, project_id, [edited, fresh]) == {
        edited: [vip, "billing"],
        fresh: ["billing"],
    }
    assert _filter_matches(public_ch, project_id, "contains", ["billing"]) == {
        edited,
        fresh,
    }
    # The public trace read shows the same tags, by name.
    builder = PublicObserveQueryBuilder(project_id=project_id)
    rows = [{"trace_id": edited}, {"trace_id": fresh}]
    assert public_service._trace_tags(builder, rows, ("tags",)) == {
        edited: ["vip", "billing"],
        fresh: ["billing"],
    }


def test_flag_off_patch_tags_updates_collector_only_trace_and_filters_match(
    auth_client, observe_project, organization, user, public_ch, settings, monkeypatch
):
    settings.FI_SAVED_TAGS_ENABLED = False
    clear_saved_tags_table_cache()
    monkeypatch.setattr(trace_writer, "_reset_client", lambda: None)

    project_id = str(observe_project.id)
    trace_id = _seed_trace(public_ch, project_id, ingested=["initial"])

    foreign_workspace = Workspace.objects.create(
        name="Other Workspace Flag Off Trace Tags",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    foreign_project = Project.objects.create(
        name="Foreign Collector Project",
        organization=organization,
        workspace=foreign_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    foreign_trace_id = _seed_trace(
        public_ch, str(foreign_project.id), ingested=["secret"]
    )

    response = auth_client.patch(
        f"/tracer/trace/{trace_id}/tags/",
        {
            "tags": [
                {"name": "initial", "color": "#7857FC"},
                {"name": "qa-1229-bulk-tag", "color": "#3B82F6"},
            ]
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert response.json()["result"] == {
        "id": trace_id,
        "tags": ["initial", "qa-1229-bulk-tag"],
    }
    assert _list_tags(public_ch, project_id, [trace_id]) == {
        trace_id: ["initial", "qa-1229-bulk-tag"]
    }
    assert _filter_matches(public_ch, project_id, "contains", ["qa-1229-bulk-tag"]) == {
        trace_id
    }
    assert public_ch.http.query(
        "SELECT count() FROM saved_tags WHERE entity_id = %(id)s",
        parameters={"id": trace_id},
    ).result_rows == [(0,)]

    cleared = auth_client.patch(
        f"/tracer/trace/{trace_id}/tags/", {"tags": []}, format="json"
    )
    assert cleared.status_code == 200, cleared.content
    assert cleared.json()["result"] == {"id": trace_id, "tags": []}
    assert _list_tags(public_ch, project_id, [trace_id]) == {trace_id: []}
    assert (
        _filter_matches(public_ch, project_id, "contains", ["qa-1229-bulk-tag"])
        == set()
    )

    foreign_response = auth_client.patch(
        f"/tracer/trace/{foreign_trace_id}/tags/", {"tags": ["leaked"]}, format="json"
    )
    assert foreign_response.status_code == 400, foreign_response.content
    assert _list_tags(public_ch, str(foreign_project.id), [foreign_trace_id]) == {
        foreign_trace_id: ["secret"]
    }


def test_flag_off_patch_tags_edits_only_the_named_projects_copy(
    auth_client, project, observe_project, public_ch, settings, monkeypatch
):
    settings.FI_SAVED_TAGS_ENABLED = False
    clear_saved_tags_table_cache()
    monkeypatch.setattr(trace_writer, "_reset_client", lambda: None)
    first, second = str(project.id), str(observe_project.id)
    trace_id = _seed_trace(public_ch, first, ingested=["first"])
    _seed_trace(public_ch, second, ingested=["second"], trace_id=trace_id)
    url = f"/tracer/trace/{trace_id}/tags/"

    refused = auth_client.patch(url, {"tags": ["edited"]}, format="json")

    assert refused.status_code == 400, refused.content
    assert b"more than one project" in refused.content
    assert _list_tags(public_ch, first, [trace_id]) == {trace_id: ["first"]}
    assert _list_tags(public_ch, second, [trace_id]) == {trace_id: ["second"]}

    saved = auth_client.patch(
        url, {"tags": ["edited"], "project_id": first}, format="json"
    )

    assert saved.status_code == 200, saved.content
    assert _list_tags(public_ch, first, [trace_id]) == {trace_id: ["edited"]}
    assert _list_tags(public_ch, second, [trace_id]) == {trace_id: ["second"]}


# --------------------------------------------------------------------------- #
# Trace detail
# --------------------------------------------------------------------------- #
def _patch_withheld_run(stack):
    """Make the recording gate withhold the trace, as a run that keeps no
    recordings does, with no database."""
    gate = SimpleNamespace(withholds_any=True, call_urls=frozenset)
    for target, replacement in (
        ("simulate.utils.recording_visibility.execution_recordings_kept", False),
        ("tracer.services.simulation_recordings.request_organization", None),
    ):
        stack.enter_context(
            patch(target, lambda *args, _value=replacement, **kwargs: _value)
        )
    stack.enter_context(
        patch(
            "tracer.services.simulation_recordings.PageRecordingGate",
            lambda *args, **kwargs: gate,
        )
    )
    stack.enter_context(
        patch(
            "tracer.services.simulation_recordings.recording_lookups",
            lambda: nullcontext(),
        )
    )


class _DetailAnalytics(_FakeAnalytics):
    """Serves the span reads from the fake and the tag reads (saved tags, and
    the tags of a ``traces`` row) from the private database."""

    def __init__(self, client, **kwargs):
        super().__init__(**kwargs)
        self.client = client

    def execute_ch_query(self, query, params=None, timeout_ms=None, **kwargs):
        if {"saved_entity_type", "tag_trace_id"} & set(params or {}):
            result = self.client.query(query, parameters=params)
            return _FakeResult(list(result.named_results()))
        return super().execute_ch_query(query, params, timeout_ms, **kwargs)


def _detail(
    ch,
    project_id,
    trace_id,
    *,
    pg_tags=None,
    ingested='["ingested"]',
    withheld=False,
    span_id="S1",
):
    """The v2 trace detail of a trace whose one span, ``span_id``, carries
    ``ingested`` tags (JSON text). ``withheld`` serves it as a trace of a run
    that keeps no recordings."""
    analytics = _DetailAnalytics(
        ch.http,
        project_rows=[{"project_id": project_id}],
        span_rows=[
            _root_span_row(id=span_id, trace_id=trace_id, tags=ingested),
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
        if withheld:
            _patch_withheld_run(stack)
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


# --------------------------------------------------------------------------- #
# The Observe tag edit of a collector trace while saved tags are off, as on a
# ClickHouse without the ``saved_tags`` table
# --------------------------------------------------------------------------- #
def _tag(client, trace_id, tags):
    return client.patch(
        f"/tracer/trace/{trace_id}/tags/", {"tags": tags}, format="json"
    )


@pytest.fixture
def no_saved_tags(settings):
    settings.FI_SAVED_TAGS_ENABLED = False


def test_a_collector_trace_can_be_tagged_while_saved_tags_are_off(
    public_ch, no_saved_tags, auth_client, observe_project
):
    project_id = str(observe_project.id)
    trace_id = _seed_trace(public_ch, project_id)
    other = _seed_trace(public_ch, project_id, ingested=["old"])

    # What the tag dialog sends: names with a colour.
    response = _tag(
        auth_client, trace_id, [{"name": "vip", "color": "#7857FC"}, "beta"]
    )

    assert response.status_code == 200, response.json()
    assert response.json()["result"] == {"id": trace_id, "tags": ["vip", "beta"]}
    # The list, the tag filter and the drawer all show the edit.
    assert _list_tags(public_ch, project_id, [trace_id, other]) == {
        trace_id: ["vip", "beta"],
        other: ["old"],
    }
    assert _filter_matches(public_ch, project_id, "contains", ["vip"]) == {trace_id}
    detail = _detail(public_ch, project_id, trace_id)
    assert detail["trace"]["tags"] == ["vip", "beta"]
    # Only the tags changed: the row is still the collector's.
    [(name, is_deleted)] = public_ch.native.execute(
        "SELECT argMax(name, _version), argMax(is_deleted, _version) FROM traces"
        " WHERE id = %(id)s",
        {"id": trace_id},
    )
    assert (name, is_deleted) == ("collector trace", 0)

    assert _tag(auth_client, trace_id, []).status_code == 200
    assert _list_tags(public_ch, project_id, [trace_id]) == {trace_id: []}


def test_the_drawer_keeps_the_ingested_tags_of_a_trace_nobody_tagged(
    public_ch, no_saved_tags
):
    project_id = str(uuid4())
    trace_id = _seed_trace(public_ch, project_id)
    assert _detail(public_ch, project_id, trace_id)["trace"]["tags"] == ["ingested"]


def test_a_collector_trace_out_of_reach_is_not_found(
    public_ch, no_saved_tags, auth_client, observe_project
):
    foreign_project = str(uuid4())
    foreign = _seed_trace(public_ch, foreign_project, ingested=["old"])
    # Deleted here, while its ClickHouse copy still reads as live.
    deleted = Trace.objects.create(project=observe_project, name="gone")
    Trace.objects.filter(pk=deleted.pk).update(deleted=True)

    for trace_id in (foreign, str(deleted.id), str(uuid4())):
        response = _tag(auth_client, trace_id, ["vip"])
        assert response.status_code == 400
        assert "Trace not found" in str(response.json())
    assert _list_tags(public_ch, foreign_project, [foreign]) == {foreign: ["old"]}


def test_a_tag_that_was_not_stored_is_an_error(
    public_ch, no_saved_tags, auth_client, observe_project, monkeypatch
):
    trace_id = _seed_trace(public_ch, str(observe_project.id))

    class Refusing:
        def insert(self, *args, **kwargs):
            raise RuntimeError("ClickHouse is read-only")

    monkeypatch.setattr(trace_writer, "_get_client", lambda: Refusing())
    assert _tag(auth_client, trace_id, ["vip"]).status_code == 500


REC_URL = "https://recordings.example.com/call-1/audio.wav"


def test_detail_withheld_collector_trace_serves_no_url_in_trace_tags(saved_ch):
    ingested = json.dumps([REC_URL, {"name": REC_URL, "color": "#ff0000"}, "ok"])
    unsaved_project, unsaved_trace = str(uuid4()), str(uuid4())
    saved_project, saved_trace = str(uuid4()), str(uuid4())
    _save(
        saved_project,
        saved_trace,
        [REC_URL, {"name": f"see {REC_URL}", "color": "#00ff00"}, "kept"],
    )

    from_ingested = _detail(
        saved_ch, unsaved_project, unsaved_trace, ingested=ingested, withheld=True
    )
    from_saved = _detail(
        saved_ch, saved_project, saved_trace, ingested=ingested, withheld=True
    )

    for detail in (from_ingested, from_saved):
        assert "://" not in json.dumps(detail["trace"]["tags"])
    # Whether the cleaner empties or drops an item whose name was a URL, the
    # names without one are kept.
    assert "ok" in from_ingested["trace"]["tags"]
    assert "kept" in from_saved["trace"]["tags"]


def test_detail_unwithheld_collector_trace_keeps_its_tags(saved_ch):
    project_id, trace_id = str(uuid4()), str(uuid4())
    ingested = json.dumps([REC_URL, {"name": "named", "color": "#ff0000"}])

    detail = _detail(saved_ch, project_id, trace_id, ingested=ingested)

    assert detail["trace"]["tags"] == [REC_URL, {"name": "named", "color": "#ff0000"}]


def test_detail_collector_trace_shows_saved_object_tags(saved_ch):
    project_id, trace_id = str(uuid4()), str(uuid4())
    saved = [{"name": "red", "color": "#ff0000"}, "plain"]
    _save(project_id, trace_id, saved)

    assert _detail(saved_ch, project_id, trace_id)["trace"]["tags"] == saved


def test_detail_span_tags_and_project_scope(saved_ch):
    project_id, trace_id = str(uuid4()), str(uuid4())
    _save(project_id, "S1", ["span-saved"], entity_type=ENTITY_SPAN)
    _save(str(uuid4()), trace_id, ["foreign"])

    detail = _detail(saved_ch, project_id, trace_id)

    span = detail["observation_spans"][0]["observation_span"]
    assert span["tags"] == ["span-saved"]
    assert detail["trace"]["tags"] == ["ingested"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('["plain"]', ["plain"]),
        (
            '["plain", {"name": "styled", "color": "#ff0000"}]',
            ["plain", {"name": "styled", "color": "#ff0000"}],
        ),
        ("[]", []),
        (["already", "parsed"], ["already", "parsed"]),
        ("not json", []),
        (None, []),
    ],
)
@pytest.mark.parametrize("saved_tags_on", [False, True])
def test_list_row_tags_are_a_list(raw, expected, settings, saved_tags_on):
    from tracer.views.trace import _trace_list_row_tags

    settings.FI_SAVED_TAGS_ENABLED = saved_tags_on
    # The list grid's Tags cell only shows a list; ClickHouse returns JSON text.
    assert _trace_list_row_tags({"trace_tags": raw}) == expected


@pytest.mark.parametrize("saved_tags_on", [False, True])
def test_two_ingested_sdk_tags_survive_list_parsing(settings, saved_tags_on):
    from tracer.views.trace import _trace_list_row_tags

    settings.FI_SAVED_TAGS_ENABLED = saved_tags_on
    tags = _trace_list_row_tags({"trace_tags": '["real", "sdk"]'})
    assert tags == ["real", "sdk"]
    assert isinstance(tags, list)


# --------------------------------------------------------------------------- #
# Current tag names (the names a tag edit may keep over the caps)
# --------------------------------------------------------------------------- #
@pytest.fixture
def current_ch(saved_ch, monkeypatch):
    """Point the current-tags reads at the private database."""
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = saved_ch.http
    monkeypatch.setattr(current_tags, "get_reader", lambda: nullcontext(reader))
    for module in (current_tags, trace_tags):
        monkeypatch.setattr(
            module,
            "V2AnalyticsQueryService",
            lambda: _NativeAnalytics(saved_ch.native),
        )
    return saved_ch


def _seed_root(ch, project_id, trace_id, tags):
    """One more parentless span of the trace, ingested with ``tags``."""
    span_id = uuid4().hex[:16]
    seed_ch_spans(
        [
            {
                "project_id": project_id,
                "trace_id": trace_id,
                "id": span_id,
                "parent_span_id": "",
                "name": "tagged root",
                "status": "OK",
                "observation_type": "unknown",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": tags,
            }
        ],
        client=ch.http,
        version_from_created_at=True,
    )
    return span_id


def _current(project_id, entity_id, *, entity_type=ENTITY_TRACE, postgres=None):
    return current_tags.current_tag_names(
        entity_type=entity_type,
        project_id=project_id,
        entity_id=entity_id,
        postgres_tags=postgres,
    )


def test_current_names_are_the_ingested_union_until_a_saved_row(current_ch):
    project_id = str(uuid4())
    trace_id = _seed_trace(current_ch, project_id, ingested=["traces-row"])
    _seed_root(current_ch, project_id, trace_id, [{"name": " root ", "color": "#abc"}])
    postgres = ["postgres", 7]

    assert _current(project_id, trace_id, postgres=postgres) == {
        "traces-row",
        "root",
        "postgres",
    }
    _save(project_id, trace_id, ["saved", {"name": "styled", "color": "#abc"}])
    assert _current(project_id, trace_id, postgres=postgres) == {"saved", "styled"}
    cleared = _seed_trace(current_ch, project_id, ingested=["traces-row"])
    _save(project_id, cleared, [])
    assert _current(project_id, cleared, postgres=postgres) == set()
    # Another project's copy of the trace adds nothing.
    assert _current(str(uuid4()), trace_id) == set()


def test_a_root_span_with_a_saved_row_still_gives_its_ingested_names(current_ch):
    project_id = str(uuid4())
    trace_id = _seed_trace(current_ch, project_id)
    root_id = _seed_root(current_ch, project_id, trace_id, ["ingested-root"])
    _save(project_id, root_id, ["saved-span"], entity_type=ENTITY_SPAN)

    assert _current(project_id, trace_id) == {"ingested-root"}
    assert _current(project_id, root_id, entity_type=ENTITY_SPAN) == {"saved-span"}


def test_a_failed_source_adds_nothing_and_does_not_raise(current_ch, monkeypatch):
    project_id = str(uuid4())
    trace_id = _seed_trace(current_ch, project_id, ingested=["traces-row"])
    _seed_root(current_ch, project_id, trace_id, ["root"])

    def unreadable(*args, **kwargs):
        raise RuntimeError("clickhouse unavailable")

    monkeypatch.setattr(current_tags, "read_collector_trace_tags", unreadable)

    assert _current(project_id, trace_id, postgres=["postgres"]) == {
        "root",
        "postgres",
    }


# More tags than the caps allow, and one name longer than the name cap.
OVER_CAP = [f"ingested-{i}" for i in range(saved_tags_writer.MAX_TAGS)] + [
    "x" * (saved_tags_writer.MAX_TAG_NAME + 1)
]
SAVED_TRACE = ["saved", {"name": "styled", "color": "#abc"}]
SAVED_SPAN = ["span-saved"]


def _shown_names(tags):
    return {(tag["name"] if isinstance(tag, dict) else tag).strip() for tag in tags}


@pytest.mark.parametrize(
    ("traces_row", "root", "pg", "saved_trace", "saved_span"),
    [
        pytest.param(OVER_CAP, [], None, None, None, id="traces-row"),
        pytest.param([], OVER_CAP, None, None, None, id="root-span"),
        pytest.param([], [], OVER_CAP, None, None, id="postgres-row"),
        pytest.param(OVER_CAP, OVER_CAP, None, SAVED_TRACE, None, id="trace-saved"),
        pytest.param(OVER_CAP, OVER_CAP, None, None, SAVED_SPAN, id="root-saved"),
        pytest.param(
            OVER_CAP, OVER_CAP, None, SAVED_TRACE, SAVED_SPAN, id="trace-and-root-saved"
        ),
    ],
)
def test_the_tags_each_screen_shows_are_current_names(
    current_ch, traces_row, root, pg, saved_trace, saved_span
):
    # A screen seeds its tag edit from the list it shows; a name outside the
    # current names would be capped again when the edit is sent back.
    project_id = str(uuid4())
    trace_id = _seed_trace(current_ch, project_id, ingested=traces_row, root_tags=root)
    span_id = _root_identity(current_ch, project_id, trace_id)[2]
    if saved_trace is not None:
        _save(project_id, trace_id, saved_trace)
    if saved_span is not None:
        _save(project_id, span_id, saved_span, entity_type=ENTITY_SPAN)

    detail = _detail(
        current_ch,
        project_id,
        trace_id,
        pg_tags=pg,
        ingested=json.dumps(root),
        span_id=span_id,
    )
    header = detail["trace"]["tags"]
    span = detail["observation_spans"][0]["observation_span"]["tags"]
    listed = _list_tags(current_ch, project_id, [trace_id])[trace_id]

    assert header or listed
    trace_names = _current(project_id, trace_id, postgres=pg)
    assert _shown_names(header) <= trace_names
    assert _shown_names(listed) <= trace_names
    assert _shown_names(span) <= _current(project_id, span_id, entity_type=ENTITY_SPAN)
