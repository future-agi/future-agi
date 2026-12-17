"""Span readers show saved tags, falling back to the ingested tags.

A private ClickHouse database gets the complete v2 schema; spans and saved rows
are written to it and every span read path is run against the real tables.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse.v2 import saved_tags_writer
from tracer.services.clickhouse.v2.physical_span_detail_reads import (
    read_physical_span_detail,
)
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_joinable
from tracer.services.clickhouse.v2.saved_tags_guard import clear_saved_tags_table_cache
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_SPAN,
    SAVED_TAGS_COLUMNS,
    build_saved_tags_row,
    database_clock_now,
    write_saved_tags,
)
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 1, 12, tzinfo=UTC)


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
    )

    with _ch_test_owned_database("test_span_saved_tags_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def saved_ch(ch, monkeypatch):
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: ch)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    return ch


@pytest.fixture
def reader(saved_ch):
    span_reader = CHSpanReader.__new__(CHSpanReader)
    span_reader._client = saved_ch
    return span_reader


@pytest.fixture
def other_project(db):
    return Project.objects.create(
        name="Other Org Project",
        organization=Organization.objects.create(name="Other Organization"),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


def _seed_span(ch, project_id, span_id, *, tags=None, trace_id=None):
    seed_ch_spans(
        [
            {
                "project_id": str(project_id),
                "trace_id": trace_id or str(uuid4()),
                "id": span_id,
                "parent_span_id": "",
                "name": "collector span",
                "status": "OK",
                "observation_type": "unknown",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": tags or [],
            }
        ],
        client=ch,
        version_from_created_at=True,
    )


def _save(project, span_id, tags, *, project_id=None):
    write_saved_tags(
        project_id=project_id or project.id,
        entity_type=ENTITY_SPAN,
        entity_id=span_id,
        tags=tags,
        organization_id=project.organization_id,
    )


def _tags(value):
    return json.loads(value) if isinstance(value, str) else value


RED = {"name": "red", "color": "#EF4444"}
# Both stored shapes: a tag name, or an object with a name and optional color.
SHAPES = [
    pytest.param(["a", "b"], id="strings"),
    pytest.param([RED, {"name": "plain"}], id="objects"),
    pytest.param(["a", RED, {"name": "plain"}], id="mixed"),
]
# Saved rows a reader cannot show: the ingested tags must show instead.
MALFORMED = [
    '{"name": "a"}',
    '["a", 3]',
    '[{"color": "#EF4444"}]',
    '[{"name": "a", "extra": "x"}]',
    "not json",
]


def _save_raw(ch, project, span_id, raw):
    """Store ``raw`` as the saved tags text, bypassing the writer's checks."""
    row = build_saved_tags_row(
        project_id=project.id,
        entity_type=ENTITY_SPAN,
        entity_id=span_id,
        tags=[],
        organization_id=project.organization_id,
        version=database_clock_now(),
    )
    row[SAVED_TAGS_COLUMNS.index("tags")] = raw
    ch.insert("saved_tags", [row], column_names=list(SAVED_TAGS_COLUMNS))


def test_list_by_ids_shows_saved_cleared_and_ingested_tags(reader, saved_ch, project):
    saved_id, cleared_id, plain_id = (uuid4().hex[:16] for _ in range(3))
    _seed_span(saved_ch, project.id, saved_id, tags=["ingested"])
    _seed_span(saved_ch, project.id, cleared_id, tags=["ingested"])
    _seed_span(saved_ch, project.id, plain_id, tags=["ingested"])
    _save(project, saved_id, ["a", "b"])
    _save(project, cleared_id, [])

    spans = reader.list_by_ids(
        [saved_id, cleared_id, plain_id], project_id=str(project.id)
    )

    assert {span.id: _tags(span.tags) for span in spans} == {
        saved_id: ["a", "b"],
        cleared_id: [],
        plain_id: ["ingested"],
    }


def test_list_by_ids_shows_saved_tags_of_a_postgres_backed_span(
    reader, saved_ch, observation_span
):
    seed_ch_spans([observation_span], client=saved_ch)
    _save(observation_span.project, observation_span.id, ["pg"])

    spans = reader.list_by_ids(
        [observation_span.id], project_id=str(observation_span.project_id)
    )

    assert [_tags(span.tags) for span in spans] == [["pg"]]


