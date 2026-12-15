"""Credential masking and partial-update preservation for email alert APIs."""

import json

import pytest
from cryptography.fernet import Fernet

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.serializers.email_alert import (
    MASKED_CREDENTIAL,
    AgentccEmailAlertSerializer,
)
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

ALERTS_URL = "/agentcc/email-alerts/"
PUBLIC_SMTP_HOST = "smtp.example.com"
PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _alert_env(settings, monkeypatch, provider_dns):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", lambda *a, **kw: None)
    provider_dns({PUBLIC_SMTP_HOST: [PUBLIC_IP]})


def _create_alert(organization, name: str, provider: str, config: dict):
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=organization,
        name=name,
        recipients=["ops@example.com"],
        events=["error.occurred"],
        provider=provider,
        encrypted_config=CredentialManager.encrypt(config),
    )


def _assert_no_secret_fragments(payload, secret: str) -> None:
    serialized = json.dumps(payload, default=str)
    assert secret not in serialized
    assert secret[:4] not in serialized
    assert secret[-4:] not in serialized
    assert f"{secret[:4]}...{secret[-4:]}" not in serialized


def test_list_and_detail_return_fixed_mask_without_secret_characters(
    auth_client, organization
):
    smtp_password = "SmtpPass9876SecretTokenXYZ"
    sendgrid_key = "SG.AlphaBetaGamma9999SecretKey"
    short_resend_key = "tiny7"

    smtp_alert = _create_alert(
        organization,
        "smtp-masked-alert",
        "smtp",
        {
            "host": PUBLIC_SMTP_HOST,
            "port": 587,
            "username": "ops-mailer",
            "password": smtp_password,
            "from_email": "alerts@example.com",
            "use_tls": True,
        },
    )
    sendgrid_alert = _create_alert(
        organization,
        "sendgrid-masked-alert",
        "sendgrid",
        {
            "api_key": sendgrid_key,
            "from_email": "alerts@example.com",
        },
    )
    resend_alert = _create_alert(
        organization,
        "resend-short-key-alert",
        "resend",
        {
            "api_key": short_resend_key,
            "from_email": "alerts@example.com",
        },
    )
    empty_pw_alert = _create_alert(
        organization,
        "smtp-no-password-alert",
        "smtp",
        {
            "host": PUBLIC_SMTP_HOST,
            "port": 587,
            "password": "",
            "from_email": "alerts@example.com",
        },
    )

    list_response = auth_client.get(ALERTS_URL)
    assert list_response.status_code == 200, list_response.json()
    list_body = list_response.json()
    _assert_no_secret_fragments(list_body, smtp_password)
    _assert_no_secret_fragments(list_body, sendgrid_key)
    assert short_resend_key not in json.dumps(list_body)

    by_id = {item["id"]: item for item in list_body["result"]}
    assert by_id[str(smtp_alert.id)]["provider_config"] == {
        "host": PUBLIC_SMTP_HOST,
        "port": 587,
        "username": "ops-mailer",
        "password": MASKED_CREDENTIAL,
        "from_email": "alerts@example.com",
        "use_tls": True,
    }
    assert by_id[str(sendgrid_alert.id)]["provider_config"] == {
        "api_key": MASKED_CREDENTIAL,
        "from_email": "alerts@example.com",
    }
    assert by_id[str(resend_alert.id)]["provider_config"] == {
        "api_key": MASKED_CREDENTIAL,
        "from_email": "alerts@example.com",
    }
    assert by_id[str(empty_pw_alert.id)]["provider_config"]["password"] == ""

    for alert, secret, key in (
        (smtp_alert, smtp_password, "password"),
        (sendgrid_alert, sendgrid_key, "api_key"),
    ):
        detail_response = auth_client.get(f"{ALERTS_URL}{alert.id}/")
        assert detail_response.status_code == 200, detail_response.json()
        detail_body = detail_response.json()
        _assert_no_secret_fragments(detail_body, secret)
        assert detail_body["result"]["provider_config"][key] == MASKED_CREDENTIAL


@pytest.mark.parametrize(
    ("provider", "secret_key", "secret_value", "extra_config"),
    [
        (
            "smtp",
            "password",
            "CreateSmtpPassword445566",
            {
                "host": PUBLIC_SMTP_HOST,
                "port": 587,
                "username": "mailer",
                "from_email": "alerts@example.com",
                "use_tls": True,
            },
        ),
        (
            "sendgrid",
            "api_key",
            "SG.CreateApiKey77889900",
            {"from_email": "alerts@example.com"},
        ),
    ],
)
def test_create_response_returns_fixed_mask_without_secret_characters(
    auth_client, provider, secret_key, secret_value, extra_config
):
    response = auth_client.post(
        ALERTS_URL,
        {
            "name": f"created-{provider}-alert",
            "recipients": ["ops@example.com"],
            "events": ["budget.exceeded"],
            "provider": provider,
            "provider_config": {**extra_config, secret_key: secret_value},
        },
        format="json",
    )

    assert response.status_code == 200, response.json()
    body = response.json()
    _assert_no_secret_fragments(body, secret_value)
    assert body["result"]["provider_config"][secret_key] == MASKED_CREDENTIAL

    alert = AgentccEmailAlert.no_workspace_objects.get(id=body["result"]["id"])
    stored = CredentialManager.decrypt(bytes(alert.encrypted_config))
    assert stored[secret_key] == secret_value


