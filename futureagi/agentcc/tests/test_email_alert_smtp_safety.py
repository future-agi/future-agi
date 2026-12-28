"""SMTP host/port validation and fixed error handling for email alerts."""

import json
import logging
import smtplib
import ssl
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from structlog.testing import capture_logs

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.serializers.email_alert import SMTP_PASSWORD_REQUIRED
from agentcc.services.email_sender import SEND_FAILED, SMTP_CONNECT_FAILED
from agentcc.services.url_safety import SMTP_PRIVATE_HOST_ERROR
from agentcc.views.email_alert import TEST_EMAIL_DELIVERY_ERROR
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

ALERTS_URL = "/agentcc/email-alerts/"
PUBLIC_IP = "93.184.216.34"
DNS_ANSWERS = {
    "smtp.example.com": [PUBLIC_IP],
    "other-smtp.example": [PUBLIC_IP],
    "private.example": ["10.0.0.2"],
    "loopback.example": ["127.0.0.1"],
    "linklocal.example": ["169.254.169.254"],
    "dual.example": [PUBLIC_IP, "127.0.0.1"],
    "rebound.example": ["127.0.0.1"],
}


@pytest.fixture(autouse=True)
def _alert_env(settings, monkeypatch, provider_dns):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", lambda *a, **kw: None)
    provider_dns(DNS_ANSWERS)


def _smtp_payload(name: str, host: str, port=587) -> dict:
    return {
        "name": name,
        "recipients": ["ops@example.com"],
        "events": ["error.occurred"],
        "provider": "smtp",
        "provider_config": {
            "host": host,
            "port": port,
            "from_email": "alerts@example.com",
            "use_tls": True,
        },
    }


def _create_saved_alert(organization, name: str, provider: str, config: dict):
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=organization,
        name=name,
        recipients=["ops@example.com"],
        events=["error.occurred"],
        provider=provider,
        encrypted_config=CredentialManager.encrypt(config),
    )


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("127.0.0.1", 587),
        ("::1", 587),
        ("[::1]", 587),
        ("10.0.0.5", 587),
        ("192.168.1.10", 587),
        ("169.254.169.254", 25),
        ("metadata.google.internal", 25),
        ("private.example", 587),
        ("loopback.example", 587),
        ("linklocal.example", 587),
        ("dual.example", 587),
        ("unresolvable.invalid", 587),
        ("::ffff:127.0.0.1", 587),
        ("smtp.example.com", 6379),
        ("smtp.example.com", "6379"),
        ("smtp.example.com", 5432),
        ("127.0.0.1:6379", 587),
        ("smtp.example.com:6379", 587),
        ("smtp.example.com", 0),
        ("smtp.example.com", True),
    ],
)
def test_save_refuses_unsafe_smtp_host_or_port(auth_client, host, port):
    response = auth_client.post(
        ALERTS_URL,
        _smtp_payload("unsafe-smtp-alert", host=host, port=port),
        format="json",
    )

    assert response.status_code == 400, response.content
    assert SMTP_PRIVATE_HOST_ERROR in json.dumps(response.json())
    alerts = AgentccEmailAlert.no_workspace_objects.filter(name="unsafe-smtp-alert")
    assert not alerts.exists()


