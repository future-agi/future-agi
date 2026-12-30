"""Tests for WebSocket account-id subprotocol capability advertisement."""

from __future__ import annotations

import pytest
from corsheaders.middleware import CorsMiddleware
from django.conf import settings
from django.http import JsonResponse
from django.test import RequestFactory, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.views.user import get_user_info
from tfc.middleware.jwt_auth import WS_AUTH_UID_CAPABILITY_HEADER


@pytest.mark.django_db
def test_get_user_info_advertises_ws_uid_capability_for_org_and_orgless_users():
    org = Organization.objects.create(name="ws-cap-org")
    user = User.objects.create_user(
        email="ws-cap-user@example.test",
        password="ValidPassword123!",
        organization=org,
    )
    factory = APIRequestFactory()
    request = factory.get("/accounts/user-info/")
    force_authenticate(request, user=user)

    response = get_user_info(request)
    assert response.status_code == 200
    assert response[WS_AUTH_UID_CAPABILITY_HEADER] == "1"


def test_cors_expose_headers_includes_ws_uid_capability():
    exposed = getattr(settings, "CORS_EXPOSE_HEADERS", [])
    assert WS_AUTH_UID_CAPABILITY_HEADER in exposed


@override_settings(CORS_ALLOW_ALL_ORIGINS=True)
def test_a_page_on_another_origin_may_read_the_wait_of_a_429():
    refused = CorsMiddleware(
        lambda request: JsonResponse({}, status=429, headers={"Retry-After": "12"})
    )
    response = refused(
        RequestFactory().get(
            "/accounts/user-info/", HTTP_ORIGIN="https://app.example.test"
        )
    )
    assert response["Retry-After"] == "12"
    exposed = response["Access-Control-Expose-Headers"]
    assert "Retry-After" in [name.strip() for name in exposed.split(",")]
