"""The Observe graph split by skill version, on a real server.

Every number is worked out by hand from the spans below. The published versions
come from PostgreSQL in production and are given here.

    pytest --noconftest tracer/services/trajectdb/tests/test_skill_graph_live.py
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb import skill_graph
from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb
from tracer.services.trajectdb.query_builders.trace_skills import (
    UnsupportedFilterShapeError,
)
from tracer.services.trajectdb.writers.adapter import span_row

DAY = datetime(2026, 12, 1, tzinfo=UTC)
H, M = timedelta(hours=1), timedelta(minutes=1)


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"skill-graph/{name}"))


MINE, THEIRS = uid("mine"), uid("theirs")
REFUND, SEARCH = uid("refund"), uid("search")
R1, R2, S1 = uid("refund-1"), uid("refund-2"), uid("search-1")
PUBLISHED = {
    R1: (REFUND, R1, "sha256:r1"),
    R2: (REFUND, R2, "sha256:r2"),
    S1: (SEARCH, S1, "sha256:s1"),
}
LABELS = {R1: "Refund v1", R2: "Refund v2", S1: "Search v1"}


def span(trace, name, at, project=MINE, **fields):
    row = {
        "project_id": project,
        "trace_id": uid(trace),
        "id": f"{trace}-{name}",
        "name": name,
        "observation_type": "chain",
        "status": "OK",
        "latency_ms": 10,
        "parent_span_id": None if name == "root" else f"{trace}-root",
        **fields,
    }
    at_end = at + timedelta(milliseconds=row["latency_ms"])
    row.update(start_time=at, end_time=at_end, created_at=at, updated_at=at)
    return span_row(row, ingested_at_ns=int((DAY + 3 * 24 * H).timestamp()) * 10**9)


def load(trace, version, at, project=MINE, key="load", identity=None, **attributes):
    skill, version, digest = identity or PUBLISHED[version]
    return span(
        trace,
        key,
        at,
        project,
        observation_type="tool",
        span_attributes={
            "fi.skill.id": skill,
            "fi.skill.version_id": version,
            "fi.skill.digest": digest,
            "fi.skill.load.evidence": "delivered",
            "gen_ai.agent.name": "Planner",
            **attributes,
        },
    ) | {"name": "skill.load"}


@pytest.fixture(scope="module")
def store():
    with trajectdb("skill-graph") as db:
        rows = [
            # Hour 1. Refund v1 alone: 100 ms, $1 + $2, 15 tokens.
            span("a", "root", DAY + H, latency_ms=100, cost=1.0),
            load("a", R1, DAY + H + M),
            span("a", "llm", DAY + H + 2 * M, cost=2.0, prompt_tokens=10, completion_tokens=5),
            # Refund v1 and Search v1 in one trace: it counts in both.
            span("b", "root", DAY + H, latency_ms=300, cost=5.0),
            load("b", R1, DAY + H + M),
            # A second batch of the same load is the same load.
            load("b", R1, DAY + H + 9 * M, key="batch"),
            load("b", S1, DAY + H + 2 * M, key="load-2"),
            # Refund v2, and the request failed. A failed child alone is no failure.
            span("c", "root", DAY + H, latency_ms=700, status="ERROR"),
            load("c", R2, DAY + H),
            # Hour 3. The root lies before the window and counts whole.
            span("d", "root", DAY - H, latency_ms=900, cost=4.0),
            load("d", R1, DAY + 3 * H),
            span("d", "child", DAY + 3 * H, status="ERROR"),
            # No root arrived.
            load("e", R2, DAY + 3 * H),
            # Not a load of a published version: other bytes, or no load at all.
            span("f", "root", DAY + H, cost=50.0),
            load("f", R1, DAY + H, identity=(REFUND, R1, "sha256:other")),
            span("g", "root", DAY + H, cost=70.0),
            # Outside the window.
            span("h", "root", DAY + 30 * H, cost=90.0),
            load("h", R1, DAY + 30 * H),
            # Another project, with the same trace and the same skill.
            span("a", "root", DAY + H, THEIRS, latency_ms=9000, cost=1000.0),
            load("a", R1, DAY + H, THEIRS),
        ]
        db.insert_rows("spans", rows)
        yield db


@pytest.fixture(autouse=True)
def outside(monkeypatch):
    """PostgreSQL and the cache."""
    kept: dict = {}

    class Cache:
        get = staticmethod(kept.get)

        @staticmethod
        def set(key, value, timeout):
            kept[key] = value

    monkeypatch.setattr(skill_graph, "cache", Cache)
    monkeypatch.setattr(
        skill_graph, "published_versions", lambda _: (list(PUBLISHED.values()), LABELS)
    )
    return kept


def skill(column, value, op="equals", group=0):
    return {
        "column_id": f"skill.{column}",
        "group": group,
        "filter_config": {
            "col_type": "SKILL",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def between(start, end):
    return {
        "column_id": "start_time",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


WINDOW = between(DAY, DAY + 4 * H)


def graph(store, metric="traffic", *filters, project=MINE, window=WINDOW, **options):
    return skill_graph.fetch_skill_version_graph(
        **{
            "analytics": store,
            "project_id": project,
            "organization_id": uid("org"),
            "workspace_id": uid("workspace"),
            "filters": [window, *filters],
            "interval": "hour",
            "metric_id": metric,
            "timeout_ms": 30_000,
            "refresh": True,
            **options,
        }
    )


def drawn(response):
    """``{version: {hour: value}}`` of the buckets that hold a trace."""
    return {
        series["version_id"]: {
            datetime.fromisoformat(point["timestamp"]).hour: point["value"]
            for point in series["data"]
            if point["traces"]
        }
        for series in response["series"]
    }


@pytest.mark.parametrize(
    "metric, expected",
    [
        ("traffic", {R1: {1: 2, 3: 1}, S1: {1: 1}, R2: {1: 1, 3: 1}}),
        ("cost", {R1: {1: 4.0, 3: 4.0}, S1: {1: 5.0}, R2: {1: 0.0, 3: 0.0}}),
        ("tokens", {R1: {1: 7.5, 3: 0.0}, S1: {1: 0.0}, R2: {1: 0.0, 3: 0.0}}),
        ("total_tokens", {R1: {1: 7.5, 3: 0.0}, S1: {1: 0.0}, R2: {1: 0.0, 3: 0.0}}),
        ("latency", {R1: {1: 300, 3: 900}, S1: {1: 300}, R2: {1: 700, 3: None}}),
        ("error_rate", {R1: {1: 0, 3: 0}, S1: {1: 0}, R2: {1: 100, 3: None}}),
    ],
)
def test_each_version_is_a_series_of_its_own(store, metric, expected):
    assert drawn(graph(store, metric)) == expected


def test_the_response_has_the_shape_of_the_graph_it_replaces(store):
    response = graph(store, "error_rate")
    series = {one["version_id"]: one for one in response.pop("series")}
    assert response == {
        "metric_name": "Failed requests (%)",
        "metric_statistic": "percentage",
        "data": [],
        "split_by": "skill_version",
        "totals_note": "cohorts overlap; not additive",
        "query_complete": True,
        "query_exact": True,
        "query_sampled": False,
        "query_status": "complete",
        "query_provenance": "bounded_candidates",
    }
    assert {key: one["label"] for key, one in series.items()} == LABELS
    # One point for each hour of the window, also where there is nothing.
    empty = {"value": None, "primary_traffic": 0, "traces": 0, "incomplete": 0}
    assert series[R2]["data"] == [
        {"timestamp": "2026-12-01T00:00:00+00:00", **empty},
        {
            "timestamp": "2026-12-01T01:00:00+00:00",
            "value": 100,
            "primary_traffic": 1,
            "traces": 1,
            "incomplete": 0,
        },
        {"timestamp": "2026-12-01T02:00:00+00:00", **empty},
        {
            "timestamp": "2026-12-01T03:00:00+00:00",
            "value": None,
            "primary_traffic": 1,
            "traces": 1,
            "incomplete": 1,
        },
    ]
    assert graph(store, "traffic")["series"][0]["data"][0]["value"] == 0


def test_the_response_passes_the_public_serializer(store):
    from tracer.serializers.filters import ObserveGraphDataResponseSerializer

    body = {"status": True, "result": graph(store, "cost")}
    serializer = ObserveGraphDataResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize(
    "filters, expected",
    [
        # Trace b loaded Search as well, which was not asked for.
        ([skill("version_id", R1)], {R1: {1: 2, 3: 1}}),
        ([skill("id", REFUND)], {R1: {1: 2, 3: 1}, R2: {1: 1, 3: 1}}),
        ([skill("version_id", [R1, S1], "in")], {R1: {1: 2, 3: 1}, S1: {1: 1}}),
        # Two groups: traces with both, and a series for each.
        ([skill("version_id", R1), skill("version_id", S1, group=1)], {R1: {1: 1}, S1: {1: 1}}),
        # An exclusion is of traces.
        ([skill("version_id", S1, "not_equals")], {R1: {1: 1, 3: 1}, R2: {1: 1, 3: 1}}),
        ([skill("version_id", R1), skill("root_status", "error")], {}),
        ([skill("version_id", R2), skill("root_status", "error")], {R2: {1: 1}}),
        ([skill("agent", "Nobody")], {}),
        ([skill("version_id", uid("unknown"))], {}),
        ([skill("load_result", "failed")], {}),
        # A filter that is not of a skill holds of the trace.
        ([{"column_id": "status", "filter_config": {"filter_type": "text", "filter_op": "equals", "filter_value": "ERROR"}}], {R2: {1: 1}}),
    ],
)  # fmt: skip
def test_filters_choose_the_loads_and_the_traces(store, filters, expected):
    assert drawn(graph(store, "traffic", *filters)) == expected


def test_a_topic_is_read_as_its_units(store, monkeypatch):
    from tracer.services.topics import observe_filter

    topic = {
        "column_id": observe_filter.TOPIC_FILTER_COL,
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "a-topic",
        },
    }
    units = {
        "column_id": "trace_id",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": [uid("a"), uid("c")],
        },
    }
    asked = []

    def of_the_topic(project_id, filters):
        assert project_id == MINE
        return [units if item == topic else item for item in filters]

    monkeypatch.setattr(
        observe_filter, "refuse_too_large", lambda project, _: asked.append(project)
    )
    monkeypatch.setattr(observe_filter, "with_topic_units", of_the_topic)
    assert drawn(graph(store, "traffic", topic)) == {R1: {1: 1}, R2: {1: 1}}
    assert asked == [MINE]

    def too_large(*_):
        raise observe_filter.TopicTooLarge

    monkeypatch.setattr(observe_filter, "refuse_too_large", too_large)
    with pytest.raises(observe_filter.TopicTooLarge):
        graph(store, "traffic", topic)


def test_another_project_has_its_own_graph(store):
    assert drawn(graph(store, "cost", project=THEIRS)) == {R1: {1: 1000.0}}
    assert graph(store, "cost", project=uid("nobody"))["series"] == []


def test_a_root_days_before_its_load_is_incomplete_but_costs_whole(store):
    """The one thing the bound on the root lookup changes."""
    at = DAY + 80 * H
    rows = [load("far", R1, at), span("far", "root", at - 60 * H, cost=3.0, latency_ms=5)]
    store.insert_rows("spans", rows)
    window = between(at - H, at + H)
    [series] = graph(store, "cost", window=window)["series"]
    [point] = [point for point in series["data"] if point["traces"]]
    assert (point["value"], point["incomplete"]) == (3.0, 1)
    assert drawn(graph(store, "latency", window=window)) == {R1: {at.hour: None}}


def test_a_denied_way_of_loading_is_no_load(store, monkeypatch):
    from django.conf import settings

    via = {"fi.skill.load.via": "host.codex"}
    store.insert_rows("spans", [load("z", R1, DAY + 50 * H, **via)])
    window = between(DAY + 49 * H, DAY + 51 * H)
    monkeypatch.setattr(settings, "SKILLS_LOAD_VIA_DENYLIST", {})
    assert drawn(graph(store, window=window)) == {R1: {2: 1}}
    monkeypatch.setattr(settings, "SKILLS_LOAD_VIA_DENYLIST", {"*": ["host.codex"]})
    assert graph(store, window=window)["series"] == []


def test_too_many_series_are_refused_and_not_cut(store, monkeypatch):
    monkeypatch.setattr(skill_graph, "MAX_SERIES", 2)
    with pytest.raises(ReadDeadlineExceeded):
        graph(store)


def test_a_metric_without_a_meaning_for_whole_traces_is_refused(store):
    with pytest.raises(UnsupportedFilterShapeError):
        graph(store, "prompt_tokens")


def test_a_graph_is_kept_for_its_own_request_only(store, outside, monkeypatch):
    from django.conf import settings

    first = graph(store, refresh=False)
    assert list(outside.values()) == [first]
    outside[next(iter(outside))] = {"kept": True}
    assert graph(store, refresh=False) == {"kept": True}
    assert graph(store, "cost", refresh=False)["series"]
    monkeypatch.setattr(settings, "SKILLS_LOAD_VIA_DENYLIST", {"*": ["host.codex"]})
    assert graph(store, refresh=False)["series"]


def test_no_published_version_means_no_series(store, monkeypatch):
    monkeypatch.setattr(skill_graph, "published_versions", lambda _: ([], {}))
    assert graph(store)["series"] == []
