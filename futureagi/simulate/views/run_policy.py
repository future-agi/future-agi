"""Workspace per-run simulation credit policy API (`GET/PUT /simulate/api/run-policy/`)."""

from __future__ import annotations

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.workspace import Workspace
from simulate.models import SimulationRunPolicy
from simulate.selectors.build_cost import build_estimate_unavailable, estimate_build
from simulate.serializers.harness_job import RunLimitRefusalSerializer
from simulate.serializers.run_policy import (
    SimulationRunPolicySerializer,
    SimulationRunPolicyWriteSerializer,
)
from simulate.services.credit_cap_migration import effective_dollar_cap
from simulate.services.harness_usage import is_cloud_billing_active
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_limit_unit import (
    CallersCreditUnitMixin,
    credit_unit_context,
)
from tfc.permissions.rbac import IsOrganizationAdminOrWorkspaceAdmin
from tfc.settings import settings as app_settings
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tfc.utils.base_viewset import withholds_workspace_rows
from tfc.utils.general_methods import GeneralMethods


def _resolve_org_and_workspace(request):
    organization = getattr(request, "organization", None) or getattr(
        request.user, "organization", None
    )
    workspace = getattr(request, "workspace", None)
    # A caller with no workspace access does not fall back to the default workspace.
    if workspace is None and withholds_workspace_rows(request):
        return organization, None
    if workspace is None and organization is not None:
        workspace = Workspace.objects.filter(
            organization=organization, is_default=True, is_active=True
        ).first()
    return organization, workspace


def _limited_runs() -> list[str]:
    """The kinds of runs that the ceiling holds for, as ``RunTestExecutionView`` starts them.

    A text simulation never takes it. A voice simulation takes it unless the hosted
    runner makes its calls.
    """
    hosted_voice = getattr(app_settings, "HOSTED_RUNNER_ENABLED", False) and getattr(
        app_settings, "HOSTED_RUNNER_VOICE_ENABLED", False
    )
    return ["environment"] if hosted_voice else ["environment", "voice"]


class SimulationRunPolicyView(CallersCreditUnitMixin, APIView):
    """Read or update the workspace's per-run simulation credit ceiling.

    Any authenticated workspace member may read; only organization or workspace
    admins may update.
    """

    def get_permissions(self):
        if self.request.method == "PUT":
            return [IsAuthenticated(), IsOrganizationAdminOrWorkspaceAdmin()]
        return [IsAuthenticated()]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                exc.as_dict(), status=exc.status_code, headers=exc.headers()
            )
        return super().handle_exception(exc)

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
            return GeneralMethods(request=request).not_found("Workspace not found.")
        can_edit = IsOrganizationAdminOrWorkspaceAdmin().has_permission(request, self)
        billing_active = is_cloud_billing_active()
        if not billing_active:
            return Response(
                {
                    "max_run_credits": None,
                    "updated_at": None,
                    "can_edit": can_edit,
                    "billing_active": False,
                    "limited_runs": [],
                    "build_estimate": build_estimate_unavailable("billing_off"),
                },
                status=status.HTTP_200_OK,
            )
        policy = SimulationRunPolicy.no_workspace_objects.filter(
            workspace=workspace
        ).first()
        # The ceiling runs are held to: a row still in $0.01 credits reads converted.
        max_run_credits = (
            effective_dollar_cap(
                policy.max_run_credits, migrated=policy.credit_unit_migrated
            )
            if policy
            else None
        )
        return Response(
            {
                "max_run_credits": max_run_credits,
                "updated_at": policy.updated_at if policy else None,
                "can_edit": can_edit,
                "billing_active": True,
                "limited_runs": _limited_runs(),
                "build_estimate": estimate_build(organization.id, workspace.id),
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
        serializer_context=credit_unit_context,
    )
    def put(self, request):
        """Set or clear the current workspace's per-run simulation credit ceiling."""
        organization, workspace = _resolve_org_and_workspace(request)
        if organization is None or workspace is None:
            return GeneralMethods(request=request).not_found("Workspace not found.")
        if not is_cloud_billing_active():
            raise HostedHarnessError(
                "run_limit_unavailable",
                "Run credit limits are only available with cloud billing.",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        max_run_credits = request.validated_data["max_run_credits"]
        policy, _ = SimulationRunPolicy.no_workspace_objects.update_or_create(
            workspace=workspace,
            defaults={
                "organization": organization,
                "max_run_credits": max_run_credits,
                # The serializer read the request in $1.00 credits, whatever unit the
                # caller sent it in and the row held before.
                "credit_unit_migrated": True,
                "updated_by": request.user,
            },
        )
        return Response(
            {
                "max_run_credits": policy.max_run_credits,
                "updated_at": policy.updated_at,
                "can_edit": True,
                "billing_active": True,
                "limited_runs": _limited_runs(),
                "build_estimate": estimate_build(organization.id, workspace.id),
            },
            status=status.HTTP_200_OK,
        )
