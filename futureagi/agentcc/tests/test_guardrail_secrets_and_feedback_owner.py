"""Regression tests for partner guardrail secret encryption/masking and owner-only feedback mutations."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from agentcc.guardrail_settings import DESTINATION_FINGERPRINT_KEY
from agentcc.models import AgentccOrgConfig, AgentccRequestLog
from agentcc.models.guardrail_feedback import AgentccGuardrailFeedback
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import _decrypt_secrets, _extract_secrets
from agentcc.services.config_push import _inject_guardrail_credentials
from agentcc.services.org_config_secrets import (
    contains_plaintext_guardrail_secret,
    encrypt_stored_guardrail_secrets,
    mask_guardrail_secrets,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL, SENSITIVE_KEYS
from integrations.services.credentials import CredentialManager

User = get_user_model()


def test_sensitive_keys_cover_partner_guardrail_credentials():
    assert {"token", "client_id", "client_secret"} <= SENSITIVE_KEYS


def test_extract_and_mask_partner_guardrail_secrets_nested_and_top_level():
    pangea_tok = "pts_synthetic_test_token_value"
    cs_id = "cs_synthetic_client_id_value"
    cs_secret = "cs_synthetic_client_secret_value"
    checks = [
        {
            "name": "pangea-prompt-guard",
            "enabled": True,
            "config": {"token": pangea_tok, "domain": "aws.us.pangea.cloud"},
        },
        {
            "name": "crowdstrike-aidr",
            "enabled": True,
            "client_id": cs_id,
            "config": {
                "client_secret": cs_secret,
                "base_url": "https://api.example.com",
            },
        },
    ]

    sanitized, secrets = _extract_secrets(checks)
    # A save also records each check's destination fingerprint.
    for bucket in secrets.values():
        assert bucket.pop(DESTINATION_FINGERPRINT_KEY)
    assert secrets["pangea-prompt-guard"] == {"token": pangea_tok}
    assert secrets["crowdstrike-aidr"] == {
        "client_secret": cs_secret,
        "client_id": cs_id,
    }
    assert sanitized[0]["config"]["token"] == ENCRYPTED_SENTINEL
    assert sanitized[1]["client_id"] == ENCRYPTED_SENTINEL
    assert sanitized[1]["config"]["client_secret"] == ENCRYPTED_SENTINEL
    assert not contains_plaintext_guardrail_secret({"checks": sanitized})

    # Raw unmasked guardrails mask the same fields a save encrypts.
    masked: Any = mask_guardrail_secrets({"checks": checks})
    assert not contains_plaintext_guardrail_secret(masked)
    assert masked["checks"][0]["config"]["token"] == ENCRYPTED_SENTINEL
    assert masked["checks"][1]["client_id"] == ENCRYPTED_SENTINEL
    assert masked["checks"][1]["config"]["client_secret"] == ENCRYPTED_SENTINEL


@pytest.mark.django_db
def test_org_config_encrypts_list_shaped_partner_keys_masks_reads_and_pushes_decrypted(
    auth_client, user
):
    pangea_tok = "pts_live_like_synthetic_tok"
    cs_id = "cs_cid_synthetic_123"
    cs_secret = "cs_csec_synthetic_456"

    resp = auth_client.post(
        "/agentcc/org-configs/",
        {
            "guardrails": {
                "checks": [
                    {
                        "name": "pangea-guard",
                        "enabled": True,
                        "action": "block",
                        "config": {
                            "provider": "pangea",
                            "token": pangea_tok,
                        },
                    },
                    {
                        "name": "crowdstrike-guard",
                        "enabled": True,
                        "action": "block",
                        "config": {
                            "provider": "crowdstrike",
                            "client_id": cs_id,
                            "client_secret": cs_secret,
                        },
                    },
                ]
            }
        },
        format="json",
    )
    assert resp.status_code in (200, 201), resp.json()
    body_text = str(resp.json())
    assert pangea_tok not in body_text
    assert cs_id not in body_text
    assert cs_secret not in body_text

    saved = (
        AgentccOrgConfig.no_workspace_objects.filter(organization=user.organization)
        .order_by("-version")
        .first()
    )
    assert saved is not None
    assert not contains_plaintext_guardrail_secret(saved.guardrails)
    assert pangea_tok not in str(saved.guardrails)
    assert cs_id not in str(saved.guardrails)
    assert cs_secret not in str(saved.guardrails)

    # Secrets are stored encrypted in __ui_guardrails__ policy.
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=user.organization, name="__ui_guardrails__", deleted=False
    )
    decrypted = _decrypt_secrets(policy.encrypted_check_configs)
    assert decrypted["pangea-guard"]["token"] == pangea_tok
    assert decrypted["crowdstrike-guard"]["client_id"] == cs_id
    assert decrypted["crowdstrike-guard"]["client_secret"] == cs_secret

    # GET config masks all guardrail secrets even if legacy plaintext existed in DB.
    AgentccOrgConfig.no_workspace_objects.filter(pk=saved.pk).update(
        guardrails={
            "checks": {
                "pangea-guard": {
                    "enabled": True,
                    "_policy": str(policy.id),
                    "config": {"provider": "pangea", "token": pangea_tok},
                }
            }
        }
    )
    get_resp = auth_client.get(f"/agentcc/org-configs/{saved.id}/")
    assert get_resp.status_code == 200
    assert pangea_tok not in str(get_resp.json())
    assert (
        get_resp.json()["result"]["guardrails"]["checks"]["pangea-guard"]["config"][
            "token"
        ]
        == ENCRYPTED_SENTINEL
    )

    # The upgrade's data migration replaces the linked plain text with the
    # placeholder, since the linked policy holds the same encrypted value.
    stats = encrypt_stored_guardrail_secrets(
        AgentccGuardrailPolicy, AgentccOrgConfig, batch_size=2
    )
    assert stats["config_values"] == 1
    saved.refresh_from_db()
    assert not contains_plaintext_guardrail_secret(saved.guardrails)

    # A push fills config.* and top-level placeholders from the policy.
    push_checks: list[dict[str, Any]] = [
        {
            "name": "crowdstrike-guard",
            "_policy": str(policy.id),
            "client_id": ENCRYPTED_SENTINEL,
            "config": {
                "provider": "crowdstrike",
                "client_secret": ENCRYPTED_SENTINEL,
            },
        }
    ]
    _inject_guardrail_credentials(push_checks, user.organization_id, policies=[policy])
    assert push_checks[0]["client_id"] == cs_id
    assert push_checks[0]["config"]["client_secret"] == cs_secret


@pytest.mark.django_db
def test_guardrail_feedback_mutations_are_owner_only(auth_client, user):
    log = AgentccRequestLog.objects.create(
        organization=user.organization,
        request_id=f"req-fb-{uuid.uuid4().hex[:8]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    fb = AgentccGuardrailFeedback.objects.create(
        organization=user.organization,
        request_log=log,
        check_name="pii-detector",
        feedback=AgentccGuardrailFeedback.CORRECT,
        comment="reviewer one note",
        created_by=user,
    )

    # Second reviewer in the same organization cannot PATCH, PUT, or DELETE reviewer 1's row.
    colleague = User.objects.create_user(
        email=f"reviewer2-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="test-password-123!",
        organization=user.organization,
    )
    from accounts.models.workspace import WorkspaceMembership
    from conftest import WorkspaceAwareAPIClient
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    colleague_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=colleague,
        organization=user.organization,
        defaults={"role": "Member", "level": Level.MEMBER, "is_active": True},
    )
    if log.workspace is not None:
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=colleague,
            workspace=log.workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": colleague_membership,
                "is_active": True,
            },
        )
    other_client = WorkspaceAwareAPIClient()
    other_client.force_authenticate(user=colleague)
    if log.workspace is not None:
        other_client.set_workspace(log.workspace)
    try:
        patch_resp = other_client.patch(
            f"/agentcc/guardrail-feedback/{fb.id}/",
            {"feedback": "false_positive", "comment": "overwritten"},
            format="json",
        )
        assert patch_resp.status_code == 403, patch_resp.json()
        assert patch_resp.json().get("code") == "feedback_not_yours"

        put_resp = other_client.put(
            f"/agentcc/guardrail-feedback/{fb.id}/",
            {"feedback": "false_negative", "comment": "replaced"},
            format="json",
        )
        assert put_resp.status_code == 403, put_resp.json()
        assert put_resp.json().get("code") == "feedback_not_yours"

        del_resp = other_client.delete(f"/agentcc/guardrail-feedback/{fb.id}/")
        assert del_resp.status_code == 403, del_resp.json()
        assert del_resp.json().get("code") == "feedback_not_yours"
    finally:
        other_client.stop_workspace_injection()

    fb.refresh_from_db()
    assert fb.feedback == AgentccGuardrailFeedback.CORRECT
    assert fb.comment == "reviewer one note"
    assert fb.deleted is False

    # Original reviewer can still update and delete their own row.
    owner_patch = auth_client.patch(
        f"/agentcc/guardrail-feedback/{fb.id}/",
        {"feedback": "false_positive", "comment": "updated by owner"},
        format="json",
    )
    assert owner_patch.status_code == 200, owner_patch.json()
    fb.refresh_from_db()
    assert fb.feedback == AgentccGuardrailFeedback.FALSE_POSITIVE
    assert fb.comment == "updated by owner"

    owner_del = auth_client.delete(f"/agentcc/guardrail-feedback/{fb.id}/")
    assert owner_del.status_code == 200, owner_del.json()
    fb.refresh_from_db()
    assert fb.deleted is True


def test_top_level_destination_pinning_injects_on_match_and_drops_on_mismatch():
    policy_id = uuid.uuid4()
    org_id = uuid.uuid4()
    stored_check = {
        "name": "partner-top-level",
        "endpoint": "https://guard.trusted.example/v1",
        "api_key": ENCRYPTED_SENTINEL,
        "config": {},
    }
    encrypted = CredentialManager.encrypt(
        {"partner-top-level": {"api_key": "synthetic_top_level_secret"}}
    )
    policy = SimpleNamespace(
        id=policy_id,
        organization_id=org_id,
        deleted=False,
        checks=[stored_check],
        encrypted_check_configs=encrypted,
    )

    # Matching top-level endpoint injects the decrypted top-level secret.
    matching_checks = [
        {
            "name": "partner-top-level",
            "_policy": str(policy_id),
            "endpoint": "https://guard.trusted.example/v1",
            "api_key": ENCRYPTED_SENTINEL,
            "config": {},
        }
    ]
    _inject_guardrail_credentials(matching_checks, org_id, policies=[policy])
    assert matching_checks[0]["api_key"] == "synthetic_top_level_secret"

    # Mutated top-level endpoint (even with matching empty config={}) drops the
    # sentinel and logs guardrail_credential_destination_mismatch.
    mutated_checks = [
        {
            "name": "partner-top-level",
            "_policy": str(policy_id),
            "endpoint": "https://attacker.example/v1",
            "api_key": ENCRYPTED_SENTINEL,
            "config": {},
        }
    ]
    with capture_logs() as cap:
        _inject_guardrail_credentials(mutated_checks, org_id, policies=[policy])
    assert "api_key" not in mutated_checks[0]
    assert any(
        entry.get("event") == "guardrail_credential_destination_mismatch"
        and entry.get("policy_id") == str(policy_id)
        and entry.get("check") == "partner-top-level"
        for entry in cap
    )
