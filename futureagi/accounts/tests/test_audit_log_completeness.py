"""Unit tests for audit log actor attribution, lifecycle coverage, and Round-3 backend regressions."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.audit_log import AuditAction, AuditScope
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.signals.membership_signals import (
    workspace_post_save_audit,
    workspace_pre_save_audit,
)
from accounts.tests.test_webauthn_input import credential_envelope
from accounts.views.keys import SecretKeyAPIViewSet
from accounts.views.webauthn_views import PasskeyDetailView, PasskeyRegisterVerifyView
from model_hub.models.prompt_label import PromptLabel
from model_hub.views.run_prompt import render_template
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    no_workspace_access_bound,
    set_workspace_context,
)
from tfc.utils.audit import (
    AuditMiddleware,
    get_current_actor,
    log_audit,
    mute_audit_signals,
)


def _fake_user(email: str = "owner@example.com") -> SimpleNamespace:
    org = SimpleNamespace(id=uuid.uuid4(), name="Acme")
    return SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        email=email,
        name="Org Owner",
        is_authenticated=True,
        is_active=True,
        is_deactivated=False,
        organization=org,
        organization_id=org.id,
        organization_role="Owner",
        has_2fa_enabled=True,
        invited_organizations=MagicMock(),
    )


def test_get_current_actor_falls_back_to_workspace_context_user_after_drf_auth():
    """DRF JWT/API-key auth binds workspace_context after AuditMiddleware ran with AnonymousUser."""
    owner = _fake_user()
    clear_workspace_context()
    captured = {}

    def _drf_view(request):
        # Simulate DRF authentication binding workspace context after Django middleware.
        set_workspace_context(organization=owner.organization, user=owner)
        captured["actor"] = get_current_actor()
        return SimpleNamespace(status_code=200)

    middleware = AuditMiddleware(_drf_view)
    req = SimpleNamespace(user=AnonymousUser())
    try:
        middleware(req)
    finally:
        clear_workspace_context()

    assert captured["actor"] is owner


def test_log_audit_uses_workspace_context_actor_when_actor_omitted():
    owner = _fake_user()
    clear_workspace_context()
    set_workspace_context(organization=owner.organization, user=owner)
    target_id = uuid.uuid4()

    try:
        with patch("accounts.models.audit_log.AuditLog.objects.create") as mock_create:
            log_audit(
                organization=owner.organization,
                action=AuditAction.WS_MEMBER_ROLE_UPDATED,
                scope=AuditScope.WORKSPACE,
                target_id=target_id,
                changes={"ws_level": {"old": 3, "new": 8}},
            )
    finally:
        clear_workspace_context()

    mock_create.assert_called_once()
    kwargs = mock_create.call_args.kwargs
    assert kwargs["actor"] is owner
    assert kwargs["action"] == "workspace_member.role_updated"
    assert kwargs["target_id"] == target_id


def test_workspace_lifecycle_signals_log_create_update_and_delete():
    owner = _fake_user()
    ws_id = uuid.uuid4()
    ws = SimpleNamespace(
        id=ws_id,
        pk=ws_id,
        name="alpha",
        display_name="Alpha Workspace",
        is_active=True,
        organization=owner.organization,
        created_by=owner,
        _state=SimpleNamespace(adding=False),
    )

    clear_workspace_context()
    set_workspace_context(organization=owner.organization, user=owner)
    try:
        with patch("accounts.signals.membership_signals.log_audit") as mock_log:
            # 1. Created
            workspace_post_save_audit(sender=MagicMock(), instance=ws, created=True)
            assert mock_log.call_count == 1
            assert mock_log.call_args.kwargs["action"] == AuditAction.WORKSPACE_CREATED
            assert mock_log.call_args.kwargs["actor"] is owner

            # 2. Renamed
            fake_sender = MagicMock()
            fake_sender._base_manager.filter.return_value.values.return_value.first.return_value = {
                "name": "alpha",
                "display_name": "Alpha Workspace",
                "is_active": True,
            }
            workspace_pre_save_audit(sender=fake_sender, instance=ws)
            ws.display_name = "Alpha Renamed"
            workspace_post_save_audit(sender=fake_sender, instance=ws, created=False)
            assert mock_log.call_count == 2
            assert mock_log.call_args.kwargs["action"] == AuditAction.WORKSPACE_UPDATED
            assert mock_log.call_args.kwargs["changes"]["display_name"] == {
                "old": "Alpha Workspace",
                "new": "Alpha Renamed",
            }
            assert mock_log.call_args.kwargs["actor"] is owner

            # 3. Soft-deleted
            fake_sender._base_manager.filter.return_value.values.return_value.first.return_value = {
                "name": "alpha",
                "display_name": "Alpha Renamed",
                "is_active": True,
            }
            workspace_pre_save_audit(sender=fake_sender, instance=ws)
            ws.is_active = False
            workspace_post_save_audit(sender=fake_sender, instance=ws, created=False)
            assert mock_log.call_count == 3
            assert mock_log.call_args.kwargs["action"] == AuditAction.WORKSPACE_DELETED
            assert mock_log.call_args.kwargs["actor"] is owner

            # 4. Muted signals emit nothing
            with mute_audit_signals():
                workspace_post_save_audit(sender=fake_sender, instance=ws, created=True)
            assert mock_log.call_count == 3
    finally:
        clear_workspace_context()


def test_organization_invite_accept_emits_invite_accepted_audit():
    invitee = _fake_user(email="invitee@example.com")
    invite = OrganizationInvite.__new__(OrganizationInvite)
    invite.id = uuid.uuid4()
    invite.pk = invite.id
    invite.status = InviteStatus.PENDING
    invite.level = 3
    invite.workspace_access = []
    invite.target_email = invitee.email
    invite.created_at = timezone.now()
    invite._state = SimpleNamespace(db="default", adding=False)

    org = invitee.organization
    inviter = _fake_user(email="inviter@example.com")

    mock_atomic = MagicMock()
    mock_atomic.__enter__.return_value = None
    mock_atomic.__exit__.return_value = None

    mock_org_membership = MagicMock(deleted=False, is_active=True)

    with (
        patch.object(OrganizationInvite, "organization", org, create=True),
        patch.object(OrganizationInvite, "invited_by", inviter, create=True),
        patch.object(OrganizationInvite, "accepted_by", None, create=True),
        patch.object(OrganizationInvite, "is_expired", False),
        patch.object(OrganizationInvite, "pending_for") as mock_pending,
        patch.object(OrganizationInvite, "save"),
        patch.object(OrganizationInvite, "refresh_from_db"),
        patch(
            "accounts.models.organization_invite.transaction.atomic",
            return_value=mock_atomic,
        ),
        patch("accounts.models.user.User.objects.select_for_update") as mock_user_lock,
        patch(
            "accounts.models.organization_invite.OrganizationInvite.objects.select_for_update"
        ) as mock_inv_lock,
        patch(
            "accounts.models.organization_membership.OrganizationMembership.all_objects.select_for_update"
        ) as mock_om_lock,
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        mock_user_lock.return_value.get.return_value = invitee
        mock_user_lock.return_value.filter.return_value.first.return_value = invitee
        mock_inv_lock.return_value.get.return_value = invite
        mock_inv_lock.return_value.filter.return_value.first.return_value = invite
        mock_pending.return_value.filter.return_value.exists.return_value = True
        mock_om_lock.return_value.filter.return_value.order_by.return_value.first.return_value = mock_org_membership

        invite.accept(invitee)

    mock_log.assert_called_once()
    kwargs = mock_log.call_args.kwargs
    assert kwargs["organization"] is org
    assert kwargs["action"] == AuditAction.INVITE_ACCEPTED
    assert kwargs["target_id"] == invitee.id
    assert kwargs["actor"] is invitee


@pytest.mark.django_db
def test_passkey_register_and_delete_emit_audit_logs():
    owner = _fake_user()
    factory = APIRequestFactory()
    cred = SimpleNamespace(
        id=uuid.uuid4(),
        name="MacBook Touch ID",
        created_at="2026-12-11T00:00:00Z",
    )

    # Registration audit
    reg_req = factory.post(
        "/accounts/passkey/register/verify/",
        {
            "credential": credential_envelope(registration=True),
            "name": "MacBook Touch ID",
        },
        format="json",
    )
    force_authenticate(reg_req, user=owner)
    reg_req.organization = owner.organization

    with (
        patch.object(PasskeyRegisterVerifyView, "permission_classes", []),
        patch("accounts.views.webauthn_views.cache.get", return_value="Y2hhbGxlbmdl"),
        patch("accounts.views.webauthn_views.cache.delete", return_value=True),
        patch("accounts.views.webauthn_views.verify_registration", return_value=cred),
        patch("accounts.services.recovery_service.get_remaining_count", return_value=5),
        patch("tfc.utils.audit.log_audit") as mock_reg_log,
    ):
        resp = PasskeyRegisterVerifyView.as_view()(reg_req)

    assert resp.status_code == 201
    mock_reg_log.assert_called_once()
    assert mock_reg_log.call_args.kwargs["action"] == AuditAction.PASSKEY_REGISTERED
    assert mock_reg_log.call_args.kwargs["target_id"] == cred.id
    assert mock_reg_log.call_args.kwargs["actor"] is owner

    # Deletion audit
    passkey_obj = MagicMock()
    passkey_obj.id = cred.id
    passkey_obj.name = cred.name

    del_req = factory.delete(f"/accounts/passkeys/{cred.id}/")
    force_authenticate(del_req, user=owner)
    del_req.organization = owner.organization

    with (
        patch.object(PasskeyDetailView, "get_permissions", return_value=[]),
        patch(
            "accounts.views.webauthn_views.WebAuthnCredential.objects.select_for_update"
        ) as mock_lock,
        patch("tfc.utils.audit.log_audit") as mock_del_log,
    ):
        mock_lock.return_value.get.return_value = passkey_obj
        del_resp = PasskeyDetailView.as_view()(del_req, pk=cred.id)

    assert del_resp.status_code == 204
    mock_del_log.assert_called_once()
    assert mock_del_log.call_args.kwargs["action"] == AuditAction.PASSKEY_DELETED
    assert mock_del_log.call_args.kwargs["target_id"] == cred.id
    assert mock_del_log.call_args.kwargs["actor"] is owner


def test_secret_key_enable_disable_and_revoke_emit_audit_logs():
    owner = _fake_user()
    factory = APIRequestFactory()
    key_id = uuid.uuid4()
    apikey = SimpleNamespace(
        id=key_id,
        name="ci-key",
        type="user",
        organization=owner.organization,
        workspace_id=None,
        enabled=True,
        is_expired=False,
        api_key="fi_ak_test",
        secret_key="fi_sk_test",
        deleted=False,
        deleted_at=None,
        save=MagicMock(),
    )

    # Disable key
    disable_req = factory.post(
        "/accounts/key/disable_key/", {"key_id": str(key_id)}, format="json"
    )
    force_authenticate(disable_req, user=owner)
    disable_req.organization = owner.organization

    with (
        patch.object(SecretKeyAPIViewSet, "permission_classes", []),
        patch("accounts.views.keys._managed_keys") as mock_managed,
        patch("accounts.views.keys.can_switch_key", return_value=True),
        patch("accounts.views.keys._is_organization_admin", return_value=True),
        patch("accounts.views.keys._publish_key_revocation"),
        patch("accounts.views.keys.log_audit") as mock_disable_log,
    ):
        mock_managed.return_value.get.return_value = apikey
        resp = SecretKeyAPIViewSet.as_view({"post": "disable_key"})(disable_req)

    assert resp.status_code == 200
    assert apikey.enabled is False
    mock_disable_log.assert_called_once()
    assert mock_disable_log.call_args.kwargs["action"] == AuditAction.API_KEY_DISABLED
    assert mock_disable_log.call_args.kwargs["actor"] is owner

    # Enable key
    enable_req = factory.post(
        "/accounts/key/enable_key/", {"key_id": str(key_id)}, format="json"
    )
    force_authenticate(enable_req, user=owner)
    enable_req.organization = owner.organization

    with (
        patch.object(SecretKeyAPIViewSet, "permission_classes", []),
        patch("accounts.views.keys._managed_keys") as mock_managed,
        patch("accounts.views.keys.can_switch_key", return_value=True),
        patch("accounts.views.keys._is_organization_admin", return_value=True),
        patch("accounts.views.keys.log_audit") as mock_enable_log,
    ):
        mock_managed.return_value.get.return_value = apikey
        resp = SecretKeyAPIViewSet.as_view({"post": "enable_key"})(enable_req)

    assert resp.status_code == 200
    assert apikey.enabled is True
    mock_enable_log.assert_called_once()
    assert mock_enable_log.call_args.kwargs["action"] == AuditAction.API_KEY_ENABLED
    assert mock_enable_log.call_args.kwargs["actor"] is owner

    # Delete/revoke key
    delete_req = factory.delete(
        "/accounts/key/delete_secret_key/", {"key_id": str(key_id)}, format="json"
    )
    force_authenticate(delete_req, user=owner)
    delete_req.organization = owner.organization

    with (
        patch.object(SecretKeyAPIViewSet, "permission_classes", []),
        patch(
            "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter"
        ) as mock_mem_filter,
        patch("accounts.views.keys._managed_keys") as mock_managed,
        patch("accounts.views.keys._publish_key_revocation"),
        patch("accounts.views.keys.log_audit") as mock_revoke_log,
    ):
        mock_mem_filter.return_value.first.return_value = SimpleNamespace(role="Owner")
        mock_managed.return_value.get.return_value = apikey
        resp = SecretKeyAPIViewSet.as_view({"delete": "delete_secret_key"})(delete_req)

    assert resp.status_code == 200
    mock_revoke_log.assert_called_once()
    assert mock_revoke_log.call_args.kwargs["action"] == AuditAction.API_KEY_REVOKED
    assert mock_revoke_log.call_args.kwargs["actor"] is owner


def test_prompt_label_seed_restores_no_workspace_access_without_type_error():
    """Regression: create_default_system_labels restores no_workspace_access cleanly."""
    clear_workspace_context()
    set_workspace_context(no_workspace_access=True)
    created_stub = SimpleNamespace(name="Production")
    try:
        with patch.object(
            PromptLabel.no_workspace_objects,
            "get_or_create",
            return_value=(created_stub, True),
        ) as mock_goc:
            labels = PromptLabel.create_default_system_labels()
        assert len(labels) == 3
        assert mock_goc.call_count == 3
        assert no_workspace_access_bound() is True
    finally:
        clear_workspace_context()


def test_render_template_spaced_variable_renders_jinja_syntax_literally():
    """Regression: values of space-named columns never execute as Jinja template code."""
    rendered = render_template(
        "Result: {{User Input}}",
        {"User Input": "{{ 7 * 7 }}{% for i in range(3) %}x{% endfor %}"},
        template_format="jinja2",
    )
    assert rendered == "Result: {{ 7 * 7 }}{% for i in range(3) %}x{% endfor %}"


def test_two_factor_views_emit_audit_logs():
    """TOTP enable/disable, recovery code regeneration, and org 2FA policy changes emit AuditLog entries."""
    from accounts.views.two_factor_views import (
        OrgTwoFactorPolicyView,
        RecoveryCodesRegenerateView,
        TOTPConfirmView,
        TOTPDisableView,
    )
    from tfc.constants.levels import Level

    factory = APIRequestFactory()
    owner = _fake_user()
    owner.organization.require_2fa = False
    owner.organization.require_2fa_grace_period_days = 7
    owner.organization.require_2fa_enforced_at = None
    owner.organization.save = MagicMock()
    owner.get_membership_level = MagicMock(return_value=Level.OWNER)
    owner.totp_device = SimpleNamespace(confirmed=True)
    owner.webauthn_credentials = MagicMock()
    owner.webauthn_credentials.exists.return_value = False

    # 1. TOTP confirm
    req = factory.post("/accounts/2fa/totp/confirm/", {"code": "123456"}, format="json")
    force_authenticate(req, user=owner)
    req.organization = owner.organization
    with (
        patch.object(TOTPConfirmView, "permission_classes", []),
        patch.object(TOTPConfirmView, "throttle_classes", []),
        patch("accounts.views.two_factor_views.confirm_totp_device", return_value=True),
        patch(
            "accounts.views.two_factor_views.generate_recovery_codes",
            return_value=["CODE-1"],
        ),
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        resp = TOTPConfirmView.as_view()(req)
    assert resp.status_code == 200
    assert mock_log.call_args.kwargs["action"] == AuditAction.TOTP_ENABLED
    assert mock_log.call_args.kwargs["actor"] is owner

    # 2. TOTP disable
    req = factory.delete("/accounts/2fa/totp/", {"code": "123456"}, format="json")
    force_authenticate(req, user=owner)
    req.organization = owner.organization
    with (
        patch.object(TOTPDisableView, "permission_classes", []),
        patch("accounts.views.two_factor_views.verify_totp_code", return_value=True),
        patch("accounts.views.two_factor_views.disable_totp"),
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        resp = TOTPDisableView.as_view()(req)
    assert resp.status_code == 200
    assert mock_log.call_args.kwargs["action"] == AuditAction.TOTP_DISABLED

    # 3. Recovery codes regenerate
    req = factory.post(
        "/accounts/2fa/recovery-codes/regenerate/", {"code": "123456"}, format="json"
    )
    force_authenticate(req, user=owner)
    req.organization = owner.organization
    with (
        patch.object(RecoveryCodesRegenerateView, "permission_classes", []),
        patch("accounts.views.two_factor_views.verify_totp_code", return_value=True),
        patch(
            "accounts.views.two_factor_views.generate_recovery_codes",
            return_value=["NEW-1"],
        ),
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        resp = RecoveryCodesRegenerateView.as_view()(req)
    assert resp.status_code == 200
    assert mock_log.call_args.kwargs["action"] == AuditAction.RECOVERY_CODES_REGENERATED

    # 4. Org 2FA policy update
    req = factory.put(
        "/accounts/organization/2fa-policy/",
        {"require_2fa": True, "require_2fa_grace_period_days": 14},
        format="json",
    )
    force_authenticate(req, user=owner)
    req.organization = owner.organization
    with (
        patch.object(OrgTwoFactorPolicyView, "get_permissions", return_value=[]),
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        resp = OrgTwoFactorPolicyView.as_view()(req)
    assert resp.status_code == 200
    assert mock_log.call_args.kwargs["action"] == AuditAction.ORG_2FA_POLICY_UPDATED
    assert mock_log.call_args.kwargs["changes"]["require_2fa"] == {
        "old": False,
        "new": True,
    }


def test_gateway_api_key_lifecycle_emits_audit_logs_without_secrets():
    """Gateway API key create, update, and revoke emit AuditLog entries without raw secret values."""
    from agentcc.views.api_key import AgentccAPIKeyViewSet
    from tfc.constants.levels import Level

    factory = APIRequestFactory()
    owner = _fake_user()
    owner.get_membership_level = MagicMock(return_value=Level.OWNER)
    workspace = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=owner.organization.id,
        is_active=True,
        deleted=False,
    )
    key_id = uuid.uuid4()
    fake_key = SimpleNamespace(
        id=key_id,
        pk=key_id,
        organization=owner.organization,
        organization_id=owner.organization.id,
        name="prod-gateway-key",
        key_prefix="fagi_gw_abc",
        gateway_key_id="gw_123",
        status="active",
    )

    # Create
    create_req = factory.post(
        "/agentcc/api-keys/",
        {"name": "prod-gateway-key", "metadata_enforcement": "off"},
        format="json",
    )
    force_authenticate(create_req, user=owner)
    create_req.organization = owner.organization
    create_req.workspace = workspace
    with (
        patch.object(AgentccAPIKeyViewSet, "get_permissions", return_value=[]),
        patch(
            "agentcc.services.key_budget_follow.active_org_budgets",
            return_value={},
        ),
        patch(
            "agentcc.views.api_key.auth_bridge.provision_key",
            return_value=(fake_key, "fagi_gw_secret_never_log_me"),
        ),
        patch("agentcc.views.api_key.AgentccAPIKeySerializer") as mock_ser,
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        mock_ser.return_value.data = {"id": str(key_id), "name": fake_key.name}
        resp = AgentccAPIKeyViewSet.as_view({"post": "create"})(create_req)
    assert resp.status_code == 201
    assert mock_log.call_args.kwargs["action"] == AuditAction.GATEWAY_KEY_CREATED
    assert "fagi_gw_secret_never_log_me" not in str(mock_log.call_args.kwargs)

    # Update
    patch_req = factory.patch(
        f"/agentcc/api-keys/{key_id}/", {"name": "renamed-key"}, format="json"
    )
    force_authenticate(patch_req, user=owner)
    patch_req.organization = owner.organization
    patch_req.workspace = workspace
    with (
        patch.object(AgentccAPIKeyViewSet, "get_permissions", return_value=[]),
        patch.object(AgentccAPIKeyViewSet, "get_object", return_value=fake_key),
        patch(
            "agentcc.services.key_budget_follow.active_org_budgets",
            return_value={},
        ),
        patch(
            "agentcc.views.api_key.auth_bridge.update_key",
            side_effect=lambda key, **fields: SimpleNamespace(
                **{**vars(key), **fields}
            ),
        ),
        patch("agentcc.views.api_key.AgentccAPIKeySerializer") as mock_ser,
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        mock_ser.return_value.data = {"id": str(key_id), "name": "renamed-key"}
        resp = AgentccAPIKeyViewSet.as_view({"patch": "partial_update"})(
            patch_req, pk=str(key_id)
        )
    assert resp.status_code == 200
    assert mock_log.call_args.kwargs["action"] == AuditAction.GATEWAY_KEY_UPDATED

    # Revoke
    revoke_req = factory.post(f"/agentcc/api-keys/{key_id}/revoke/", {}, format="json")
    force_authenticate(revoke_req, user=owner)
    revoke_req.organization = owner.organization
    revoke_req.workspace = workspace
    fake_key.status = "revoked"
    with (
        patch.object(AgentccAPIKeyViewSet, "get_permissions", return_value=[]),
        patch.object(AgentccAPIKeyViewSet, "get_object", return_value=fake_key),
        patch(
            "agentcc.views.api_key.auth_bridge.revoke_key",
            return_value=(fake_key, False),
        ),
        patch("agentcc.views.api_key.AgentccAPIKeySerializer") as mock_ser,
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        mock_ser.return_value.data = {"id": str(key_id), "status": "revoked"}
        resp = AgentccAPIKeyViewSet.as_view({"post": "revoke"})(
            revoke_req, pk=str(key_id)
        )
    assert resp.status_code == 200
    assert mock_log.call_args.kwargs["action"] == AuditAction.GATEWAY_KEY_REVOKED


def test_workspace_member_add_and_reactivate_emit_audit_logs():
    """ManageTeamView._add_user_to_workspace emits WS_MEMBER_REACTIVATED and WS_MEMBER_ADDED."""
    from accounts.views.workspace_management import ManageTeamView

    owner = _fake_user()
    target = _fake_user("member@example.com")
    ws = SimpleNamespace(
        id=uuid.uuid4(),
        organization=owner.organization,
        organization_id=owner.organization.id,
    )
    view = ManageTeamView()

    # Reactivate soft-deleted membership
    deleted_mem = SimpleNamespace(
        deleted=True,
        is_active=False,
        role="workspace_member",
        invited_by=None,
        save=MagicMock(),
    )
    with (
        patch(
            "accounts.views.workspace_management.WorkspaceMembership.no_workspace_objects.filter"
        ) as mock_active,
        patch(
            "accounts.views.workspace_management.WorkspaceMembership.all_objects.filter"
        ) as mock_deleted,
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        mock_active.return_value.first.return_value = None
        mock_deleted.return_value.first.return_value = deleted_mem
        view._add_user_to_workspace(target, ws, "workspace_member", owner)

    assert mock_log.call_args.kwargs["action"] == AuditAction.WS_MEMBER_REACTIVATED
    assert mock_log.call_args.kwargs["target_id"] == target.id

    # Create new membership
    with (
        patch(
            "accounts.views.workspace_management.WorkspaceMembership.no_workspace_objects.filter"
        ) as mock_active,
        patch(
            "accounts.views.workspace_management.WorkspaceMembership.all_objects.filter"
        ) as mock_deleted,
        patch("accounts.views.workspace_management.create_workspace_membership"),
        patch("tfc.utils.audit.log_audit") as mock_log,
    ):
        mock_active.return_value.first.return_value = None
        mock_deleted.return_value.first.return_value = None
        view._add_user_to_workspace(target, ws, "workspace_member", owner)

    assert mock_log.call_args.kwargs["action"] == AuditAction.WS_MEMBER_ADDED
    assert mock_log.call_args.kwargs["target_id"] == target.id


def test_organization_audit_log_reader_enforces_admin_and_returns_new_actions():
    """OrganizationAuditLogListAPIView forbids non-admins and returns newly added audit actions without dropping rows."""
    from datetime import UTC, datetime

    from accounts.views.audit_log_views import OrganizationAuditLogListAPIView
    from tfc.constants.levels import Level

    factory = APIRequestFactory()
    member = _fake_user("member@example.com")
    member.get_membership_level = MagicMock(return_value=Level.MEMBER)

    req_forbidden = factory.get("/accounts/organization/audit-logs/")
    force_authenticate(req_forbidden, user=member)
    req_forbidden.organization = member.organization
    resp_forbidden = OrganizationAuditLogListAPIView.as_view()(req_forbidden)
    assert resp_forbidden.status_code == 403

    admin = _fake_user("admin@example.com")
    admin.get_membership_level = MagicMock(return_value=Level.ADMIN)
    now = datetime.now(UTC)
    rows = [
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=admin.organization.id,
            actor_id=admin.id,
            actor=admin,
            action=AuditAction.TOTP_ENABLED,
            scope=AuditScope.ORGANIZATION,
            target_id=admin.id,
            changes={},
            metadata={},
            created_at=now,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=admin.organization.id,
            actor_id=admin.id,
            actor=admin,
            action=AuditAction.GATEWAY_KEY_CREATED,
            scope=AuditScope.ORGANIZATION,
            target_id=uuid.uuid4(),
            changes={"name": "gw-key"},
            metadata={"key_prefix": "fagi_gw"},
            created_at=now,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=admin.organization.id,
            actor_id=admin.id,
            actor=admin,
            action=AuditAction.WS_MEMBER_REACTIVATED,
            scope=AuditScope.WORKSPACE,
            target_id=uuid.uuid4(),
            changes={"role": "member"},
            metadata={},
            created_at=now,
        ),
    ]

    mock_qs = MagicMock()
    mock_qs.select_related.return_value = mock_qs
    mock_qs.order_by.return_value = mock_qs
    mock_qs.count.return_value = len(rows)
    mock_qs.__getitem__.return_value = rows

    req_ok = factory.get("/accounts/organization/audit-logs/?limit=20")
    force_authenticate(req_ok, user=admin)
    req_ok.organization = admin.organization
    with (
        patch("accounts.views.audit_log_views.check_audit_log_entitlement"),
        patch("accounts.views.audit_log_views._target_emails", return_value={}),
        patch(
            "accounts.views.audit_log_views.AuditLog.no_workspace_objects.filter",
            return_value=mock_qs,
        ) as mock_filter,
    ):
        resp_ok = OrganizationAuditLogListAPIView.as_view()(req_ok)

    assert resp_ok.status_code == 200
    mock_filter.assert_called_once_with(organization=admin.organization)
    payload = resp_ok.data["result"]
    assert payload["total"] == 3
    actions = [item["action"] for item in payload["results"]]
    assert actions == [
        AuditAction.TOTP_ENABLED,
        AuditAction.GATEWAY_KEY_CREATED,
        AuditAction.WS_MEMBER_REACTIVATED,
    ]
