"""API views for workspace settings as code (plan, apply, promote, rollback, state)."""

from __future__ import annotations

import json
from typing import Any

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from tfc.permissions.rbac import IsNotViewer, IsOrganizationMember
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode, build_error_envelope
from workspace_config.permissions import CanApplyWorkspaceSettings, HasWorkspaceContext
from workspace_config.selectors import (
    get_plan,
    get_state,
    list_plans,
    resolve_plan_ref,
    serialize_plan_payload,
)
from workspace_config.serializers import (
    WORKSPACE_CONFIG_ERROR_RESPONSES,
    ApplyPlanRequestSerializer,
    ConfigPlanListResponseSerializer,
    ConfigPlanResponseSerializer,
    CreatePlanRequestSerializer,
    PlanListQuerySerializer,
    RollbackPlanRequestSerializer,
    WorkspaceConfigStateResponseSerializer,
)
from workspace_config.services import (
    apply_plan,
    create_plan,
    create_promote_plan,
    create_rollback_plan,
    recover_stale_applying_plans,
)
from workspace_config.types import (
    MAX_DOCUMENT_BYTES,
    PlanOrigin,
    WorkspaceConfigError,
)


def _error_response(exc: WorkspaceConfigError) -> Response:
    body = build_error_envelope(
        exc.message,
        status_code=exc.status_code,
        code=exc.code.value,
        extra=exc.extra or None,
    )
    return Response(body, status=exc.status_code)


class WorkspaceConfigStateView(APIView):
    """Return managed settings, drift state, and pullable document for the active workspace."""

    permission_classes = [IsAuthenticated, IsOrganizationMember, HasWorkspaceContext]

    @validated_request(
        responses={
            200: WorkspaceConfigStateResponseSerializer,
            **WORKSPACE_CONFIG_ERROR_RESPONSES,
        }
    )
    def get(self, request: Request) -> Response:
        try:
            payload = get_state(request.workspace)
        except WorkspaceConfigError as exc:
            return _error_response(exc)
        serializer = WorkspaceConfigStateResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_200_OK)


