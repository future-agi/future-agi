"""Tests for request-organization resolution in develop_dataset views."""

from types import SimpleNamespace
from unittest.mock import patch

from model_hub.views import develop_dataset


def test_develop_dataset_request_organization_requires_bound_request_org():
    org = SimpleNamespace(id="org-1")
    scoped_org = SimpleNamespace(id="org-scoped")
    user_org = SimpleNamespace(id="user-org")

    bound = SimpleNamespace(
        organization=org,
        user=SimpleNamespace(organization=user_org),
    )
    assert develop_dataset._request_organization(bound) is org

    scoped = SimpleNamespace(
        _authenticated_request_scope=(scoped_org, None),
        user=SimpleNamespace(organization=user_org),
    )
    assert develop_dataset._request_organization(scoped) is scoped_org

    unbound = SimpleNamespace(user=SimpleNamespace(organization=user_org))
    assert develop_dataset._request_organization(unbound) is None

    explicit_none = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=user_org),
    )
    assert develop_dataset._request_organization(explicit_none) is None


def test_develop_dataset_force_auth_user_only_binds_when_unset_and_authenticated():
    org = SimpleNamespace(id="org-forced")
    user_org = SimpleNamespace(id="user-org")
    force_user = SimpleNamespace(organization=user_org, is_authenticated=True)

    explicit_none = SimpleNamespace(
        organization=None,
        _force_auth_user=force_user,
        user=force_user,
    )
    assert develop_dataset._request_organization(explicit_none) is None

    explicit_scope_none = SimpleNamespace(
        _authenticated_request_scope=(None, None),
        _force_auth_user=force_user,
        user=force_user,
    )
    assert develop_dataset._request_organization(explicit_scope_none) is None

    unauth_user = SimpleNamespace(organization=user_org, is_authenticated=False)
    unauth_request = SimpleNamespace(_force_auth_user=unauth_user, user=unauth_user)
    assert develop_dataset._request_organization(unauth_request) is None

    existing_workspace = SimpleNamespace(id="ws-1")
    forced_request = SimpleNamespace(
        _force_auth_user=force_user,
        user=force_user,
        workspace=existing_workspace,
    )

    with (
        patch(
            "accounts.authentication.APIKeyAuthentication._resolve_organization",
            return_value=org,
        ) as mock_resolve,
        patch(
            "accounts.authentication.APIKeyAuthentication._set_workspace_context",
        ) as mock_set,
    ):
        assert develop_dataset._request_organization(forced_request) is org
        mock_resolve.assert_called_once_with(forced_request, force_user)
        mock_set.assert_not_called()
        assert forced_request.workspace is existing_workspace


def test_develop_dataset_has_no_active_user_organization_fallbacks():
    source_path = develop_dataset.__file__
    with open(source_path, encoding="utf-8") as handle:
        active_lines = [line for line in handle if not line.lstrip().startswith("#")]
    active_source = "".join(active_lines)
    assert "request.user.organization" not in active_source
    assert 'getattr(request.user, "organization"' not in active_source
