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


STRONG_CURRENT = "0123456789abcdef0123456789abcdef"
STRONG_PREVIOUS = "fedcba9876543210fedcba9876543210"


@pytest.mark.parametrize("configured", [STRONG_CURRENT, "tést-secret"])
def test_admin_token_refuses_a_non_ascii_bearer(configured):
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {NON_ASCII}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", configured):
        assert IsAdminToken().has_permission(request, None) is False


def test_admin_token_accepts_the_configured_token():
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {STRONG_CURRENT}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", STRONG_CURRENT):
        assert IsAdminToken().has_permission(request, None) is True


@pytest.mark.parametrize(
    ("current", "previous", "header", "allowed"),
    [
        (STRONG_CURRENT, STRONG_PREVIOUS, f"Bearer {STRONG_CURRENT}", True),
        (STRONG_CURRENT, STRONG_PREVIOUS, f"Bearer {STRONG_PREVIOUS}", True),
        (STRONG_CURRENT, STRONG_PREVIOUS, "Bearer other", False),
        (STRONG_CURRENT, STRONG_PREVIOUS, STRONG_PREVIOUS, False),
        (STRONG_CURRENT, "", f"Bearer {STRONG_CURRENT}", True),
        (STRONG_CURRENT, "", f"Bearer {STRONG_PREVIOUS}", False),
        (STRONG_CURRENT, "", "Bearer ", False),
        (STRONG_CURRENT, "", "", False),
        (STRONG_CURRENT, "", None, False),
        ("", STRONG_PREVIOUS, f"Bearer {STRONG_PREVIOUS}", False),
        ("", STRONG_PREVIOUS, "Bearer ", False),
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
            for token, want in [
                ("fedcba9876543210fedcba9876543210", 200),
                ("0123456789abcdef0123456789abcdef", 200),
                ("other", 403),
            ]:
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
            "AGENTCC_ADMIN_TOKEN": STRONG_CURRENT,
            "AGENTCC_ADMIN_TOKEN_PREVIOUS": STRONG_PREVIOUS,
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
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert "Invalid webhook secret" in response.content.decode()

        response = api_client.post(
            path, body, format="json", HTTP_X_WEBHOOK_SECRET="test-secret"
        )
        assert response.status_code == status.HTTP_200_OK
