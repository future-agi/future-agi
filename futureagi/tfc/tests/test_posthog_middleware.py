"""PostHogMiddleware keys api_request events by the same id as the frontend.

The frontend calls ``posthog.identify(user.id)``; if the backend used the
email instead, api_request and $pageview would land on two separate persons.
No database or network needed.
"""

import uuid
from unittest.mock import MagicMock, patch

from django.http import HttpResponse
from django.test import RequestFactory

from tfc.middleware.posthog_middleware import PostHogMiddleware


def _authenticated_user():
    user = MagicMock()
    user.id = uuid.uuid4()
    user.email = "lead@example.com"
    user.is_authenticated = True
    user.organization = None
    user.organization_id = "org-1"
    user.default_workspace_id = "ws-1"
    return user


def test_api_request_distinct_id_is_the_user_id_not_the_email(monkeypatch):
    import tfc.deployment_telemetry.config as telemetry_config
    from analytics.posthog_util import PostHogTracker

    # The hosted service; the self-hosted event is covered below.
    monkeypatch.setattr(telemetry_config, "is_self_hosted_deployment", lambda: False)
    monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
    user = _authenticated_user()
    request = RequestFactory().get("/model-hub/datasets/")
    request.user = user

    with patch("analytics.posthog_util.Posthog") as client:
        middleware = PostHogMiddleware(lambda r: HttpResponse("ok"))
        middleware._tracker = PostHogTracker()
        middleware._capture_api_event(request, HttpResponse("ok"), 12.5)

    client.return_value.capture.assert_called_once()
    call = client.return_value.capture.call_args
    assert call.args[0] == "api_request"
    assert call.kwargs["distinct_id"] == str(user.id)
    assert call.kwargs["distinct_id"] != user.email
    assert call.kwargs["groups"] == {"organization": "org-1", "workspace": "ws-1"}
    assert call.kwargs["properties"]["path"] == "/model-hub/datasets/"
