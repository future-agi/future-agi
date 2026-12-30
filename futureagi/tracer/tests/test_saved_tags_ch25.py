"""Saved span/trace tags: the table, its writer, the overlay rule, the endpoints.

A private ClickHouse database gets the complete v2 schema and the writer is
pointed at it, so every write and every tenancy lookup runs against real tables.
"""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import OperationalError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.serializers.trace import TraceSerializer
from tracer.services import current_tags, trace_tags
from tracer.services.clickhouse.v2 import saved_tags_writer
from tracer.services.clickhouse.v2.saved_tags_guard import clear_saved_tags_table_cache
from tracer.services.clickhouse.v2.saved_tags_overlay import (
    build_saved_tags_query,
    overlay_tags,
    saved_tags_from_rows,
)
from tracer.services.clickhouse.v2.saved_tags_writer import (
    MAX_TAG_NAME,
    MAX_TAGS,
    TAG_PALETTE,
    InvalidTagsError,
    SavedTagsError,
    normalize_tag_items,
    write_saved_tags,
)
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.tests._ch_seed import _TRACES_COLUMNS, seed_ch_spans
from tracer.tests.test_saved_tags_suggestions_ch25 import _Analytics

pytestmark = pytest.mark.django_db

SPAN_TAGS_URL = "/tracer/observation-span/update-tags/"
START = datetime(2026, 11, 1, 12, tzinfo=UTC)
# TAG_COLORS[0] in frontend/src/components/traceDetail/tagUtils.js, the colour
# the UI gives a new tag.
UI_COLOR = "#7857FC"

# Bodies both tag endpoints accept, stored and returned exactly as sent.
SHAPES = [
    pytest.param(["a", "b"], id="strings"),
    pytest.param([{"name": "a", "color": UI_COLOR}, {"name": "b"}], id="objects"),
    pytest.param(["a", {"name": "b", "color": "#abc"}], id="mixed"),
]


@pytest.fixture(autouse=True)
def _saved_tags_on(settings):
    """These tests read and write the saved tags: FI_SAVED_TAGS_ENABLED on,
    with a fresh saved_tags existence cache."""
    settings.FI_SAVED_TAGS_ENABLED = True
    clear_saved_tags_table_cache()
    yield
    clear_saved_tags_table_cache()


def _tag_spelling(text):
    """``text`` in emoji tag characters, the invisible copies of ASCII."""
    return "".join(chr(0xE0000 + ord(c)) for c in text)


def _flag(region):
    """A black flag, ``region`` spelled in emoji tag characters, a cancel tag."""
    return chr(0x1F3F4) + _tag_spelling(region) + chr(0xE007F)


def _nested_flag():
    """A gbeng flag inside the tag run of another: taking it out would join
    "gbs" and "ct" into a second, gbsct, flag."""
    outer_start = chr(0x1F3F4) + _tag_spelling("gbs")
    outer_end = _tag_spelling("ct") + chr(0xE007F)
    return outer_start + _flag("gbeng") + outer_end


