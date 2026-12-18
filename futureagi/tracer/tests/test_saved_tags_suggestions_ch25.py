"""Saved tags in tag suggestions and shared trace links.

A private ClickHouse database gets the complete v2 schema, so the suggestion
selector and the shared-link overlay run against real tables.
"""

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse.filter_value_reads import (
    read_span_system_filter_value_cursor_page,
    read_span_system_filter_values,
)
from tracer.services.clickhouse.v2 import saved_tags_writer
from tracer.services.clickhouse.v2.saved_tags_guard import clear_saved_tags_table_cache
from tracer.services.clickhouse.v2.saved_tags_writer import write_saved_tags
from tracer.tests._ch_seed import _TRACES_COLUMNS, seed_ch_spans
from tracer.views import shared_link

pytestmark = pytest.mark.django_db

# The clock the tests read against is taken per test (the autouse fixture
# below), never at import: a shard imports this file minutes before it runs it,
# and the saved tags are stamped with the clock at the moment of the write.
NOW = datetime.now(UTC)
START = NOW - timedelta(hours=1)
IMPORTED_NOW = NOW


@pytest.fixture(autouse=True)
def _clock_for_this_test(monkeypatch):
    """NOW and START as of this test, not of the import."""
    now = datetime.now(UTC)
    monkeypatch.setattr(sys.modules[__name__], "NOW", now)
    monkeypatch.setattr(sys.modules[__name__], "START", now - timedelta(hours=1))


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

    with _ch_test_owned_database("test_saved_tags_suggest_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def saved_ch(ch, monkeypatch):
    """Point the writer at the private database."""
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: ch)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    return ch


@pytest.fixture
def other_project(db, organization):
    return Project.objects.create(
        name="Other Project",
        organization=organization,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


class _Analytics:
    """The query executor the readers take, backed by the private database."""

    def __init__(self, client):
        self.client = client

    def execute_ch_query(self, query, params=None, **_kwargs):
        result = self.client.query(query, parameters=params or {})
        return SimpleNamespace(data=list(result.named_results()))


@pytest.fixture
def analytics(saved_ch, monkeypatch):
    executor = _Analytics(saved_ch)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: executor,
    )
    return executor


def _seed_span(ch, project, span_id, *, tags=None, trace_id=None):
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
                "created_at": START,
                "updated_at": START,
                "tags": tags or [],
            }
        ],
        client=ch,
        version_from_created_at=True,
    )


def _seed_trace(ch, project, trace_id, *, tags="[]"):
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
                10,
            )
        ],
        column_names=[*_TRACES_COLUMNS, "_version"],
    )


def _save(project, entity_type, entity_id, tags):
    write_saved_tags(
        project_id=project.id,
        entity_type=entity_type,
        entity_id=entity_id,
        tags=tags,
        organization_id=project.organization_id,
    )


def _suggestions(analytics, project):
    return read_span_system_filter_values(
        analytics,
        project_ids=[str(project.id)],
        metric_name="tag",
        now=NOW + timedelta(minutes=5),
    ).values


def test_suggestions_offer_tags_saved_on_collector_only_span_and_trace(
    analytics, project
):
    span_id, trace_id = uuid4().hex[:16], str(uuid4())
    _seed_span(analytics.client, project, span_id)
    _seed_trace(analytics.client, project, trace_id)
    assert _suggestions(analytics, project) == ()

    _save(project, "span", span_id, ["span-tag"])
    _save(project, "trace", trace_id, ["trace-tag"])

    assert _suggestions(analytics, project) == ("span-tag", "trace-tag")


def test_suggestions_union_ingested_span_and_trace_tags(analytics, project):
    _seed_span(analytics.client, project, uuid4().hex[:16], tags=["from-span"])
    _seed_trace(analytics.client, project, str(uuid4()), tags='["from-trace"]')

    assert _suggestions(analytics, project) == ("from-span", "from-trace")


