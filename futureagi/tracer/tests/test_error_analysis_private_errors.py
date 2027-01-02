"""The error analysis endpoints never answer with the text of an exception."""

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from tracer.queries.error_analysis import TraceErrorAnalysisDB
from tracer.views.error_analysis import ErrorClusterDetailView, ErrorClusterFeedView

pytestmark = [pytest.mark.integration, pytest.mark.api]

SECRET = 'relation "tracer_private" does not exist at 10.0.0.7'
TRACE_TEXT = (
    "The error analysis of this trace could not be loaded. "
    "Check the trace ID and try again."
)


@pytest.fixture
def logger(mocker):
    return mocker.patch("tracer.views.error_analysis.logger")


def _break(monkeypatch, method):
    def fail(*args, **kwargs):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(TraceErrorAnalysisDB, method, fail)


def _assert_private(response, status, text):
    assert response.status_code == status
    assert response.data["result"] == text
    assert "tracer_private" not in str(response.data)
    assert "10.0.0.7" not in str(response.data)


def test_trace_error_analysis(auth_client, trace, monkeypatch, logger):
    _break(monkeypatch, "get_analysis_by_trace_id")
    response = auth_client.get(f"/tracer/trace-error-analysis/{trace.id}/")
    _assert_private(response, 400, TRACE_TEXT)
    logger.exception.assert_called_once_with(
        "trace_error_analysis_failed", trace_id=str(trace.id)
    )


@pytest.mark.parametrize(
    "method,event,text",
    [
        (
            "get",
            "trace_error_task_load_failed",
            "The error analysis settings of this project could not be loaded",
        ),
        (
            "post",
            "trace_error_task_update_failed",
            "The error analysis settings of this project could not be updated",
        ),
    ],
)
def test_trace_error_task(
    auth_client, project, monkeypatch, logger, method, event, text
):
    _break(monkeypatch, "get_or_create_task_for_project")
    response = getattr(auth_client, method)(
        f"/tracer/trace-error-task/{project.id}/",
        {"sampling_rate": 0.5} if method == "post" else None,
        format="json",
    )
    _assert_private(response, 500, text)
    logger.exception.assert_called_once_with(event, project_id=str(project.id))


@pytest.mark.parametrize(
    "view,broken,kwargs,text",
    [
        (
            ErrorClusterFeedView,
            "get_user_accessible_projects",
            {},
            "Failed to fetch clusters",
        ),
        (
            ErrorClusterDetailView,
            "get_cluster_detail_data",
            {"cluster_id": "C-1"},
            "Failed to fetch cluster data",
        ),
    ],
)
def test_cluster_views_without_a_route(
    user, monkeypatch, logger, view, broken, kwargs, text
):
    """No URL leads to these two today; they must be safe if one does again."""
    _break(monkeypatch, broken)
    request = APIRequestFactory().get("/")
    force_authenticate(request, user=user)
    _assert_private(view.as_view()(request, **kwargs), 500, text)
    logger.exception.assert_called_once()