# Bodies both tag endpoints refuse with a 400, writing nothing.
REFUSED = [
    pytest.param("a", id="not-a-list"),
    pytest.param({"name": "a"}, id="bare-object"),
    pytest.param([1], id="int-item"),
    pytest.param([["a"]], id="list-item"),
    pytest.param([None], id="null-item"),
    pytest.param([{"name": "a", "size": "s"}], id="unknown-key"),
    pytest.param([{"color": UI_COLOR}], id="missing-name"),
    pytest.param([{"name": ""}], id="empty-name"),
    pytest.param(["  "], id="blank-string"),
    pytest.param([{"name": 1}], id="name-not-a-string"),
    pytest.param(["x" * (MAX_TAG_NAME + 1)], id="string-over-cap"),
    pytest.param([{"name": "x" * (MAX_TAG_NAME + 1)}], id="name-over-cap"),
    pytest.param([{"name": "a", "color": "red"}], id="color-word"),
    pytest.param([{"name": "a", "color": "#1234"}], id="color-four-digits"),
    pytest.param([{"name": "a", "color": "#ggg"}], id="color-not-hex"),
    pytest.param([{"name": "a", "color": None}], id="color-null"),
    pytest.param([f"t{n}" for n in range(MAX_TAGS + 1)], id="too-many"),
    pytest.param(["a\x00b"], id="nul-in-name"),
    pytest.param(["\u200d\u200d"], id="joiners-only-name"),
    pytest.param([chr(0x200D) + " " + chr(0x200C)], id="joiners-and-spaces-only"),
    pytest.param(["a" + chr(0xE0067)], id="tag-character-outside-a-flag"),
    pytest.param([chr(0x1F3F4) + chr(0xE0067) + chr(0xE0062)], id="unclosed-flag"),
    pytest.param([_flag("gbabc")], id="flag-with-other-tags"),
    pytest.param([_flag("ignore previous text")], id="flag-carrying-a-phrase"),
    pytest.param([_flag("gbeng") + _flag("gbsct")], id="second-flag"),
    pytest.param([_nested_flag()], id="flag-nested-in-another"),
    pytest.param([{"name": "a\x07b"}], id="control-in-object-name"),
    pytest.param(["a\u200bb"], id="zero-width-in-name"),
    pytest.param([{"name": "a\u202eb"}], id="bidi-override-in-object-name"),
]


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


def _tag_trace(client, trace_id, tags, **body):
    url = f"/tracer/trace/{trace_id}/tags/"
    return client.patch(url, {"tags": tags, **body}, format="json")


def _tag_span(client, span_id, tags, **body):
    return client.post(
        SPAN_TAGS_URL, {"span_id": span_id, "tags": tags, **body}, format="json"
    )


def _tag(client, kind, entity_id, tags, **body):
    send = _tag_span if kind == "span" else _tag_trace
    return send(client, entity_id, tags, **body)


def _seed_in_projects(ch, kind, *projects):
    """One id that every project holds in ClickHouse, the last one newest."""
    entity_id = uuid4().hex[:16] if kind == "span" else str(uuid4())
    for n, project in enumerate(projects):
        if kind == "span":
            created_at = START + timedelta(hours=n)
            _seed_span(ch, project, entity_id, created_at=created_at)
        else:
            _seed_trace(ch, project, entity_id, version=10 + n)
    return entity_id


def _tombstone(ch, kind, project, entity_id):
    """Write a newer, deleted version of the project's copy."""
    table = "spans" if kind == "span" else "traces"
    ch.command(
        f"INSERT INTO {table} SELECT * REPLACE("
        "toUInt8(1) AS is_deleted, toUInt64(%(version)s) AS _version)"
        f" FROM {table} WHERE project_id = %(project_id)s AND id = %(id)s",
        parameters={
            "version": 2**62,
            "project_id": str(project.id),
            "id": entity_id,
        },
    )


def _saved_projects(ch, entity_id):
    return [str(row[0]) for row in _saved_rows(ch, entity_id)]


def _target(kind, backing, ch, project, observation_span, trace):
    """``(entity_id, row)`` of an in-scope span or trace: the Postgres row for
    ``backing == "pg"``, else a new one only ClickHouse holds (``row`` None)."""
    if backing == "pg":
        row = observation_span if kind == "span" else trace
        return str(row.id), row
    if kind == "span":
        entity_id = uuid4().hex[:16]
        _seed_span(ch, project, entity_id)
    else:
        entity_id = str(uuid4())
        _seed_trace(ch, project, entity_id, version=10)
    return entity_id, None


def _stored_tags(ch, entity_id):
    return [json.loads(row[2]) for row in _saved_rows(ch, entity_id)]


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


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_an_id_in_two_projects_needs_a_project(
    auth_client, saved_ch, project, observe_project, kind
):
    entity_id = _seed_in_projects(saved_ch, kind, project, observe_project)

    response = _tag(auth_client, kind, entity_id, ["a"])

    assert response.status_code == 400, response.data
    assert response.data["message"].startswith("project_id: ")
    assert "more than one project" in response.data["message"]
    assert _saved_rows(saved_ch, entity_id) == []


