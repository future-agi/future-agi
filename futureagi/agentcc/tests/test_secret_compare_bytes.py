"""Shared-secret checks answer a header with non-ASCII text as a mismatch."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import RequestFactory
from rest_framework import status

from agentcc.permissions import IsAdminToken

# UTF-8 bytes, as a server hands them on in a header (decoded as Latin-1).
NON_ASCII = "tést-secret".encode().decode("latin-1")


@pytest.mark.parametrize("configured", ["admin-secret", "tést-secret"])
def test_admin_token_refuses_a_non_ascii_bearer(configured):
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {NON_ASCII}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", configured):
        assert IsAdminToken().has_permission(request, None) is False


def test_admin_token_accepts_the_configured_token():
    request = RequestFactory().get("/", HTTP_AUTHORIZATION="Bearer admin-secret")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", "admin-secret"):
        assert IsAdminToken().has_permission(request, None) is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("module", "path", "body"),
    [
        (
            "agentcc.views.webhook",
            "/agentcc/webhook/logs/",
            {"gateway_id": str(uuid4()), "logs": []},
        ),
        ("agentcc.views.shadow_webhook", "/agentcc/webhook/shadow-results/", {}),
    ],
)
def test_webhooks_refuse_a_non_ascii_secret(api_client, module, path, body):
    with patch(f"{module}.AGENTCC_WEBHOOK_SECRET", "test-secret"):
        response = api_client.post(
            path, body, format="json", HTTP_X_WEBHOOK_SECRET=NON_ASCII
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid webhook secret" in response.content.decode()

        response = api_client.post(
            path, body, format="json", HTTP_X_WEBHOOK_SECRET="test-secret"
        )
        assert response.status_code == status.HTTP_200_OK
