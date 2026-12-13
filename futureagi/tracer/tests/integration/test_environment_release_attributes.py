"""Environment and release on real ClickHouse, populated via 039 DEFAULT columns.

Schema 039 computes `environment` and `release` LowCardinality(String) columns
at insert time from a span's own OTEL attributes first and its resource's
attributes second (trimmed, first non-blank wins, with date-typed resource
values converted to text) and indexes them with `idx_environment` (set) and
`idx_release` (bloom_filter). The Observe span, trace and session list filters
and the public metrics group-by read those columns directly so latest-state
collapses stay narrow and skip indexes engage. These cases run that SQL on real
ClickHouse when span writers omit `environment` and `release`.
"""

import json
import uuid
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.public_query.service import metrics_query
from tracer.tests._ch_seed import (
    seed_ch_spans,
    seed_ch_trace_sessions,
    seed_ch_traces,
)
from tracer.tests.integration._seed import _NOW

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.django_db]

_SPAN_LIST_URL = "/tracer/observation-span/list_spans_observe/"
_TRACE_LIST_URL = "/tracer/trace/list_traces_of_session/"
_SESSION_LIST_URL = "/tracer/trace-session/list_sessions/"

_WINDOW_FILTER = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "col_type": "SYSTEM_METRIC",
        "filter_value": [
            (_NOW - timedelta(days=1)).isoformat(),
            (_NOW + timedelta(days=7)).isoformat(),
        ],
    },
}


def _root_span(project_id, minute, *, span_attributes=None, resource_attributes=None):
    """One root span of its own trace, in the shape ``adapter.adapt()`` reads."""
    start = _NOW + timedelta(minutes=minute)
    return {
        "id": str(uuid.uuid4()),
        "trace_id": str(uuid.uuid4()),
        # Each minted span is its own trace and its own session.
        "trace_session_id": str(uuid.uuid4()),
        "project_id": str(project_id),
        "parent_span_id": None,
        "name": "environment-release",
        "observation_type": "llm",
        "status": "OK",
        "start_time": start,
        "end_time": start + timedelta(milliseconds=5),
        "latency_ms": 5,
        "cost": 0.001,
        "span_attributes": span_attributes or {},
        "resource_attributes": resource_attributes or {},
        "created_at": start,
        "updated_at": start,
    }


def _values(tag):
    """The minted values for one test; the date is date-shaped and per test."""
    day = date(2001, 1, 1) + timedelta(days=int(tag, 16) % 9000)
    return {
        "res": f"res-{tag}",
        "span": f"span-{tag}",
        "pad": f"pad-{tag}",
        "renv": f"renv-{tag}",
        "rel": f"rel-{tag}",
        "srel": f"srel-{tag}",
        "prel": f"prel-{tag}",
        "date": day.isoformat(),
    }


def _minted_spans(project_id, v):
    """Five spans whose environment and release read as:

    1 resource-only     environment ``res``, release ``rel``
    2 span-over-res     environment ``span`` and release ``srel`` (the span's
                        keys beat the resource's ``res`` and ``rel``)
    3 padded            environment ``pad`` and release ``prel``, both stored
                        with spaces
    4 resource keys     environment ``renv`` from the resource's bare
                        ``environment`` key, release ``date`` (date-shaped)
    5 unset             environment ``default``, release ``''``
    """
    return [
        _root_span(
            project_id,
            1,
            resource_attributes={
                "service.name": "envrel",
                "deployment.environment": v["res"],
                "service.version": v["rel"],
            },
        ),
        _root_span(
            project_id,
            2,
            span_attributes={"langfuse.environment": v["span"], "release": v["srel"]},
            resource_attributes={
                "deployment.environment": v["res"],
                "service.version": v["rel"],
            },
        ),
        _root_span(
            project_id,
            3,
            span_attributes={
                "deployment.environment.name": f"  {v['pad']}  ",
                "langfuse.release": f"  {v['prel']}  ",
            },
        ),
        _root_span(
            project_id,
            4,
            resource_attributes={
                "environment": v["renv"],
                "service.version": v["date"],
            },
        ),
        _root_span(project_id, 5),
    ]


