"""Tests verifying SAMLConfigPermission and IDPUploadViews refuse API keys
(personal and legacy system keys) and SOS support sessions on all write methods."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.exceptions import PermissionDenied

from saml2_auth.permissions import SAMLConfigPermission
from saml2_auth.views import IDPUploadViews


def _make_request(method: str, *, org_api_key=None, auth="jwt-token", is_sos=False):
    user = SimpleNamespace(is_authenticated=True, pk="user-1")
    req = SimpleNamespace(
        method=method,
        user=user,
        auth=None if org_api_key else auth,
        org_api_key=org_api_key,
        successful_authenticator=None,
        _is_sos_test=is_sos,
    )
    return req


class TestSAMLConfigPermissionWriteHardening:
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_refuses_personal_api_key_on_write(self, method):
        req = _make_request(
            method,
            org_api_key=SimpleNamespace(type="personal", id="key-1"),
        )
        perm = SAMLConfigPermission()
        with pytest.raises(PermissionDenied) as exc_info:
            perm.has_permission(req, IDPUploadViews())
        assert exc_info.value.get_codes() == "api_key_not_allowed"

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_refuses_legacy_system_api_key_on_write(self, method):
        req = _make_request(
            method,
            org_api_key=SimpleNamespace(type="system", id="sys-key-1"),
        )
        perm = SAMLConfigPermission()
        with pytest.raises(PermissionDenied) as exc_info:
            perm.has_permission(req, IDPUploadViews())
        assert exc_info.value.get_codes() == "api_key_not_allowed"

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_refuses_support_session_on_write(self, method):
        req = _make_request(method, org_api_key=None, auth="sos-token", is_sos=True)
        perm = SAMLConfigPermission()
        with (
            patch("accounts.authentication.is_browser_session", return_value=True),
            patch("accounts.authentication.is_support_session", return_value=True),
            pytest.raises(PermissionDenied) as exc_info,
        ):
            perm.has_permission(req, IDPUploadViews())
        assert exc_info.value.get_codes() == "support_session"

    def test_allows_signed_in_org_admin_on_write_and_member_on_read(self):
        perm = SAMLConfigPermission()

        read_req = _make_request(
            "GET",
            org_api_key=SimpleNamespace(type="personal", id="key-1"),
        )
        with patch(
            "saml2_auth.permissions.IsOrganizationMember.has_permission",
            return_value=True,
        ):
            assert perm.has_permission(read_req, IDPUploadViews()) is True

        write_req = _make_request("PUT", org_api_key=None, auth="interactive-jwt")
        with (
            patch("accounts.authentication.is_browser_session", return_value=True),
            patch("accounts.authentication.is_support_session", return_value=False),
            patch(
                "saml2_auth.permissions.IsOrganizationAdmin.has_permission",
                return_value=True,
            ),
        ):
            assert perm.has_permission(write_req, IDPUploadViews()) is True

    def test_idp_upload_views_get_permissions_includes_sign_in_and_sos_guards(self):
        view = IDPUploadViews()
        for method in ("POST", "PUT", "DELETE"):
            view.request = _make_request(method)
            names = [type(p).__name__ for p in view.get_permissions()]
            assert "SAMLConfigPermission" in names
            assert "RequiresUserSignIn" in names
            assert "RefusesSupportSession" in names