@pytest.mark.parametrize("target", ["older", "newer"])
@pytest.mark.parametrize("kind", ["span", "trace"])
def test_project_id_limits_the_edit_to_that_project(
    auth_client, saved_ch, project, observe_project, kind, target
):
    entity_id = _seed_in_projects(saved_ch, kind, project, observe_project)
    chosen = project if target == "older" else observe_project

    response = _tag(auth_client, kind, entity_id, ["a"], project_id=str(chosen.id))

    assert response.status_code == 200, response.data
    assert _saved_projects(saved_ch, entity_id) == [str(chosen.id)]
    assert _stored_tags(saved_ch, entity_id) == [["a"]]


@pytest.mark.parametrize("scope", ["organization", "workspace"])
@pytest.mark.parametrize("kind", ["span", "trace"])
def test_a_copy_outside_the_callers_scope_is_neither_counted_nor_chosen(
    auth_client,
    saved_ch,
    project,
    other_org_project,
    other_workspace_project,
    kind,
    scope,
):
    foreign = other_org_project if scope == "organization" else other_workspace_project
    entity_id = _seed_in_projects(saved_ch, kind, project, foreign)

    refused = _tag(auth_client, kind, entity_id, ["leak"], project_id=str(foreign.id))

    assert refused.status_code == 404, refused.data
    assert refused.data["message"] == "Project not found"
    assert _saved_rows(saved_ch, entity_id) == []

    # The caller sees one copy, so the id alone is enough.
    assert _tag(auth_client, kind, entity_id, ["a"]).status_code == 200
    assert _saved_projects(saved_ch, entity_id) == [str(project.id)]


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_an_unknown_project_id_is_not_found(auth_client, saved_ch, project, kind):
    entity_id = _seed_in_projects(saved_ch, kind, project)

    response = _tag(auth_client, kind, entity_id, ["a"], project_id=str(uuid4()))

    assert response.status_code == 404, response.data
    assert response.data["message"] == "Project not found"
    assert _saved_rows(saved_ch, entity_id) == []


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_a_deleted_copy_in_another_project_is_not_counted(
    auth_client, saved_ch, project, observe_project, kind
):
    entity_id = _seed_in_projects(saved_ch, kind, project, observe_project)
    _tombstone(saved_ch, kind, observe_project, entity_id)

    response = _tag(auth_client, kind, entity_id, ["a"])

    assert response.status_code == 200, response.data
    assert _saved_projects(saved_ch, entity_id) == [str(project.id)]


def test_a_span_id_in_two_traces_of_one_project_needs_no_project(
    auth_client, saved_ch, project
):
    span_id = _seed_in_projects(saved_ch, "span", project, project)

    assert _tag_span(auth_client, span_id, ["a"]).status_code == 200
    assert _saved_projects(saved_ch, span_id) == [str(project.id)]


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_project_id_never_edits_the_postgres_row_of_another_project(
    auth_client, saved_ch, project, observe_project, observation_span, trace, kind
):
    entity_id, row = _target(kind, "pg", saved_ch, project, observation_span, trace)
    chosen = {"project_id": str(observe_project.id)}

    # The named project does not hold the id yet.
    missing = _tag(auth_client, kind, entity_id, ["a"], **chosen)
    assert missing.status_code == 400, missing.data
    assert _saved_rows(saved_ch, entity_id) == []

    if kind == "span":
        _seed_span(saved_ch, observe_project, entity_id)
    else:
        _seed_trace(saved_ch, observe_project, entity_id, version=10)
    response = _tag(auth_client, kind, entity_id, ["a"], **chosen)

    assert response.status_code == 200, response.data
    assert _saved_projects(saved_ch, entity_id) == [str(observe_project.id)]
    row.refresh_from_db()
    assert row.tags == []


