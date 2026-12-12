"""Real-DB per-feature view tests for Security Pack fail-closed enforcement.

Exercises actual Django/DRF views with real ``PlanEntitlement`` rows and the
production ``CloudPlanResolver`` (no mocking out of ``check_ee_feature``):
- SAML SSO (IdP upload/update/delete + ACS)
- Custom Roles (org & workspace non-built-in roles vs built-in roles)
- Data Masking (gateway org config privacy masking)
- Audit Log Export (gateway org config audit export sink)
- Fail-closed HTTP 402 on resolver errors
- Lifecycle: denied (402) -> Security Pack enabled -> allowed -> removed -> denied (402)
- Deploy-time ``sync_billing_config`` wiring (entrypoint, bootstrap, post_migrate)
"""

from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.apps import apps
from django.db.models.signals import post_migrate
from django.test import override_settings
from rest_framework.test import APIRequestFactory

from accounts.authentication import custom_exception_handler
from accounts.models.organization import Organization
from accounts.views.rbac_views import (
    MemberRoleUpdateAPIView,
    WorkspaceMemberRoleUpdateAPIView,
)
from agentcc.views.org_config import AgentccOrgConfigViewSet
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanChoices,
    PlanEntitlement,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from ee.usage.services.entitlements import Entitlements, get_cloud_plan_resolver
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS
from saml2_auth.views import ACSView, IDPUploadViews
from tfc.capabilities import service as cap_service
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation

pytestmark = pytest.mark.django_db

SECURITY_PACK_ENTITLEMENT_KEYS = (
    "has_saml_sso",
    "has_custom_roles",
    "has_data_masking",
    "has_audit_logs",
)


@pytest.fixture
def cloud_real_resolver(monkeypatch):
    """Configure capability service in CLOUD mode backed by the real DB resolver."""
    prev_flavor = cap_service._deployment_flavor
    prev_location = cap_service._deployment_location
    prev_license = cap_service._license_resolver
    prev_cloud = cap_service._cloud_plan_resolver
    prev_configured = cap_service._configured

    # Force direct DB reads so Redis is never required or stale in tests.
    monkeypatch.setattr(
        "ee.usage.services.entitlements._cache_get",
        lambda _key: Entitlements.get_entitlement.__globals__["CACHE_MISS"],
    )
    monkeypatch.setattr(
        "ee.usage.services.entitlements._cache_setex", lambda *_a, **_kw: None
    )
    monkeypatch.setattr("ee.usage.deployment.DeploymentMode.is_cloud", lambda: True)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)

    cap_service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        license_resolver=None,
        cloud_plan_resolver=get_cloud_plan_resolver(),
    )

    yield

    cap_service._deployment_flavor = prev_flavor
    cap_service._deployment_location = prev_location
    cap_service._license_resolver = prev_license
    cap_service._cloud_plan_resolver = prev_cloud
    cap_service._configured = prev_configured


def _make_business_org() -> Organization:
    org = Organization.objects.create(name=f"SecPack Org {uuid4().hex[:8]}")
    tier, _ = SubscriptionTier.objects.get_or_create(
        name=SubscriptionTierChoices.BUSINESS,
        defaults={"description": "Business tier"},
    )
    OrganizationSubscription.objects.update_or_create(
        organization=org,
        defaults={
            "subscription_tier": tier,
            "plan": PlanChoices.SCALE,
            "deleted": False,
        },
    )
    for feature in SECURITY_PACK_ENTITLEMENT_KEYS:
        PlanEntitlement.objects.update_or_create(
            feature=feature,
            plan=PlanChoices.SCALE,
            organization=None,
            defaults={"value_bool": False, "value_int": None, "deleted": False},
        )
    return org


def _set_security_pack(org: Organization, *, enabled: bool) -> None:
    for feature in SECURITY_PACK_ENTITLEMENT_KEYS:
        PlanEntitlement.objects.update_or_create(
            feature=feature,
            plan=PlanChoices.SCALE,
            organization=org,
            defaults={"value_bool": enabled, "value_int": None, "deleted": False},
        )


def _assert_402_security_pack(exc: FeatureUnavailable, request=None) -> None:
    resp = custom_exception_handler(exc, {"request": request})
    assert resp is not None
    assert resp.status_code == 402
    assert resp.data.get("upgrade_required") is True
    cta = resp.data.get("upgrade_cta") or {}
    assert "Security Pack" in (cta.get("text") or cta.get("label") or "")


