"""Prompt metrics read the identity bound on the request they are given.

The three prompt metrics modules take the request explicitly and never fall
back to thread-local context when one is supplied. Each test below clears the
ambient user, organization and workspace (or points them at another
workspace), so only an explicit binding can give the right answer.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.workspace import Workspace
from model_hub.models.run_prompt import PromptTemplate
from model_hub.queries.prompt.prompt_metrics import (
    fetch_prompt_metrics_query_sql_cte,
    fetch_prompt_metrics_span_query,
)
from model_hub.views.prompt_metrics import (
    FetchPromptMetricsSpanView,
    FetchPromptObserveMetricsView,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def template(organization, workspace, user):
    return PromptTemplate.no_workspace_objects.create(
        name="Prompt metrics request binding",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Prompt metrics ambient workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture(params=["cleared", "other-workspace"])
def ambient(request, user, organization, other_workspace):
    """Ambient context that is wrong for the request: empty, or another workspace."""
    clear_workspace_context()
    if request.param == "other-workspace":
        set_workspace_context(
            user=user, organization=organization, workspace=other_workspace
        )
    yield request.param
    clear_workspace_context()


def _bound_request(path, params, *, user, organization, workspace):
    """A request that carries its own organization and workspace binding."""
    request = APIRequestFactory().get(path, params)
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    return request


def test_aggregate_metrics_view_resolves_the_template_from_the_request(
    ambient, template, user, organization, workspace
):
    request = _bound_request(
        "/model-hub/prompt/metrics/",
        {"prompt_template_id": str(template.id), "page_size": 5},
        user=user,
        organization=organization,
        workspace=workspace,
    )

    with patch(
        "model_hub.services.prompt_metrics.fetch_prompt_metrics_query_sql_cte",
        return_value=([], 0),
    ) as metrics_query:
        response = FetchPromptObserveMetricsView.as_view()(request)

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"]["prompt_template_id"] == str(template.id)
    # The query gets the same request, so its own scope is explicit too.
    assert metrics_query.call_args.kwargs["http_request"].workspace == workspace


def test_span_metrics_view_resolves_the_template_from_the_request(
    ambient, template, user, organization, workspace
):
    request = _bound_request(
        "/model-hub/prompt/span-metrics/",
        {"prompt_template_id": str(template.id), "page_size": 5},
        user=user,
        organization=organization,
        workspace=workspace,
    )

    with patch(
        "model_hub.services.prompt_metrics.fetch_prompt_metrics_span_query",
        return_value=([], 0),
    ) as span_query:
        response = FetchPromptMetricsSpanView.as_view()(request)

    assert response.status_code == status.HTTP_200_OK
    span_query.assert_called_once()
    assert span_query.call_args.kwargs["http_request"].workspace == workspace


def test_aggregate_query_reads_no_spans_for_a_request_without_a_scope(
    ambient, template, user
):
    unbound = SimpleNamespace(user=user)

    with CaptureQueriesContext(connection) as queries:
        fetch_prompt_metrics_query_sql_cte(
            template, [], {}, 0, 10, http_request=unbound
        )

    sql = [query["sql"] for query in queries]
    assert any("AND FALSE" in statement for statement in sql)


def test_span_query_reads_no_spans_for_a_request_without_a_scope(
    ambient, template, user, organization, workspace
):
    unbound = SimpleNamespace(user=user)
    bound = SimpleNamespace(user=user, organization=organization, workspace=workspace)

    with CaptureQueriesContext(connection) as unscoped:
        rows, total = fetch_prompt_metrics_span_query(
            template, [], {}, http_request=unbound
        )
    with CaptureQueriesContext(connection) as scoped:
        fetch_prompt_metrics_span_query(template, [], {}, http_request=bound)

    assert (rows, total) == ([], 0)
    # An unreadable scope never reaches the span table; a readable one does.
    assert not any("observation_span" in query["sql"] for query in unscoped)
    assert any("observation_span" in query["sql"] for query in scoped)
