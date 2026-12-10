"""Unit regression tests for C0797 tenant isolation & org-key access controls.

Verifies both remaining C0797 gaps without requiring a live Postgres server:
1. GetKeysView enforces [IsAuthenticated, IsNotViewer, CanReadOrganizationKey,
   RefusesWorkspaceBoundKey] in both retirement modes while preserving 410
   KEYS_ORG_RETIRED when retirement is enforced or no legacy system key exists.
2. custom_models_for_request / _custom_ai_model_queryset enforce
   without_workspace when no workspace is resolved on the request.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import User
from accounts.permissions import RefusesWorkspaceBoundKey
from accounts.views.keys import CanReadOrganizationKey, GetKeysView
from tfc.permissions.rbac import IsNotViewer


def _make_user(*, user_id="u-1", org=None, is_authenticated=True):
    user = User.__new__(User)
    user.pk = user_id
    user.id = user_id
    user.email = f"{user_id}@example.invalid"
    user.is_active = True
    user._state = SimpleNamespace(adding=False, db="default")
    if org is not None:
        user.__dict__["organization"] = org
    return user


def _call_get_keys(
    *,
    user,
    org,
    org_api_key=None,
    is_viewer=False,
    is_admin=False,
    retirement_enforced=False,
    existing_key=None,
):
    factory = APIRequestFactory()
    request = factory.get("/accounts/keys/")
    force_authenticate(request, user=user)
    request.organization = org
    request.workspace = None
    if org_api_key is not None:
        request.org_api_key = org_api_key

    mock_qs = MagicMock()
    mock_qs.order_by.return_value.first.return_value = existing_key

    with (
        patch("tfc.permissions.rbac.is_read_only_user", return_value=is_viewer),
        patch("accounts.views.keys.is_organization_admin", return_value=is_admin),
        patch(
            "accounts.api_key_policy.org_key_retirement_enforced",
            return_value=retirement_enforced,
        ),
        patch("accounts.views.keys.OrgApiKey.no_workspace_objects") as mock_mgr,
    ):
        mock_mgr.filter.return_value = mock_qs
        response = GetKeysView.as_view()(request)
        return response, mock_mgr


def test_get_keys_view_declares_full_permission_stack():
    assert GetKeysView.permission_classes == [
        IsAuthenticated,
        IsNotViewer,
        CanReadOrganizationKey,
        RefusesWorkspaceBoundKey,
    ]
    assert GetKeysView.viewer_denied_action == "see API keys"


@pytest.mark.parametrize("retirement_enforced", [False, True])
def test_viewer_is_denied_on_get_keys(retirement_enforced):
    org = SimpleNamespace(id="org-1")
    viewer = _make_user(user_id="u-viewer", org=org)
    existing = SimpleNamespace(api_key="legacy-pub", secret_key="legacy-val")

    response, mock_mgr = _call_get_keys(
        user=viewer,
        org=org,
        is_viewer=True,
        is_admin=False,
        retirement_enforced=retirement_enforced,
        existing_key=existing,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert "legacy-val" not in str(response.data)
    mock_mgr.filter.assert_not_called()


@pytest.mark.parametrize("retirement_enforced", [False, True])
def test_member_is_denied_with_can_read_organization_key_message(retirement_enforced):
    org = SimpleNamespace(id="org-1")
    member = _make_user(user_id="u-member", org=org)
    existing = SimpleNamespace(api_key="legacy-pub", secret_key="legacy-val")

    response, mock_mgr = _call_get_keys(
        user=member,
        org=org,
        is_viewer=False,
        is_admin=False,
        retirement_enforced=retirement_enforced,
        existing_key=existing,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert str(response.data["detail"]) == CanReadOrganizationKey.message
    assert "legacy-val" not in str(response.data)
    mock_mgr.filter.assert_not_called()


@pytest.mark.parametrize("retirement_enforced", [False, True])
def test_workspace_bound_admin_key_is_denied_on_get_keys(retirement_enforced):
    org = SimpleNamespace(id="org-1")
    admin = _make_user(user_id="u-admin", org=org)
    bound_key = SimpleNamespace(workspace_id="ws-1", type="user")
    existing = SimpleNamespace(api_key="legacy-pub", secret_key="legacy-val")

    response, mock_mgr = _call_get_keys(
        user=admin,
        org=org,
        org_api_key=bound_key,
        is_viewer=False,
        is_admin=True,
        retirement_enforced=retirement_enforced,
        existing_key=existing,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert str(response.data["detail"]) == RefusesWorkspaceBoundKey.message
    assert "legacy-val" not in str(response.data)
    mock_mgr.filter.assert_not_called()


def test_org_admin_reads_existing_system_key_in_grace_window_and_gets_410_when_enforced():
    org = SimpleNamespace(id="org-1")
    admin = _make_user(user_id="u-admin", org=org)
    existing = SimpleNamespace(api_key="sys-pub", secret_key="sys-val")

    grace_resp, grace_mgr = _call_get_keys(
        user=admin,
        org=org,
        is_viewer=False,
        is_admin=True,
        retirement_enforced=False,
        existing_key=existing,
    )
    assert grace_resp.status_code == status.HTTP_200_OK
    assert grace_resp.data["result"]["api_key"] == "sys-pub"
    assert grace_resp.data["result"]["deprecated"] is True
    grace_mgr.filter.assert_called_once()

    enforced_resp, enforced_mgr = _call_get_keys(
        user=admin,
        org=org,
        is_viewer=False,
        is_admin=True,
        retirement_enforced=True,
        existing_key=existing,
    )
    assert enforced_resp.status_code == status.HTTP_410_GONE
    assert enforced_resp.data["code"] == "org_keys_retired"
    assert enforced_resp.data["error"]["code"] == "KEYS_ORG_RETIRED"
    assert "sys-val" not in str(enforced_resp.data)
    enforced_mgr.filter.assert_not_called()


def test_org_admin_with_no_existing_system_key_gets_410_and_never_mints():
    org = SimpleNamespace(id="org-1")
    admin = _make_user(user_id="u-admin", org=org)

    response, mock_mgr = _call_get_keys(
        user=admin,
        org=org,
        is_viewer=False,
        is_admin=True,
        retirement_enforced=False,
        existing_key=None,
    )

    assert response.status_code == status.HTTP_410_GONE
    assert response.data["code"] == "org_keys_retired"
    mock_mgr.create.assert_not_called()


def test_custom_models_for_request_enforces_without_workspace_guard():
    from model_hub.services.custom_model_prices import custom_models_for_request
    from model_hub.views.custom_model import _custom_ai_model_queryset

    org = SimpleNamespace(id="org-1")
    non_admin = SimpleNamespace(
        is_authenticated=True,
        has_global_workspace_access=lambda _o: False,
    )
    admin = SimpleNamespace(
        is_authenticated=True,
        has_global_workspace_access=lambda _o: True,
    )

    req_member_no_ws = SimpleNamespace(user=non_admin, organization=org, workspace=None)
    req_admin_no_ws = SimpleNamespace(user=admin, organization=org, workspace=None)
    req_with_ws = SimpleNamespace(
        user=non_admin,
        organization=org,
        workspace=SimpleNamespace(id="ws-1", is_default=False, organization=org),
    )
    req_no_org = SimpleNamespace(user=non_admin, organization=None, workspace=None)

    base_qs = MagicMock(name="org_qs")
    empty_qs = MagicMock(name="empty_qs")
    filtered_qs = MagicMock(name="ws_filtered_qs")
    base_qs.none.return_value = empty_qs
    base_qs.filter.return_value = filtered_qs

    with (
        patch("model_hub.services.custom_model_prices.CustomAIModel.no_workspace_objects") as mock_mgr,
        patch(
            "model_hub.services.custom_model_prices.get_request_organization",
            side_effect=lambda r: r.organization,
        ),
        patch(
            "model_hub.services.custom_model_prices.request_workspace",
            side_effect=lambda r: r.workspace,
        ),
        patch(
            "model_hub.services.custom_model_prices.request_workspace_filter",
            return_value="WS_Q",
        ) as mock_ws_filter,
    ):
        mock_mgr.filter.return_value = base_qs
        mock_mgr.none.return_value = empty_qs

        # 1. Missing organization fails closed.
        assert custom_models_for_request(req_no_org) is empty_qs

        # 2. Non-admin with no workspace sees zero rows (without_workspace guard).
        assert custom_models_for_request(req_member_no_ws) is empty_qs
        assert _custom_ai_model_queryset(req_member_no_ws) is empty_qs

        # 3. Org admin with no workspace sees the organization's queryset.
        assert custom_models_for_request(req_admin_no_ws) is base_qs
        assert _custom_ai_model_queryset(req_admin_no_ws) is base_qs

        # 4. Caller with resolved workspace is filtered to that workspace.
        assert custom_models_for_request(req_with_ws) is filtered_qs
        mock_ws_filter.assert_called_once_with(req_with_ws)
        base_qs.filter.assert_called_once_with("WS_Q")
