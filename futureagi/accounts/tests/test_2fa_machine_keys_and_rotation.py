"""Tests for 2FA machine-key visibility, system-key read auditing, and rotation."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pyotp
import pytest
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.key_scopes import SCOPE_FULL, SCOPE_OBSERVE_READ
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.models.workspace import Workspace
from accounts.services.offboarding import offboard_organization_member
from accounts.services.personal_key_lifecycle import revoke_personal_keys
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.tests.personal_keys import personal_key_for
from model_hub.models.api_key import mask_key
from simulate.tests.test_coding_agent_key import MINT_URL, _job, _versioned
from tfc.constants.levels import Level
from tfc.tests.sign_in import sign_in

AFFECTED_KEYS_URL = "/accounts/organization/2fa-policy/affected-keys/"
SYSTEM_KEY_URL = "/accounts/keys/"
FIRST_CHECKS_URL = "/accounts/first-checks/"

pytestmark = pytest.mark.django_db


def _require_2fa(organization, *, started_ago=timedelta(days=30), grace_days=7):
    organization.require_2fa = True
    organization.require_2fa_enforced_at = timezone.now() - started_ago
    organization.require_2fa_grace_period_days = grace_days
    organization.save()
    organization.refresh_from_db()


def _enroll_totp(user):
    _device, _uri, secret = create_totp_device(user)
    confirm_totp_device(user, pyotp.TOTP(secret).now())


def _member(organization, *, level=Level.MEMBER, active=True):
    role = Level.LEVEL_TO_ORG_STRING[level]
    member = User.objects.create_user(
        email=f"synthetic-{uuid.uuid4().hex[:12]}@example.invalid",
        name="Synthetic Member",
        organization=organization,
        organization_role=role,
        is_active=active,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    return member


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _hosted_harness(settings):
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"


def test_affected_keys_lists_machine_keys_minted_without_2fa_and_excludes_2fa_keys(
    signed_in_client, user, organization, workspace, settings
):
    """Admins see machine keys (system, coding_agent, rl_trainer) minted without
    2FA, while machine keys minted with 2FA or belonging to another org are excluded."""
    _hosted_harness(settings)
    settings.HARNESS_VERSIONING_ENABLED = True
    environment = _versioned(_job(workspace))
    # Renamed in the page: only the name people see changed.
    Workspace.objects.filter(pk=workspace.pk).update(display_name="Research")

    # Before Require-2FA is enabled, a member without 2FA mints coding_agent and
    # rl_trainer keys, and an admin without 2FA creates/reads the system key.
    no_2fa_admin = _member(organization, level=Level.ADMIN)
    no_2fa_client = sign_in(no_2fa_admin, workspace=workspace)

    sys_resp = no_2fa_client.get(SYSTEM_KEY_URL)
    assert sys_resp.status_code == 200, sys_resp.content
    system_key = OrgApiKey.no_workspace_objects.get(id=sys_resp.json()["data"]["id"])

    coding_resp = no_2fa_client.post(
        MINT_URL,
        {
            "key_name": "Synthetic no-2fa coding agent",
            "type": "coding_agent",
            "simulation_environment_id": str(environment.id),
        },
        format="json",
    )
    assert coding_resp.status_code == 200, coding_resp.content
    coding_key = OrgApiKey.no_workspace_objects.get(
        id=coding_resp.json()["result"]["key_id"]
    )

    trainer_resp = no_2fa_client.post(
        MINT_URL,
        {"key_name": "Synthetic no-2fa trainer", "type": "rl_trainer"},
        format="json",
    )
    assert trainer_resp.status_code == 200, trainer_resp.content
    trainer_key = OrgApiKey.no_workspace_objects.get(
        id=trainer_resp.json()["result"]["key_id"]
    )

    # An admin WITH 2FA mints an rl_trainer key (must NOT be flagged).
    _enroll_totp(user)
    with_2fa_resp = signed_in_client.post(
        MINT_URL,
        {"key_name": "Synthetic 2fa trainer", "type": "rl_trainer"},
        format="json",
    )
    assert with_2fa_resp.status_code == 200, with_2fa_resp.content
    with_2fa_key_id = with_2fa_resp.json()["result"]["key_id"]

    # Another org's machine keys must never leak across tenant boundaries.
    other_org = Organization.objects.create(name="Synthetic other org")
    other_admin = _member(other_org, level=Level.ADMIN)
    OrgApiKey.no_workspace_objects.create(
        name="Other org trainer",
        organization=other_org,
        type="rl_trainer",
        minted_by=other_admin,
    )
    OrgApiKey.no_workspace_objects.create(
        name="Other org system",
        organization=other_org,
        type="system",
        minted_by=other_admin,
    )

    # Even if the original minter later enrolls 2FA, the keys they minted
    # without 2FA remain surfaced until revoked or rotated.
    _enroll_totp(no_2fa_admin)
    _require_2fa(organization)

    response = signed_in_client.get(AFFECTED_KEYS_URL)
    assert response.status_code == 200, response.content
    data = response.json()
    assert data["status"] == "enforced"
    assert data["has_active_system_key"] is True

    by_id = {row["id"]: row for row in data["machine_keys"]}
    assert set(by_id) == {str(system_key.id), str(coding_key.id), str(trainer_key.id)}
    assert with_2fa_key_id not in by_id

    assert by_id[str(system_key.id)]["type"] == "system"
    assert by_id[str(system_key.id)]["reason"] == "minted_without_2fa"
    assert by_id[str(system_key.id)]["can_rotate"] is True
    assert by_id[str(system_key.id)]["api_key"] == mask_key(system_key.api_key)
    assert "secret_key" not in by_id[str(system_key.id)]

    assert by_id[str(coding_key.id)]["type"] == "coding_agent"
    assert by_id[str(coding_key.id)]["reason"] == "minted_without_2fa"
    assert by_id[str(coding_key.id)]["can_rotate"] is False
    assert by_id[str(coding_key.id)]["minted_by_id"] == str(no_2fa_admin.id)
    assert by_id[str(coding_key.id)]["workspace_name"] == "Research"

    assert by_id[str(trainer_key.id)]["type"] == "rl_trainer"
    assert by_id[str(trainer_key.id)]["reason"] == "minted_without_2fa"
    assert by_id[str(trainer_key.id)]["can_rotate"] is False

    # The non-2FA read when creating the system key is also surfaced.
    assert len(data["system_key_reads"]) == 1
    read_row = data["system_key_reads"][0]
    assert read_row["key_id"] == str(system_key.id)
    assert read_row["user_id"] == str(no_2fa_admin.id)
    assert read_row["user_email"] == no_2fa_admin.email
    assert read_row["api_key"] == mask_key(system_key.api_key)


def test_legacy_untraced_system_key_and_non_2fa_reads_are_surfaced(
    signed_in_client, user, organization, workspace
):
    """A pre-existing system key with no audit history is flagged as untraced,
    and any subsequent read by an admin without 2FA is recorded and listed."""
    _enroll_totp(user)
    legacy_system_key = OrgApiKey.no_workspace_objects.create(
        name="system_org_key",
        organization=organization,
        type="system",
    )

    # Without any reads yet, the legacy system key is surfaced as untraced_history.
    initial = signed_in_client.get(AFFECTED_KEYS_URL)
    assert initial.status_code == 200, initial.content
    initial_data = initial.json()
    assert [row["id"] for row in initial_data["machine_keys"]] == [
        str(legacy_system_key.id)
    ]
    assert initial_data["machine_keys"][0]["reason"] == "untraced_history"
    assert initial_data["system_key_reads"] == []

    # Admin with 2FA reads the system key: NOT listed in non-2FA reads.
    with_2fa_read = signed_in_client.get(SYSTEM_KEY_URL)
    assert with_2fa_read.status_code == 200, with_2fa_read.content

    # Another admin WITHOUT 2FA reads the system key before Require-2FA is turned on.
    reader_without_2fa = _member(organization, level=Level.ADMIN)
    no_2fa_read = sign_in(reader_without_2fa, workspace=workspace).get(SYSTEM_KEY_URL)
    assert no_2fa_read.status_code == 200, no_2fa_read.content

    _require_2fa(organization)

    after = signed_in_client.get(AFFECTED_KEYS_URL)
    assert after.status_code == 200, after.content
    after_data = after.json()
    assert [row["id"] for row in after_data["machine_keys"]] == [
        str(legacy_system_key.id)
    ]
    assert after_data["machine_keys"][0]["reason"] == "read_without_2fa"
    assert [row["user_id"] for row in after_data["system_key_reads"]] == [
        str(reader_without_2fa.id)
    ]


def test_preexisting_machine_key_fallback_uses_2fa_creation_time(
    signed_in_client, user, organization
):
    """Pre-existing machine keys without audit metadata fall back to checking
    whether the minter held 2FA when the key was created."""
    _enroll_totp(user)
    passkey_user = _member(organization)
    WebAuthnCredential.objects.create(
        user=passkey_user,
        credential_id=f"synthetic-{uuid.uuid4().hex}",
        public_key="synthetic-public-key",
    )
    key_with_passkey = OrgApiKey.no_workspace_objects.create(
        name="Preexisting passkey trainer",
        organization=organization,
        type="rl_trainer",
        minted_by=passkey_user,
    )

    late_2fa_user = _member(organization)
    key_before_2fa = OrgApiKey.no_workspace_objects.create(
        name="Preexisting late-2fa trainer",
        organization=organization,
        type="rl_trainer",
        minted_by=late_2fa_user,
    )
    OrgApiKey.no_workspace_objects.filter(pk=key_before_2fa.pk).update(
        created_at=timezone.now() - timedelta(days=5)
    )
    _enroll_totp(late_2fa_user)

    _require_2fa(organization)
    response = signed_in_client.get(AFFECTED_KEYS_URL)
    assert response.status_code == 200, response.content
    flagged_ids = {row["id"] for row in response.json()["machine_keys"]}
    assert str(key_before_2fa.id) in flagged_ids
    assert str(key_with_passkey.id) not in flagged_ids


def test_rotating_system_key_revokes_previous_key_and_clears_2fa_warnings(
    signed_in_client, user, organization, workspace, django_capture_on_commit_callbacks
):
    """One-click system-key rotation revokes the old key, publishes cache
    eviction, returns a working replacement pair, and clears old reads/flags."""
    reader_without_2fa = _member(organization, level=Level.ADMIN)
    old_read = sign_in(reader_without_2fa, workspace=workspace).get(SYSTEM_KEY_URL)
    assert old_read.status_code == 200, old_read.content
    old_key = OrgApiKey.no_workspace_objects.get(id=old_read.json()["data"]["id"])
    old_api_key = old_key.api_key
    old_secret_key = old_key.secret_key

    # Old system key currently authenticates.
    assert _key_client(old_key).get(FIRST_CHECKS_URL).status_code == 200

    _enroll_totp(user)
    _require_2fa(organization)

    with (
        patch("accounts.views.keys._publish_key_revocation") as mock_publish,
        patch(
            "agentcc.services.config_push.push_active_org_config_activity.apply_async"
        ) as mock_push_config,
        django_capture_on_commit_callbacks(execute=True),
    ):
        rotated = signed_in_client.post(SYSTEM_KEY_URL, {}, format="json")

    assert rotated.status_code == 200, rotated.content
    payload = rotated.json()["data"]
    assert payload["previous_key_id"] == str(old_key.id)
    assert payload["id"] != str(old_key.id)
    assert payload["api_key"] != old_api_key
    assert payload["secret_key"] != old_secret_key
    assert payload["rotated_at"] is not None

    mock_publish.assert_called_once_with(old_api_key, old_secret_key)
    mock_push_config.assert_called_once_with(
        args=(str(organization.id),),
        dispatch_timeout_seconds=5,
    )

    old_key.refresh_from_db()
    assert old_key.minted_by_id is None
    assert old_key.deleted is True
    assert old_key.enabled is False
    assert old_key.retired_reason == "rotated"
    assert old_key.retired_at is not None

    # Old key pair is rejected; new key pair authenticates.
    old_auth = APIClient()
    old_auth.credentials(HTTP_X_API_KEY=old_api_key, HTTP_X_SECRET_KEY=old_secret_key)
    assert old_auth.get(FIRST_CHECKS_URL).status_code in (401, 403)

    new_key = OrgApiKey.no_workspace_objects.get(id=payload["id"])
    assert new_key.minted_by_id is None
    assert _key_client(new_key).get(FIRST_CHECKS_URL).status_code == 200

    # Audit log records the rotation with masked keys only.
    audit_entry = AuditLog.objects.get(
        organization=organization,
        action=AuditAction.SYSTEM_KEY_ROTATED,
        target_id=new_key.id,
    )
    assert audit_entry.actor_id == user.id
    assert audit_entry.changes["minted_with_2fa"] is True
    assert audit_entry.changes["previous_key_id"] == str(old_key.id)
    assert old_api_key not in str(audit_entry.changes)
    assert old_secret_key not in str(audit_entry.changes)

    # Enforcement view now clears the system key warning and old reads.
    after = signed_in_client.get(AFFECTED_KEYS_URL)
    assert after.status_code == 200, after.content
    after_data = after.json()
    assert after_data["has_active_system_key"] is True
    assert after_data["machine_keys"] == []
    assert after_data["system_key_reads"] == []


def test_system_key_rotation_guards_permissions_2fa_and_empty_state(
    signed_in_client, user, organization, workspace
):
    """System-key rotation requires an interactive org-admin session with 2FA
    when required, rejects API keys and unknown body fields, and fails cleanly
    when no active system key exists."""
    # No system key yet -> 400 (does not mint one unexpectedly).
    _enroll_totp(user)
    empty = signed_in_client.post(SYSTEM_KEY_URL, {}, format="json")
    assert empty.status_code == 400, empty.content

    # Unknown request body fields are rejected.
    bad_body = signed_in_client.post(
        SYSTEM_KEY_URL, {"unexpected": True}, format="json"
    )
    assert bad_body.status_code == 400, bad_body.content

    # Create an active system key.
    system_key = OrgApiKey.no_workspace_objects.create(
        name="system_org_key",
        organization=organization,
        type="system",
    )

    # Non-admin member cannot rotate.
    member = _member(organization, level=Level.MEMBER)
    member_resp = sign_in(member, workspace=workspace).post(
        SYSTEM_KEY_URL, {}, format="json"
    )
    assert member_resp.status_code == 403

    # The system key itself cannot rotate itself.
    self_resp = _key_client(system_key).post(SYSTEM_KEY_URL, {}, format="json")
    assert self_resp.status_code == 403

    # A personal API key of an admin cannot rotate the system key.
    admin_personal = personal_key_for(
        user, organization, workspace=None, name="Admin personal key"
    )
    personal_resp = _key_client(admin_personal).post(SYSTEM_KEY_URL, {}, format="json")
    assert personal_resp.status_code == 403

    # An admin without 2FA cannot rotate once Require-2FA is enabled.
    admin_without_2fa = _member(organization, level=Level.ADMIN)
    _require_2fa(organization, started_ago=timedelta(0))
    no_2fa_resp = sign_in(admin_without_2fa, workspace=workspace).post(
        SYSTEM_KEY_URL, {}, format="json"
    )
    assert no_2fa_resp.status_code == 403
    assert no_2fa_resp.json()["code"] == "2fa_required"

    # Original system key remained untouched across every rejected call.
    system_key.refresh_from_db()
    assert system_key.deleted is False
    assert system_key.enabled is True

    # A disabled system key is not silently re-enabled by rotation.
    OrgApiKey.no_workspace_objects.filter(pk=system_key.pk).update(enabled=False)
    disabled_resp = signed_in_client.post(SYSTEM_KEY_URL, {}, format="json")
    assert disabled_resp.status_code == 400, disabled_resp.content
    system_key.refresh_from_db()
    assert system_key.deleted is False
    assert system_key.enabled is False


def test_rotating_system_key_survives_admin_offboarding_and_preserves_metadata(
    signed_in_client, user, organization, workspace, django_capture_on_commit_callbacks
):
    """Rotating the org system key leaves minted_by unset, preserves workspace,
    name, and scope, and survives when the rotating admin is offboarded."""
    _enroll_totp(user)
    rotating_admin = _member(organization, level=Level.ADMIN)
    _enroll_totp(rotating_admin)
    rotating_client = sign_in(rotating_admin, workspace=workspace)

    original_key = OrgApiKey.no_workspace_objects.create(
        name="custom_system_key",
        organization=organization,
        workspace=workspace,
        type="system",
        scope=SCOPE_FULL,
    )

    with (
        patch("accounts.views.keys._publish_key_revocation"),
        patch(
            "agentcc.services.config_push.push_active_org_config_activity.apply_async"
        ) as mock_push_config,
        django_capture_on_commit_callbacks(execute=True),
    ):
        rotated = rotating_client.post(SYSTEM_KEY_URL, {}, format="json")

    assert rotated.status_code == 200, rotated.content
    mock_push_config.assert_called_once_with(
        args=(str(organization.id),),
        dispatch_timeout_seconds=5,
    )

    new_key = OrgApiKey.no_workspace_objects.get(id=rotated.json()["data"]["id"])
    assert new_key.id != original_key.id
    assert new_key.minted_by_id is None
    assert new_key.workspace_id == workspace.id
    assert new_key.name == "custom_system_key"
    assert new_key.scope == SCOPE_FULL

    # Offboarding the admin who rotated the system key must leave it active.
    with (
        patch("accounts.key_cache.publish_key_revocation"),
        django_capture_on_commit_callbacks(execute=True),
        transaction.atomic(),
    ):
        offboard_organization_member(
            rotating_admin, organization, actor=user, mark_removed=True
        )

    new_key.refresh_from_db()
    assert new_key.enabled is True
    assert new_key.deleted is False
    assert _key_client(new_key).get(FIRST_CHECKS_URL).status_code == 200

    # revoke_personal_keys excludes system keys even when minted_by is populated.
    legacy_admin = _member(organization, level=Level.ADMIN)
    OrgApiKey.no_workspace_objects.filter(pk=new_key.pk).update(minted_by=legacy_admin)
    with transaction.atomic():
        revoke_personal_keys(legacy_admin.id, organization.id)
    new_key.refresh_from_db()
    assert new_key.enabled is True

    # Non-default scope is preserved across rotation as well.
    OrgApiKey.no_workspace_objects.filter(pk=new_key.pk).update(
        minted_by=None, scope=SCOPE_OBSERVE_READ
    )
    with (
        patch("accounts.views.keys._publish_key_revocation"),
        patch(
            "agentcc.services.config_push.push_active_org_config_activity.apply_async"
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        rotated_again = signed_in_client.post(SYSTEM_KEY_URL, {}, format="json")
    assert rotated_again.status_code == 200, rotated_again.content
    scoped_key = OrgApiKey.no_workspace_objects.get(
        id=rotated_again.json()["data"]["id"]
    )
    assert scoped_key.scope == SCOPE_OBSERVE_READ
    assert scoped_key.workspace_id == workspace.id
    assert scoped_key.name == "custom_system_key"
    assert scoped_key.minted_by_id is None


def test_affected_keys_surfaces_newer_system_key_beyond_machine_key_row_cap(
    signed_in_client, user, organization, workspace
):
    """A newer active system key is queried independently and stays visible
    even when older machine keys exceed AFFECTED_KEYS_MAX_ROWS."""
    _enroll_totp(user)
    minter = _member(organization, level=Level.ADMIN)
    now = timezone.now()

    for idx in range(3):
        key = OrgApiKey.no_workspace_objects.create(
            name=f"Older trainer {idx}",
            organization=organization,
            type="rl_trainer",
            minted_by=minter,
        )
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(
            created_at=now - timedelta(days=10 - idx)
        )

    no_2fa_client = sign_in(minter, workspace=workspace)
    sys_resp = no_2fa_client.get(SYSTEM_KEY_URL)
    assert sys_resp.status_code == 200, sys_resp.content
    system_key_id = sys_resp.json()["data"]["id"]

    _require_2fa(organization)
    with patch("accounts.views.two_factor_views.AFFECTED_KEYS_MAX_ROWS", 2):
        response = signed_in_client.get(AFFECTED_KEYS_URL)

    assert response.status_code == 200, response.content
    data = response.json()
    assert data["has_active_system_key"] is True
    assert len(data["machine_keys"]) == 2
    assert data["machine_keys"][0]["id"] == system_key_id
    assert data["machine_keys"][0]["type"] == "system"
    assert data["machine_keys"][0]["minted_by_id"] == str(minter.id)
    assert len(data["system_key_reads"]) == 1