def _stored_resource_types(ch, spans):
    """What ClickHouse stored for each seeded resource, for failure messages."""
    try:
        return ch._client.execute(
            "SELECT id, JSONAllPathsWithTypes(resource_attrs) FROM spans "
            "WHERE id IN %(ids)s",
            {"ids": tuple(span["id"] for span in spans)},
        )
    except Exception as exc:  # the message must not hide the real failure
        return f"stored types unavailable: {exc!r}"


def _total_rows(body) -> int:
    # Same reading as test_list_endpoints_filter_count._read_total.
    payload = body.get("result", body)
    metadata = payload.get("metadata")
    total = metadata.get("total_rows") if isinstance(metadata, dict) else None
    if total is None:
        total = payload.get("count")
    if total is None:
        table = (
            payload.get("table") or payload.get("data") or payload.get("results") or []
        )
        total = len(table)
    return int(total)


def _seed_traces(ch, spans):
    """Curated ``traces`` and ``trace_sessions`` rows for the minted root spans,
    as the corpus seeder writes them, then the dictionaries the lists read."""
    seed_ch_trace_sessions(
        [
            SimpleNamespace(
                project_id=span["project_id"],
                id=span["trace_session_id"],
                name=f"session-{span['trace_session_id'][:8]}",
                created_at=span["start_time"],
            )
            for span in spans
        ]
    )
    seed_ch_traces(
        [
            {
                "id": span["trace_id"],
                "project_id": span["project_id"],
                "project_version_id": None,
                "name": span["name"],
                "session_id": span["trace_session_id"],
                "external_id": None,
                "tags": "[]",
                "metadata": "{}",
                "input": "",
                "output": "",
                "error": "",
                "error_analysis_status": "PENDING",
                "created_at": span["start_time"],
                "updated_at": span["start_time"],
                "is_deleted": 0,
            }
            for span in spans
        ]
    )
    for dictionary in ("trace_dict", "trace_sessions_dict"):
        ch.command(f"SYSTEM RELOAD DICTIONARY {dictionary}")


def _env_release_filters(column, value):
    return [
        {
            "column_id": column,
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": value,
            },
        },
        _WINDOW_FILTER,
    ]


@pytest.mark.parametrize(
    ("column", "value_name"),
    [
        ("environment", "res"),
        ("environment", "span"),
        ("environment", "pad"),
        ("environment", "renv"),
        ("release", "rel"),
        ("release", "srel"),
        ("release", "prel"),
        ("release", "date"),
    ],
)
def test_observe_span_list_filters_environment_and_release_from_attributes(
    ch_schema, auth_client, seeded_corpus, ch_routes_on, column, value_name
):
    values = _values(uuid.uuid4().hex[:10])
    spans = _minted_spans(seeded_corpus.project.id, values)
    seed_ch_spans(spans)
    filters = [
        {
            "column_id": column,
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": values[value_name],
            },
        },
        _WINDOW_FILTER,
    ]

    resp = auth_client.get(
        _SPAN_LIST_URL,
        {
            "project_id": str(seeded_corpus.project.id),
            "page_number": 0,
            "page_size": 100,
            "filters": json.dumps(filters),
        },
    )

    assert resp.status_code == 200, getattr(resp, "content", resp)
    # Exactly one minted span reads as each value. ``res`` and ``rel`` also sit
    # on the second span's resource, where the span's own keys win.
    assert _total_rows(resp.data) == 1, _stored_resource_types(ch_schema, spans)


@pytest.mark.parametrize(
    ("column", "value_name"),
    [
        ("environment", "res"),
        ("environment", "span"),
        ("release", "rel"),
        ("release", "date"),
    ],
)
def test_observe_trace_list_filters_environment_and_release_from_attributes(
    ch_schema, auth_client, seeded_corpus, ch_routes_on, column, value_name
):
    # The Observe environment picker filters the trace list: a trace matches
    # when one of its spans reads as the value. Each minted span is its own
    # trace, so exactly one trace matches each value.
    values = _values(uuid.uuid4().hex[:10])
    spans = _minted_spans(seeded_corpus.project.id, values)
    seed_ch_spans(spans)
    _seed_traces(ch_schema, spans)

    resp = auth_client.get(
        _TRACE_LIST_URL,
        {
            "project_id": str(seeded_corpus.project.id),
            "page_number": 0,
            "page_size": 100,
            "filters": json.dumps(_env_release_filters(column, values[value_name])),
        },
    )

    assert resp.status_code == 200, getattr(resp, "content", resp)
    assert _total_rows(resp.data) == 1, _stored_resource_types(ch_schema, spans)


