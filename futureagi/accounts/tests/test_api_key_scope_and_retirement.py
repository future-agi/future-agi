"""Tests for OrgApiKey scope field, issuance, scope enforcement, and org-key retirement policy."""

from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.permissions import AllowAny
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.views import APIView

from accounts.api_key_policy import (
    APIKeyRetired,
    authenticate_api_key,
    is_retired_key,
    org_key_retirement_enforced,
    reject_if_retired,
    retire_organization_keys,
)
from accounts.authentication import APIKeyAuthentication
from accounts.key_scopes import (
    REFUSED_CODE,
    SCOPE_EVALUATIONS_RUN,
    SCOPE_FULL,
    SCOPE_OBSERVE_READ,
    RequiresKeyScope,
    RequiresOptInKeyScope,
)
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.service_grant import ServiceGrant
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.serializers.org_api_key import CreateSecretKeySerializer
from accounts.services.personal_key_lifecycle import revoke_personal_keys
from accounts.services.service_grants import issue_person_grant
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

TEST_SECRET = hashlib.sha256(b"api-key-scope-test-fixture-key").hexdigest()


class _ObserveReadView(APIView):
    permission_classes = [RequiresKeyScope(SCOPE_OBSERVE_READ)]


class _EvalsRunView(APIView):
    permission_classes = [RequiresOptInKeyScope(SCOPE_EVALUATIONS_RUN)]


class _GeneralView(APIView):
    permission_classes = [AllowAny]


def _resolved_request(factory: APIRequestFactory, method: str, view_cls, headers: dict):
    req = getattr(factory, method.lower())("/test-route/", **headers)
    req.resolver_match = SimpleNamespace(func=view_cls.as_view())
    return req


