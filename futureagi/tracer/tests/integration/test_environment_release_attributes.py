"""Environment and release on real ClickHouse, read from the OTEL attributes.

The span writers derive a span's environment and release from its own
attributes first and its resource's attributes second, trimmed, first
non-blank value wins (``extract_environment`` / ``extract_release``). The
Observe span list filter and the public metrics group-by read the same values
straight from ``attrs_string`` and ``resource_attrs``, through the latest-state
collapse that packs those columns into the winner tuple. These cases run that
SQL on ClickHouse, including a value only the resource carries.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from tracer.services.public_query.service import metrics_query
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.integration._seed import _NOW

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.django_db]

_SPAN_LIST_URL = "/tracer/observation-span/list_spans_observe/"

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
        "id": f"envrel-{uuid.uuid4().hex}",
        "trace_id": f"envrel-trace-{uuid.uuid4().hex}",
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


def _minted_spans(project_id, tag):
    """Four spans whose environment and release the writers would derive as:

    resource-only   environment ``res-<tag>``, release ``rel-<tag>``
    span-over-res   environment ``span-<tag>`` (the span's key beats the
                    resource's ``res-<tag>``), release ``''``
    padded          environment ``pad-<tag>`` (stored with spaces), release ``''``
    unset           environment ``default``, release ``''``
    """
    return [
        _root_span(
            project_id,
            1,
            resource_attributes={
                "service.name": "envrel",
                "deployment.environment": f"res-{tag}",
                "service.version": f"rel-{tag}",
            },
        ),
        _root_span(
            project_id,
            2,
            span_attributes={"langfuse.environment": f"span-{tag}"},
            resource_attributes={"deployment.environment": f"res-{tag}"},
        ),
        _root_span(
            project_id,
            3,
            span_attributes={"deployment.environment.name": f"  pad-{tag}  "},
        ),
        _root_span(project_id, 4),
    ]


def _total_rows(body) -> int:
    payload = body.get("result", body)
    metadata = payload.get("metadata")
    assert isinstance(metadata, dict) and "total_rows" in metadata, body
    return int(metadata["total_rows"])


@pytest.mark.parametrize(
    ("column", "value_prefix"),
    [
        ("environment", "res"),
        ("environment", "span"),
        ("environment", "pad"),
        ("release", "rel"),
    ],
)
def test_observe_span_list_filters_environment_and_release_from_attributes(
    ch_schema, auth_client, seeded_corpus, ch_routes_on, column, value_prefix
):
    tag = uuid.uuid4().hex[:10]
    seed_ch_spans(_minted_spans(seeded_corpus.project.id, tag))
    filters = [
        {
            "column_id": column,
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": f"{value_prefix}-{tag}",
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
    # Exactly one minted span carries each value. ``res-<tag>`` also sits on
    # the second span's resource, where the span's own key wins.
    assert _total_rows(resp.data) == 1


@pytest.mark.parametrize(
    ("group_by", "expected"),
    [
        (
            "environment",
            {"res-{tag}": 1, "span-{tag}": 1, "pad-{tag}": 1, "default": 1},
        ),
        ("release", {"rel-{tag}": 1, None: 3}),
    ],
)
def test_public_metrics_groups_environment_and_release_from_attributes(
    ch_schema, group_by, expected
):
    tag = uuid.uuid4().hex[:10]
    project = SimpleNamespace(id=uuid.uuid4())
    seed_ch_spans(_minted_spans(project.id, tag))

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
    assert counts == {
        (key.format(tag=tag) if key is not None else None): count
        for key, count in expected.items()
    }
    assert page.has_more is False
