"""Saved span/trace tags: the table, its writer, the overlay rule, the endpoints.

A private ClickHouse database gets the complete v2 schema and the writer is
pointed at it, so every write and every tenancy lookup runs against real tables.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.serializers.trace import TraceSerializer
from tracer.services.clickhouse.v2 import saved_tags_writer
from tracer.services.clickhouse.v2.saved_tags_overlay import (
    build_saved_tags_query,
    overlay_tags,
    saved_tags_from_rows,
)
from tracer.services.clickhouse.v2.saved_tags_writer import (
    SavedTagsError,
    write_saved_tags,
)
from tracer.tests._ch_seed import _TRACES_COLUMNS, seed_ch_spans

pytestmark = pytest.mark.django_db

SPAN_TAGS_URL = "/tracer/observation-span/update-tags/"
START = datetime(2026, 11, 1, 12, tzinfo=UTC)


@pytest.fixture(scope="module")
def ch():
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
    )

    with _ch_test_owned_database("test_saved_tags_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def saved_ch(ch, monkeypatch):
    """Point the writer and its lookups at the private database."""
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: ch)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    return ch


def _seed_span(ch, project, span_id, *, tags=None, created_at=START, trace_id=None):
    seed_ch_spans(
        [
            {
                "project_id": str(project.id),
                "trace_id": trace_id or str(uuid4()),
                "id": span_id,
                "parent_span_id": "",
                "name": "collector span",
                "status": "OK",
                "observation_type": "unknown",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": created_at,
                "updated_at": created_at,
                "tags": tags or [],
            }
        ],
        client=ch,
        version_from_created_at=True,
    )


def _seed_trace(ch, project, trace_id, *, tags="[]", version):
    ch.insert(
        "traces",
        [
            (
                trace_id,
                str(project.id),
                None,
                "collector trace",
                None,
                None,
                tags,
                "{}",
                "",
                "",
                "",
                "PENDING",
                START,
                START,
                0,
                version,
            )
        ],
        column_names=[*_TRACES_COLUMNS, "_version"],
    )


def _saved_rows(ch, entity_id):
    return ch.query(
        "SELECT project_id, entity_type, tags, organization_id, updated_by "
        "FROM saved_tags WHERE entity_id = %(id)s",
        parameters={"id": entity_id},
    ).result_rows


def _overlay(ch, project, entity_type, entity_id, ingested):
    sql, params = build_saved_tags_query(
        project_id=project.id, entity_type=entity_type, entity_ids=[entity_id]
    )
    saved = saved_tags_from_rows(ch.query(sql, parameters=params).result_rows)
    return overlay_tags({entity_id: ingested}, saved)[entity_id]


def _tag_trace(client, trace_id, tags):
    url = f"/tracer/trace/{trace_id}/tags/"
    return client.patch(url, {"tags": tags}, format="json")


def _tag_span(client, span_id, tags):
    return client.post(SPAN_TAGS_URL, {"span_id": span_id, "tags": tags}, format="json")


@pytest.fixture
def other_org_project(db):
    organization = Organization.objects.create(name="Other Organization")
    return Project.objects.create(
        name="Other Org Project",
        organization=organization,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


@pytest.fixture
def other_workspace_project(db, organization, user):
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    return Project.objects.create(
        name="Other Workspace Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


def test_table_shape(ch):
    columns = {
        row[0]: row[1] for row in ch.query("DESCRIBE TABLE saved_tags").result_rows
    }
    assert columns == {
        "project_id": "UUID",
        "entity_type": "LowCardinality(String)",
        "entity_id": "String",
        "tags": "String",
        "organization_id": "UUID",
        "workspace_id": "Nullable(UUID)",
        "updated_by": "Nullable(UUID)",
        "version": "DateTime64(6, 'UTC')",
        "is_deleted": "UInt8",
    }
    engine, engine_full, sorting_key, create = ch.query(
        "SELECT engine, engine_full, sorting_key, create_table_query "
        "FROM system.tables WHERE database = currentDatabase() "
        "AND name = 'saved_tags'"
    ).result_rows[0]
    assert engine == "ReplacingMergeTree"
    assert "ReplacingMergeTree(version, is_deleted)" in engine_full
    assert sorting_key == "project_id, entity_type, entity_id"
    assert "TTL" not in create


def test_span_tags_on_collector_only_span(auth_client, saved_ch, project, user):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project, span_id)

    response = _tag_span(auth_client, span_id, ["a", "b"])

    assert response.status_code == 200, response.data
    ((project_id, entity_type, tags, organization_id, updated_by),) = _saved_rows(
        saved_ch, span_id
    )
    assert str(project_id) == str(project.id)
    assert entity_type == "span"
    assert tags == '["a", "b"]'
    assert str(organization_id) == str(project.organization_id)
    assert str(updated_by) == str(user.id)


def test_trace_tags_on_collector_only_trace(auth_client, saved_ch, project):
    trace_id = str(uuid4())
    _seed_trace(saved_ch, project, trace_id, version=10)

    response = _tag_trace(auth_client, trace_id, ["x"])

    assert response.status_code == 200, response.data
    ((project_id, entity_type, tags, *_),) = _saved_rows(saved_ch, trace_id)
    assert str(project_id) == str(project.id)
    assert entity_type == "trace"
    assert tags == '["x"]'


def test_span_tags_on_pg_backed_span_write_both(
    auth_client, saved_ch, observation_span
):
    response = _tag_span(auth_client, observation_span.id, ["pg"])

    assert response.status_code == 200, response.data
    observation_span.refresh_from_db()
    assert observation_span.tags == ["pg"]
    assert [row[2] for row in _saved_rows(saved_ch, observation_span.id)] == ['["pg"]']


def test_trace_tags_on_pg_backed_trace_write_both(auth_client, saved_ch, trace):
    response = _tag_trace(auth_client, trace.id, ["pg"])

    assert response.status_code == 200, response.data
    trace.refresh_from_db()
    assert trace.tags == ["pg"]
    assert [row[2] for row in _saved_rows(saved_ch, str(trace.id))] == ['["pg"]']


def test_newer_ingested_span_row_does_not_change_saved_tags(
    auth_client, saved_ch, project
):
    span_id, trace_id = uuid4().hex[:16], str(uuid4())
    _seed_span(saved_ch, project, span_id, tags=["ingested"], trace_id=trace_id)
    assert _tag_span(auth_client, span_id, ["saved"]).status_code == 200

    later = START + timedelta(hours=1)
    _seed_span(saved_ch, project, span_id, created_at=later, trace_id=trace_id)

    assert len(_saved_rows(saved_ch, span_id)) == 1
    latest = saved_ch.query(
        "SELECT argMax(tags, _version) FROM spans WHERE id = %(id)s",
        parameters={"id": span_id},
    ).result_rows
    assert latest == [("[]",)]
    assert _overlay(saved_ch, project, "span", span_id, "[]") == ["saved"]


def test_newer_ingested_trace_row_does_not_change_saved_tags(
    auth_client, saved_ch, project
):
    trace_id = str(uuid4())
    _seed_trace(saved_ch, project, trace_id, tags='["ingested"]', version=10)
    assert _tag_trace(auth_client, trace_id, ["saved"]).status_code == 200

    _seed_trace(saved_ch, project, trace_id, version=20)

    assert len(_saved_rows(saved_ch, trace_id)) == 1
    assert _overlay(saved_ch, project, "trace", trace_id, "[]") == ["saved"]


def test_cleared_tags_are_an_explicit_empty_list(auth_client, saved_ch, project):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project, span_id, tags=["ingested"])

    assert _tag_span(auth_client, span_id, []).status_code == 200

    assert _overlay(saved_ch, project, "span", span_id, '["ingested"]') == []
    unsaved = _overlay(saved_ch, project, "span", "no-saved-row", '["ingested"]')
    assert unsaved == ["ingested"]


def test_overlay_merge_rules():
    saved = saved_tags_from_rows(
        [("a", '["x"]'), ("b", "[]"), ("c", "not json"), ("d", "[1]")]
    )
    assert saved == {"a": ["x"], "b": []}
    merged = overlay_tags(
        {"a": ["old"], "b": '["old"]', "c": '["kept"]', "e": ["only-ingested"]},
        saved,
    )
    assert merged == {
        "a": ["x"],
        "b": [],
        "c": ["kept"],
        "e": ["only-ingested"],
    }


@pytest.mark.parametrize("kind", ["span", "trace"])
@pytest.mark.parametrize("scope", ["organization", "workspace"])
def test_foreign_ids_are_refused_and_nothing_is_written(
    auth_client,
    saved_ch,
    other_org_project,
    other_workspace_project,
    kind,
    scope,
):
    foreign = other_org_project if scope == "organization" else other_workspace_project
    entity_id = uuid4().hex[:16] if kind == "span" else str(uuid4())
    if kind == "span":
        _seed_span(saved_ch, foreign, entity_id)
        response = _tag_span(auth_client, entity_id, ["leak"])
    else:
        _seed_trace(saved_ch, foreign, entity_id, version=10)
        response = _tag_trace(auth_client, entity_id, ["leak"])

    assert response.status_code == 400, response.data
    assert _saved_rows(saved_ch, entity_id) == []


def test_unknown_ids_are_refused(auth_client, saved_ch):
    assert _tag_span(auth_client, uuid4().hex[:16], ["x"]).status_code == 400
    assert _tag_trace(auth_client, uuid4(), ["x"]).status_code == 400


@pytest.mark.parametrize("tags", [None, "x", ["a", 1], {"a": 1}])
def test_span_tags_must_be_a_list_of_strings(auth_client, tags):
    response = _tag_span(auth_client, uuid4().hex[:16], tags)
    assert response.status_code == 400


@pytest.mark.parametrize("method", ["patch", "put"])
def test_general_trace_update_cannot_change_tags(auth_client, trace, project, method):
    body = {"name": "renamed", "tags": ["sneaky"], "project": str(project.id)}

    response = getattr(auth_client, method)(
        f"/tracer/trace/{trace.id}/", body, format="json"
    )

    assert response.status_code == 200, response.data
    trace.refresh_from_db()
    assert trace.name == "renamed"
    assert trace.tags == []


@pytest.mark.parametrize("method", ["patch", "put"])
def test_general_span_update_cannot_change_tags(
    auth_client, observation_span, project, trace, method
):
    body = {
        "name": "renamed",
        "tags": ["sneaky"],
        "project": str(project.id),
        "trace": str(trace.id),
        "observation_type": "llm",
    }

    response = getattr(auth_client, method)(
        f"/tracer/observation-span/{observation_span.id}/", body, format="json"
    )

    assert response.status_code == 200, response.data
    observation_span.refresh_from_db()
    assert observation_span.name == "renamed"
    assert observation_span.tags == []


def test_serializers_take_tags_on_create_only(trace, observation_span):
    assert TraceSerializer().fields["tags"].read_only is False
    assert TraceSerializer(trace).fields["tags"].read_only is True
    assert ObservationSpanSerializer().fields["tags"].read_only is False
    assert ObservationSpanSerializer(observation_span).fields["tags"].read_only is True


class _FailingClient:
    def insert(self, *args, **kwargs):
        raise RuntimeError("clickhouse unavailable")


@pytest.fixture
def failing_writer(monkeypatch):
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: _FailingClient())
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)


def test_writer_raises_on_failure(failing_writer, project):
    with pytest.raises(SavedTagsError):
        write_saved_tags(
            project_id=project.id,
            entity_type="span",
            entity_id="s1",
            tags=["a"],
            organization_id=project.organization_id,
        )


def test_span_tags_write_failure_is_an_error_and_leaves_postgres(
    auth_client, failing_writer, observation_span
):
    response = _tag_span(auth_client, observation_span.id, ["lost"])

    assert response.status_code == 500
    observation_span.refresh_from_db()
    assert observation_span.tags == []


def test_trace_tags_write_failure_is_an_error_and_leaves_postgres(
    auth_client, failing_writer, trace
):
    response = _tag_trace(auth_client, trace.id, ["lost"])

    assert response.status_code == 500
    trace.refresh_from_db()
    assert trace.tags == []