def test_patch_without_credential_fields_preserves_stored_secret(
    auth_client, organization
):
    smtp_password = "KeepMeSmtpSecretPassword8888"
    sendgrid_key = "SG.KeepMeSendgridSecretKey8888"

    smtp_alert = _create_alert(
        organization,
        "smtp-keep-secret",
        "smtp",
        {
            "host": PUBLIC_SMTP_HOST,
            "port": 587,
            "username": "ops",
            "password": smtp_password,
            "from_email": "old@example.com",
            "use_tls": True,
        },
    )
    sendgrid_alert = _create_alert(
        organization,
        "sendgrid-keep-secret",
        "sendgrid",
        {
            "api_key": sendgrid_key,
            "from_email": "old@example.com",
        },
    )

    # PATCH omitting provider_config altogether keeps stored SMTP password.
    no_cfg_resp = auth_client.patch(
        f"{ALERTS_URL}{smtp_alert.id}/",
        {"cooldown_minutes": 15},
        format="json",
    )
    assert no_cfg_resp.status_code == 200, no_cfg_resp.json()
    no_cfg_body = no_cfg_resp.json()
    _assert_no_secret_fragments(no_cfg_body, smtp_password)
    assert no_cfg_body["result"]["provider_config"]["password"] == MASKED_CREDENTIAL
    smtp_alert.refresh_from_db()
    decrypted_smtp = CredentialManager.decrypt(bytes(smtp_alert.encrypted_config))
    assert decrypted_smtp["password"] == smtp_password

    # PATCH with provider_config omitting password keeps stored SMTP password.
    omit_pw_resp = auth_client.patch(
        f"{ALERTS_URL}{smtp_alert.id}/",
        {
            "provider_config": {
                "host": PUBLIC_SMTP_HOST,
                "port": 587,
                "from_email": "updated@example.com",
            }
        },
        format="json",
    )
    assert omit_pw_resp.status_code == 200, omit_pw_resp.json()
    omit_pw_body = omit_pw_resp.json()
    _assert_no_secret_fragments(omit_pw_body, smtp_password)
    assert omit_pw_body["result"]["provider_config"]["password"] == MASKED_CREDENTIAL
    smtp_alert.refresh_from_db()
    stored_smtp = CredentialManager.decrypt(bytes(smtp_alert.encrypted_config))
    assert stored_smtp["password"] == smtp_password
    assert stored_smtp["from_email"] == "updated@example.com"

    # PATCH with provider_config omitting api_key keeps stored SendGrid key.
    omit_key_resp = auth_client.patch(
        f"{ALERTS_URL}{sendgrid_alert.id}/",
        {"provider_config": {"from_email": "updated-sg@example.com"}},
        format="json",
    )
    assert omit_key_resp.status_code == 200, omit_key_resp.json()
    omit_key_body = omit_key_resp.json()
    _assert_no_secret_fragments(omit_key_body, sendgrid_key)
    assert omit_key_body["result"]["provider_config"]["api_key"] == MASKED_CREDENTIAL
    sendgrid_alert.refresh_from_db()
    stored_sg = CredentialManager.decrypt(bytes(sendgrid_alert.encrypted_config))
    assert stored_sg["api_key"] == sendgrid_key
    assert stored_sg["from_email"] == "updated-sg@example.com"


@pytest.mark.parametrize(
    ("provider", "secret_key", "old_secret", "new_secret", "base_config"),
    [
        (
            "smtp",
            "password",
            "OldSmtpPassword11223344",
            "NewSmtpPassword99887766",
            {
                "host": PUBLIC_SMTP_HOST,
                "port": 587,
                "username": "ops-user",
                "from_email": "alerts@example.com",
                "use_tls": True,
            },
        ),
        (
            "sendgrid",
            "api_key",
            "SG.OldSecretKey11223344",
            "SG.NewSecretKey99887766",
            {"from_email": "alerts@example.com"},
        ),
    ],
)
def test_patch_with_new_credential_replaces_stored_secret_and_masks_response(
    auth_client,
    organization,
    provider,
    secret_key,
    old_secret,
    new_secret,
    base_config,
):
    alert = _create_alert(
        organization,
        f"rotate-{provider}-secret",
        provider,
        {**base_config, secret_key: old_secret},
    )

    patch_resp = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"provider_config": {secret_key: new_secret}},
        format="json",
    )
    assert patch_resp.status_code == 200, patch_resp.json()
    patch_body = patch_resp.json()
    _assert_no_secret_fragments(patch_body, old_secret)
    _assert_no_secret_fragments(patch_body, new_secret)
    assert patch_body["result"]["provider_config"][secret_key] == MASKED_CREDENTIAL

    alert.refresh_from_db()
    stored = CredentialManager.decrypt(bytes(alert.encrypted_config))
    assert stored[secret_key] == new_secret
    for field_name, expected_val in base_config.items():
        assert stored[field_name] == expected_val

    detail_resp = auth_client.get(f"{ALERTS_URL}{alert.id}/")
    assert detail_resp.status_code == 200, detail_resp.json()
    detail_body = detail_resp.json()
    _assert_no_secret_fragments(detail_body, old_secret)
    _assert_no_secret_fragments(detail_body, new_secret)
    assert detail_body["result"]["provider_config"][secret_key] == MASKED_CREDENTIAL


def test_serializer_masks_case_variant_sensitive_keys(organization):
    alert = _create_alert(
        organization,
        "mixed-case-keys-alert",
        "smtp",
        {
            "host": PUBLIC_SMTP_HOST,
            "Password": "MixedCasePassword12345",
            "API_KEY": "SG.UpperCaseKey12345678",
        },
    )

    data = AgentccEmailAlertSerializer(alert).data
    _assert_no_secret_fragments(data, "MixedCasePassword12345")
    _assert_no_secret_fragments(data, "SG.UpperCaseKey12345678")
    assert data["provider_config"] == {
        "host": PUBLIC_SMTP_HOST,
        "Password": MASKED_CREDENTIAL,
        "API_KEY": MASKED_CREDENTIAL,
    }