def test_update_refuses_unsafe_smtp_host_port_and_provider_switch(
    auth_client, organization
):
    smtp_alert = _create_saved_alert(
        organization,
        "smtp-update-alert",
        "smtp",
        {
            "host": "smtp.example.com",
            "port": 587,
            "from_email": "alerts@example.com",
        },
    )

    bad_host = auth_client.patch(
        f"{ALERTS_URL}{smtp_alert.id}/",
        {"provider_config": {"host": "127.0.0.1"}},
        format="json",
    )
    assert bad_host.status_code == 400
    assert SMTP_PRIVATE_HOST_ERROR in json.dumps(bad_host.json())

    bad_port = auth_client.patch(
        f"{ALERTS_URL}{smtp_alert.id}/",
        {"provider_config": {"port": 6379}},
        format="json",
    )
    assert bad_port.status_code == 400
    assert SMTP_PRIVATE_HOST_ERROR in json.dumps(bad_port.json())

    sendgrid_alert = _create_saved_alert(
        organization,
        "switch-to-smtp-alert",
        "sendgrid",
        {
            "api_key": "sg.test-key",
            "host": "169.254.169.254",
            "port": 25,
            "from_email": "alerts@example.com",
        },
    )
    switched = auth_client.patch(
        f"{ALERTS_URL}{sendgrid_alert.id}/",
        {"provider": "smtp"},
        format="json",
    )
    assert switched.status_code == 400
    assert "SMTP host is required." in json.dumps(switched.json())

    switched_to_private_host = auth_client.patch(
        f"{ALERTS_URL}{sendgrid_alert.id}/",
        {
            "provider": "smtp",
            "provider_config": {
                "host": "169.254.169.254",
                "port": 25,
                "from_email": "alerts@example.com",
            },
        },
        format="json",
    )
    assert switched_to_private_host.status_code == 400
    assert SMTP_PRIVATE_HOST_ERROR in json.dumps(switched_to_private_host.json())


SAVED_LOGIN = {
    "host": "smtp.example.com",
    "port": 587,
    "username": "mailer",
    "password": "saved-password",
    "from_email": "alerts@example.com",
    "use_tls": True,
}


@pytest.mark.parametrize(
    "server",
    [
        {"host": "other-smtp.example"},
        {"port": 2525},
        {"host": "other-smtp.example", "username": "someone-else"},
    ],
)
def test_saved_password_is_not_kept_for_another_smtp_server(
    auth_client, organization, server
):
    alert = _create_saved_alert(organization, "saved-login", "smtp", SAVED_LOGIN)
    url = f"{ALERTS_URL}{alert.id}/"

    refused = auth_client.patch(url, {"provider_config": server}, format="json")

    assert refused.status_code == 400, refused.content
    assert SMTP_PASSWORD_REQUIRED in json.dumps(refused.json())
    alert.refresh_from_db()
    assert CredentialManager.decrypt(bytes(alert.encrypted_config)) == SAVED_LOGIN

    accepted = auth_client.patch(
        url,
        {"provider_config": {**server, "password": "new-password"}},
        format="json",
    )

    assert accepted.status_code == 200, accepted.content
    alert.refresh_from_db()
    assert CredentialManager.decrypt(bytes(alert.encrypted_config)) == {
        "verify_certificate": True,
        **SAVED_LOGIN,
        **server,
        "password": "new-password",
    }


@pytest.mark.parametrize(
    ("saved_port", "change"),
    [
        (587, {"from_email": "new@example.com"}),
        (587, {"host": " SMTP.example.com ", "port": "587"}),
        (None, {"port": 587}),
        (" 587 ", {"port": 587}),
    ],
)
def test_saved_password_is_kept_for_the_same_smtp_server(
    auth_client, organization, saved_port, change
):
    alert = _create_saved_alert(
        organization, "saved-login", "smtp", {**SAVED_LOGIN, "port": saved_port}
    )

    response = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/", {"provider_config": change}, format="json"
    )

    assert response.status_code == 200, response.content
    alert.refresh_from_db()
    saved = CredentialManager.decrypt(bytes(alert.encrypted_config))
    assert saved["password"] == "saved-password"


