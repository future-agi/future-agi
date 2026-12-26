"""Changing the organization's SAML configuration needs the admin's own
password or OAuth sign-in, not a session that SAML itself issued."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.exceptions import PermissionDenied

from saml2_auth.views import IDPUploadViews

WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
READ_METHODS = ("GET", "HEAD", "OPTIONS")


def _make_request(method: str, *, auth_scope=None):
    user = SimpleNamespace(is_authenticated=True, pk="user-1")
    return SimpleNamespace(
        method=method,
        user=user,
        auth="jwt-token",
        org_api_key=None,
        successful_authenticator=None,
        _is_sos_test=False,
        auth_scope=auth_scope,
    )


def _permission_names(method: str) -> list[str]:
    view = IDPUploadViews()
    view.request = _make_request(method)
    return [type(permission).__name__ for permission in view.get_permissions()]


def _run_permission_chain(method: str, *, auth_scope=None, org_admin=True):
    """Evaluate every permission of the view the way DRF does, in order."""
    view = IDPUploadViews()
    request = _make_request(method, auth_scope=auth_scope)
    view.request = request
    with (
        patch("accounts.authentication.is_browser_session", return_value=True),
        patch("accounts.authentication.is_support_session", return_value=False),
        patch(
            "saml2_auth.permissions.IsOrganizationAdmin.has_permission",
            return_value=org_admin,
        ),
        patch(
            "saml2_auth.permissions.IsOrganizationMember.has_permission",
            return_value=True,
        ),
    ):
        for permission in view.get_permissions():
            if not permission.has_permission(request, view):
                return False
    return True


class TestIdpConfigRequiresOwnSignIn:
    @pytest.mark.parametrize("method", WRITE_METHODS)
    def test_writes_require_independent_auth(self, method):
        assert "RequiresIndependentAuth" in _permission_names(method)

    @pytest.mark.parametrize("method", READ_METHODS)
    def test_reads_do_not_require_independent_auth(self, method):
        assert "RequiresIndependentAuth" not in _permission_names(method)

    @pytest.mark.parametrize("method", WRITE_METHODS)
    def test_saml_scoped_session_cannot_change_the_idp(self, method):
        with pytest.raises(PermissionDenied) as exc_info:
            _run_permission_chain(method, auth_scope=SimpleNamespace(org_id="org-1"))
        assert exc_info.value.get_codes() == "saml_scoped_session"

    @pytest.mark.parametrize("method", WRITE_METHODS)
    def test_independently_signed_in_admin_can_change_the_idp(self, method):
        assert _run_permission_chain(method, auth_scope=None) is True

    @pytest.mark.parametrize("method", WRITE_METHODS)
    def test_independently_signed_in_non_admin_is_refused(self, method):
        assert _run_permission_chain(method, auth_scope=None, org_admin=False) is False

    @pytest.mark.parametrize("method", READ_METHODS)
    def test_saml_scoped_session_keeps_read_access(self, method):
        scope = SimpleNamespace(org_id="org-1")
        assert _run_permission_chain(method, auth_scope=scope) is True
