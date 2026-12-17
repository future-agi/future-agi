"""Console API routes for managed tool usage and settings."""

from __future__ import annotations

import uuid

from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from accounts.models.workspace import Workspace
from agentcc.permissions import IsOrganizationAdminOrAbove
from agentcc.services import managed_tool_usage as usage
from tfc.middleware.workspace_context import get_current_organization
from tfc.utils.api_contracts import validated_request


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


def _resolve_workspace(request: Request) -> tuple[Workspace | None, Response | None]:
    org = _resolve_organization(request)
    if org is None:
        return None, Response(
            {
                "error": "organization_required",
                "detail": "Organization context is required.",
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    raw_ws = request.query_params.get("workspace")
    if not raw_ws:
        workspace = getattr(request, "workspace", None)
        if workspace is not None and workspace.organization_id == org.pk:
            return workspace, None
        return None, Response(
            {
                "error": "invalid",
                "attr": "workspace",
                "detail": "workspace is required.",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        ws_uuid = uuid.UUID(str(raw_ws))
    except ValueError:
        return None, Response(
            {
                "error": "invalid",
                "attr": "workspace",
                "detail": "workspace must be a valid UUID.",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    workspace = Workspace.objects.filter(
        pk=ws_uuid, organization=org, deleted=False
    ).first()
    if workspace is None:
        return None, Response(
            {"error": "not_found", "detail": "Workspace not found."},
            status=status.HTTP_404_NOT_FOUND,
        )
    return workspace, None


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
        workspace, err = _resolve_workspace(request)
        if err is not None:
            return err
        params = request.query_params
        try:
            limit = usage.parse_limit(params.get("limit"))
            start = usage.parse_time("from", params.get("from"))
            end = usage.parse_time("to", params.get("to"))
            page = usage.usage_page(
                _resolve_organization(request),
                workspace,
                start=start,
                end=end,
                cursor=params.get("cursor"),
                limit=limit,
            )
        except usage.UsageQueryError as exc:
            return Response(
                {"error": "invalid", "attr": exc.attr, "detail": exc.message},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {"results": page.rows, "next_cursor": page.next_cursor},
            status=status.HTTP_200_OK,
        )


class ManagedToolSettingsView(APIView):
    """GET and PUT /agentcc/managed-tools/settings/?workspace=."""

    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "put", "head", "options"]

    def get_permissions(self):
        if self.request.method == "PUT":
            return [IsAuthenticated(), IsOrganizationAdminOrAbove()]
        return [IsAuthenticated()]

    @validated_request(
        query_serializer=ManagedToolSettingsQuerySerializer,
        responses={200: ManagedToolSettingsResponseSerializer},
        operation_id="agentcc_managed_tools_settings_read",
    )
    def get(self, request: Request) -> Response:
        workspace, err = _resolve_workspace(request)
        if err is not None:
            return err
        return Response(
            usage.settings_for(_resolve_organization(request), workspace),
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
        workspace, err = _resolve_workspace(request)
        if err is not None:
            return err
        body = request.data if isinstance(request.data, dict) else {}
        try:
            change = usage.parse_settings_change(body)
        except usage.UsageQueryError as exc:
            return Response(
                {"error": "invalid", "attr": exc.attr, "detail": exc.message},
                status=status.HTTP_400_BAD_REQUEST,
            )
        actor = (
            request.user if getattr(request.user, "is_authenticated", False) else None
        )
        usage.apply_settings_change(
            _resolve_organization(request),
            workspace,
            change,
            actor,  # type: ignore[arg-type]
        )
        return Response(
            usage.settings_for(_resolve_organization(request), workspace),
            status=status.HTTP_200_OK,
        )
