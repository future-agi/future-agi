"""Tests for WebAuthn origin derivation and Org 2FA policy permissions."""

from types import SimpleNamespace
from unittest.mock import patch

from accounts.permissions import (
    RefusesSupportSession,
    RequiresIndependentAuth,
    RequiresPersonalSignIn,
    RequiresUserSignIn,
)
from accounts.services import webauthn_service
from accounts.views.two_factor_views import OrgTwoFactorPolicyView


class TestWebAuthnOriginResolution:
    def test_defaults_to_localhost_3000_when_unconfigured(self):
        fake_settings = SimpleNamespace(
            WEBAUTHN_ORIGIN=None,
            FRONTEND_BASE_URL=None,
            APP_URL=None,
            WEBAUTHN_RP_ID=None,
        )
        with patch.object(webauthn_service, "settings", fake_settings):
            assert webauthn_service._get_origin() == "http://localhost:3000"
            assert webauthn_service._get_rp_id() == "localhost"

    def test_derives_from_frontend_base_url_including_localhost_ports(self):
        fake_settings = SimpleNamespace(
            WEBAUTHN_ORIGIN=None,
            FRONTEND_BASE_URL="http://localhost:3080/dashboard/",
            APP_URL=None,
            WEBAUTHN_RP_ID=None,
        )
        with patch.object(webauthn_service, "settings", fake_settings):
            assert webauthn_service._get_origin() == "http://localhost:3080"
            assert webauthn_service._get_rp_id() == "localhost"

    def test_derives_from_app_url_when_frontend_base_url_unset(self):
        fake_settings = SimpleNamespace(
            WEBAUTHN_ORIGIN=None,
            FRONTEND_BASE_URL="",
            APP_URL="https://app.example.com/auth",
            WEBAUTHN_RP_ID=None,
        )
        with patch.object(webauthn_service, "settings", fake_settings):
            assert webauthn_service._get_origin() == "https://app.example.com"
            assert webauthn_service._get_rp_id() == "app.example.com"

    def test_explicit_webauthn_origin_and_rp_id_take_precedence(self):
        fake_settings = SimpleNamespace(
            WEBAUTHN_ORIGIN="https://passkeys.example.com:8443/",
            FRONTEND_BASE_URL="http://localhost:3000",
            APP_URL="http://localhost:3000",
            WEBAUTHN_RP_ID="example.com",
        )
        with patch.object(webauthn_service, "settings", fake_settings):
            assert webauthn_service._get_origin() == "https://passkeys.example.com:8443"
            assert webauthn_service._get_rp_id() == "example.com"


class TestOrgTwoFactorPolicyPermissions:
    def test_put_requires_independent_personal_sign_in(self):
        view = OrgTwoFactorPolicyView()
        view.request = SimpleNamespace(method="PUT")
        perms = [type(p) for p in view.get_permissions()]
        assert RequiresIndependentAuth in perms
        assert RequiresPersonalSignIn in perms
        assert RequiresUserSignIn in perms
        assert RefusesSupportSession in perms

    def test_get_remains_readable_for_authenticated_members(self):
        view = OrgTwoFactorPolicyView()
        view.request = SimpleNamespace(method="GET")
        perms = [type(p) for p in view.get_permissions()]
        assert RequiresIndependentAuth not in perms
        assert RequiresPersonalSignIn not in perms