@pytest.mark.parametrize(
    ("column", "value_name"),
    [
        ("environment", "res"),
        ("environment", "span"),
        ("release", "rel"),
    ],
)
def test_observe_session_list_filters_environment_and_release_from_attributes(
    ch_schema, auth_client, seeded_corpus, ch_routes_on, column, value_name
):
    # Each minted span is its own session, so exactly one session matches.
    values = _values(uuid.uuid4().hex[:10])
    spans = _minted_spans(seeded_corpus.project.id, values)
    seed_ch_spans(spans)
    _seed_traces(ch_schema, spans)

    resp = auth_client.get(
        _SESSION_LIST_URL,
        {
            "project_id": str(seeded_corpus.project.id),
            "page_number": 0,
            "page_size": 100,
            "filters": json.dumps(_env_release_filters(column, values[value_name])),
        },
    )

    assert resp.status_code == 200, getattr(resp, "content", resp)
    assert _total_rows(resp.data) == 1, _stored_resource_types(ch_schema, spans)


@pytest.fixture
def isolated_project(seeded_corpus):
    """A project holding only the spans a test mints, so negative filters have
    an exact expected count."""
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.no_workspace_objects.create(
        name=f"envrel-{uuid.uuid4().hex[:8]}",
        organization=seeded_corpus.organization,
        workspace=seeded_corpus.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


@pytest.mark.parametrize(
    ("column", "op", "value_name", "expected"),
    [
        # Five spans read as res, span, pad, renv and "default" (unset).
        ("environment", "not_equals", "res", 4),
        ("environment", "is_null", None, 1),
        ("environment", "is_not_null", None, 4),
        # Five spans read as rel, srel, prel, date and "" (unset).
        ("release", "not_equals", "rel", 4),
        ("release", "is_null", None, 1),
    ],
)
def test_observe_span_list_negative_and_null_environment_release_filters(
    ch_schema,
    auth_client,
    isolated_project,
    ch_routes_on,
    column,
    op,
    value_name,
    expected,
):
    values = _values(uuid.uuid4().hex[:10])
    spans = _minted_spans(isolated_project.id, values)
    seed_ch_spans(spans)
    leaf = {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": values[value_name] if value_name else None,
        },
    }

    resp = auth_client.get(
        _SPAN_LIST_URL,
        {
            "project_id": str(isolated_project.id),
            "page_number": 0,
            "page_size": 100,
            "filters": json.dumps([leaf, _WINDOW_FILTER]),
        },
    )

    assert resp.status_code == 200, getattr(resp, "content", resp)
    assert _total_rows(resp.data) == expected, _stored_resource_types(ch_schema, spans)


@pytest.mark.parametrize(
    ("group_by", "expected"),
    [
        (
            "environment",
            {"res": 1, "span": 1, "pad": 1, "renv": 1, "default": 1},
        ),
        ("release", {"rel": 1, "srel": 1, "prel": 1, "date": 1, None: 1}),
    ],
)
def test_public_metrics_groups_environment_and_release_from_attributes(
    ch_schema, group_by, expected
):
    values = _values(uuid.uuid4().hex[:10])
    project = SimpleNamespace(id=uuid.uuid4())
    spans = _minted_spans(project.id, values)
    seed_ch_spans(spans)

    page = metrics_query(
        project,
        start_time=_NOW,
        end_time=_NOW + timedelta(hours=1),
        interval="none",
        group_by=group_by,
        metrics=["span_count"],
        limit=10,
    )

    counts = {
        series["group"]: sum(point["span_count"] for point in series["points"])
        for series in page.data
    }
    want = {
        values.get(key, key) if key is not None else None: count
        for key, count in expected.items()
    }
    assert counts == want, _stored_resource_types(ch_schema, spans)
    assert page.has_more is False
