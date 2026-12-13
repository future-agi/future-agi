"""update-guardrail and update-config refuse plaintext partner credentials.

Both routes store the guardrail config as sent, so a partner credential sent
in plain text would be saved and copied into every later config version.
They refuse it; the encrypted placeholder a read returns is accepted. All
values are synthetic.
"""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccOrgConfig
from agentcc.services.org_config_secrets import (
    contains_plaintext_guardrail_secret,
    mask_guardrail_secrets,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

DUMMY = "synthetic-partner-credential-0001"
PARTNER_KEYS = ("api_key", "token", "client_id", "client_secret")
SECRET_DETECTION = {
    "enabled": True,
    "action": "block",
    "config": {"types": ["jwt", "private_key"]},
}


def _versions(user):
    return list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=user.organization, deleted=False
        )
        .order_by("version")
        .values_list("version", "is_active")
    )


def _start(user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )


def _stored_text(user):
    return str(
        list(
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=user.organization
            ).values_list("guardrails", flat=True)
        )
    )


@pytest.mark.unit
def test_check_names_in_a_checks_map_are_not_credential_names():
    # "secret-detection" names a built-in check, not a credential field.
    section = {
        "checks": {
            "secret-detection": SECRET_DETECTION,
            "secrets-detector": SECRET_DETECTION,
        }
    }
    assert not contains_plaintext_guardrail_secret(section)
    assert mask_guardrail_secrets(section) == section
    # A credential inside such an entry is still found and masked.
    leaky = {"checks": {"secret-detection": {**SECRET_DETECTION, "api_key": DUMMY}}}
    assert contains_plaintext_guardrail_secret(leaky)
    masked = mask_guardrail_secrets(leaky)
    assert masked["checks"]["secret-detection"]["api_key"] == ENCRYPTED_SENTINEL
    assert masked["checks"]["secret-detection"]["enabled"] is True


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize("key", PARTNER_KEYS)
@pytest.mark.parametrize("nested", [True, False])
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_refuses_plaintext_credential(
    push, auth_client, user, key, nested
):
    _start(user)
    config = {"enabled": True, "action": "block"}
    if nested:
        config["config"] = {key: DUMMY}
    else:
        config[key] = DUMMY
    response = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {"name": "lakera-guard", "config": config},
        format="json",
    )
    assert response.status_code == 400, response.json()
    assert DUMMY not in str(response.json())
    push.assert_not_called()
    assert _versions(user) == [(1, True)]
    assert DUMMY not in _stored_text(user)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_accepts_the_encrypted_placeholder(push, auth_client, user):
    _start(user)
    response = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {
            "name": "lakera-guard",
            "config": {"enabled": False, "config": {"api_key": ENCRYPTED_SENTINEL}},
        },
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert [v for v, active in _versions(user) if active] == [2]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize("key", PARTNER_KEYS)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_config_refuses_plaintext_guardrail_credential(
    push, auth_client, user, key
):
    _start(user)
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {
            "guardrails": {
                "checks": {"lakera-guard": {"enabled": False, "config": {key: DUMMY}}}
            }
        },
        format="json",
    )
    assert response.status_code == 400, response.json()
    assert DUMMY not in str(response.json())
    push.assert_not_called()
    assert _versions(user) == [(1, True)]
    assert DUMMY not in _stored_text(user)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_config_saves_secret_detection_check_unmasked(push, auth_client, user):
    # The check name holds "secret"; neither the refusal nor read masking
    # treats it as a credential.
    _start(user)
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"guardrails": {"checks": {"secret-detection": SECRET_DETECTION}}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    read = auth_client.get("/agentcc/gateways/default/config/")
    assert read.status_code == 200, read.json()
    assert ENCRYPTED_SENTINEL not in str(read.json())
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert saved.guardrails["checks"]["secret-detection"]["enabled"] is True
