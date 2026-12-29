"""The time limit on the queries of the analytics and log pages.

The queries here are slow for real (pg_sleep), so PostgreSQL itself ends them.
"""

import time
from unittest.mock import patch

import pytest
from django.db import DataError, OperationalError, connection, transaction
from rest_framework import status
from rest_framework.response import Response

from agentcc.models import AgentccMCPCredential, AgentccOrgConfig, AgentccSession
from agentcc.services.read_time_limit import (
    READ_TIMEOUT_CODE,
    READ_TIMEOUT_MESSAGE,
    limit_read_time,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def one_second(settings):
    settings.AGENTCC_READ_QUERY_TIMEOUT_SECONDS = 1


def _query(sql, params=None):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def _limit():
    return _query("SHOW statement_timeout")


def _sleep(*args, **kwargs):
    _query("SELECT pg_sleep(20)")


# Where each page starts its first query on the log tables.
PAGES = {
    "/agentcc/agent-runs/": "agentcc.views.agent_runs.run_ids",
    "/agentcc/agent-runs/summary/?run_id=run-1": "agentcc.views.agent_runs.run_summary",
    "/agentcc/analytics/overview/": "agentcc.views.analytics.get_overview_kpis",
    "/agentcc/analytics/usage-timeseries/": "agentcc.views.analytics.get_usage_timeseries",
    "/agentcc/analytics/cost-breakdown/": "agentcc.views.analytics.get_cost_breakdown",
    "/agentcc/analytics/latency-stats/": "agentcc.views.analytics.get_latency_stats",
    "/agentcc/analytics/error-breakdown/": "agentcc.views.analytics.get_error_breakdown",
    "/agentcc/analytics/model-comparison/": "agentcc.views.analytics.get_model_comparison",
    "/agentcc/analytics/guardrail-overview/": "agentcc.views.analytics.get_guardrail_overview",
    "/agentcc/analytics/guardrail-rules/": "agentcc.views.analytics.get_guardrail_rules",
    "/agentcc/analytics/guardrail-trends/": "agentcc.views.analytics.get_guardrail_trends",
    "/agentcc/analytics/attribution/": "agentcc.views.analytics.AgentccAnalyticsViewSet.get_queryset",
    "/agentcc/request-logs/": "agentcc.views.request_log.AgentccRequestLogViewSet.get_queryset",
    "/agentcc/request-logs/search/?q=gpt": "agentcc.views.request_log.AgentccRequestLogViewSet.get_queryset",
    "/agentcc/request-logs/metadata-values/": "agentcc.views.request_log.get_metadata_values",
    "/agentcc/request-logs/volume/": "agentcc.views.request_log.get_request_volume",
    "/agentcc/request-logs/sessions/": "agentcc.views.request_log.AgentccRequestLogViewSet.get_queryset",
    "/agentcc/request-logs/sessions/s-1/": "agentcc.views.request_log.AgentccRequestLogViewSet.get_queryset",
    "/agentcc/sessions/": "agentcc.views.session.AgentccSessionViewSet.get_queryset",
    "/agentcc/sessions/{session}/": "agentcc.views.session.AgentccSessionViewSet._get_session_stats",
    "/agentcc/sessions/{session}/requests/": "agentcc.views.session.AgentccSessionViewSet._session_logs",
    "/agentcc/mcp/analytics/": "agentcc.views.mcp_analytics._annotate_analytics_fields",
}


@pytest.mark.parametrize("url, slow", PAGES.items(), ids=PAGES)
def test_a_slow_query_of_a_page_ends_at_the_limit(
    auth_client, organization, workspace, url, slow
):
    session = AgentccSession.no_workspace_objects.create(
        organization=organization, workspace=workspace, session_id="s-1", name="s"
    )
    before = _limit()

    started = time.monotonic()
    with patch(slow, side_effect=_sleep) as query:
        resp = auth_client.get(url.format(session=session.pk))

    assert query.called
    assert 0.9 < time.monotonic() - started < 10
    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    body = resp.json()
    assert (body["code"], body["detail"]) == (READ_TIMEOUT_CODE, READ_TIMEOUT_MESSAGE)
    assert _limit() == before


@pytest.mark.parametrize("url", PAGES)
def test_a_fast_page_leaves_no_limit_on_the_connection(
    auth_client, organization, workspace, url, settings
):
    settings.AGENTCC_READ_QUERY_TIMEOUT_SECONDS = 60
    session = AgentccSession.no_workspace_objects.create(
        organization=organization, workspace=workspace, session_id="s-1", name="s"
    )
    before = _limit()

    resp = auth_client.get(url.format(session=session.pk))

    assert resp.status_code in (status.HTTP_200_OK, status.HTTP_404_NOT_FOUND)
    assert _limit() == before


MCP_ANALYTICS = "/agentcc/mcp/analytics/"
# MCP analytics goes on without these two when their query fails.
MCP_HINTS = [
    (AgentccOrgConfig, "no_workspace_objects"),
    (AgentccMCPCredential, "objects"),
]


@pytest.mark.parametrize("model, manager", MCP_HINTS)
def test_a_slow_query_that_the_page_can_do_without_ends_the_page_too(
    auth_client, model, manager
):
    with patch.object(model, manager) as rows:
        rows.filter.side_effect = _sleep
        resp = auth_client.get(MCP_ANALYTICS)

    assert rows.filter.called
    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert resp.json()["code"] == READ_TIMEOUT_CODE


@pytest.mark.parametrize("model, manager", MCP_HINTS)
def test_mcp_analytics_answers_without_a_query_that_failed(auth_client, model, manager):
    with patch.object(model, manager) as rows:
        rows.filter.side_effect = lambda **_: _query("SELECT 1 / 0")
        resp = auth_client.get(MCP_ANALYTICS)

    assert rows.filter.called
    assert resp.status_code == status.HTTP_200_OK, resp.content


class _Page:
    """A view that runs ``read`` under the limit."""

    def __init__(self, read):
        self.read = read

    @limit_read_time
    def get(self, request):
        return self.read()


def test_the_limit_holds_inside_the_page_only(settings):
    settings.AGENTCC_READ_QUERY_TIMEOUT_SECONDS = 60
    with transaction.atomic():
        _query("SELECT set_config('statement_timeout', '7s', true)")
        assert _Page(_limit).get(None) == "1min"
        assert _limit() == "7s"


def test_zero_switches_the_limit_off(settings):
    settings.AGENTCC_READ_QUERY_TIMEOUT_SECONDS = 0
    with transaction.atomic():
        _query("SELECT set_config('statement_timeout', '7s', true)")
        assert _Page(_limit).get(None) == "7s"


def test_another_failed_query_keeps_the_answer_of_the_page():
    def read():
        try:
            _query("SELECT 1 / 0")
        except DataError:
            return Response({"code": "own"}, status=status.HTTP_400_BAD_REQUEST)

    before = _limit()
    assert _Page(read).get(None).data == {"code": "own"}
    assert _limit() == before


def test_a_page_that_goes_on_after_a_slow_query_answers_with_the_timeout():
    def read():
        try:
            _sleep()
        except OperationalError:
            return _query("SELECT 1")

    resp = _Page(read).get(None)
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.data["code"] == READ_TIMEOUT_CODE


def test_another_database_error_is_not_a_timeout():
    def read():
        raise OperationalError("the connection is lost")

    with pytest.raises(OperationalError, match="lost"):
        _Page(read).get(None)
