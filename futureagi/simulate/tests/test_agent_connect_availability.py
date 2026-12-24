from unittest.mock import patch

from rest_framework.test import APIRequestFactory, force_authenticate

from simulate.views.agent_connect import AgentConnectAvailabilityView


def _call_availability(user):
    request = APIRequestFactory().get("/simulate/agents/connect-availability/")
    force_authenticate(request, user=user)
    return AgentConnectAvailabilityView.as_view()(request)


class _DummyUser:
    is_authenticated = True


def test_connect_availability_reports_github_app_configured_false():
    with (
        patch("simulate.views.agent_connect.reading_enabled", return_value=True),
        patch(
            "integrations.services.github_app.github_app_configured",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_ingress.hosted_runner_preflight_blockers",
            return_value=[],
        ),
    ):
        response = _call_availability(_DummyUser())

    assert response.status_code == 200
    assert response.data["reading_enabled"] is True
    assert response.data["github_app_configured"] is False
    assert response.data["hosted_runner_ready"] is True


def test_connect_availability_reports_github_app_configured_true():
    with (
        patch("simulate.views.agent_connect.reading_enabled", return_value=True),
        patch(
            "integrations.services.github_app.github_app_configured",
            return_value=True,
        ),
        patch(
            "simulate.services.hosted_harness_ingress.hosted_runner_preflight_blockers",
            return_value=[],
        ),
    ):
        response = _call_availability(_DummyUser())

    assert response.status_code == 200
    assert response.data["github_app_configured"] is True
