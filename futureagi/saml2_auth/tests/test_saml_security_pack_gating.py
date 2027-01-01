"""Regression tests for Cloud SAML Security Pack (has_saml_sso) 402 gating."""

import base64
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.test import override_settings
from rest_framework.test import APIRequestFactory

from accounts.authentication import custom_exception_handler
from saml2_auth.views import ACSView, IDPUploadViews, _require_saml_sso_entitlement
from tfc.capabilities import service as cap_service
from tfc.ee_gating import EEFeature, FeatureUnavailable
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation


class _StubCloudPlanResolver:
    def __init__(self, allowed_features=()):
        self.allowed_features = set(allowed_features)

    def has_feature(self, org_id: str, feature_id: str) -> bool:
        return feature_id in self.allowed_features

    def get_upgrade_cta(self, org_id: str, feature_id: str) -> dict | None:
        if feature_id == EEFeature.SAML_SSO.value:
            return {
                "label": "Add Security Pack",
                "addon": "security_pack",
                "feature": feature_id,
            }
        return None


@pytest.fixture
def cloud_saml_gate():
    prev_flavor = cap_service._deployment_flavor
    prev_location = cap_service._deployment_location
    prev_license = cap_service._license_resolver
    prev_cloud = cap_service._cloud_plan_resolver
    prev_configured = cap_service._configured

    def _configure(*, location=DeploymentLocation.CLOUD, allowed=()):
        flavor = (
            DeploymentFlavor.CLOUD
            if location == DeploymentLocation.CLOUD
            else DeploymentFlavor.SELF_HOSTED_EE
        )
        cap_service.configure(
            flavor=flavor,
            location=location,
            license_resolver=None,
            cloud_plan_resolver=_StubCloudPlanResolver(allowed),
        )

    yield _configure

    cap_service._deployment_flavor = prev_flavor
    cap_service._deployment_location = prev_location
    cap_service._license_resolver = prev_license
    cap_service._cloud_plan_resolver = prev_cloud
    cap_service._configured = prev_configured


@pytest.mark.unit
def test_saml_sso_entitlement_denies_cloud_org_without_security_pack(cloud_saml_gate):
    cloud_saml_gate(location=DeploymentLocation.CLOUD, allowed=())

    with pytest.raises(FeatureUnavailable) as exc_info:
        _require_saml_sso_entitlement(uuid4())

    exc = exc_info.value
    assert exc.status_code == 402
    assert "Add Security Pack" in str(exc.detail)
    assert exc.upgrade_cta["label"] == "Add Security Pack"

    response = custom_exception_handler(exc, {"request": None})
    assert response.status_code == 402
    assert "Add Security Pack" in response.data["message"]
    assert response.data["upgrade_required"] is True
    assert response.data["upgrade_cta"]["label"] == "Add Security Pack"


@pytest.mark.unit
def test_saml_sso_entitlement_allows_cloud_org_with_security_pack(cloud_saml_gate):
    cloud_saml_gate(
        location=DeploymentLocation.CLOUD, allowed=(EEFeature.SAML_SSO.value,)
    )
    _require_saml_sso_entitlement(uuid4())


@pytest.mark.unit
def test_saml_sso_entitlement_allows_self_hosted_without_cloud_plan(cloud_saml_gate):
    cloud_saml_gate(location=DeploymentLocation.SELF_HOSTED, allowed=())
    _require_saml_sso_entitlement(uuid4())


@pytest.mark.unit
def test_idp_upload_create_and_update_return_402_on_cloud_without_security_pack(
    cloud_saml_gate,
):
    cloud_saml_gate(location=DeploymentLocation.CLOUD, allowed=())
    org = MagicMock(id=uuid4())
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
        ):
            req = getattr(factory, method)("/saml2_auth/idp-uploads/")
            req.user = user
            with pytest.raises(FeatureUnavailable) as exc_info:
                getattr(view, action)(req)
            resp = custom_exception_handler(exc_info.value, {"request": req})
            assert resp.status_code == 402, f"{action} must return 402"
            assert "Add Security Pack" in resp.data["message"]
            assert resp.data["upgrade_cta"]["label"] == "Add Security Pack"


@pytest.mark.unit
def test_idp_upload_delete_allowed_on_cloud_after_security_pack_detach(
    cloud_saml_gate,
):
    cloud_saml_gate(location=DeploymentLocation.CLOUD, allowed=())
    org = MagicMock(id=uuid4())
    user = MagicMock(id=uuid4(), is_authenticated=True, organization=org)
    idp_obj = MagicMock(
        id=uuid4(),
        organization_id=org.id,
        deleted=False,
        deleted_at=None,
        security_generation=1,
    )
    factory = APIRequestFactory()

    view = IDPUploadViews()
    view.format_kwarg = None

    locked_qs = MagicMock()
    locked_qs.select_for_update.return_value.get.return_value = idp_obj

    class _NoopAtomic:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    with (
        patch.object(IDPUploadViews, "get_object", return_value=idp_obj),
        patch.object(IDPUploadViews, "get_queryset", return_value=locked_qs),
        patch.object(IDPUploadViews, "_revoke_idp_tokens") as revoke_tokens,
        patch("saml2_auth.views.transaction.atomic", return_value=_NoopAtomic()),
    ):
        req = factory.delete("/saml2_auth/idp-uploads/")
        req.user = user
        resp = view.destroy(req)

    assert resp.status_code == 200
    assert idp_obj.deleted is True
    assert idp_obj.deleted_at is not None
    assert idp_obj.security_generation == 2
    idp_obj.save.assert_called_once_with(
        update_fields=["deleted", "deleted_at", "security_generation"]
    )
    revoke_tokens.assert_called_once_with(idp_obj)


@pytest.mark.unit
@override_settings(
    SAML_LOGIN_ENABLED=True,
    SAML_MAX_ACS_BODY_BYTES=1024 * 1024,
    SAML_MAX_RESPONSE_BYTES=1024 * 1024,
)
def test_acs_post_returns_402_on_cloud_without_security_pack(cloud_saml_gate):
    cloud_saml_gate(location=DeploymentLocation.CLOUD, allowed=())
    org_id = uuid4()
    attempt = MagicMock()
    attempt.idp = MagicMock(organization_id=org_id)

    payload = base64.b64encode(b"<samlp:Response/>").decode("ascii")
    factory = APIRequestFactory()
    req = factory.post(
        "/saml2_auth/acs/",
        data={"RelayState": "relay-1", "SAMLResponse": payload},
    )
    req.META["CONTENT_LENGTH"] = str(len(req.body))

    attempt_qs = MagicMock()
    attempt_qs.first.return_value = attempt

    with patch(
        "saml2_auth.views.SamlLoginAttempt.objects.filter",
        return_value=attempt_qs,
    ):
        resp = ACSView.as_view()(req)

    assert resp.status_code == 402
    assert "Add Security Pack" in resp.data["message"]
    assert resp.data["upgrade_cta"]["label"] == "Add Security Pack"
