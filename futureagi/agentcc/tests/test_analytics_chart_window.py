"""A chart window over MAX_CHART_BUCKETS is refused by every endpoint that fills
one row per bucket, before any row is built. Endpoints with no series keep
accepting long windows."""

from datetime import UTC, datetime, timedelta

import pytest
from rest_framework import status

from agentcc.services.analytics import MAX_CHART_BUCKETS

T0 = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)

SERIES_ENDPOINTS = {
    "/agentcc/analytics/usage-timeseries/": "series",
    "/agentcc/analytics/usage-timeseries/?group_by=model": "groups",
    "/agentcc/analytics/latency-stats/": "timeseries",
    "/agentcc/analytics/error-breakdown/": "error_timeseries",
    "/agentcc/analytics/guardrail-trends/": "series",
    "/agentcc/request-logs/volume/": "series",
}
TOTALS_ENDPOINTS = [
    "/agentcc/analytics/overview/",
    "/agentcc/analytics/cost-breakdown/",
    "/agentcc/analytics/model-comparison/",
    "/agentcc/analytics/guardrail-overview/",
    "/agentcc/analytics/guardrail-rules/",
]


def _get(client, url, span, granularity="minute"):
    path, _, query = url.partition("?")
    params = dict(pair.split("=") for pair in query.split("&") if pair)
    return client.get(
        path,
        {
            **params,
            "start": (T0 - span).isoformat(),
            "end": T0.isoformat(),
            "granularity": granularity,
        },
    )


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsChartWindow:
    @pytest.mark.parametrize("url", SERIES_ENDPOINTS)
    def test_series_refuses_one_bucket_over_the_limit(self, auth_client, url):
        response = _get(auth_client, url, timedelta(minutes=MAX_CHART_BUCKETS))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"] == (
            "This window has 2,001 minute buckets; a chart takes at most 2,000. "
            "Choose a shorter window or a larger bucket size."
        )

    @pytest.mark.parametrize("url", SERIES_ENDPOINTS)
    def test_series_answers_at_the_limit(self, auth_client, url):
        response = _get(auth_client, url, timedelta(minutes=MAX_CHART_BUCKETS - 1))

        assert response.status_code == status.HTTP_200_OK
        points = response.json()["result"][SERIES_ENDPOINTS[url]]
        # No logs: a grouped answer has no group to fill.
        assert len(points) == (0 if "group_by" in url else MAX_CHART_BUCKETS)

    @pytest.mark.parametrize("url", SERIES_ENDPOINTS)
    def test_series_takes_a_long_window_in_a_larger_bucket(self, auth_client, url):
        response = _get(auth_client, url, timedelta(days=365), granularity="day")

        assert response.status_code == status.HTTP_200_OK

    def test_series_counts_hours_when_no_granularity_is_sent(self, auth_client):
        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/",
            {"start": (T0 - timedelta(days=84)).isoformat(), "end": T0.isoformat()},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "2,017 hour buckets" in response.json()["result"]

    def test_series_refuses_a_reversed_window_over_the_limit(self, auth_client):
        response = _get(
            auth_client,
            "/agentcc/analytics/usage-timeseries/",
            -timedelta(minutes=MAX_CHART_BUCKETS),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize("url", TOTALS_ENDPOINTS)
    def test_totals_take_a_long_window(self, auth_client, url):
        response = _get(auth_client, url, timedelta(days=365))

        assert response.status_code == status.HTTP_200_OK