def _exceeds_max_document_bytes(request: Request, document: Any) -> bool:
    raw_len = request.META.get("CONTENT_LENGTH")
    if raw_len:
        try:
            if int(raw_len) > MAX_DOCUMENT_BYTES:
                return True
        except (TypeError, ValueError):
            pass
    if document is not None:
        encoded = json.dumps(document, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
        if len(encoded) > MAX_DOCUMENT_BYTES:
            return True
    return False


class ConfigPlanListCreateView(APIView):
    """List plans for the active workspace or create a file/promote plan."""

    viewer_denied_action = "create workspace settings plans"

    def get_permissions(self):
        if self.request.method == "POST":
            return [
                IsAuthenticated(),
                RefusesSupportSession(),
                IsOrganizationMember(),
                HasWorkspaceContext(),
                IsNotViewer(),
            ]
        return [IsAuthenticated(), IsOrganizationMember(), HasWorkspaceContext()]

    @validated_request(
        query_serializer=PlanListQuerySerializer,
        reject_unknown_fields=True,
        responses={
            200: ConfigPlanListResponseSerializer,
            **WORKSPACE_CONFIG_ERROR_RESPONSES,
        },
    )
    def get(self, request: Request) -> Response:
        query = request.validated_query_data
        try:
            payload = list_plans(
                request.workspace,
                applied_only=bool(query.get("applied", False)),
                status_filter=query.get("status"),
                limit=query.get("limit", 20),
                offset=query.get("offset", 0),
            )
        except WorkspaceConfigError as exc:
            return _error_response(exc)
        serializer = ConfigPlanListResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @validated_request(
        request_serializer=CreatePlanRequestSerializer,
        reject_unknown_fields=True,
        responses={
            201: ConfigPlanResponseSerializer,
            **WORKSPACE_CONFIG_ERROR_RESPONSES,
        },
    )
    def post(self, request: Request) -> Response:
        data = request.validated_data
        if _exceeds_max_document_bytes(request, data.get("document")):
            return _error_response(
                WorkspaceConfigError(
                    code=ApiErrorCode.INVALID_DOCUMENT,
                    message="Settings request exceeds the 1 MiB size limit.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    extra={
                        "errors": [
                            {
                                "path": "document",
                                "message": "Settings request exceeds the 1 MiB size limit.",
                            }
                        ]
                    },
                )
            )

        origin = data.get("origin", PlanOrigin.FILE)
        try:
            if origin == PlanOrigin.PROMOTE:
                plan = create_promote_plan(
                    target_ws=request.workspace,
                    source_workspace_id=data["source_workspace_id"],
                    user=request.user,
                    org_api_key=getattr(request, "org_api_key", None),
                )
            else:
                plan = create_plan(
                    workspace=request.workspace,
                    user=request.user,
                    document=data["document"],
                    origin=PlanOrigin.FILE,
                    source_label=data.get("source_label", ""),
                )
        except WorkspaceConfigError as exc:
            return _error_response(exc)

        payload = serialize_plan_payload(plan, include_staleness=False)
        serializer = ConfigPlanResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ConfigPlanDetailView(APIView):
    """Retrieve one plan by UUID or short ``plan-xxxxxxxx`` ref with live staleness."""

    permission_classes = [IsAuthenticated, IsOrganizationMember, HasWorkspaceContext]

    @validated_request(
        responses={
            200: ConfigPlanResponseSerializer,
            **WORKSPACE_CONFIG_ERROR_RESPONSES,
        }
    )
    def get(self, request: Request, ref: str) -> Response:
        try:
            payload = get_plan(request.workspace, ref)
        except WorkspaceConfigError as exc:
            return _error_response(exc)
        serializer = ConfigPlanResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ConfigPlanApplyView(APIView):
    """Apply a pending settings plan against the server-resolved workspace."""

    permission_classes = [
        IsAuthenticated,
        RefusesSupportSession,
        IsOrganizationMember,
        HasWorkspaceContext,
        CanApplyWorkspaceSettings,
    ]

    @validated_request(
        request_serializer=ApplyPlanRequestSerializer,
        reject_unknown_fields=True,
        responses={
            200: ConfigPlanResponseSerializer,
            **WORKSPACE_CONFIG_ERROR_RESPONSES,
        },
    )
    def post(self, request: Request, ref: str) -> Response:
        data = request.validated_data
        try:
            recover_stale_applying_plans(request.workspace)
            plan = resolve_plan_ref(
                request.workspace,
                ref,
                allow_org_mismatch_check=True,
                user=request.user,
            )
            self.check_object_permissions(request, plan)
            applied_plan = apply_plan(
                plan=plan,
                workspace=request.workspace,
                user=request.user,
                acknowledge_irreversible=bool(
                    data.get("acknowledge_irreversible", False)
                ),
            )
        except WorkspaceConfigError as exc:
            return _error_response(exc)

        payload = serialize_plan_payload(applied_plan, include_staleness=False)
        serializer = ConfigPlanResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ConfigPlanRollbackView(APIView):
    """Create a pending rollback plan that undoes an applied plan's reversible changes."""

    viewer_denied_action = "create workspace settings rollback plans"
    permission_classes = [
        IsAuthenticated,
        RefusesSupportSession,
        IsOrganizationMember,
        HasWorkspaceContext,
        IsNotViewer,
    ]

    @validated_request(
        request_serializer=RollbackPlanRequestSerializer,
        reject_unknown_fields=True,
        responses={
            201: ConfigPlanResponseSerializer,
            **WORKSPACE_CONFIG_ERROR_RESPONSES,
        },
    )
    def post(self, request: Request, ref: str) -> Response:
        try:
            plan = resolve_plan_ref(request.workspace, ref)
            rollback_plan = create_rollback_plan(plan=plan, user=request.user)
        except WorkspaceConfigError as exc:
            return _error_response(exc)

        payload = serialize_plan_payload(rollback_plan, include_staleness=False)
        serializer = ConfigPlanResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_201_CREATED)
