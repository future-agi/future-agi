"""End-to-end backend tests for Observe environment and release filters.

Covers:
1. Property catalog (`source_adapters._SYSTEM_PROPERTY_SPECS`) and dashboard
   metrics catalog (`dashboard_metrics_catalog.build_metrics_catalog`).
2. The filter's picker (whole and page by page), the trace list and a dashboard
   over the same spans of two projects: the values resolved from the span's
   attributes or its resource, without deleted spans and without the other
   project's.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from tracer.models.project import Project
from tracer.services.dashboard_metrics_catalog import build_metrics_catalog
from tracer.services.property_catalog.models import PropertyRole
from tracer.services.property_catalog.source_adapters import (
    canonical_system_definitions,
    system_property_value_adapter,
)
from tracer.services.topics import scope
from tracer.services.trajectdb.filter_value_reads import (
    read_span_system_filter_value_cursor_page,
    read_span_system_filter_values,
)
from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tests._tdb_seed import seed_spans

BASE_TIME = datetime(2026, 12, 17, 0, 0, 0, tzinfo=UTC)


@pytest.mark.unit
def test_property_catalog_and_dashboard_metrics_catalog_include_environment_and_release():
    defs_by_id = {item.property_id: item for item in canonical_system_definitions()}
    for source in ("traces", "spans"):
        for name, label in (("environment", "Environment"), ("release", "Release")):
            prop_id = f"system_attribute:{source}:{name}"
            assert prop_id in defs_by_id
            definition = defs_by_id[prop_id]
            assert definition.display_name == label
            assert definition.value_type == "string"
            assert definition.role == PropertyRole.DIMENSION
            assert system_property_value_adapter(source, name) is not None

    catalog = build_metrics_catalog(
        workspace=SimpleNamespace(id=UUID(int=1), organization_id=UUID(int=2)),
        include_custom_attributes=False,
        category="system_metric",
        source="traces",
        _resolved_project_scope=([], False),
    )
    by_name = {entry["name"]: entry for entry in catalog}
    assert by_name["environment"]["display_name"] == "Environment"
    assert by_name["environment"]["category"] == "system_metric"
    assert by_name["environment"]["type"] == "string"
    assert (
        by_name["environment"]["property_id"] == "system_attribute:traces:environment"
    )
    assert by_name["release"]["display_name"] == "Release"
    assert by_name["release"]["category"] == "system_metric"
    assert by_name["release"]["type"] == "string"
    assert by_name["release"]["property_id"] == "system_attribute:traces:release"


ENTERPRISE = {"customer.tier": "enterprise"}
# How many traces, their span attributes and their resource.
_GROUPS = {
    "prod": (8, {**ENTERPRISE, "environment": "prod", "release": "v2.1.0"}, {}),
    "staging": (
        6,
        {
            **ENTERPRISE,
            "deployment.environment.name": "staging",
            "service.version": "v2.2.0",
        },
        {},
    ),
    "canary": (
        5,
        {},
        {"deployment.environment": "canary", "langfuse.release": "r-2026.12"},
    ),
    "default": (3, {}, {}),
    "deleted-env": (2, {"environment": "deleted-env", "release": "deleted-rel"}, {}),
}


@pytest.fixture
def traces(observe_project):
    """The trace ids by environment, beside a project with values of its own."""
    other = Project.objects.create(
        name="Other Observe Project",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    ids: dict[str, set[str]] = {}
    rows = []

    def add(project, name, count, attributes, resource):
        for _ in range(count):
            trace = str(uuid4())
            ids.setdefault(name, set()).add(trace)
            at = BASE_TIME + timedelta(seconds=len(rows))
            rows.append(
                {
                    "project_id": str(project.id),
                    "trace_id": trace,
                    "id": f"{trace}-root",
                    "name": "root",
                    "observation_type": "llm",
                    "status": "OK",
                    "start_time": at,
                    "end_time": at,
                    "span_attributes": attributes,
                    "resource_attributes": resource,
                }
            )

    for name, (count, attributes, resource) in _GROUPS.items():
        add(observe_project, name, count, attributes, resource)
    foreign = {"environment": "other-env", "release": "other-rel", **ENTERPRISE}
    add(other, "other-env", 4, foreign, {})
    seed_spans(rows)
    delete_spans(
        [
            (str(observe_project.id), trace, f"{trace}-root")
            for trace in ids["deleted-env"]
        ]
    )
    return ids


@pytest.mark.django_db
def test_the_picker_offers_the_values_of_the_live_spans(observe_project, traces):
    def whole(name):
        return read_span_system_filter_values(
            None,
            project_ids=[str(observe_project.id)],
            metric_name=name,
            now=BASE_TIME + timedelta(hours=1),
        ).values

    def by_page(name, search=""):
        found: list[str] = []
        position: dict = {}
        for _ in range(20):
            page = read_span_system_filter_value_cursor_page(
                None,
                project_ids=[str(observe_project.id)],
                metric_name=name,
                search=search,
                window_start=BASE_TIME,
                window_end=BASE_TIME + timedelta(minutes=5),
                page_size=2,
                **position,
            )
            found.extend(page.values)
            if page.browse_status == "exhausted":
                return tuple(sorted(found))
            position = {
                "segment_end": page.next_segment_end,
                "segment_start": page.next_segment_start,
                "value_after": page.next_value_after,
                "seen_value_digests": page.seen_value_digests,
            }
        raise AssertionError("the pages did not end")

    environments = ("canary", "default", "prod", "staging")
    releases = ("r-2026.12", "v2.1.0", "v2.2.0")
    assert whole("environment") == by_page("environment") == environments
    assert whole("release") == by_page("release") == releases
    assert by_page("environment", search="stag") == ("staging",)


@pytest.mark.django_db
@pytest.mark.parametrize("environment", [*_GROUPS, "other-env"])
def test_the_list_filter_keeps_the_traces_of_the_environment(
    observe_project, traces, environment
):
    item = {
        "column_id": "environment",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": environment,
        },
    }
    window = (BASE_TIME - timedelta(hours=1), BASE_TIME + timedelta(hours=1))
    kept = scope.matching_unit_ids(str(observe_project.id), "traces", [item], window)
    gone = environment in {"deleted-env", "other-env"}
    assert kept == (set() if gone else traces[environment])


def _breakdown(client, project, name, *filters):
    """The number of traces by the value of ``name``."""
    response = client.post(
        "/tracer/dashboard/query/",
        {
            "project_ids": [str(project.id)],
            "granularity": "day",
            "time_range": {
                "custom_start": (BASE_TIME - timedelta(hours=1)).isoformat(),
                "custom_end": (BASE_TIME + timedelta(hours=1)).isoformat(),
            },
            "metrics": [
                {
                    "id": "trace_count",
                    "name": "trace_count",
                    "type": "system_metric",
                    "aggregation": "count_distinct",
                }
            ],
            "breakdowns": [{"type": "system_metric", "name": name}],
            "filters": list(filters),
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    (metric,) = response.json()["result"]["metrics"]
    return {
        series["name"]: sum(point["value"] or 0 for point in series["data"])
        for series in metric["series"]
    }


@pytest.mark.django_db
def test_a_dashboard_counts_by_environment_and_release(
    auth_client, observe_project, traces
):
    counts = _breakdown(auth_client, observe_project, "environment")
    assert counts == {"prod": 8, "staging": 6, "canary": 5, "default": 3}

    enterprise = {
        "metric_type": "custom_attribute",
        "metric_name": "customer.tier",
        "operator": "equal_to",
        "value": "enterprise",
    }
    staging = {
        "metric_type": "system_metric",
        "metric_name": "environment",
        "operator": "equal_to",
        "value": "staging",
    }
    counts = _breakdown(auth_client, observe_project, "release", enterprise, staging)
    assert counts == {"v2.2.0": 6}
