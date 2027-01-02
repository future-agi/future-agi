"""Console API routes for managed tool usage and settings."""

from __future__ import annotations

import uuid
from typing import cast

from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from accounts.models import User
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.permissions import CREDIT_ADMIN_PERMISSIONS, RefusesSupportWritesMixin
from agentcc.services import managed_tool_usage as usage
from agentcc.services.config_push import OrgConfigRejected
from tfc.middleware.workspace_context import get_current_organization
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    bound_key_names_other_workspace,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods


class ManagedToolUsageQuerySerializer(serializers.Serializer):
    workspace = serializers.UUIDField(required=False)
    from_time = serializers.CharField(source="from", required=False, allow_blank=True)
    to = serializers.CharField(required=False, allow_blank=True)
    cursor = serializers.CharField(required=False, allow_blank=True)
    limit = serializers.CharField(required=False, allow_blank=True)


class ManagedToolUsageRowSerializer(serializers.Serializer):
    occurred_at = serializers.CharField()
    idempotency_key = serializers.CharField()
    workspace_id = serializers.CharField()
    capability = serializers.CharField()
    vendor = serializers.CharField()
    sku = serializers.CharField(allow_null=True)
    units = serializers.CharField(allow_null=True)
    unit = serializers.CharField(allow_null=True)
    cost_usd = serializers.CharField()
    cost_source = serializers.CharField()
    charge_state = serializers.CharField()
    credential_type = serializers.CharField()
    status = serializers.CharField()
    agent_run_id = serializers.CharField(required=False)
    conversation_id = serializers.CharField(required=False)
    deployment_id = serializers.CharField(required=False)


class ManagedToolUsageResponseSerializer(serializers.Serializer):
    results = ManagedToolUsageRowSerializer(many=True)
    next_cursor = serializers.CharField(allow_null=True)


class ManagedToolSettingsQuerySerializer(serializers.Serializer):
    workspace = serializers.UUIDField(required=False)


class ManagedToolSettingsUpdateRequestSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(required=False)
    workspace_override = serializers.BooleanField(required=False, allow_null=True)


class ManagedToolSettingsResponseSerializer(serializers.Serializer):
    workspace_id = serializers.CharField()
    org_enabled = serializers.BooleanField()
    workspace_override = serializers.BooleanField(allow_null=True)
    enabled = serializers.BooleanField()


def _resolve_organization(request: Request):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    org = (
        getattr(request, "organization", None)
        or get_current_organization()
        or getattr(user, "organization", None)
    )
    if org is None:
        return None
    if user.get_membership_level(org) is None:
        return None
    return org


def _resolve_scope(request: Request) -> tuple[Organization, Workspace]:
    """Return the caller's organization and a workspace they may access.

    Raises ``PermissionDenied`` without an organization context, ``ValidationError``
    for a missing or malformed ``workspace``, and ``NotFound`` when the workspace
    is outside the organization or the caller has no access to it. A
    workspace-bound API key naming another workspace is a ``PermissionDenied``
    too, even when its user may access that workspace.
    """
    org = _resolve_organization(request)
    if org is None:
        raise PermissionDenied("Organization context is required.")
    raw_ws = request.query_params.get("workspace")
    if not raw_ws:
        workspace = getattr(request, "workspace", None)
        if workspace is None or workspace.organization_id != org.pk:
            raise ValidationError({"workspace": ["workspace is required."]})
    else:
        try:
            ws_uuid = uuid.UUID(str(raw_ws))
        except ValueError:
            raise ValidationError(
                {"workspace": ["workspace must be a valid UUID."]}
            ) from None
        workspace = Workspace.objects.filter(
            pk=ws_uuid, organization=org, deleted=False
        ).first()
    if (
        workspace is None
        or not isinstance(request.user, User)
        or not request.user.can_access_workspace(workspace)
    ):
        raise NotFound("Workspace not found.")
    # Authentication keeps a bound key in its own workspace, but these routes act on
    # the one their ``workspace`` parameter names.
    if bound_key_names_other_workspace(request, workspace.pk):
        raise PermissionDenied(BOUND_KEY_OTHER_WORKSPACE)
    return org, workspace


class ManagedToolUsageView(APIView):
    """GET /agentcc/managed-tools/usage/?workspace=&from=&to=&cursor=&limit=."""

    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "head", "options"]

    @validated_request(
        query_serializer=ManagedToolUsageQuerySerializer,
        responses={200: ManagedToolUsageResponseSerializer},
        operation_id="agentcc_managed_tools_usage_list",
    )
    def get(self, request: Request) -> Response:
        org, workspace = _resolve_scope(request)
        params = request.query_params
        validated = getattr(request, "validated_query_data", None) or {}
        raw_from = (
            validated.get("from") or params.get("from_time") or params.get("from")
        )
        raw_to = validated.get("to") or params.get("to")
        raw_cursor = validated.get("cursor") or params.get("cursor")
        raw_limit = validated.get("limit") or params.get("limit")
        try:
            limit = usage.parse_limit(raw_limit)
            start = usage.parse_time("from", raw_from)
            end = usage.parse_time("to", raw_to)
            page = usage.usage_page(
                org,
                workspace,
                start=start,
                end=end,
                cursor=raw_cursor,
                limit=limit,
            )
        except usage.UsageQueryError as exc:
            raise ValidationError({exc.attr: [exc.message]}) from exc
        return Response(
            {"results": page.rows, "next_cursor": page.next_cursor},
            status=status.HTTP_200_OK,
        )


class ManagedToolSettingsView(RefusesSupportWritesMixin, APIView):
    """GET and PUT /agentcc/managed-tools/settings/?workspace=."""

    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "put", "head", "options"]

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method == "PUT":
            # Keep authentication and the support-session refusal first.
            permissions.extend(
                permission()
                for permission in CREDIT_ADMIN_PERMISSIONS
                if permission is not IsAuthenticated
            )
        return permissions

    @validated_request(
        query_serializer=ManagedToolSettingsQuerySerializer,
        responses={200: ManagedToolSettingsResponseSerializer},
        operation_id="agentcc_managed_tools_settings_read",
    )
    def get(self, request: Request) -> Response:
        org, workspace = _resolve_scope(request)
        return Response(
            usage.settings_for(org, workspace),
            status=status.HTTP_200_OK,
        )

    @validated_request(
        ManagedToolSettingsUpdateRequestSerializer,
        query_serializer=ManagedToolSettingsQuerySerializer,
        responses={200: ManagedToolSettingsResponseSerializer},
        strict_request_validation=False,
        operation_id="agentcc_managed_tools_settings_update",
    )
    def put(self, request: Request) -> Response:
        org, workspace = _resolve_scope(request)
        body = request.data if isinstance(request.data, dict) else {}
        try:
            change = usage.parse_settings_change(body)
        except usage.UsageQueryError as exc:
            raise ValidationError({exc.attr: [exc.message]}) from exc
        actor = (
            request.user if getattr(request.user, "is_authenticated", False) else None
        )
        try:
            usage.apply_settings_change(
                org,
                workspace,
                change,
                actor,  # type: ignore[arg-type]
            )
        except OrgConfigRejected as exc:
            raise ValidationError({"config": [str(exc)]}) from exc
        except usage.GatewayPushError as exc:
            return cast(
                Response,
                GeneralMethods().custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    str(exc),
                    code="gateway_unavailable",
                ),
            )
        return Response(
            usage.settings_for(org, workspace),
            status=status.HTTP_200_OK,
        )
