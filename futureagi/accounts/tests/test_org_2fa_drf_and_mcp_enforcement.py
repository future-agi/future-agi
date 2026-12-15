"""Integration and unit tests for organization-required 2FA enforcement across
DRF JWT/personal API key authentication and MCP/Falcon tool dispatch."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.http import JsonResponse
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from accounts.authentication import APIKeyAuthentication
from accounts.middleware.require_2fa import (
    Require2FAMiddleware,
    enforce_org_2fa_for_request,
    evaluate_org_2fa_policy,
)
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import GeneratedTool

pytestmark = pytest.mark.django_db


def _make_2fa_org_and_members(*, grace_expired: bool):
    enforced_at = timezone.now() - (
        timedelta(days=10) if grace_expired else timedelta(days=2)
    )
    org = Organization.objects.create(
        name=f"Org2FA-{uuid4().hex[:8]}",
        require_2fa=True,
        require_2fa_enforced_at=enforced_at,
        require_2fa_grace_period_days=7,
    )
    ws = Workspace.objects.create(name=f"WS2FA-{uuid4().hex[:8]}", organization=org)
    enrolled = User.objects.create_user(
        email=f"enrolled-{uuid4().hex[:8]}@example.test",
        password="SyntheticPassword123!",
        organization=org,
        is_active=True,
    )
    unenrolled = User.objects.create_user(
        email=f"unenrolled-{uuid4().hex[:8]}@example.test",
        password="SyntheticPassword123!",
        organization=org,
        is_active=True,
    )
    for member in (enrolled, unenrolled):
        OrganizationMembership.objects.create(
            user=member,
            organization=org,
            role="member",
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            user=member,
            workspace=ws,
            role="member",
            is_active=True,
        )
    UserTOTPDevice.objects.create(
        user=enrolled,
        secret_encrypted="synthetic-secret",
        confirmed=True,
    )
    return org, ws, enrolled, unenrolled


class TestOrg2FADrfAndMiddlewareEnforcement:
    def test_drf_auth_blocks_unenrolled_member_after_grace_and_allows_enrolled(self):
        org, ws, enrolled, unenrolled = _make_2fa_org_and_members(grace_expired=True)
        auth = APIKeyAuthentication()
        factory = RequestFactory()

        req_enrolled = factory.get("/model-hub/develops/get-datasets-names/")
        req_enrolled.META["HTTP_X_ORGANIZATION_ID"] = str(org.id)
        req_enrolled.META["HTTP_X_WORKSPACE_ID"] = str(ws.id)
        auth._set_workspace_context(req_enrolled, enrolled)
        assert req_enrolled.organization.id == org.id

        req_unenrolled = factory.get("/model-hub/develops/get-datasets-names/")
        req_unenrolled.META["HTTP_X_ORGANIZATION_ID"] = str(org.id)
        req_unenrolled.META["HTTP_X_WORKSPACE_ID"] = str(ws.id)
        with pytest.raises(PermissionDenied) as exc_info:
            auth._set_workspace_context(req_unenrolled, unenrolled)
        # The refusal carries the standard error envelope.
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["code"] == "2fa_required"

    def test_exempt_enrollment_paths_remain_accessible_after_grace(self):
        org, ws, _enrolled, unenrolled = _make_2fa_org_and_members(grace_expired=True)
        auth = APIKeyAuthentication()
        factory = RequestFactory()

        for path in ("/accounts/2fa/setup/", "/accounts/passkeys/register/"):
            req = factory.get(path)
            req.META["HTTP_X_ORGANIZATION_ID"] = str(org.id)
            req.META["HTTP_X_WORKSPACE_ID"] = str(ws.id)
            auth._set_workspace_context(req, unenrolled)
            assert req.organization.id == org.id

    def test_within_grace_period_allows_and_attaches_both_warning_headers(self):
        org, ws, _enrolled, unenrolled = _make_2fa_org_and_members(grace_expired=False)
        auth = APIKeyAuthentication()
        factory = RequestFactory()
        req = factory.get("/model-hub/develops/get-datasets-names/")
        req.META["HTTP_X_ORGANIZATION_ID"] = str(org.id)
        req.META["HTTP_X_WORKSPACE_ID"] = str(ws.id)

        def fake_drf_view(http_req):
            auth._set_workspace_context(http_req, unenrolled)
            return JsonResponse({"datasets": []})

        middleware = Require2FAMiddleware(fake_drf_view)
        response = middleware(req)

        assert response.status_code == 200
        assert response["X-2FA-Required"] == "grace-period"
        assert response["X-2FA-Grace-Ends"]

    def test_system_org_api_key_is_exempt_from_human_2fa_requirement(self):
        org, _ws, _enrolled, unenrolled = _make_2fa_org_and_members(grace_expired=True)
        system_key = SimpleNamespace(type="system")
        personal_key = SimpleNamespace(type="personal")

        assert evaluate_org_2fa_policy(
            unenrolled, org, path="/model-hub/datasets/", api_key=system_key
        ) == ("allow", None)
        assert evaluate_org_2fa_policy(
            unenrolled, org, path="/model-hub/datasets/", api_key=personal_key
        ) == ("deny", None)


class TestOrg2FAMcpAndFalconExecutorEnforcement:
    def test_mcp_executor_denies_unenrolled_member_before_view_dispatch(self):
        org, ws, _enrolled, unenrolled = _make_2fa_org_and_members(grace_expired=True)
        executor = DjangoAPIExecutor()
        tool = GeneratedTool(
            name="list_datasets",
            group="datasets",
            description="List datasets",
            input_schema={"type": "object", "properties": {}},
            annotations={"readOnlyHint": True},
            request={
                "method": "GET",
                "path": "/model-hub/develops/get-datasets-names/",
                "parameters": {},
            },
            response={},
            source={},
        )
        ctx = MCPRequestContext(
            user=unenrolled,
            organization=org,
            workspace=ws,
            api_key=SimpleNamespace(type="personal"),
        )
        mock_view = MagicMock()
        mock_match = SimpleNamespace(func=mock_view, args=(), kwargs={})

        with (
            patch.object(executor, "_require_tenant_access", return_value=None),
            patch.object(executor, "_require_authenticated_tenant", return_value=None),
            patch("mcp_server.api_executor.resolve", return_value=mock_match),
            patch.object(
                APIKeyAuthentication,
                "_set_workspace_context",
                side_effect=lambda req, _u: (
                    setattr(req, "organization", org),
                    setattr(req, "workspace", ws),
                ),
            ),
            pytest.raises(APIExecutionError) as exc_info,
        ):
            executor.execute_sync(tool, {}, ctx)

        assert exc_info.value.status_code == 403
        assert exc_info.value.data["code"] == "2fa_required"
        mock_view.assert_not_called()

    def test_enforce_org_2fa_helper_allows_enrolled_member_after_grace(self):
        org, _ws, enrolled, _unenrolled = _make_2fa_org_and_members(grace_expired=True)
        enforce_org_2fa_for_request(
            enrolled,
            org,
            path="/model-hub/develops/get-datasets-names/",
            api_key=SimpleNamespace(type="personal"),
        )