def _make_org_user_workspace(suffix: str):
    org = Organization.objects.create(name=f"scope-org-{suffix}")
    ws = Workspace.objects.create(
        name=f"scope-ws-{suffix}", organization=org, is_default=True
    )
    user = User.objects.create(
        email=f"scope-{suffix}@example.com",
        name=f"Scope User {suffix}",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws,
        role="admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    return org, ws, user


@pytest.mark.django_db
class TestOrgApiKeyScopeAndRetirement:
    def test_serializer_accepts_scopes_for_user_keys_and_rejects_for_machine_keys(self):
        s_default = CreateSecretKeySerializer(data={"key_name": "Default key"})
        assert s_default.is_valid(), s_default.errors
        assert s_default.validated_data["scope"] == SCOPE_FULL

        s_obs = CreateSecretKeySerializer(
            data={"key_name": "Observe key", "scope": SCOPE_OBSERVE_READ}
        )
        assert s_obs.is_valid(), s_obs.errors
        assert s_obs.validated_data["scope"] == SCOPE_OBSERVE_READ

        s_eval = CreateSecretKeySerializer(
            data={"key_name": "Evals key", "scope": SCOPE_EVALUATIONS_RUN}
        )
        assert s_eval.is_valid(), s_eval.errors
        assert s_eval.validated_data["scope"] == SCOPE_EVALUATIONS_RUN

        s_bad_machine = CreateSecretKeySerializer(
            data={
                "key_name": "Trainer scoped",
                "type": "rl_trainer",
                "scope": SCOPE_OBSERVE_READ,
            }
        )
        assert not s_bad_machine.is_valid()
        assert "scope" in s_bad_machine.errors

    def test_generate_and_list_secret_keys_persist_and_return_scope(self):
        org, ws, user = _make_org_user_workspace(uuid.uuid4().hex[:8])
        client = APIClient()
        client.force_authenticate(user=user)

        create_resp = client.post(
            "/accounts/key/generate_secret_key/",
            {"key_name": "Read Only Key", "scope": SCOPE_OBSERVE_READ},
            format="json",
        )
        assert create_resp.status_code == 200, create_resp.data
        created = create_resp.data["result"]
        assert created["scope"] == SCOPE_OBSERVE_READ

        key_row = OrgApiKey.no_workspace_objects.get(pk=created["key_id"])
        assert key_row.scope == SCOPE_OBSERVE_READ
        assert key_row.retired_at is None

        list_resp = client.get("/accounts/key/get_secret_keys/")
        assert list_resp.status_code == 200, list_resp.data
        rows = list_resp.data["result"]["table"]
        matched = [r for r in rows if str(r["id"]) == str(key_row.pk)]
        assert len(matched) == 1
        assert matched[0]["scope"] == SCOPE_OBSERVE_READ
        assert matched[0]["retired_at"] is None

    def test_api_key_authentication_enforces_observe_read_and_evaluations_run_scopes(
        self,
    ):
        org, ws, user = _make_org_user_workspace(uuid.uuid4().hex[:8])
        obs_key = OrgApiKey.objects.create(
            name="Obs Key",
            organization=org,
            workspace=ws,
            user=user,
            type="user",
            scope=SCOPE_OBSERVE_READ,
        )
        eval_key = OrgApiKey.objects.create(
            name="Eval Key",
            organization=org,
            workspace=ws,
            user=user,
            type="user",
            scope=SCOPE_EVALUATIONS_RUN,
        )
        full_key = OrgApiKey.objects.create(
            name="Full Key",
            organization=org,
            workspace=ws,
            user=user,
            type="user",
            scope=SCOPE_FULL,
        )

        auth = APIKeyAuthentication()
        factory = APIRequestFactory()

        obs_headers = {
            "HTTP_X_API_KEY": obs_key.api_key,
            "HTTP_X_SECRET_KEY": obs_key.secret_key,
        }
        eval_headers = {
            "HTTP_X_API_KEY": eval_key.api_key,
            "HTTP_X_SECRET_KEY": eval_key.secret_key,
        }
        full_headers = {
            "HTTP_X_API_KEY": full_key.api_key,
            "HTTP_X_SECRET_KEY": full_key.secret_key,
        }

        # observe:read allowed on GET RequiresKeyScope("observe:read")
        authed_user, _ = auth.authenticate(
            _resolved_request(factory, "GET", _ObserveReadView, obs_headers)
        )
        assert authed_user.pk == user.pk

        # observe:read refused on POST even to RequiresKeyScope("observe:read")
        with pytest.raises(PermissionDenied) as exc:
            auth.authenticate(
                _resolved_request(factory, "POST", _ObserveReadView, obs_headers)
            )
        assert exc.value.get_codes() == REFUSED_CODE

        # observe:read refused on general routes
        with pytest.raises(PermissionDenied) as exc:
            auth.authenticate(
                _resolved_request(factory, "GET", _GeneralView, obs_headers)
            )
        assert exc.value.get_codes() == REFUSED_CODE

        # evaluations:run admitted ONLY on RequiresOptInKeyScope("evaluations:run")
        authed_eval_user, _ = auth.authenticate(
            _resolved_request(factory, "POST", _EvalsRunView, eval_headers)
        )
        assert authed_eval_user.pk == user.pk

        with pytest.raises(PermissionDenied) as exc:
            auth.authenticate(
                _resolved_request(factory, "GET", _ObserveReadView, eval_headers)
            )
        assert exc.value.get_codes() == REFUSED_CODE

        # full key works on general routes
        authed_full, _ = auth.authenticate(
            _resolved_request(factory, "POST", _GeneralView, full_headers)
        )
        assert authed_full.pk == user.pk

    def test_org_key_retirement_policy_grace_window_and_explicit_retirement(
        self, monkeypatch
    ):
        org, ws, user = _make_org_user_workspace(uuid.uuid4().hex[:8])
        sys_key = OrgApiKey.no_workspace_objects.create(
            name="Org System Key",
            organization=org,
            type="system",
            enabled=True,
        )
        user_key = OrgApiKey.objects.create(
            name="Personal Key",
            organization=org,
            workspace=ws,
            user=user,
            type="user",
            enabled=True,
        )

        # Default grace window: org_key_retirement_enforced() is False
        monkeypatch.delenv("ENFORCE_ORG_KEY_RETIREMENT", raising=False)
        assert org_key_retirement_enforced() is False
        assert is_retired_key(sys_key) is False

        # Opt-in flag enforces retirement for system keys, never personal user keys
        monkeypatch.setenv("ENFORCE_ORG_KEY_RETIREMENT", "true")
        assert org_key_retirement_enforced() is True
        assert is_retired_key(sys_key) is True
        assert is_retired_key(user_key) is False
        with pytest.raises(APIKeyRetired):
            reject_if_retired(sys_key)

        # Back to grace window; explicit retire_organization_keys marks & disables system key
        monkeypatch.setenv("ENFORCE_ORG_KEY_RETIREMENT", "false")
        published: list[str] = []
        with patch(
            "accounts.api_key_policy.publish_key_revocation",
            side_effect=lambda k: published.append(k.api_key),
        ):
            count = retire_organization_keys(org)
        assert count == 1

        sys_key.refresh_from_db()
        assert sys_key.enabled is False
        assert sys_key.prior_enabled is True
        assert sys_key.retired_at is not None
        assert sys_key.retired_reason == "733"

        # Valid secret on retired key raises APIKeyRetired
        with pytest.raises(APIKeyRetired):
            authenticate_api_key(sys_key.api_key, sys_key.secret_key)

        # Wrong secret on retired key raises generic AuthenticationFailed (no oracle)
        with pytest.raises(AuthenticationFailed) as exc:
            authenticate_api_key(sys_key.api_key, "wrong-secret")
        assert not isinstance(exc.value, APIKeyRetired)

        # Personal key remains unaffected
        authed_user, authed_row, _ = authenticate_api_key(
            user_key.api_key, user_key.secret_key
        )
        assert authed_user.pk == user.pk
        assert authed_row.pk == user_key.pk

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_revoke_personal_keys_revokes_keys_and_service_grants_for_target_only(self):
        org, ws, target = _make_org_user_workspace(uuid.uuid4().hex[:8])
        other = User.objects.create(
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            name="Other User",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            user=other,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        target_key = OrgApiKey.objects.create(
            name="Target Key", organization=org, workspace=ws, user=target, type="user"
        )
        other_key = OrgApiKey.objects.create(
            name="Other Key", organization=org, workspace=ws, user=other, type="user"
        )
        _, _, target_grant = issue_person_grant(
            kind="console-run",
            org=org.pk,
            user=target.pk,
            workspace=ws.pk,
            sub=f"chat:{uuid.uuid4()}",
            ttl=600,
            models=["gpt-4o"],
        )

        revoke_personal_keys(target.pk, org.pk)

        target_key.refresh_from_db()
        other_key.refresh_from_db()
        target_grant.refresh_from_db()
        assert target_key.enabled is False
        assert other_key.enabled is True
        assert target_grant.revoked_at is not None
        assert ServiceGrant.objects.get(pk=target_grant.pk).revoked_at is not None

    def test_membership_role_preserves_operator_role(self):
        from accounts.api_key_policy import membership_role

        membership = OrganizationMembership(
            role=OrganizationRoles.OPERATOR,
            level=Level.OPERATOR,
        )
        assert membership_role(membership) == OrganizationRoles.OPERATOR
