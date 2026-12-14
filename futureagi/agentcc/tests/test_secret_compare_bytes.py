"""Shared-secret checks answer a header with non-ASCII text as a mismatch."""

import os
import subprocess
import sys
from hmac import compare_digest
from pathlib import Path
from textwrap import dedent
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


@pytest.mark.parametrize(
    ("current", "previous", "header", "allowed"),
    [
        ("new", "old", "Bearer new", True),
        ("new", "old", "Bearer old", True),
        ("new", "old", "Bearer other", False),
        ("new", "old", "old", False),
        ("new", "", "Bearer new", True),
        ("new", "", "Bearer old", False),
        ("new", "", "Bearer ", False),
        ("new", "", "", False),
        ("new", "", None, False),
        ("", "old", "Bearer old", False),
        ("", "old", "Bearer ", False),
        ("", "", "", False),
        ("", "", None, False),
    ],
)
def test_admin_token_rotation(current, previous, header, allowed):
    headers = {} if header is None else {"HTTP_AUTHORIZATION": header}
    request = RequestFactory().get("/", **headers)
    with (
        patch.multiple(
            "agentcc.permissions",
            AGENTCC_ADMIN_TOKEN=current,
            AGENTCC_ADMIN_TOKEN_PREVIOUS=previous,
        ),
        patch("agentcc.permissions.hmac.compare_digest", wraps=compare_digest) as check,
    ):
        assert IsAdminToken().has_permission(request, None) is allowed
        assert check.call_count == 2


def test_key_sync_accepts_both_tokens_from_the_startup_environment():
    probe = dedent("""\
        from unittest.mock import patch

        import django

        django.setup()
        from rest_framework.test import APIRequestFactory
        from agentcc.models import AgentccAPIKey
        from agentcc.views.api_key_bulk import APIKeyBulkView

        factory = APIRequestFactory()
        view = APIKeyBulkView.as_view()
        with patch(
            "agentcc.views.api_key_bulk._live_keys",
            return_value=AgentccAPIKey.no_workspace_objects.none(),
        ):
            for token, want in [("old", 200), ("new", 200), ("other", 403)]:
                request = factory.get(
                    "/agentcc/api-keys/bulk/", HTTP_AUTHORIZATION=f"Bearer {token}"
                )
                assert view(request).status_code == want
        """)
    subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tfc.settings.test",
            "AGENTCC_ADMIN_TOKEN": "new",
            "AGENTCC_ADMIN_TOKEN_PREVIOUS": "old",
        },
        check=True,
        timeout=120,
    )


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
