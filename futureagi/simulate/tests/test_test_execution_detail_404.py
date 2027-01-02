"""Unit tests for TestExecutionDetailView 404 handling on scoped lookup misses."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock

from django.http import Http404
from rest_framework import status
from rest_framework.request import Request as DRFRequest
from rest_framework.test import APIRequestFactory

from simulate.views import run_test as run_test_views


def _make_request(test_execution_id: str) -> DRFRequest:
    factory = APIRequestFactory()
    django_req = factory.get(f"/simulate/test-executions/{test_execution_id}/")
    request = DRFRequest(django_req)
    request.organization = SimpleNamespace(id=uuid.uuid4())
    request.workspace = SimpleNamespace(id=uuid.uuid4())
    request._user = SimpleNamespace(id=uuid.uuid4(), is_authenticated=True)
    return request


def test_test_execution_detail_returns_404_when_scoped_lookup_misses() -> None:
    """Out-of-scope or missing test executions must return 404, never 500."""
    test_execution_id = str(uuid.uuid4())
    request = _make_request(test_execution_id)
    view = run_test_views.TestExecutionDetailView()

    with (
        mock.patch.object(
            run_test_views,
            "get_object_or_404",
            side_effect=Http404("No TestExecution matches the given query."),
        ),
        mock.patch.object(
            run_test_views,
            "limit_to_readable_workspace",
            side_effect=lambda qs, *args, **kwargs: qs,
        ),
        mock.patch.object(run_test_views, "TestExecution") as mock_model,
    ):
        mock_model.objects.select_related.return_value.filter.return_value = mock.Mock()
        response = view.get(request, test_execution_id)

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_test_execution_detail_still_returns_500_on_unexpected_errors() -> None:
    """Non-404 unexpected errors continue to return 500."""
    test_execution_id = str(uuid.uuid4())
    request = _make_request(test_execution_id)
    view = run_test_views.TestExecutionDetailView()

    with (
        mock.patch.object(
            run_test_views,
            "get_object_or_404",
            side_effect=RuntimeError("unexpected failure"),
        ),
        mock.patch.object(
            run_test_views,
            "limit_to_readable_workspace",
            side_effect=lambda qs, *args, **kwargs: qs,
        ),
        mock.patch.object(run_test_views, "TestExecution") as mock_model,
    ):
        mock_model.objects.select_related.return_value.filter.return_value = mock.Mock()
        response = view.get(request, test_execution_id)

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