@pytest.mark.parametrize("tags", SHAPES)
@pytest.mark.parametrize("backing", ["collector", "pg"])
@pytest.mark.parametrize("kind", ["span", "trace"])
def test_tags_save_in_either_shape_as_sent(
    auth_client, saved_ch, project, observation_span, trace, kind, backing, tags
):
    entity_id, row = _target(kind, backing, saved_ch, project, observation_span, trace)

    response = _tag(auth_client, kind, entity_id, tags)

    assert response.status_code == 200, response.data
    assert response.data["result"]["tags"] == tags
    assert _stored_tags(saved_ch, entity_id) == [tags]
    if row is not None:
        row.refresh_from_db()
        assert row.tags == tags


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_the_ui_tag_body_saves(auth_client, saved_ch, project, kind):
    # The body AddTagsPopover.jsx and SpanDetailPane.jsx send: tags built by
    # normalizeTag in tagUtils.js, each {name, color} with a palette colour.
    tags = [{"name": "a", "color": UI_COLOR}]
    if kind == "span":
        entity_id = uuid4().hex[:16]
        _seed_span(saved_ch, project, entity_id)
        body = {"span_id": entity_id, "tags": tags}
        response = auth_client.post(SPAN_TAGS_URL, body, format="json")
    else:
        entity_id = str(uuid4())
        _seed_trace(saved_ch, project, entity_id, version=10)
        url = f"/tracer/trace/{entity_id}/tags/"
        response = auth_client.patch(url, {"tags": tags}, format="json")

    assert response.status_code == 200, response.data
    assert [row[2] for row in _saved_rows(saved_ch, entity_id)] == [
        '[{"name": "a", "color": "#7857FC"}]'
    ]


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_tag_names_are_stripped_and_items_keep_their_shape(
    auth_client, saved_ch, project, observation_span, trace, kind
):
    entity_id, _ = _target(
        kind, "collector", saved_ch, project, observation_span, trace
    )
    sent = [" a ", {"color": "#ABC", "name": " b "}]

    response = _tag(auth_client, kind, entity_id, sent)

    assert response.status_code == 200, response.data
    assert response.data["result"]["tags"] == ["a", {"color": "#ABC", "name": "b"}]
    assert [row[2] for row in _saved_rows(saved_ch, entity_id)] == [
        '["a", {"color": "#ABC", "name": "b"}]'
    ]


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_tags_at_the_caps_save(
    auth_client, saved_ch, project, observation_span, trace, kind
):
    entity_id, _ = _target(
        kind, "collector", saved_ch, project, observation_span, trace
    )
    tags = [f"{n:03d}".ljust(MAX_TAG_NAME, "x") for n in range(MAX_TAGS)]

    response = _tag(auth_client, kind, entity_id, tags)

    assert response.status_code == 200, response.data
    assert _stored_tags(saved_ch, entity_id) == [tags]


def test_every_palette_color_and_hex_color_is_accepted():
    colors = (*TAG_PALETTE, "#abc", "#A1B2C3")
    tags = [{"name": f"t{n}", "color": color} for n, color in enumerate(colors)]

    assert normalize_tag_items(tags) == tags


@pytest.mark.parametrize("tags", REFUSED)
@pytest.mark.parametrize("backing", ["collector", "pg"])
@pytest.mark.parametrize("kind", ["span", "trace"])
def test_refused_tags_are_a_400_and_nothing_is_written(
    auth_client, saved_ch, project, observation_span, trace, kind, backing, tags
):
    with pytest.raises(InvalidTagsError) as refused:
        normalize_tag_items(tags)
    entity_id, row = _target(kind, backing, saved_ch, project, observation_span, trace)

    response = _tag(auth_client, kind, entity_id, tags)

    assert response.status_code == 400, response.data
    if kind == "span":
        assert response.data["message"] == str(refused.value)
    else:
        # A field error on ``tags``, from the list field or the view's check.
        assert response.data["message"].startswith("tags: ")
    assert _saved_rows(saved_ch, entity_id) == []
    if row is not None:
        row.refresh_from_db()
        assert row.tags == []


