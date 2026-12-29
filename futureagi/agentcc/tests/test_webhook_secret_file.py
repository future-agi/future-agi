"""The gateway webhooks read AGENTCC_WEBHOOK_SECRET_FILE on every request."""

from unittest.mock import patch

import pytest
from rest_framework import status

WEBHOOK_ENDPOINTS = [
    (
        "/agentcc/webhook/logs/",
        {"logs": [{"request_id": "secret-file-1"}]},
        "agentcc.views.webhook.ingest_request_logs",
    ),
    (
        "/agentcc/webhook/shadow-results/",
        {"results": [{"request_id": "secret-file-1"}]},
        "agentcc.views.shadow_webhook.ShadowResultWebhookView._ingest_shadow_results",
    ),
]

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.parametrize(
        ("path", "body", "ingest_target"),
        WEBHOOK_ENDPOINTS,
        ids=["logs", "shadow-results"],
    ),
]


@pytest.fixture
def secret_file(tmp_path, monkeypatch, settings):
    """A secret file path in the environment, next to an environment secret."""
    settings.AGENTCC_WEBHOOK_SECRET = None
    path = tmp_path / "webhook-secret"
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "env-secret")
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET_FILE", str(path))
    return path


def _post(client, path, body, ingest_target, secret):
    with patch(ingest_target, return_value=1) as ingest:
        response = client.post(path, body, format="json", HTTP_X_WEBHOOK_SECRET=secret)
    assert ingest.called is (response.status_code == status.HTTP_200_OK)
    return response


def test_secret_file_is_read_on_each_request(
    api_client, secret_file, path, body, ingest_target
):
    def answer(secret):
        return _post(api_client, path, body, ingest_target, secret).status_code

    secret_file.write_text("file-secret-v1\n", encoding="utf-8")
    assert answer("file-secret-v1") == status.HTTP_200_OK
    assert answer("env-secret") == status.HTTP_401_UNAUTHORIZED

    secret_file.write_text("  file-secret-v2 \r\n", encoding="utf-8")
    assert answer("file-secret-v2") == status.HTTP_200_OK
    assert answer("file-secret-v1") == status.HTTP_401_UNAUTHORIZED

    secret_file.unlink()
    assert answer("file-secret-v2") == status.HTTP_503_SERVICE_UNAVAILABLE

    secret_file.write_text("file-secret-v3", encoding="utf-8")
    assert answer("file-secret-v3") == status.HTTP_200_OK


@pytest.mark.parametrize(
    "content",
    [None, b"", b" \r\n\t\n", b"\xff\xfe\xfa"],
    ids=["missing", "empty", "blank", "not-utf-8"],
)
@pytest.mark.parametrize("secret", ["env-secret", ""])
def test_secret_file_without_a_secret_leaves_the_webhook_unconfigured(
    api_client, secret_file, path, body, ingest_target, content, secret
):
    if content is not None:
        secret_file.write_bytes(content)

    response = _post(api_client, path, body, ingest_target, secret)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "webhook_not_configured"
    assert str(secret_file) not in response.content.decode()


def test_secret_file_that_is_a_directory_leaves_the_webhook_unconfigured(
    api_client, secret_file, path, body, ingest_target
):
    secret_file.mkdir()

    response = _post(api_client, path, body, ingest_target, "env-secret")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "webhook_not_configured"


def test_blank_secret_file_setting_uses_the_environment_secret(
    api_client, secret_file, monkeypatch, path, body, ingest_target
):
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET_FILE", " ")

    response = _post(api_client, path, body, ingest_target, "env-secret")

    assert response.status_code == status.HTTP_200_OK


def test_ingestion_failure_is_a_500_with_a_secret_file(
    api_client, secret_file, path, body, ingest_target
):
    secret_file.write_text("file-secret\n", encoding="utf-8")

    with patch(ingest_target, side_effect=RuntimeError("store failure")):
        response = api_client.post(
            path, body, format="json", HTTP_X_WEBHOOK_SECRET="file-secret"
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json()["code"] == "server_error"
