"""DB-free unit tests for WebSocket ticket origin validation and handoff issuance.

Exercises ``_allowed_ws_origins``, ``WebSocketTicketView.post``,
``WebSocketSessionAuthentication``, and single-use ticket redemption without
requiring a live Postgres database so CI and local checks always verify the
self-hosted origin allowlist and strict rejection of arbitrary/spoofed origins.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import OperationalError
from django.urls import reverse
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIRequestFactory, force_authenticate
from structlog.testing import capture_logs

from accounts.services.handoff_exchange import (
    KIND_SAML,
    KIND_SSO,
    KIND_WS,
    HandoffRefused,
    binder_cookie_name,
    binder_cookie_secure,
    issue,
    new_binder,
    redeem,
)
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
        ("http://evil.example", {}, 400),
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
        user=cast(Any, fake_user),
        token=cast(Any, {"user_id": "u-1", "session_id": "sess-1"}),
    )

    with patch.object(views, "issue", return_value="ws-ticket-123"):
        response = views.WebSocketTicketView.as_view()(request)

    assert response.status_code == expected_status
    assert "no-store" in response["Cache-Control"]
    assert response["Pragma"] == "no-cache"
    assert response["Referrer-Policy"] == "no-referrer"
    if expected_status == 200:
        assert response.data == {"ticket": "ws-ticket-123"}
    else:
        assert response.data["error"] == "handoff_refused"


def test_ws_ticket_non_loopback_app_does_not_allow_localhost_3080(settings):
    settings.APP_BASE_URL = "https://app.production.test"
    settings.FRONTEND_URL = ""
    settings.ALLOWED_HOSTS = ["app.production.test"]

    rf = APIRequestFactory()
    for blocked in (
        "http://localhost:3080",
        "http://127.0.0.1:3000",
        "https://evil.example",
    ):
        req = rf.post(
            "/accounts/handoff/ws-ticket/",
            {"path": "/ws/connect/", "query": {}},
            format="json",
            HTTP_ORIGIN=blocked,
        )
        assert blocked not in views._allowed_ws_origins(req)


def test_ws_ticket_refuses_when_app_base_url_unset(settings):
    settings.APP_BASE_URL = ""
    settings.FRONTEND_URL = "http://localhost:3000"

    rf = APIRequestFactory()
    request = rf.post(
        "/accounts/handoff/ws-ticket/",
        {"path": "/ws/connect/", "query": {}},
        format="json",
        HTTP_ORIGIN="http://localhost:3000",
    )
    fake_user = SimpleNamespace(pk="u-1", is_authenticated=True, is_active=True)
    force_authenticate(
        request,
        user=cast(Any, fake_user),
        token=cast(Any, {"user_id": "u-1", "session_id": "sess-1"}),
    )

    response = views.WebSocketTicketView.as_view()(request)
    assert response.status_code == 400
    assert response.data["error"] == "handoff_refused"


def test_handoff_url_routes_and_single_use_ticket_roundtrip(settings):
    assert reverse("handoff-ws-ticket").endswith("/handoff/ws-ticket/")
    assert reverse("handoff-redeem").endswith("/handoff/redeem/")

    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"ws-ticket-unit-{uuid.uuid4()}",
        }
    }
    settings.APP_BASE_URL = "http://localhost:3000"
    settings.FRONTEND_URL = ""
    cache.clear()

    user_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    rf = APIRequestFactory()
    request = rf.post(
        reverse("handoff-ws-ticket"),
        {"path": "/ws/connect/", "query": {}},
        format="json",
        HTTP_ORIGIN="http://localhost:3080",
    )
    fake_user = SimpleNamespace(pk=user_id, is_authenticated=True, is_active=True)
    force_authenticate(
        request,
        user=cast(Any, fake_user),
        token=cast(Any, {"user_id": user_id, "session_id": session_id}),
    )

    response = views.WebSocketTicketView.as_view()(request)
    assert response.status_code == 200
    ticket = response.data["ticket"]
    assert isinstance(ticket, str) and len(ticket) == 43

    payload = redeem(ticket, KIND_WS)
    assert payload == {
        "user_id": user_id,
        "session_id": session_id,
        "path": "/ws/connect/",
        "query": {},
    }

    with pytest.raises(HandoffRefused):
        redeem(ticket, KIND_WS)
    cache.clear()


def test_ws_session_auth_uses_no_touch_decode_and_handles_faults():
    rf = APIRequestFactory()
    auth = views.WebSocketSessionAuthentication()

    missing_req = rf.post("/accounts/handoff/ws-ticket/")
    with pytest.raises(AuthenticationFailed):
        auth.authenticate(missing_req)

    user_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    fake_user = SimpleNamespace(pk=user_id, is_authenticated=True, is_active=True)
    ok_req = rf.post(
        "/accounts/handoff/ws-ticket/",
        HTTP_AUTHORIZATION="Bearer synthetic-access-token",
    )
    with (
        patch.object(
            views,
            "decode_token",
            return_value=(fake_user, "synthetic-access-token", None),
        ) as mock_decode,
        patch.object(
            views,
            "decrypt_message",
            return_value={"user_id": user_id, "id": session_id},
        ),
    ):
        user, auth_ctx = auth.authenticate(ok_req)

    mock_decode.assert_called_once_with(
        "synthetic-access-token", transport="websocket", touch=False
    )
    assert user is fake_user
    assert auth_ctx == {"user_id": user_id, "session_id": session_id}

    with (
        patch.object(views, "decode_token", side_effect=OperationalError("db down")),
        capture_logs() as logs,
        pytest.raises(OperationalError),
    ):
        auth.authenticate(ok_req)

    assert logs == [
        {
            "event": "ws_ticket_session_check_failed",
            "log_level": "warning",
            "error_class": "OperationalError",
        }
    ]


@pytest.mark.parametrize(
    ("env_type", "base_url", "expected_secure"),
    [
        ("local", "https://app.example.test", False),
        ("test", "https://app.example.test", False),
        ("development", "https://app.example.test", False),
        ("production", "http://selfhost.example.test", False),
        ("production", "https://app.example.test", True),
        ("production", "", True),
    ],
)
def test_binder_cookie_secure_follows_env_and_base_url_scheme(
    settings, env_type, base_url, expected_secure
):
    settings.ENV_TYPE = env_type
    settings.BASE_URL = base_url
    assert binder_cookie_secure() is expected_secure


@pytest.mark.parametrize("kind", [KIND_SSO, KIND_SAML])
def test_handoff_redeem_origin_allowlist_binder_and_single_use(settings, kind):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"handoff-redeem-unit-{uuid.uuid4()}",
        }
    }
    settings.APP_BASE_URL = "http://localhost:3000"
    settings.FRONTEND_URL = "https://ui.configured.test"
    settings.ENV_TYPE = "local"
    cache.clear()

    binder = new_binder()
    code = issue(kind, {"access": "synthetic-access", "refresh": None}, binder=binder)
    cookie_name = binder_cookie_name(code)
    rf = APIRequestFactory()

    bad_origin = rf.post(
        "/accounts/handoff/redeem/",
        {"code": code, "kind": kind},
        format="json",
        HTTP_ORIGIN="https://evil.example",
        HTTP_COOKIE=f"{cookie_name}={binder}",
    )
    assert views.HandoffRedeemView.as_view()(bad_origin).status_code == 400

    missing_binder = rf.post(
        "/accounts/handoff/redeem/",
        {"code": code, "kind": kind},
        format="json",
        HTTP_ORIGIN="http://localhost:3080",
    )
    assert views.HandoffRedeemView.as_view()(missing_binder).status_code == 400

    binder2 = new_binder()
    code2 = issue(
        kind, {"access": "synthetic-access-2", "refresh": None}, binder=binder2
    )
    cookie2 = binder_cookie_name(code2)
    valid = rf.post(
        "/accounts/handoff/redeem/",
        {"code": code2, "kind": kind},
        format="json",
        HTTP_ORIGIN="http://localhost:3080",
        HTTP_COOKIE=f"{cookie2}={binder2}",
    )
    res = views.HandoffRedeemView.as_view()(valid)
    assert res.status_code == 200
    assert res.data == {"access": "synthetic-access-2", "refresh": None}
    assert "no-store" in res["Cache-Control"]
    assert res["Referrer-Policy"] == "no-referrer"
    assert res.cookies[cookie2]["max-age"] == 0

    replay = rf.post(
        "/accounts/handoff/redeem/",
        {"code": code2, "kind": kind},
        format="json",
        HTTP_ORIGIN="https://ui.configured.test",
        HTTP_COOKIE=f"{cookie2}={binder2}",
    )
    assert views.HandoffRedeemView.as_view()(replay).status_code == 400
    cache.clear()