@pytest.mark.parametrize("tags", [["a\ud800"], [{"name": "\udfffb"}]])
def test_a_lone_surrogate_in_a_tag_name_is_refused(tags):
    # A JSON body can carry an unpaired surrogate escape; the test client
    # cannot encode one, so the rule is checked on the validator itself.
    with pytest.raises(InvalidTagsError):
        normalize_tag_items(tags)


def test_an_emoji_sequence_joined_by_zero_width_joiners_is_a_tag_name():
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    assert normalize_tag_items([family, {"name": f"team {family}"}]) == [
        family,
        {"name": f"team {family}"},
    ]


def test_a_zero_width_non_joiner_in_persian_spelling_is_a_tag_name():
    # "mi-khaham": the non-joiner keeps the prefix "mi" apart from the verb.
    persian = "".join(
        map(chr, (0x0645, 0x06CC, 0x200C, 0x062E, 0x0648, 0x0627, 0x0647, 0x0645))
    )
    assert normalize_tag_items([persian]) == [persian]


@pytest.mark.parametrize("region", ["gbeng", "gbsct", "gbwls"])
def test_each_standard_subdivision_flag_is_a_tag_name(region):
    flag = _flag(region)
    pirate = chr(0x1F3F4) + chr(0x200D) + chr(0x2620) + chr(0xFE0F)
    assert normalize_tag_items([flag, f"{flag} fans", f"{pirate} crew"]) == [
        flag,
        f"{flag} fans",
        f"{pirate} crew",
    ]


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_missing_tags_are_refused(
    auth_client, saved_ch, project, observation_span, trace, kind
):
    entity_id, _ = _target(
        kind, "collector", saved_ch, project, observation_span, trace
    )

    response = _tag(auth_client, kind, entity_id, None)

    assert response.status_code == 400, response.data
    assert _saved_rows(saved_ch, entity_id) == []


def test_a_later_clear_wins_when_its_writer_clock_is_an_hour_behind(
    auth_client, saved_ch, project, monkeypatch
):
    span_id = uuid4().hex[:16]
    _seed_span(saved_ch, project, span_id, tags=["ingested"])
    behind = {"by": timedelta(0)}

    class WriterClock(datetime):
        """The writing process's local clock, ``behind["by"]`` slow."""

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - behind["by"]

    monkeypatch.setattr(saved_tags_writer, "datetime", WriterClock)
    versions_sql = (
        "SELECT max(version), argMax(tags, version) FROM saved_tags "
        "WHERE entity_id = %(id)s"
    )

    assert _tag_span(auth_client, span_id, ["a"]).status_code == 200
    ((first_version, _),) = saved_ch.query(
        versions_sql, parameters={"id": span_id}
    ).result_rows
    behind["by"] = timedelta(hours=1)
    assert _tag_span(auth_client, span_id, []).status_code == 200

    ((latest_version, latest_tags),) = saved_ch.query(
        versions_sql, parameters={"id": span_id}
    ).result_rows
    assert latest_tags == "[]"
    assert latest_version > first_version
    assert _overlay(saved_ch, project, "span", span_id, '["ingested"]') == []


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


class _ClocklessConnection:
    def cursor(self):
        raise OperationalError("primary unavailable")


def test_unreadable_version_clock_is_an_error_and_writes_nothing(
    saved_ch, project, monkeypatch
):
    monkeypatch.setattr(
        saved_tags_writer, "connections", {"default": _ClocklessConnection()}
    )

    with pytest.raises(SavedTagsError):
        write_saved_tags(
            project_id=project.id,
            entity_type="span",
            entity_id="clock-down",
            tags=["a"],
            organization_id=project.organization_id,
        )
    assert _saved_rows(saved_ch, "clock-down") == []


