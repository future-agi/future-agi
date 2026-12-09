"""The log webhook secret is read from AGENTCC_WEBHOOK_SECRET_FILE on every
delivery, so rotating the file takes effect without reloading the backend."""

import hashlib
import hmac
import json
import time
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

URL = "/agentcc/webhook/logs/"
INGEST = "agentcc.views.webhook.ingest_request_logs"


def _sign(secret, ts, body):
    return hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def _post(client, secret):
    body = json.dumps(
        {"logs": [{"request_id": "req_file_1", "model": "m", "metadata": {}}]}
    ).encode()
    ts = str(int(time.time()))
    return client.generic(
        "POST",
        URL,
        body,
        content_type="application/json",
        HTTP_X_WEBHOOK_TIMESTAMP=ts,
        HTTP_X_WEBHOOK_SIGNATURE=_sign(secret, ts, body),
    )


@pytest.mark.integration
@pytest.mark.django_db
def test_the_secret_file_is_read_on_every_delivery(tmp_path, monkeypatch):
    secret_file = tmp_path / "webhook-credential"
    secret_file.write_text("s1\n")
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET_FILE", str(secret_file))
    client = APIClient()

    with (
        patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", ""),
        patch(INGEST, return_value=0),
    ):
        assert _post(client, "s1").status_code == status.HTTP_200_OK
        secret_file.write_text("s2\n")
        assert _post(client, "s1").status_code == status.HTTP_401_UNAUTHORIZED
        assert _post(client, "s2").status_code == status.HTTP_200_OK


@pytest.mark.integration
@pytest.mark.django_db
def test_an_unreadable_or_empty_secret_file_is_not_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET_FILE", str(tmp_path / "missing"))
    client = APIClient()
    with patch(INGEST, return_value=0) as ingest:
        assert _post(client, "s1").status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        empty = tmp_path / "empty"
        empty.write_text("\n")
        monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET_FILE", str(empty))
        assert _post(client, "s1").status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    ingest.assert_not_called()
