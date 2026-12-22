"""Required provider credentials on enabled AI-powered guardrail checks."""

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization
from accounts.models.user import OrgApiKey
from agentcc.models import AgentccOrgConfig
from agentcc.serializers.org_config import (
    MissingGuardrailCredentials,
    validate_guardrail_credentials,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ORG = "/agentcc/org-configs/"
UPDATE = "/agentcc/gateways/default/update-guardrail/"
TOGGLE = "/agentcc/gateways/default/toggle-guardrail/"
ORG_PUSH = "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
GW_PUSH = "agentcc.views.gateway.push_org_config"


def _seed(
    organization: Organization,
    guardrails: dict,
    *,
    version: int = 1,
    active: bool = True,
) -> AgentccOrgConfig:
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=active,
        guardrails=guardrails,
    )


def test_futureagi_eval_rejects_empty_credentials_without_inherited_key(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(organization, {"checks": {}})
    payload = {
        "guardrails": {
            "checks": {
                "futureagi-eval": {
                    "enabled": True,
                    "config": {"eval_ids": ["tpl-1"]},
                }
            }
        }
    }
    with patch(ORG_PUSH, return_value=True) as push:
        resp = auth_client.post(ORG, payload, format="json")
    assert resp.status_code == 400, resp.json()
    body = resp.json()
    assert body["code"] == "missing_guardrail_credentials"
    assert body["attr"] == "guardrails.checks.futureagi-eval.config.api_key"
    push.assert_not_called()


def test_futureagi_eval_rejects_partial_credentials_even_with_inherited_key(
    auth_client: APIClient, organization: Organization
) -> None:
    OrgApiKey.no_workspace_objects.create(
        organization=organization,
        api_key="fi-sys-key",
        secret_key="fi-sys-secret",
        type="system",
        enabled=True,
    )
    _seed(organization, {"checks": {}})
    payload = {
        "guardrails": {
            "checks": {
                "futureagi-eval": {
                    "enabled": True,
                    "config": {
                        "eval_ids": ["tpl-1"],
                        "api_key": "explicit-api-key",
                        "secret_key": "",
                    },
                }
            }
        }
    }
    with patch(ORG_PUSH, return_value=True) as push:
        resp = auth_client.post(ORG, payload, format="json")
    assert resp.status_code == 400, resp.json()
    body = resp.json()
    assert body["code"] == "missing_guardrail_credentials"
    assert body["attr"] == "guardrails.checks.futureagi-eval.config.secret_key"
    push.assert_not_called()


def test_futureagi_eval_accepts_inherited_system_key_for_local_platform(
    auth_client: APIClient, organization: Organization
) -> None:
    OrgApiKey.no_workspace_objects.create(
        organization=organization,
        api_key="fi-sys-key",
        secret_key="fi-sys-secret",
        type="system",
        enabled=True,
    )
    _seed(organization, {"checks": {}})
    payload = {
        "guardrails": {
            "checks": {
                "futureagi-eval": {
                    "enabled": True,
                    "config": {"eval_ids": ["tpl-1"]},
                }
            }
        }
    }
    with patch(ORG_PUSH, return_value=True) as push:
        resp = auth_client.post(ORG, payload, format="json")
    assert resp.status_code == 200, resp.json()
    push.assert_called_once()


def test_futureagi_eval_accepts_previously_saved_credentials_without_reentry(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(
        organization,
        {
            "checks": {
                "futureagi-eval": {
                    "enabled": False,
                    "config": {
                        "eval_ids": ["tpl-1"],
                        "api_key": "saved-api-key",
                        "secret_key": "saved-secret-key",
                    },
                }
            }
        },
    )
    payload = {
        "guardrails": {
            "checks": {
                "futureagi-eval": {
                    "enabled": True,
                    "config": {
                        "eval_ids": ["tpl-1"],
                        "api_key": ENCRYPTED_SENTINEL,
                        "secret_key": ENCRYPTED_SENTINEL,
                    },
                }
            }
        }
    }
    with patch(ORG_PUSH, return_value=True) as push:
        resp = auth_client.post(ORG, payload, format="json")
    assert resp.status_code == 200, resp.json()
    push.assert_called_once()


def test_disabled_ai_check_can_be_saved_without_credentials(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(organization, {"checks": {}})
    payload = {
        "guardrails": {
            "checks": {
                "bedrock-guardrails": {
                    "enabled": False,
                    "config": {"guardrail_id": "gr-1", "access_key": "ak"},
                }
            }
        }
    }
    with patch(ORG_PUSH, return_value=True) as push:
        resp = auth_client.post(ORG, payload, format="json")
    assert resp.status_code == 200, resp.json()
    push.assert_called_once()


@pytest.mark.parametrize(
    "check_name,config,expected_key",
    [
        ("lakera-guard", {}, "api_key"),
        (
            "llama-guard",
            {"endpoint": "https://api.together.xyz/v1/chat/completions"},
            "api_key",
        ),
        ("bedrock-guardrails", {"access_key": "ak-only"}, "secret_key"),
        ("crowdstrike-aidr", {"client_id": "cid-only"}, "client_secret"),
        ("pangea-guard", {"domain": "aws.us.pangea.cloud"}, "token"),
    ],
)
def test_partner_providers_reject_missing_required_credentials(
    auth_client: APIClient,
    organization: Organization,
    check_name: str,
    config: dict,
    expected_key: str,
) -> None:
    _seed(organization, {"checks": {}})
    payload = {
        "guardrails": {
            "checks": {
                check_name: {
                    "enabled": True,
                    "config": config,
                }
            }
        }
    }
    with patch(ORG_PUSH, return_value=True) as push:
        resp = auth_client.post(ORG, payload, format="json")
    assert resp.status_code == 400, resp.json()
    body = resp.json()
    assert body["code"] == "missing_guardrail_credentials"
    assert body["attr"] == f"guardrails.checks.{check_name}.config.{expected_key}"
    push.assert_not_called()


def test_gateway_update_and_toggle_reject_missing_credentials(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed(
        organization,
        {
            "checks": {
                "crowdstrike-aidr": {
                    "enabled": False,
                    "config": {"client_id": "cid-only"},
                }
            }
        },
    )
    with patch(GW_PUSH, return_value=True) as push:
        resp_toggle = auth_client.post(
            TOGGLE, {"name": "crowdstrike-aidr", "enabled": True}, format="json"
        )
        resp_update = auth_client.post(
            UPDATE,
            {
                "name": "lakera-guard",
                "config": {"enabled": True, "config": {}},
            },
            format="json",
        )
    assert resp_toggle.status_code == 400, resp_toggle.json()
    assert resp_toggle.json()["code"] == "missing_guardrail_credentials"
    assert resp_update.status_code == 400, resp_update.json()
    assert resp_update.json()["code"] == "missing_guardrail_credentials"
    push.assert_not_called()


def test_activate_rejects_version_with_missing_credentials(
    auth_client: APIClient, organization: Organization
) -> None:
    bad = _seed(
        organization,
        {
            "checks": {
                "futureagi-eval": {
                    "enabled": True,
                    "config": {
                        "eval_ids": ["tpl-1"],
                        "api_key": "only-api-key",
                    },
                }
            }
        },
        version=1,
        active=False,
    )
    _seed(organization, {"checks": {}}, version=2, active=True)
    with patch(ORG_PUSH, return_value=True) as push:
        resp = auth_client.post(f"{ORG}{bad.id}/activate/", {}, format="json")
    assert resp.status_code == 400, resp.json()
    assert resp.json()["code"] == "missing_guardrail_credentials"
    push.assert_not_called()


def test_enable_disabled_org_check_preserves_saved_encrypted_sentinel() -> None:
    policy_previous = {
        "checks": {
            "azure-content-safety": {
                "enabled": False,
                "_policy": {"id": "pol-1"},
                "config": {
                    "endpoint": "https://guard.example.com/v1",
                    "api_key": ENCRYPTED_SENTINEL,
                },
            }
        }
    }
    policy_current = {
        "checks": {
            "azure-content-safety": {
                "enabled": True,
                "_policy": {"id": "pol-1"},
                "config": {
                    "endpoint": "https://guard.example.com/v1",
                    "api_key": ENCRYPTED_SENTINEL,
                },
            }
        }
    }
    # Enabling a disabled policy-backed check whose prior row holds the
    # encrypted sentinel must succeed.
    validate_guardrail_credentials(policy_previous, policy_current)

    # Without _policy, the placeholder has no vaulted credential behind it and
    # must be refused even when the disabled prior row held the placeholder.
    unbacked_previous = {
        "checks": {
            "azure-content-safety": {
                "enabled": False,
                "config": {
                    "endpoint": "https://guard.example.com/v1",
                    "api_key": ENCRYPTED_SENTINEL,
                },
            }
        }
    }
    unbacked_current = {
        "checks": {
            "azure-content-safety": {
                "enabled": True,
                "config": {
                    "endpoint": "https://guard.example.com/v1",
                    "api_key": ENCRYPTED_SENTINEL,
                },
            }
        }
    }
    with pytest.raises(MissingGuardrailCredentials):
        validate_guardrail_credentials(unbacked_previous, unbacked_current)

    # A new/spoofed sentinel without a prior stored encrypted credential stays
    # rejected.
    with pytest.raises(MissingGuardrailCredentials):
        validate_guardrail_credentials({"checks": {}}, unbacked_current)