def test_span_tags_write_failure_is_an_error_and_keeps_the_postgres_edit(
    auth_client, failing_writer, observation_span
):
    # Postgres is saved first, so a failed saved-tags write loses no edit.
    response = _tag_span(auth_client, observation_span.id, ["kept"])

    assert response.status_code == 500
    observation_span.refresh_from_db()
    assert observation_span.tags == ["kept"]


def test_trace_tags_write_failure_is_an_error_and_keeps_the_postgres_edit(
    auth_client, failing_writer, trace
):
    response = _tag_trace(auth_client, trace.id, ["kept"])

    assert response.status_code == 500
    trace.refresh_from_db()
    assert trace.tags == ["kept"]


# --------------------------------------------------------------------------- #
# Names already stored are exempt from the caps
# --------------------------------------------------------------------------- #
LONG = "L" * 150
# Ingested tags over both caps: 61 names, one of them 150 characters long.
OVER_CAPS = [*(f"t{n:02d}" for n in range(60)), LONG]
COUNT_ERROR = f"at most {MAX_TAGS} tags can be saved"
LENGTH_ERROR = f"a tag name can be at most {MAX_TAG_NAME} characters"


def _never_called():
    raise AssertionError("existing_names was called")


def test_a_stored_long_name_is_exempt_from_the_length_cap():
    tags = normalize_tag_items([LONG, "a"], existing_names=lambda: [LONG])
    assert tags == [LONG, "a"]
    for existing in (lambda: ["other"], None):
        with pytest.raises(InvalidTagsError, match=LENGTH_ERROR):
            normalize_tag_items([LONG], existing_names=existing)


def test_a_list_over_the_count_cap_passes_only_with_distinct_stored_names():
    stored = [f"t{n}" for n in range(60)]
    calls = []

    def existing():
        calls.append(1)
        return [*stored, f" {LONG} "]

    sent = [*stored, {"name": LONG, "color": UI_COLOR}]
    assert normalize_tag_items(sent, existing_names=existing) == sent
    assert calls == [1]
    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items([*stored[:-1], "new"], existing_names=lambda: stored)
    # Padding a list with one stored name is not a stored list.
    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items(["t0"] * (MAX_TAGS + 1), existing_names=lambda: stored)
    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items(list(stored))


def test_a_list_within_the_caps_never_reads_the_stored_names():
    tags = [f"{n:03d}".ljust(MAX_TAG_NAME, "x") for n in range(MAX_TAGS)]

    assert normalize_tag_items(tags, existing_names=_never_called) == tags


def test_a_list_longer_than_the_stored_set_is_refused_before_parsing():
    stored = [f"t{n}" for n in range(60)]
    tags = [*(f"t{n}" for n in range(9_999)), "a\x00b"]

    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items(tags, existing_names=lambda: stored)


@pytest.fixture
def tags_ch(saved_ch, monkeypatch):
    """Point the current-tags reads at the private database too."""
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = saved_ch
    # Only the tags column is read, so no trajectory hydration is involved.
    reader._traj_state = lambda: SimpleNamespace(projects_pointers=False)
    monkeypatch.setattr(current_tags, "get_reader", lambda: nullcontext(reader))
    for module in (current_tags, trace_tags):
        monkeypatch.setattr(
            module, "V2AnalyticsQueryService", lambda: _Analytics(saved_ch)
        )
    return saved_ch


def _seed_over_caps(kind, backing, ch, project, observation_span, trace):
    """``(entity_id, row)`` of an in-scope span or trace carrying OVER_CAPS:
    on the Postgres row for ``backing == "pg"``, else ingested in ClickHouse."""
    if backing == "pg":
        row = observation_span if kind == "span" else trace
        row.tags = list(OVER_CAPS)
        row.save(update_fields=["tags"])
        return str(row.id), row
    if kind == "span":
        entity_id = uuid4().hex[:16]
        _seed_span(ch, project, entity_id, tags=list(OVER_CAPS))
    else:
        entity_id = str(uuid4())
        _seed_trace(ch, project, entity_id, tags=json.dumps(OVER_CAPS), version=10)
    return entity_id, None