def test_saved_tags_of_another_project_do_not_apply(
    reader, saved_ch, project, other_project
):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"])
    _save(project, span_id, ["foreign"], project_id=other_project.id)

    spans = reader.list_by_ids([span_id], project_id=str(project.id))

    assert [_tags(span.tags) for span in spans] == [["ingested"]]


def test_get_shows_saved_tags(reader, saved_ch, project):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"])
    _save(project, span_id, ["detail"])

    span = reader.get(span_id, project_id=str(project.id))

    assert _tags(span.tags) == ["detail"]


def test_list_by_trace_shows_saved_tags(reader, saved_ch, project):
    span_id, trace_id = uuid4().hex[:16], str(uuid4())
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"], trace_id=trace_id)
    _save(project, span_id, [])

    spans = reader.list_by_trace(trace_id, project_id=str(project.id))

    assert [_tags(span.tags) for span in spans] == [[]]


def test_child_tree_shows_saved_tags_and_hides_the_lookup_key(
    reader, saved_ch, project
):
    saved_id, plain_id, trace_id = uuid4().hex[:16], uuid4().hex[:16], str(uuid4())
    _seed_span(saved_ch, project.id, saved_id, tags=["ingested"], trace_id=trace_id)
    _seed_span(saved_ch, project.id, plain_id, tags=["ingested"], trace_id=trace_id)
    _save(project, saved_id, ["tree"])

    tree = reader.child_tree_spans_by_trace_ids([trace_id], project_id=str(project.id))

    rows = {row["id"]: row for row in tree[trace_id]}
    assert _tags(rows[saved_id]["tags"]) == ["tree"]
    assert _tags(rows[plain_id]["tags"]) == ["ingested"]
    assert "saved_tags_project" not in rows[saved_id]


def test_export_shows_saved_tags(reader, saved_ch, project):
    saved_id, cleared_id, plain_id = (uuid4().hex[:16] for _ in range(3))
    for span_id in (saved_id, cleared_id, plain_id):
        _seed_span(saved_ch, project.id, span_id, tags=["ingested"])
    _save(project, saved_id, ["export"])
    _save(project, cleared_id, [])

    out = reader.export_fields_by_ids(
        [saved_id, cleared_id, plain_id], {"tags", "name"}, project_id=str(project.id)
    )

    assert {sid: _tags(row["tags"]) for sid, row in out.items()} == {
        saved_id: ["export"],
        cleared_id: [],
        plain_id: ["ingested"],
    }
    assert "saved_tags_project" not in out[saved_id]


def test_export_with_project_field_shows_saved_tags(reader, saved_ch, project):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"])
    _save(project, span_id, ["export"])

    out = reader.export_fields_by_ids(
        [span_id], {"tags", "project"}, project_id=str(project.id)
    )

    assert _tags(out[span_id]["tags"]) == ["export"]
    assert out[span_id]["project_id"] == str(project.id)


class _Analytics:
    """The ``execute_ch_query`` surface over the private database."""

    def __init__(self, client):
        self._client = client

    def execute_ch_query(self, sql, params, settings=None):
        result = self._client.query(sql, parameters=params, settings=settings or {})
        return SimpleNamespace(data=list(result.named_results()), complete=True)


def _reference(ch, project_id, span_id):
    # The physical key as stored: the seed helper keeps no service name.
    (trace_id, start, hour, version, observation_type, service_name) = ch.query(
        "SELECT trace_id, start_time, toStartOfHour(start_time), toString(_version), "
        "observation_type, service_name FROM spans WHERE id = %(id)s",
        parameters={"id": span_id},
    ).result_rows[0]
    return {
        "project_id": str(project_id),
        "trace_id": trace_id,
        "start_hour": hour.replace(tzinfo=UTC),
        "observation_type": observation_type,
        "service_name": service_name,
        "expected_start_time": start.replace(tzinfo=UTC),
        "expected_version": version,
    }


