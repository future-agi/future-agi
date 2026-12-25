"""Regression tests requiring independent sign-in for secret key state changes."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import OrgApiKey
from accounts.views.keys import SecretKeyAPIViewSet

pytestmark = [pytest.mark.unit]

KEY_STATE_ACTIONS = ("enable_key", "disable_key", "delete_secret_key")
KEY_READ_ACTIONS = ("get_secret_keys", "list")


def _permission_names(action: str) -> list[str]:
    view = SecretKeyAPIViewSet()
    view.action = action
    return [type(permission).__name__ for permission in view.get_permissions()]


@pytest.mark.parametrize("action", ("generate_secret_key", *KEY_STATE_ACTIONS))
def test_key_mutation_actions_require_independent_auth(action):
    names = _permission_names(action)
    assert "RequiresIndependentAuth" in names


@pytest.mark.parametrize("action", KEY_STATE_ACTIONS)
def test_key_state_actions_check_support_session_before_independent_auth(action):
    names = _permission_names(action)
    assert names.index("RefusesSupportSession") < names.index("RequiresIndependentAuth")


@pytest.mark.parametrize("action", KEY_READ_ACTIONS)
def test_key_read_actions_do_not_require_independent_auth(action):
    assert "RequiresIndependentAuth" not in _permission_names(action)


def _create_user_key(organization, user, *, enabled: bool = True) -> OrgApiKey:
    suffix = uuid.uuid4().hex[:8]
    return OrgApiKey.no_workspace_objects.create(
        name=f"independent-auth-key-{suffix}",
        api_key=f"api-indep-{suffix}",
        secret_key=f"secret-indep-{suffix}",
        organization=organization,
        user=user,
        type="user",
        enabled=enabled,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("action", "http_method", "initial_enabled"),
    [
        ("enable_key", "post", False),
        ("disable_key", "post", True),
        ("delete_secret_key", "delete", True),
    ],
)
def test_saml_scoped_session_refused_and_leaves_key_unchanged(
    organization, user, action, http_method, initial_enabled
):
    key = _create_user_key(organization, user, enabled=initial_enabled)
    factory = APIRequestFactory()
    make_req = getattr(factory, http_method)
    request = make_req(
        f"/accounts/key/{action}/",
        {"key_id": str(key.id)},
        format="json",
    )
    force_authenticate(request, user=user)
    request.organization = organization
    request.auth_scope = SimpleNamespace(org_id=str(organization.id))

    with patch("accounts.authentication.is_support_session", return_value=False):
        response = SecretKeyAPIViewSet.as_view({http_method: action})(request)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    key.refresh_from_db()
    assert key.enabled is initial_enabled
    assert key.deleted is False


@pytest.mark.django_db
def test_independently_signed_in_admin_can_toggle_and_delete_key(organization, user):
    key = _create_user_key(organization, user, enabled=True)
    factory = APIRequestFactory()

    for action, http_method, expected_enabled, expected_deleted in [
        ("disable_key", "post", False, False),
        ("enable_key", "post", True, False),
        ("delete_secret_key", "delete", True, True),
    ]:
        request = getattr(factory, http_method)(
            f"/accounts/key/{action}/",
            {"key_id": str(key.id)},
            format="json",
        )
        force_authenticate(request, user=user)
        request.organization = organization
        request.auth_scope = None

        with (
            patch("accounts.authentication.is_support_session", return_value=False),
            patch("accounts.views.keys._publish_key_revocation"),
        ):
            response = SecretKeyAPIViewSet.as_view({http_method: action})(request)

        assert response.status_code == status.HTTP_200_OK, response.data
        key.refresh_from_db()
        assert key.enabled is expected_enabled
        assert key.deleted is expected_deleted