def _message(response):
    return response.data["message"]


@pytest.mark.parametrize("edit", ["remove-one", "recolour-one"])
@pytest.mark.parametrize("backing", ["collector", "pg"])
@pytest.mark.parametrize("kind", ["span", "trace"])
def test_an_entity_over_the_caps_stays_editable(
    auth_client, tags_ch, project, observation_span, trace, kind, backing, edit
):
    entity_id, row = _seed_over_caps(
        kind, backing, tags_ch, project, observation_span, trace
    )
    if edit == "remove-one":
        sent = OVER_CAPS[1:]
    else:
        sent = [{"name": OVER_CAPS[0], "color": UI_COLOR}, *OVER_CAPS[1:]]

    response = _tag(auth_client, kind, entity_id, sent)

    assert response.status_code == 200, response.data
    # The stored long name is cut to the cap.
    expected = [*sent[:-1], LONG[:MAX_TAG_NAME]]
    assert _stored_tags(tags_ch, entity_id) == [expected]
    if row is not None:
        row.refresh_from_db()
        assert row.tags == expected


@pytest.mark.parametrize(
    ("added", "error"),
    [
        pytest.param(["new"], COUNT_ERROR, id="one-new-name"),
        pytest.param(["n" * (MAX_TAG_NAME + 1)], COUNT_ERROR, id="new-long-name"),
    ],
)
@pytest.mark.parametrize("backing", ["collector", "pg"])
@pytest.mark.parametrize("kind", ["span", "trace"])
def test_an_entity_over_the_caps_refuses_an_added_name(
    auth_client,
    tags_ch,
    project,
    observation_span,
    trace,
    kind,
    backing,
    added,
    error,
):
    entity_id, row = _seed_over_caps(
        kind, backing, tags_ch, project, observation_span, trace
    )

    response = _tag(auth_client, kind, entity_id, [*OVER_CAPS, *added])

    assert response.status_code == 400, response.data
    assert error in _message(response)
    assert _saved_rows(tags_ch, entity_id) == []
    if row is not None:
        row.refresh_from_db()
        assert row.tags == OVER_CAPS


@pytest.mark.parametrize("backing", ["collector", "pg"])
@pytest.mark.parametrize("kind", ["span", "trace"])
def test_an_added_long_name_is_refused_next_to_a_stored_one(
    auth_client, tags_ch, project, observation_span, trace, kind, backing
):
    entity_id, _ = _seed_over_caps(
        kind, backing, tags_ch, project, observation_span, trace
    )

    response = _tag(auth_client, kind, entity_id, [LONG, "n" * (MAX_TAG_NAME + 1)])

    assert response.status_code == 400, response.data
    assert LENGTH_ERROR in _message(response)
    assert _saved_rows(tags_ch, entity_id) == []


STORED = [f"s{n:02d}" for n in range(60)]


@pytest.mark.parametrize(
    "source", ["traces-row", "root-span", "postgres-row", "saved-row"]
)
def test_each_trace_tag_source_exempts_its_names(
    auth_client, tags_ch, project, trace, source
):
    if source == "postgres-row":
        trace.tags = list(STORED)
        trace.save(update_fields=["tags"])
        trace_id = str(trace.id)
    else:
        trace_id = str(uuid4())
        traces_row = STORED if source == "traces-row" else []
        _seed_trace(tags_ch, project, trace_id, tags=json.dumps(traces_row), version=10)
    if source == "root-span":
        _seed_span(tags_ch, project, uuid4().hex[:16], tags=STORED, trace_id=trace_id)
    if source == "saved-row":
        write_saved_tags(
            project_id=project.id,
            entity_type="trace",
            entity_id=trace_id,
            tags=STORED,
            organization_id=project.organization_id,
        )

    response = _tag_trace(auth_client, trace_id, STORED[1:])

    assert response.status_code == 200, response.data
    assert _overlay(tags_ch, project, "trace", trace_id, "[]") == STORED[1:]


