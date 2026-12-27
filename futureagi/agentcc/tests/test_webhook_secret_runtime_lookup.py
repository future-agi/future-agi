"""Tests for runtime webhook secret lookup and uniform error responses."""

from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

pytestmark = [pytest.mark.django_db]

WEBHOOK_URL = "/agentcc/webhook/logs/"


def test_webhook_reads_secret_from_env_at_runtime(monkeypatch):
    client = APIClient()
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "runtime-secret-v1")

    ok = client.post(
        WEBHOOK_URL,
        {"logs": []},
        format="json",
        HTTP_X_WEBHOOK_SECRET="runtime-secret-v1",
    )
    assert ok.status_code == status.HTTP_200_OK, ok.content
    assert ok.json()["result"]["ingested"] == 0

    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "runtime-secret-v2")
    stale = client.post(
        WEBHOOK_URL,
        {"logs": []},
        format="json",
        HTTP_X_WEBHOOK_SECRET="runtime-secret-v1",
    )
    assert stale.status_code == status.HTTP_400_BAD_REQUEST, stale.content

    rotated = client.post(
        WEBHOOK_URL,
        {"logs": []},
        format="json",
        HTTP_X_WEBHOOK_SECRET="runtime-secret-v2",
    )
    assert rotated.status_code == status.HTTP_200_OK, rotated.content


def test_webhook_reads_secret_from_django_settings_at_runtime(monkeypatch):
    client = APIClient()
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "env-secret")

    with override_settings(AGENTCC_WEBHOOK_SECRET="settings-secret"):
        from_env = client.post(
            WEBHOOK_URL,
            {"logs": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="env-secret",
        )
        assert from_env.status_code == status.HTTP_400_BAD_REQUEST, from_env.content

        from_settings = client.post(
            WEBHOOK_URL,
            {"logs": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="settings-secret",
        )
        assert from_settings.status_code == status.HTTP_200_OK, from_settings.content


def test_webhook_unconfigured_and_invalid_secret_return_identical_error(monkeypatch):
    client = APIClient()
    monkeypatch.delenv("AGENTCC_WEBHOOK_SECRET", raising=False)

    with override_settings(AGENTCC_WEBHOOK_SECRET=None):
        unconfigured = client.post(
            WEBHOOK_URL,
            {"logs": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="any-value",
        )

    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "configured-secret")
    with override_settings(AGENTCC_WEBHOOK_SECRET=None):
        invalid = client.post(
            WEBHOOK_URL,
            {"logs": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="wrong-value",
        )

    assert unconfigured.status_code == status.HTTP_400_BAD_REQUEST
    assert invalid.status_code == status.HTTP_400_BAD_REQUEST
    assert unconfigured.json() == invalid.json()
    assert "Invalid webhook secret" in unconfigured.content.decode()


def test_webhook_module_override_empty_string_rejects_even_with_env_set(monkeypatch):
    client = APIClient()
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "env-secret")

    with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", ""):
        resp = client.post(
            WEBHOOK_URL,
            {"logs": []},
            format="json",
            HTTP_X_WEBHOOK_SECRET="env-secret",
        )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "Invalid webhook secret" in resp.content.decode()