def test_public_smtp_host_is_accepted_on_save_and_test(auth_client):
    create_response = auth_client.post(
        ALERTS_URL,
        _smtp_payload("public-smtp-alert", host="smtp.example.com", port=587),
        format="json",
    )
    assert create_response.status_code == 200, create_response.content
    alert_id = create_response.json()["result"]["id"]

    mock_server = MagicMock()
    with patch(
        "agentcc.services.email_sender.smtplib.SMTP",
        return_value=mock_server,
    ) as mock_smtp:
        test_response = auth_client.post(
            f"{ALERTS_URL}{alert_id}/test/",
            {},
            format="json",
        )

    assert test_response.status_code == 200, test_response.content
    mock_smtp.assert_called_once_with(PUBLIC_IP, 587, timeout=15)
    assert mock_server._host == "smtp.example.com"
    mock_server.starttls.assert_called_once()
    tls = mock_server.starttls.call_args.kwargs["context"]
    assert tls.verify_mode == ssl.CERT_REQUIRED and tls.check_hostname
    mock_server.sendmail.assert_called_once()


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("127.0.0.1", 587),
        ("10.0.0.1", 587),
        ("169.254.169.254", 25),
        ("rebound.example", 587),
        ("smtp.example.com", 6379),
    ],
)
def test_test_action_refuses_unsafe_saved_smtp_target_before_connecting(
    auth_client, organization, host, port
):
    alert = _create_saved_alert(
        organization,
        f"saved-unsafe-{host}-{port}",
        "smtp",
        {
            "host": host,
            "port": port,
            "from_email": "alerts@example.com",
        },
    )

    with patch("agentcc.services.email_sender.smtplib.SMTP") as mock_smtp:
        response = auth_client.post(
            f"{ALERTS_URL}{alert.id}/test/",
            {},
            format="json",
        )

    assert response.status_code == 400, response.content
    assert SMTP_PRIVATE_HOST_ERROR in json.dumps(response.json())
    mock_smtp.assert_not_called()


@pytest.mark.parametrize(
    ("exc", "expected_class", "secret_text", "reason"),
    [
        (
            OSError("secret-banner-10.20.30.40-refused"),
            "OSError",
            "secret-banner-10.20.30.40-refused",
            SMTP_CONNECT_FAILED,
        ),
        (
            smtplib.SMTPConnectError(421, b"internal-relay-secret-detail"),
            "SMTPConnectError",
            "internal-relay-secret-detail",
            SMTP_CONNECT_FAILED,
        ),
        (
            RuntimeError("secret-sender-runtime-detail"),
            "RuntimeError",
            "secret-sender-runtime-detail",
            SEND_FAILED,
        ),
    ],
)
def test_smtp_connection_failure_returns_fixed_message_and_logs_class_only(
    auth_client, organization, caplog, exc, expected_class, secret_text, reason
):
    alert = _create_saved_alert(
        organization,
        f"smtp-fail-{expected_class}",
        "smtp",
        {
            "host": "smtp.example.com",
            "port": 587,
            "from_email": "alerts@example.com",
        },
    )

    with (
        caplog.at_level(logging.WARNING, logger="agentcc.services.email_sender"),
        capture_logs() as struct_logs,
        patch("agentcc.services.email_sender.smtplib.SMTP", side_effect=exc),
    ):
        response = auth_client.post(
            f"{ALERTS_URL}{alert.id}/test/",
            {},
            format="json",
        )

    body = json.dumps(response.json())
    assert response.status_code == 400
    assert reason in body
    assert secret_text not in body
    assert expected_class in caplog.text
    assert secret_text not in caplog.text
    assert not any(record.exc_info for record in caplog.records)
    assert secret_text not in json.dumps(struct_logs, default=str)


def test_test_action_exception_returns_fixed_message_and_logs_class_only(
    auth_client, organization
):
    alert = _create_saved_alert(
        organization,
        "smtp-view-error",
        "smtp",
        {
            "host": "smtp.example.com",
            "port": 587,
            "from_email": "alerts@example.com",
        },
    )
    secret_text = "secret-view-exception-detail"

    with (
        capture_logs() as struct_logs,
        patch(
            "agentcc.views.email_alert.send_test_email",
            side_effect=RuntimeError(secret_text),
        ),
    ):
        response = auth_client.post(
            f"{ALERTS_URL}{alert.id}/test/",
            {},
            format="json",
        )

    body = json.dumps(response.json())
    assert response.status_code == 400
    assert TEST_EMAIL_DELIVERY_ERROR in body
    assert secret_text not in body
    assert secret_text not in json.dumps(struct_logs, default=str)
    events = [e for e in struct_logs if e.get("event") == "email_alert_test_error"]
    assert len(events) == 1
    assert events[0].get("error_type") == "RuntimeError"
    assert "error" not in events[0]
    assert "exc_info" not in events[0]
