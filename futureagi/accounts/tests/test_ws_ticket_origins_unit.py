"""DB-free unit tests for WebSocket ticket origin validation (Finding #8).

Exercises ``_allowed_ws_origins`` and ``WebSocketTicketView.post`` without
requiring a live Postgres database so CI and local checks always verify the
self-hosted origin allowlist and strict rejection of arbitrary/spoofed origins.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.views import handoff_exchange as views


@pytest.mark.parametrize(
    "origin,extra_headers,expected_status",
    [
        ("http://localhost:3000", {}, 200),
        ("http://127.0.0.1:3000", {}, 200),
        ("http://localhost:3080", {}, 200),
        ("http://127.0.0.1:3080", {}, 200),
        ("https://ui.configured.test", {}, 200),
        (
            "https://proxy.selfhosted.test",
            {
                "HTTP_X_FORWARDED_HOST": "proxy.selfhosted.test",
                "HTTP_X_FORWARDED_PROTO": "https",
            },
            200,
        ),
        ("https://evil.example", {}, 400),
        ("http://evil.example:3000", {}, 400),
        (
            "https://evil.example",
            {
                "HTTP_X_FORWARDED_HOST": "evil.example",
                "HTTP_X_FORWARDED_PROTO": "https",
            },
            400,
        ),
        ("null", {}, 400),
        (None, {}, 400),
    ],
)
def test_ws_ticket_origin_validation_self_hosted_and_strict_refusal(
    settings, origin, extra_headers, expected_status
):
    settings.APP_BASE_URL = "http://localhost:3000"
    settings.FRONTEND_URL = "https://ui.configured.test"
    settings.ALLOWED_HOSTS = ["localhost", "127.0.0.1", "proxy.selfhosted.test"]

    rf = APIRequestFactory()
    headers = dict(extra_headers)
    if origin is not None:
        headers["HTTP_ORIGIN"] = origin
    request = rf.post(
        "/accounts/handoff/ws-ticket/",
        {"path": "/ws/connect/", "query": {}},
        format="json",
        **headers,
    )
    fake_user = SimpleNamespace(pk="u-1", is_authenticated=True, is_active=True)
    force_authenticate(
        request,
        user=fake_user,
        token={"user_id": "u-1", "session_id": "sess-1"},
    )

    with patch.object(views, "issue", return_value="ws-ticket-123"):
        response = views.WebSocketTicketView.as_view()(request)

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.data == {"ticket": "ws-ticket-123"}
    else:
        assert response.data["error"] == "handoff_refused"


def test_ws_ticket_non_loopback_app_does_not_allow_localhost_3080(settings):
    settings.APP_BASE_URL = "https://app.production.test"
    settings.FRONTEND_URL = ""
    settings.ALLOWED_HOSTS = ["app.production.test"]

    rf = APIRequestFactory()
    for blocked in ("http://localhost:3080", "http://127.0.0.1:3000", "https://evil.example"):
        req = rf.post(
            "/accounts/handoff/ws-ticket/",
            {"path": "/ws/connect/", "query": {}},
            format="json",
            HTTP_ORIGIN=blocked,
        )
        assert blocked not in views._allowed_ws_origins(req)