@pytest.mark.parametrize(
    ("saved", "expected"),
    [(["physical"], ["physical"]), ([], []), (None, ["ingested"])],
)
def test_physical_span_detail_shows_saved_tags(saved_ch, project, saved, expected):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"])
    if saved is not None:
        _save(project, span_id, saved)

    row = read_physical_span_detail(
        analytics=_Analytics(saved_ch),
        span_id=span_id,
        reference=_reference(saved_ch, project.id, span_id),
        authorized_project_id=project.id,
    )

    assert _tags(row["tags"]) == expected


def _physical_detail(ch, project, span_id):
    return read_physical_span_detail(
        analytics=_Analytics(ch),
        span_id=span_id,
        reference=_reference(ch, project.id, span_id),
        authorized_project_id=project.id,
    )


@pytest.mark.parametrize("saved", SHAPES)
def test_both_shapes_round_trip_through_list_get_and_physical_detail(
    reader, saved_ch, project, saved
):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"])
    _save(project, span_id, saved)

    listed = reader.list_by_ids([span_id], project_id=str(project.id))
    got = reader.get(span_id, project_id=str(project.id))
    detail = _physical_detail(saved_ch, project, span_id)

    assert [_tags(span.tags) for span in listed] == [saved]
    assert _tags(got.tags) == saved
    assert _tags(detail["tags"]) == saved


@pytest.mark.parametrize("raw", MALFORMED)
def test_malformed_saved_row_shows_ingested_tags(reader, saved_ch, project, raw):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"])
    _save_raw(saved_ch, project, span_id, raw)

    listed = reader.list_by_ids([span_id], project_id=str(project.id))
    got = reader.get(span_id, project_id=str(project.id))
    detail = _physical_detail(saved_ch, project, span_id)

    assert [_tags(span.tags) for span in listed] == [["ingested"]]
    assert _tags(got.tags) == ["ingested"]
    assert _tags(detail["tags"]) == ["ingested"]


@pytest.mark.parametrize(
    ("saved", "names"),
    [
        (["a", "b"], ["a", "b"]),
        ([RED, {"name": "plain"}], ["red", "plain"]),
        (["a", RED, {"name": "plain"}], ["a", "red", "plain"]),
    ],
    ids=["strings", "objects", "mixed"],
)
def test_exports_write_tag_names_never_objects(reader, saved_ch, project, saved, names):
    span_id, trace_id = uuid4().hex[:16], str(uuid4())
    _seed_span(saved_ch, project.id, span_id, tags=["ingested"], trace_id=trace_id)
    _save(project, span_id, saved)

    out = reader.export_fields_by_ids(
        [span_id], {"tags", "name"}, project_id=str(project.id)
    )
    tree = reader.child_tree_spans_by_trace_ids([trace_id], project_id=str(project.id))

    assert _tags(out[span_id]["tags"]) == names
    assert [_tags(row["tags"]) for row in tree[trace_id]] == [names]


@pytest.fixture(scope="module")
def ch_without_saved_tags():
    """A private database with the v2 schema but no saved_tags table: a
    cluster where FI_SAVED_TAGS_ENABLED is on before 041 was applied."""
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
    )

    with _ch_test_owned_database("test_span_no_saved_tags_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            client.command("DROP TABLE saved_tags")
            yield client
        finally:
            client.close()


def test_missing_table_reads_ingested_tags_and_leaves_joins_out(
    ch_without_saved_tags, monkeypatch, project
):
    ch = ch_without_saved_tags
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: ch)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    span_id = uuid4().hex[:16]
    _seed_span(ch, project.id, span_id, tags=["ingested"])
    span_reader = CHSpanReader.__new__(CHSpanReader)
    span_reader._client = ch

    # The real UNKNOWN_TABLE error of the saved-tags lookup reads as no saved
    # tags; the span read itself succeeds.
    (span,) = span_reader.list_by_ids([span_id], project_id=str(project.id))
    assert _tags(span.tags) == ["ingested"]
    exported = span_reader.export_fields_by_ids(
        [span_id], {"tags"}, project_id=str(project.id)
    )
    assert _tags(exported[span_id]["tags"]) == ["ingested"]
    # The JOIN readers' probe finds no table, so they keep the ingested SQL.
    assert saved_tags_joinable() is False