def test_saml_sso_views_enforce_security_pack_lifecycle(cloud_real_resolver):
    org = _make_business_org()
    user = MagicMock(id=uuid4(), is_authenticated=True, organization=org)
    idp_obj = MagicMock(id=uuid4(), organization_id=org.id)
    factory = APIRequestFactory()
    view = IDPUploadViews()
    view.format_kwarg = None

    with (
        patch("saml2_auth.views.get_request_organization", return_value=org),
        patch.object(IDPUploadViews, "get_object", return_value=idp_obj),
    ):
        for method, action in (
            ("post", "create"),
            ("put", "update"),
            ("delete", "destroy"),
        ):
            req = getattr(factory, method)("/saml2_auth/idp-uploads/")
            req.user = user
            with pytest.raises(FeatureUnavailable) as exc_info:
                getattr(view, action)(req)
            _assert_402_security_pack(exc_info.value, req)

    # ACS POST fails closed with HTTP 402 without Security Pack.
    attempt = MagicMock()
    attempt.idp = MagicMock(organization_id=org.id)
    attempt_qs = MagicMock()
    attempt_qs.first.return_value = attempt
    payload = base64.b64encode(b"<samlp:Response/>").decode("ascii")
    acs_req = factory.post(
        "/saml2_auth/acs/",
        data={"RelayState": "relay-secpack", "SAMLResponse": payload},
    )
    acs_req.META["CONTENT_LENGTH"] = str(len(acs_req.body))
    with (
        override_settings(
            SAML_LOGIN_ENABLED=True,
            SAML_MAX_ACS_BODY_BYTES=1024 * 1024,
            SAML_MAX_RESPONSE_BYTES=1024 * 1024,
        ),
        patch(
            "saml2_auth.views.SamlLoginAttempt.objects.filter", return_value=attempt_qs
        ),
    ):
        acs_resp = ACSView.as_view()(acs_req)
    assert acs_resp.status_code == 402

    # Purchase Security Pack -> check_ee_feature allows SAML SSO.
    _set_security_pack(org, enabled=True)
    check_ee_feature(EEFeature.SAML_SSO, org_id=str(org.id))

    # Immediate removal -> fail-closed 402 again.
    _set_security_pack(org, enabled=False)
    with pytest.raises(FeatureUnavailable) as exc_info:
        check_ee_feature(EEFeature.SAML_SSO, org_id=str(org.id))
    _assert_402_security_pack(exc_info.value)


def test_custom_roles_views_enforce_security_pack_lifecycle(cloud_real_resolver):
    org = _make_business_org()

    def _passthrough_validator(_serializer_class, data, **_kwargs):
        ser = MagicMock()
        ser.validated_data = data if isinstance(data, dict) else {}
        return ser, {}, True

    with patch("tfc.utils.api_contracts._validate_serializer", _passthrough_validator):
        # 1. Org-level custom role denied (402) without Security Pack.
        org_view = MemberRoleUpdateAPIView()
        org_req = MagicMock(data={"user_id": str(uuid4()), "org_level": 10})
        with (
            patch("accounts.views.rbac_views.resolve_org", return_value=org),
            patch("accounts.views.rbac_views.MemberRoleUpdateSerializer") as mock_ser,
        ):
            mock_ser.return_value.is_valid.return_value = True
            mock_ser.return_value.validated_data = org_req.data
            with pytest.raises(FeatureUnavailable) as exc_info:
                org_view.post(org_req)
            _assert_402_security_pack(exc_info.value, org_req)

        # 2. Workspace-level custom role denied (402) without Security Pack.
        ws_view = WorkspaceMemberRoleUpdateAPIView()
        ws_req = MagicMock(data={"user_id": str(uuid4()), "ws_level": 5})
        with patch("accounts.views.rbac_views.resolve_org", return_value=org):
            with pytest.raises(FeatureUnavailable) as exc_info:
                ws_view.post(ws_req, workspace_id=str(uuid4()))
            _assert_402_security_pack(exc_info.value, ws_req)

        # 3. After enabling Security Pack, org custom role gate passes.
        _set_security_pack(org, enabled=True)
        with (
            patch("accounts.views.rbac_views.resolve_org", return_value=org),
            patch("accounts.views.rbac_views.MemberRoleUpdateSerializer") as mock_ser,
            patch(
                "accounts.views.rbac_views.member_role_service.update_member_role",
                return_value={"org_level": {"old": 3, "new": 10}},
            ),
            patch("accounts.views.rbac_views.log_audit"),
        ):
            mock_ser.return_value.is_valid.return_value = True
            mock_ser.return_value.validated_data = org_req.data
            ok_resp = org_view.post(org_req)
        assert ok_resp.status_code == 200

        # 4. Immediate removal -> denied (402) again.
        _set_security_pack(org, enabled=False)
        with (
            patch("accounts.views.rbac_views.resolve_org", return_value=org),
            patch("accounts.views.rbac_views.MemberRoleUpdateSerializer") as mock_ser,
        ):
            mock_ser.return_value.is_valid.return_value = True
            mock_ser.return_value.validated_data = org_req.data
            with pytest.raises(FeatureUnavailable) as exc_info:
                org_view.post(org_req)
            _assert_402_security_pack(exc_info.value, org_req)


