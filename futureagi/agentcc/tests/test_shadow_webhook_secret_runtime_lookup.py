"""Tests for shadow webhook runtime secret lookup and its error responses."""

from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

pytestmark = [pytest.mark.django_db]

SHADOW_WEBHOOK_URL = "/agentcc/webhook/shadow-results/"


def test_shadow_webhook_reads_secret_from_env_at_runtime(monkeypatch):
    client = APIClient()
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "runtime-secret-v1")

    ok = client.post(
        SHADOW_WEBHOOK_URL,
        {"results": []},
        format="json",
        HTTP_X_WEBHOOK_SECRET="runtime-secret-v1",
    )
    assert ok.status_code == status.HTTP_200_OK, ok.content
    assert ok.json()["result"]["ingested"] == 0

    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "runtime-secret-v2")
    stale = client.post(
        SHADOW_WEBHOOK_URL,
        {"results": []},
        format="json",
        HTTP_X_WEBHOOK_SECRET="runtime-secret-v1",
    )
    assert stale.status_code == status.HTTP_401_UNAUTHORIZED, stale.content

    rotated = client.post(
        SHADOW_WEBHOOK_URL,
        {"results": []},
        format="json",
        HTTP_X_WEBHOOK_SECRET="runtime-secret-v2",
    )
    assert rotated.status_code == status.HTTP_200_OK, rotated.content


def test_shadow_webhook_reads_secret_from_django_settings_at_runtime(monkeypatch):
    client = APIClient()
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "env-secret")

    with override_settings(AGENTCC_WEBHOOK_SECRET="settings-secret"):
        from_env = client.post(
            SHADOW_WEBHOOK_URL,
            {"results": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="env-secret",
        )
        assert from_env.status_code == status.HTTP_401_UNAUTHORIZED, from_env.content

        from_settings = client.post(
            SHADOW_WEBHOOK_URL,
            {"results": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="settings-secret",
        )
        assert from_settings.status_code == status.HTTP_200_OK, from_settings.content


def test_shadow_webhook_tells_unconfigured_from_invalid_secret(monkeypatch):
    client = APIClient()
    monkeypatch.delenv("AGENTCC_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("AGENTCC_WEBHOOK_SECRET_FILE", raising=False)

    with override_settings(AGENTCC_WEBHOOK_SECRET=None):
        unconfigured = client.post(
            SHADOW_WEBHOOK_URL,
            {"results": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="any-value",
        )

    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "configured-secret")
    with override_settings(AGENTCC_WEBHOOK_SECRET=None):
        invalid = client.post(
            SHADOW_WEBHOOK_URL,
            {"results": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="wrong-value",
        )
        missing = client.post(SHADOW_WEBHOOK_URL, {"results": []}, format="json")

    assert unconfigured.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert unconfigured.json()["code"] == "webhook_not_configured"
    assert unconfigured.json()["type"] == "service_unavailable"
    assert invalid.status_code == status.HTTP_401_UNAUTHORIZED
    assert invalid.json()["code"] == "invalid_webhook_secret"
    assert invalid.json()["type"] == "authentication_error"
    assert missing.status_code == status.HTTP_401_UNAUTHORIZED
    assert missing.json() == invalid.json()


def test_shadow_webhook_module_override_empty_rejects_even_with_env_set(monkeypatch):
    client = APIClient()
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "env-secret")

    with patch("agentcc.views.shadow_webhook.AGENTCC_WEBHOOK_SECRET", ""):
        resp = client.post(
            SHADOW_WEBHOOK_URL,
            {"results": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="env-secret",
        )

    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert resp.json()["code"] == "webhook_not_configured"