def test_saved_tags_replace_ingested_and_removed_tags_drop_out(analytics, project):
    span_id, trace_id = uuid4().hex[:16], str(uuid4())
    _seed_span(analytics.client, project, span_id, tags=["old-span"])
    _seed_trace(analytics.client, project, trace_id, tags='["old-trace"]')
    assert _suggestions(analytics, project) == ("old-span", "old-trace")

    _save(project, "span", span_id, ["new-span"])
    _save(project, "trace", trace_id, ["old-trace", "kept"])
    assert _suggestions(analytics, project) == ("kept", "new-span", "old-trace")

    _save(project, "span", span_id, [])
    _save(project, "trace", trace_id, [])
    assert _suggestions(analytics, project) == ()


def test_suggestions_offer_the_name_of_an_object_tag(analytics, project):
    span_id, trace_id = uuid4().hex[:16], str(uuid4())
    _seed_span(analytics.client, project, span_id)
    _seed_trace(analytics.client, project, trace_id)

    _save(project, "span", span_id, [{"name": "styled", "color": "#ff0000"}])
    _save(project, "trace", trace_id, ["plain", {"name": "styled"}])

    assert _suggestions(analytics, project) == ("plain", "styled")


def test_a_tag_stays_while_another_entity_still_carries_it(analytics, project):
    first, second = uuid4().hex[:16], uuid4().hex[:16]
    _seed_span(analytics.client, project, first, tags=["shared"])
    _seed_span(analytics.client, project, second, tags=["shared"])

    _save(project, "span", first, [])

    assert _suggestions(analytics, project) == ("shared",)


def test_suggestions_are_scoped_to_the_project(analytics, project, other_project):
    _save(project, "span", uuid4().hex[:16], ["mine"])
    _save(other_project, "span", uuid4().hex[:16], ["theirs"])

    assert _suggestions(analytics, project) == ("mine",)


def test_saved_tags_outside_the_lookback_window_are_not_offered(analytics, project):
    _save(project, "span", uuid4().hex[:16], ["recent"])

    read = read_span_system_filter_values(
        analytics,
        project_ids=[str(project.id)],
        metric_name="tag",
        lookback_days=1,
        now=NOW + timedelta(days=30),
    )

    assert read.values == ()


def test_cursor_page_offers_saved_tags(analytics, project):
    span_id = uuid4().hex[:16]
    _seed_span(analytics.client, project, span_id, tags=["old"])
    _save(project, "span", span_id, ["new"])

    page = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[str(project.id)],
        metric_name="tag",
        page_size=10,
        window_start=NOW - timedelta(days=7),
        window_end=NOW + timedelta(minutes=5),
    )

    assert page.values == ("new",)


def test_shared_link_shows_saved_tags(analytics, project):
    trace_id = str(uuid4())
    saved_id, cleared_id, plain_id = (uuid4().hex[:16] for _ in range(3))
    _save(project, "span", saved_id, ["saved"])
    _save(project, "span", cleared_id, [])
    _save(project, "trace", trace_id, ["trace-saved"])
    spans = [
        {"id": saved_id, "tags": ["ingested"]},
        {"id": cleared_id, "tags": ["ingested"]},
        {"id": plain_id, "tags": ["ingested"]},
    ]

    trace_tags = shared_link._apply_saved_shared_tags(trace_id, project.id, spans)

    assert trace_tags == ["trace-saved"]
    assert [span["tags"] for span in spans] == [["saved"], [], ["ingested"]]


def test_shared_link_without_saved_tags_keeps_ingested_tags(analytics, project):
    spans = [{"id": uuid4().hex[:16], "tags": ["ingested"]}]

    trace_tags = shared_link._apply_saved_shared_tags(str(uuid4()), project.id, spans)

    assert trace_tags is None
    assert spans[0]["tags"] == ["ingested"]


def test_the_clock_is_taken_per_test_not_at_import():
    # A shard runs this file minutes after importing it; the saved tags are
    # stamped at the write, so the read window must end after this test began.
    assert NOW > IMPORTED_NOW
    assert datetime.now(UTC) - NOW < timedelta(minutes=1)
