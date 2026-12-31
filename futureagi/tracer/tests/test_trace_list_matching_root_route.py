"""The trace list of a project version: whose rows it reads, and which.

``tokens`` / ``avg_latency`` come with ``col_type`` NORMAL from the prototype
page. A filter on the root compares the row the list shows, inside the version
that was asked for only.
"""

import uuid
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.services.trajectdb.client import TrajectDbClient
from tracer.tests._tdb_seed import seed_spans

URL = "/tracer/trace/list_traces/"
PROJECT = "11111111-1111-4111-8111-111111111111"
VERSION = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _time_filter():
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (START - timedelta(minutes=30)).isoformat(),
                (START + timedelta(minutes=30)).isoformat(),
            ],
        },
    }


def _normal_filter(column_id, value):
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": value,
        },
    }


@pytest.fixture
def runs(project, project_version):
    """Traces by name: two of the version, and one of another."""
    traces = {name: str(uuid.uuid4()) for name in ("large", "small", "other")}
    versions = {"other": str(uuid.uuid4())}
    size = {"large": 500, "small": 5, "other": 900}
    rows = []
    for name, trace in traces.items():
        root = {
            "project_id": str(project.id),
            "project_version_id": versions.get(name, str(project_version.id)),
            "trace_id": trace,
            "id": f"{trace}-root",
            "name": name,
            "observation_type": "chain",
            "status": "OK",
            "start_time": START,
            "end_time": START + timedelta(milliseconds=size[name]),
            "latency_ms": size[name],
            "total_tokens": size[name],
        }
        rows += [root]
    # A child is not the row the list shows.
    rows.append(
        {
            **rows[1],
            "id": f"{traces['small']}-child",
            "parent_span_id": f"{traces['small']}-root",
            "latency_ms": 5000,
        }
    )
    seed_spans(rows)
    return traces


def _listed(client, version, *filters):
    response = client.post(
        URL,
        {
            "project_version_id": str(version.id),
            "filters": [_time_filter(), *filters],
            "page_number": 0,
            "page_size": 25,
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    return {row["trace_id"] for row in result["table"]}, result["metadata"]


@pytest.mark.django_db
def test_the_list_and_its_count_are_of_the_version(auth_client, project_version, runs):
    listed, metadata = _listed(auth_client, project_version)
    assert listed == {runs["large"], runs["small"]}
    assert metadata["total_rows"] == 2


@pytest.mark.django_db
@pytest.mark.parametrize("column", ["tokens", "avg_latency"])
def test_a_filter_of_the_prototype_page(auth_client, project_version, runs, column):
    listed, metadata = _listed(auth_client, project_version, _normal_filter(column, 100))
    assert listed == {runs["large"]}
    assert metadata["total_rows"] == 1


@pytest.mark.django_db
def test_unsupported_filter_returns_400_before_any_read(
    auth_client, project_version, monkeypatch
):
    reads = []
    monkeypatch.setattr(
        TrajectDbClient, "query", lambda self, sql, *args, **kwargs: reads.append(sql)
    )
    response = auth_client.post(
        URL,
        {
            "project_version_id": str(project_version.id),
            "filters": [_time_filter(), _normal_filter("no_such_column", 10)],
        },
        format="json",
    )
    assert response.status_code == 400, response.content
    assert reads == []


@pytest.mark.unit
def test_member_without_a_workspace_gets_no_trace_read(monkeypatch):
    from tracer.views import trace as trace_view

    versions = mock.MagicMock()
    # An organization-only scope would find the version; the gate must not.
    org_scope = versions.no_workspace_objects.filter.return_value
    org_scope.filter.return_value.first.return_value = SimpleNamespace(
        project_id=PROJECT
    )
    denied_scope = versions.no_workspace_objects.none.return_value
    denied_scope.filter.return_value.first.return_value = None
    versions.objects.get.return_value = SimpleNamespace(project_id=PROJECT)
    monkeypatch.setattr(trace_view, "ProjectVersion", versions)
    analytics_service = mock.MagicMock()
    monkeypatch.setattr(trace_view, "TraceViewQueryService", analytics_service)
    organization = SimpleNamespace(id="org-a")
    request = SimpleNamespace(
        organization=organization,
        workspace=None,
        user=SimpleNamespace(
            organization=organization,
            has_global_workspace_access=lambda _organization: False,
        ),
        validated_query_data={
            "project_version_id": VERSION,
            "trace_ids": [],
            "filters": [_time_filter(), _normal_filter("tokens", 10)],
            "sort_params": [],
            "page_number": 0,
            "page_size": 25,
        },
    )
    view = trace_view.TraceView.__new__(trace_view.TraceView)
    view.request = request
    with (
        mock.patch("tracer.views.trace.CustomEvalConfig") as configs,
        mock.patch(
            "tracer.views.trace.get_annotation_labels_for_project", return_value=[]
        ),
    ):
        configs.objects.filter.return_value.select_related.return_value = []
        response = unwrap(trace_view.TraceView.list_traces)(view, request)

    assert response.status_code == 400
    analytics_service.return_value.run.assert_not_called()


@pytest.mark.unit
def test_workspace_less_gate_keeps_the_org_scope_for_org_wide_roles(monkeypatch):
    from tracer.views import trace as trace_view

    versions = mock.MagicMock()
    monkeypatch.setattr(trace_view, "ProjectVersion", versions)
    organization = SimpleNamespace(id="org-a")
    checked = []
    request = SimpleNamespace(
        organization=organization,
        workspace=None,
        user=SimpleNamespace(
            has_global_workspace_access=lambda org: checked.append(org) or True,
        ),
    )

    scope = trace_view._project_version_queryset_for_request(request)

    assert scope is versions.no_workspace_objects.filter.return_value
    versions.no_workspace_objects.none.assert_not_called()
    assert checked == [organization]
