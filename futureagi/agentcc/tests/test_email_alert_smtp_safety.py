"""SMTP host/port validation and fixed error handling for email alerts."""

import json
import logging
import smtplib
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from structlog.testing import capture_logs

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.services.email_sender import EMAIL_DELIVERY_ERROR
from agentcc.services.url_safety import SMTP_PRIVATE_HOST_ERROR
from agentcc.views.email_alert import TEST_EMAIL_DELIVERY_ERROR
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

ALERTS_URL = "/agentcc/email-alerts/"
# The sentence the SMTP host policy answers with, spelled out rather than
# imported: the tests below that import SMTP_PRIVATE_HOST_ERROR would pass
# whatever text it held. The private-URL opt-in does not apply to SMTP hosts,
# so the sentence must not point at it.
SMTP_REFUSAL_SENTENCE = "SMTP host cannot point to internal or private addresses"
PUBLIC_IP = "93.184.216.34"
DNS_ANSWERS = {
    "smtp.example.com": [PUBLIC_IP],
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


def test_every_importer_gets_the_one_smtp_refusal_sentence():
    from agentcc.serializers import email_alert as email_alert_serializers
    from agentcc.services import email_sender, url_safety

    for module in (url_safety, email_alert_serializers, email_sender):
        assert module.SMTP_PRIVATE_HOST_ERROR == SMTP_REFUSAL_SENTENCE, module
    assert url_safety.ALLOW_PRIVATE_PROVIDER_URLS_ENV not in SMTP_REFUSAL_SENTENCE


def test_private_smtp_host_is_refused_without_opt_in_advice(auth_client, monkeypatch):
    from agentcc.services.email_sender import _send_via_smtp
    from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV

    # The provider opt-in is on, and a private SMTP host is still refused.
    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "true")
    response = auth_client.post(
        ALERTS_URL,
        _smtp_payload("private-smtp-alert", host="10.0.0.5"),
        format="json",
    )

    assert response.status_code == 400, response.content
    body = json.dumps(response.json())
    assert SMTP_REFUSAL_SENTENCE in body
    assert ALLOW_PRIVATE_PROVIDER_URLS_ENV not in body

    with patch("agentcc.services.email_sender.smtplib.SMTP") as mock_smtp:
        result = _send_via_smtp(
            {"host": "10.0.0.5", "port": 587, "from_email": "alerts@example.com"},
            ["ops@example.com"],
            "subject",
            "<p>body</p>",
        )
    assert result == {"success": False, "error": SMTP_REFUSAL_SENTENCE}
    mock_smtp.assert_not_called()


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
    assert SMTP_PRIVATE_HOST_ERROR in json.dumps(switched.json())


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
    mock_server.starttls.assert_called_once_with()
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
    ("exc", "expected_class", "secret_text"),
    [
        (
            OSError("secret-banner-10.20.30.40-refused"),
            "OSError",
            "secret-banner-10.20.30.40-refused",
        ),
        (
            smtplib.SMTPConnectError(421, b"internal-relay-secret-detail"),
            "SMTPConnectError",
            "internal-relay-secret-detail",
        ),
        (
            RuntimeError("secret-sender-runtime-detail"),
            "RuntimeError",
            "secret-sender-runtime-detail",
        ),
    ],
)
def test_smtp_connection_failure_returns_fixed_message_and_logs_class_only(
    auth_client, organization, caplog, exc, expected_class, secret_text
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
    assert EMAIL_DELIVERY_ERROR in body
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
            "agentcc.views.email_alert.send_alert_email",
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