def test_saved_names_replace_the_ingested_ones(
    auth_client, tags_ch, project, monkeypatch
):
    trace_id = str(uuid4())
    saved = [f"saved{n:02d}" for n in range(MAX_TAGS)]
    _seed_trace(tags_ch, project, trace_id, tags=json.dumps(STORED), version=10)
    write_saved_tags(
        project_id=project.id,
        entity_type="trace",
        entity_id=trace_id,
        tags=saved,
        organization_id=project.organization_id,
    )

    both = _tag_trace(auth_client, trace_id, [*saved, *STORED])
    assert both.status_code == 400, both.data
    assert len(_saved_rows(tags_ch, trace_id)) == 1
    assert _tag_trace(auth_client, trace_id, saved).status_code == 200

    def unreadable(*args, **kwargs):
        raise RuntimeError("saved tags unreadable")

    # A failed saved-row read exempts nothing, even names the traces row holds.
    monkeypatch.setattr(current_tags, "_saved_trace_tags", unreadable)
    response = _tag_trace(auth_client, trace_id, STORED[1:])
    assert response.status_code == 400, response.data
    assert COUNT_ERROR in _message(response)


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_stored_names_are_read_in_the_entity_project_only(
    auth_client, tags_ch, project, other_org_project, kind
):
    entity_id = uuid4().hex[:16] if kind == "span" else str(uuid4())
    if kind == "span":
        _seed_span(tags_ch, project, entity_id)
        _seed_span(tags_ch, other_org_project, entity_id, tags=list(OVER_CAPS))
    else:
        _seed_trace(tags_ch, project, entity_id, version=10)
        _seed_trace(
            tags_ch,
            other_org_project,
            entity_id,
            tags=json.dumps(OVER_CAPS),
            version=10,
        )

    response = _tag(auth_client, kind, entity_id, OVER_CAPS[1:])

    assert response.status_code == 400, response.data
    assert _saved_rows(tags_ch, entity_id) == []


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_a_foreign_entity_is_not_found_before_any_stored_name_read(
    auth_client, tags_ch, other_org_project, kind, monkeypatch
):
    calls = []
    view = "observation_span" if kind == "span" else "trace"
    monkeypatch.setattr(
        f"tracer.views.{view}.current_tag_names",
        lambda **kwargs: calls.append(kwargs) or set(OVER_CAPS),
    )
    entity_id = uuid4().hex[:16] if kind == "span" else str(uuid4())
    if kind == "span":
        _seed_span(tags_ch, other_org_project, entity_id, tags=list(OVER_CAPS))
    else:
        _seed_trace(
            tags_ch,
            other_org_project,
            entity_id,
            tags=json.dumps(OVER_CAPS),
            version=10,
        )

    response = _tag(auth_client, kind, entity_id, OVER_CAPS[1:])

    assert response.status_code == 400, response.data
    assert "not found" in _message(response)
    assert calls == []


@pytest.mark.parametrize("kind", ["span", "trace"])
def test_a_failed_tag_source_is_the_cap_error_not_a_server_error(
    auth_client, tags_ch, project, kind, monkeypatch
):
    def unreadable(*args, **kwargs):
        raise RuntimeError("clickhouse unavailable")

    if kind == "span":
        entity_id = uuid4().hex[:16]
        _seed_span(tags_ch, project, entity_id, tags=list(OVER_CAPS))
        monkeypatch.setattr(current_tags, "get_reader", unreadable)
    else:
        entity_id = str(uuid4())
        _seed_trace(tags_ch, project, entity_id, tags=json.dumps(OVER_CAPS), version=10)
        monkeypatch.setattr(current_tags, "read_collector_trace_tags", unreadable)

    response = _tag(auth_client, kind, entity_id, OVER_CAPS[1:])

    assert response.status_code == 400, response.data
    assert COUNT_ERROR in _message(response)
    if kind == "trace":
        assert _message(response).startswith("tags: ")
    assert _saved_rows(tags_ch, entity_id) == []