@pytest.mark.parametrize(
    ("payload", "feature"),
    [
        ({"privacy": {"masking": {"enabled": True}}}, EEFeature.DATA_MASKING),
        (
            {
                "audit": {
                    "enabled": True,
                    "export": {"destination": "s3://audit-bucket/logs"},
                }
            },
            EEFeature.AUDIT_LOGS,
        ),
    ],
    ids=["data_masking", "audit_log_export"],
)
def test_gateway_security_pack_views_enforce_fail_closed_lifecycle(
    cloud_real_resolver, payload, feature
):
    org = _make_business_org()
    view = AgentccOrgConfigViewSet()
    view._gm = MagicMock()
    view._gm.bad_request.return_value = MagicMock(status_code=400)
    view._gm.forbidden_response.return_value = MagicMock(status_code=403)

    req = MagicMock()
    req.user.organization = org
    req.organization = org
    req.data = payload

    with patch("agentcc.views.org_config.AgentccOrgConfigWriteSerializer") as mock_ser:
        mock_ser.return_value.is_valid.return_value = True
        mock_ser.return_value.validated_data = payload

        # Denied (402) without Security Pack.
        with pytest.raises(FeatureUnavailable) as exc_info:
            view.create(req)
        _assert_402_security_pack(exc_info.value, req)

        # Enabled -> gate passes (proceeds past check_ee_feature to refuse_control_characters).
        _set_security_pack(org, enabled=True)
        with patch(
            "agentcc.views.org_config.refuse_control_characters",
            side_effect=RuntimeError("passed_security_pack_gate"),
        ) as mock_refuse:
            view.create(req)
        assert mock_refuse.called

        # Removed -> immediately returns 402 again.
        _set_security_pack(org, enabled=False)
        with pytest.raises(FeatureUnavailable) as exc_info:
            view.create(req)
        _assert_402_security_pack(exc_info.value, req)

    assert feature in (EEFeature.DATA_MASKING, EEFeature.AUDIT_LOGS)


def test_capability_resolver_failure_fails_closed_with_402(cloud_real_resolver):
    """An exception inside the entitlement/capability resolver must NEVER silently pass."""
    org = _make_business_org()
    with patch.object(
        Entitlements,
        "has_feature",
        side_effect=RuntimeError("entitlement db timeout"),
    ):
        for feature in (
            EEFeature.SAML_SSO,
            EEFeature.CUSTOM_ROLES,
            EEFeature.DATA_MASKING,
            EEFeature.AUDIT_LOGS,
        ):
            with pytest.raises(FeatureUnavailable) as exc_info:
                check_ee_feature(feature, org_id=str(org.id))
            resp = custom_exception_handler(exc_info.value, {"request": None})
            assert resp.status_code == 402


def test_deploy_time_sync_billing_config_is_wired():
    assert "sync_billing_config" in OPERATOR_STARTUP_MUTATION_COMMANDS

    entrypoint = Path(__file__).resolve().parents[3] / "entrypoint.sh"
    content = entrypoint.read_text(encoding="utf-8")
    assert "python manage.py sync_billing_config" in content

    usage_app = apps.get_app_config("usage")
    with patch("django.core.management.call_command") as mock_call_command:
        post_migrate.send(sender=usage_app, app_config=usage_app, using="default")
    called_commands = [call.args[0] for call in mock_call_command.call_args_list]
    assert "sync_billing_config" in called_commands
