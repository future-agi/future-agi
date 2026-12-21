"""Enabling, disabling, or generating organization API keys requires the
caller's own password or OAuth sign-in, not a SAML-scoped or support session."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.exceptions import PermissionDenied

from accounts.views.keys import SecretKeyAPIViewSet

INDEPENDENT_ACTIONS = ("generate_secret_key", "enable_key", "disable_key")
SUPPORT_REFUSED_ONLY_ACTIONS = ("delete_secret_key",)
READ_ACTIONS = ("get_secret_keys",)


def _make_request(*, auth_scope=None):
    user = SimpleNamespace(is_authenticated=True, pk="user-1")
    return SimpleNamespace(
        method="POST",
        user=user,
        auth="jwt-token",
        org_api_key=None,
        successful_authenticator=None,
        _is_sos_test=False,
        auth_scope=auth_scope,
    )


def _permission_names(action: str) -> list[str]:
    view = SecretKeyAPIViewSet()
    view.action = action
    view.request = _make_request()
    return [type(permission).__name__ for permission in view.get_permissions()]


def _run_permission_chain(
    action: str,
    *,
    auth_scope=None,
    support_session: bool = False,
    not_viewer: bool = True,
):
    """Evaluate every permission of the viewset the way DRF does, in order."""
    view = SecretKeyAPIViewSet()
    view.action = action
    request = _make_request(auth_scope=auth_scope)
    view.request = request
    with (
        patch(
            "accounts.authentication.is_support_session",
            return_value=support_session,
        ),
        patch(
            "tfc.permissions.IsNotViewer.has_permission",
            return_value=not_viewer,
        ),
    ):
        for permission in view.get_permissions():
            if not permission.has_permission(request, view):
                return False
    return True


class TestSecretKeyActionsRequireIndependentAuth:
    @pytest.mark.parametrize("action", INDEPENDENT_ACTIONS)
    def test_key_lifecycle_actions_require_independent_auth(self, action):
        assert "RequiresIndependentAuth" in _permission_names(action)

    @pytest.mark.parametrize("action", READ_ACTIONS + SUPPORT_REFUSED_ONLY_ACTIONS)
    def test_read_and_delete_actions_do_not_require_independent_auth(self, action):
        assert "RequiresIndependentAuth" not in _permission_names(action)

    @pytest.mark.parametrize("action", INDEPENDENT_ACTIONS)
    def test_saml_scoped_session_is_refused(self, action):
        with pytest.raises(PermissionDenied) as exc_info:
            _run_permission_chain(action, auth_scope=SimpleNamespace(org_id="org-1"))
        assert exc_info.value.get_codes() == "saml_scoped_session"

    @pytest.mark.parametrize(
        "action", INDEPENDENT_ACTIONS + SUPPORT_REFUSED_ONLY_ACTIONS
    )
    def test_support_session_is_refused(self, action):
        with pytest.raises(PermissionDenied) as exc_info:
            _run_permission_chain(action, support_session=True)
        assert exc_info.value.get_codes() == "support_session"

    @pytest.mark.parametrize("action", INDEPENDENT_ACTIONS)
    def test_independent_sign_in_is_allowed(self, action):
        assert _run_permission_chain(action, auth_scope=None) is True

    @pytest.mark.parametrize("action", READ_ACTIONS)
    def test_saml_scoped_session_keeps_read_access(self, action):
        scope = SimpleNamespace(org_id="org-1")
        assert _run_permission_chain(action, auth_scope=scope) is True
