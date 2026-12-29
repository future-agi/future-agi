from types import SimpleNamespace

import pytest

from mcp_server.views.analytics import _parse_days

ANALYTICS_ROUTES = [
    "/mcp/analytics/summary/",
    "/mcp/analytics/tools/",
    "/mcp/analytics/timeline/",
]


@pytest.mark.parametrize("route", ANALYTICS_ROUTES)
@pytest.mark.parametrize("days", ["abc", "1000000000", "0", "-3", "1.5"])
def test_invalid_days_returns_field_error(auth_client, route, days):
    response = auth_client.get(route, {"days": days})

    assert response.status_code == 400
    assert response.data["status"] is False
    assert "days" in response.data["details"]
    assert response.data["attr"] == "days"


@pytest.mark.parametrize("route", ANALYTICS_ROUTES)
@pytest.mark.parametrize("params", [{"days": 1}, {"days": 7}, {}])
def test_valid_days_succeeds(auth_client, route, params):
    response = auth_client.get(route, params)

    assert response.status_code == 200
    assert response.data["status"] is True


@pytest.mark.parametrize("raw", [None, "", "7"])
def test_omitted_days_matches_seven(raw):
    params = {} if raw is None else {"days": raw}
    days, error = _parse_days(SimpleNamespace(query_params=params))

    assert error is None
    assert days == 7
