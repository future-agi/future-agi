"""Email alert writes only take text for a saved password or API key."""

import pytest
from cryptography.fernet import Fernet
from rest_framework.exceptions import ValidationError

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.serializers.email_alert import AgentccEmailAlertWriteSerializer
from integrations.services.credentials import CredentialManager


@pytest.mark.parametrize("key", ["password", "api_key"])
@pytest.mark.parametrize("bad", [None, 0, True, ["x"], {"a": "b"}])
def test_non_string_credential_is_refused(key, bad):
    with pytest.raises(ValidationError) as caught:
        AgentccEmailAlertWriteSerializer().validate_provider_config(
            {"host": "smtp.example.test", key: bad}
        )

    assert f"{key} must be a string" in str(caught.value.detail[0])


def test_string_credentials_and_other_settings_are_accepted():
    config = {"host": "smtp.example.test", "password": "synthetic", "port": 587}

    assert AgentccEmailAlertWriteSerializer().validate_provider_config(config) == config


def test_config_without_credentials_is_accepted():
    config = {"host": "smtp.example.test"}

    assert AgentccEmailAlertWriteSerializer().validate_provider_config(config) == config


ALERTS_URL = "/agentcc/email-alerts/"


@pytest.fixture
def _alert_env(settings, monkeypatch):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", lambda *a, **kw: None)


def _sendgrid_payload(**overrides):
    return {
        "name": "Checkout errors",
        "recipients": ["ops@example.com"],
        "events": ["error.occurred"],
        "provider": "sendgrid",
        "provider_config": {"api_key": "sg.test", "from_email": "alerts@example.com"},
        **overrides,
    }


def _saved_alert(user, **fields):
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=user.organization,
        **{
            "name": "Saved alert",
            "recipients": ["ops@example.com"],
            "events": ["error.occurred"],
            "provider": "sendgrid",
            "encrypted_config": CredentialManager.encrypt(
                {"api_key": "sg.saved", "from_email": "alerts@example.com"}
            ),
            **fields,
        },
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("_alert_env")
@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"recipients": []}, "recipients"),
        ({"recipients": ["not an email@"]}, "recipients"),
        ({"events": []}, "events"),
        ({"provider_config": {"from_email": "alerts@example.com"}}, "provider_config"),
        (
            {"provider_config": {"api_key": "sg.test", "from_email": ""}},
            "provider_config",
        ),
        (
            {
                "provider": "smtp",
                "provider_config": {"port": 587, "from_email": "alerts@example.com"},
            },
            "provider_config",
        ),
        (
            {
                "provider": "smtp",
                "provider_config": {
                    "host": "smtp.example.com",
                    "username": "ops",
                    "from_email": "alerts@example.com",
                },
            },
            "provider_config",
        ),
        ({"cooldown_minutes": -1}, "cooldown_minutes"),
        ({"cooldown_minutes": ""}, "cooldown_minutes"),
        ({"thresholds": {"window_minutes": 0}}, "thresholds"),
    ],
)
def test_create_refuses_an_incomplete_alert(auth_client, overrides, field):
    response = auth_client.post(
        ALERTS_URL, _sendgrid_payload(**overrides), format="json"
    )

    assert response.status_code == 400
    assert field in response.json()["details"]
    assert not AgentccEmailAlert.no_workspace_objects.exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("_alert_env")
def test_create_refuses_a_name_already_used(auth_client, user):
    _saved_alert(user, name="Checkout errors")

    response = auth_client.post(ALERTS_URL, _sendgrid_payload(), format="json")

    assert response.status_code == 400
    assert response.json()["details"]["name"] == [
        "An email alert with this name already exists."
    ]


@pytest.mark.django_db
@pytest.mark.usefixtures("_alert_env")
def test_incomplete_saved_alert_turns_off_but_not_on(auth_client, user):
    alert = _saved_alert(user, recipients=[], is_active=True)
    url = f"{ALERTS_URL}{alert.id}/"

    turned_off = auth_client.patch(url, {"is_active": False}, format="json")
    turned_on = auth_client.patch(url, {"is_active": True}, format="json")

    assert turned_off.status_code == 200
    assert turned_on.status_code == 400
    alert.refresh_from_db()
    assert alert.is_active is False


@pytest.mark.django_db
@pytest.mark.usefixtures("_alert_env")
def test_provider_switch_does_not_keep_the_old_key(auth_client, user):
    alert = _saved_alert(user)
    url = f"{ALERTS_URL}{alert.id}/"

    without_key = auth_client.patch(
        url,
        {"provider": "resend", "provider_config": {"from_email": "a@example.com"}},
        format="json",
    )
    with_key = auth_client.patch(
        url,
        {
            "provider": "resend",
            "provider_config": {"api_key": "re.new", "from_email": "a@example.com"},
        },
        format="json",
    )

    assert without_key.status_code == 400
    assert with_key.status_code == 200
    alert.refresh_from_db()
    assert CredentialManager.decrypt(bytes(alert.encrypted_config)) == {
        "api_key": "re.new",
        "from_email": "a@example.com",
    }
