"""Workspace Viewers can load the observe graphs on a project's tracing pages.

The trace, span and session graph actions take their filters in a POST body
and write nothing, so a Workspace Viewer reaches each handler and gets its
graph. POST actions that write on the same viewsets still need write access.

The viewer signs in for real, so the authentication class's workspace write
check runs as it does in the app (the forced-auth fixture skips it).
"""

from unittest import mock

import pytest
from rest_framework import status

from accounts.authentication import _is_workspace_write_exempt_view
from accounts.tests.test_rbac_regressions import _read_auth_request, _viewer_client

WORKSPACE_WRITE_DENIED = "Write access denied to this workspace"

GRAPH_READ_POSTS = (
    "/tracer/trace/get_graph_methods/",
    "/tracer/observation-span/get_graph_methods/",
    "/tracer/trace-session/get_session_graph_data/",
)
WRITE_POSTS_ON_THE_SAME_VIEWSETS = (
    "/tracer/trace/",
    "/tracer/trace/bulk_create/",
    "/tracer/observation-span/",
    "/tracer/trace-session/",
)


def _graph(metric_name):
    return {
        "metric_name": metric_name,
        "data": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }


def _latency_graph_body(project):
    return {
        "project_id": str(project.id),
        "interval": "day",
        "property": "average",
        "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
        "filters": [
            {
                "column_id": "latency",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 1,
                    "col_type": "SYSTEM_METRIC",
                },
            }
        ],
    }


def _session_graph_body(project):
    return {
        "project_id": str(project.id),
        "interval": "day",
        "property": "average",
        "req_data_config": {"id": "session_count", "type": "SYSTEM_METRIC"},
        "filters": [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2026-06-18T00:00:00Z",
                        "2026-06-19T00:00:00Z",
                    ],
                },
            },
        ],
    }


@pytest.mark.parametrize("path", GRAPH_READ_POSTS)
def test_graph_post_is_a_workspace_read(path):
    assert _is_workspace_write_exempt_view(_read_auth_request(path, "POST")) is True


@pytest.mark.parametrize("path", WRITE_POSTS_ON_THE_SAME_VIEWSETS)
def test_write_posts_on_the_graph_viewsets_still_need_write_access(path):
    assert _is_workspace_write_exempt_view(_read_auth_request(path, "POST")) is False


@pytest.mark.django_db
def test_viewer_gets_the_trace_graph(organization, workspace, observe_project):
    client = _viewer_client(organization, workspace)

    with mock.patch(
        "tracer.views.trace.fetch_system_metric_graph_ch",
        return_value=_graph("latency"),
    ) as graph_read:
        response = client.post(
            "/tracer/trace/get_graph_methods/",
            _latency_graph_body(observe_project),
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert WORKSPACE_WRITE_DENIED not in str(response.data)
    assert response.json()["result"]["metric_name"] == "latency"
    graph_read.assert_called_once()


@pytest.mark.django_db
def test_viewer_gets_the_span_graph(organization, workspace, observe_project):
    client = _viewer_client(organization, workspace)

    with mock.patch(
        "tracer.views.observation_span.fetch_system_metric_graph_ch",
        return_value=_graph("latency"),
    ) as graph_read:
        response = client.post(
            "/tracer/observation-span/get_graph_methods/",
            _latency_graph_body(observe_project),
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert WORKSPACE_WRITE_DENIED not in str(response.data)
    assert response.json()["result"]["metric_name"] == "latency"
    graph_read.assert_called_once()


@pytest.mark.django_db
def test_viewer_gets_the_session_graph(organization, workspace, observe_project):
    client = _viewer_client(organization, workspace)

    with mock.patch(
        "tracer.views.trace_session.fetch_session_graph_ch",
        return_value=_graph("session_count"),
    ) as graph_read:
        response = client.post(
            "/tracer/trace-session/get_session_graph_data/",
            _session_graph_body(observe_project),
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert WORKSPACE_WRITE_DENIED not in str(response.data)
    assert response.json()["result"]["metric_name"] == "session_count"
    graph_read.assert_called_once()


@pytest.mark.django_db
def test_viewer_is_still_refused_a_trace_write(organization, workspace):
    client = _viewer_client(organization, workspace)

    response = client.post("/tracer/trace/bulk_create/", {"traces": []}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert WORKSPACE_WRITE_DENIED in str(response.data)
