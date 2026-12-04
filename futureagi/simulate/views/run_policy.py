"""Workspace per-run simulation credit policy API (`GET/PUT /simulate/api/run-policy/`)."""

from __future__ import annotations

from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.workspace import Workspace
from simulate.models import SimulationRunPolicy
from simulate.serializers.harness_job import RunLimitRefusalSerializer
from simulate.services.harness_usage import is_cloud_billing_active
from tfc.permissions.rbac import IsOrganizationAdminOrWorkspaceAdmin
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    StrictInputSerializer,
)


class SimulationRunPolicySerializer(serializers.Serializer):
    """Per-workspace simulation run credit policy."""

    max_run_credits = serializers.IntegerField(
        allow_null=True,
        min_value=1,
        help_text="Workspace maximum credits per simulation run at list rates; null means no ceiling.",
    )
    updated_at = serializers.DateTimeField(allow_null=True)
    can_edit = serializers.BooleanField(
        help_text="Whether the current user can change the workspace run credit limit."
    )
    billing_active = serializers.BooleanField(
        help_text="Whether cloud billing is active in this deployment."
    )


class SimulationRunPolicyWriteSerializer(StrictInputSerializer):
    """Request body for updating the workspace simulation run credit limit."""

    max_run_credits = serializers.IntegerField(
        min_value=1,
        allow_null=True,
        help_text="Maximum credits per run at list rates; null removes the ceiling.",
    )


def _resolve_org_and_workspace(request):
    organization = getattr(request, "organization", None) or getattr(
        request.user, "organization", None
    )
    workspace = getattr(request, "workspace", None)
    if workspace is None and organization is not None:
        workspace = Workspace.objects.filter(
            organization=organization, is_default=True, is_active=True
        ).first()
    return organization, workspace


class SimulationRunPolicyView(APIView):
    """Read or update the workspace's per-run simulation credit ceiling.

    Any authenticated workspace member may read; only organization or workspace
    admins may update.
    """

    def get_permissions(self):
        if self.request.method == "PUT":
            return [IsAuthenticated(), IsOrganizationAdminOrWorkspaceAdmin()]
        return [IsAuthenticated()]

    @validated_request(
        responses={
            200: SimulationRunPolicySerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request):
        """Return the current workspace's per-run simulation credit ceiling."""
        organization, workspace = _resolve_org_and_workspace(request)
        if organization is None or workspace is None:
            return Response(
                {"error": "workspace_not_found", "message": "Workspace not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        can_edit = IsOrganizationAdminOrWorkspaceAdmin().has_permission(request, self)
        billing_active = is_cloud_billing_active()
        if not billing_active:
            return Response(
                {
                    "max_run_credits": None,
                    "updated_at": None,
                    "can_edit": can_edit,
                    "billing_active": False,
                },
                status=status.HTTP_200_OK,
            )
        policy = SimulationRunPolicy.no_workspace_objects.filter(
            workspace=workspace
        ).first()
        return Response(
            {
                "max_run_credits": policy.max_run_credits if policy else None,
                "updated_at": policy.updated_at if policy else None,
                "can_edit": can_edit,
                "billing_active": True,
            },
            status=status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=SimulationRunPolicyWriteSerializer,
        responses={
            200: SimulationRunPolicySerializer,
            403: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            422: RunLimitRefusalSerializer,
        },
        reject_unknown_fields=True,
    )
    def put(self, request):
        """Set or clear the current workspace's per-run simulation credit ceiling."""
        organization, workspace = _resolve_org_and_workspace(request)
        if organization is None or workspace is None:
            return Response(
                {"error": "workspace_not_found", "message": "Workspace not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not is_cloud_billing_active():
            return Response(
                {
                    "error": "run_limit_unavailable",
                    "message": "Run credit limits are only available with cloud billing.",
                    "retryable": False,
                },
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        max_run_credits = request.validated_data["max_run_credits"]
        policy, _ = SimulationRunPolicy.no_workspace_objects.update_or_create(
            workspace=workspace,
            defaults={
                "organization": organization,
                "max_run_credits": max_run_credits,
                "updated_by": request.user,
            },
        )
        return Response(
            {
                "max_run_credits": policy.max_run_credits,
                "updated_at": policy.updated_at,
                "can_edit": True,
                "billing_active": True,
            },
            status=status.HTTP_200_OK,
        )
