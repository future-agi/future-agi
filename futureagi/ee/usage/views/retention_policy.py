"""Customer-facing DRF API views for Variable Data Retention Policy & Gateway Log Storage.

Endpoints (mounted under ``usage/``):
- ``GET  /usage/retention-policy/``       — Org retention policy & pricing summary (org members; read_only for non-admins)
- ``PATCH /usage/retention-policy/``      — Update retention windows / gateway log mode (Org Billing Admin / Owner only)
- ``GET  /usage/v2/retention/``           — Canonical BillingV2 DataRetentionSection endpoint
- ``POST /usage/v2/retention/preview/``   — Live monthly cost & shortening grace-period preview (Org Billing Admin / Owner)
- ``POST /usage/v2/retention/update/``    — Persist retention window / gateway log mode update (Org Billing Admin / Owner)

Security invariants:
- Caller organization is ALWAYS resolved from authenticated ``OrganizationMembership``
  (NEVER from request body, query params, or headers -> zero cross-tenant IDOR).
- Mutations strictly require ``IsOrgBillingAdmin`` (org level >= ADMIN / Owner).
"""

from __future__ import annotations

from django.apps import apps
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ee.usage.services.retention_policy import (
    RetentionPolicyError,
    apply_retention_change,
    get_org_retention_summary,
    preview_retention_change,
)
from tfc.constants.levels import Level
from tfc.permissions.utils import get_org_membership


def _cloud_retention_active() -> bool:
    """True when Cloud billing (ee.cloud.control_plane) owns billed retention."""
    return apps.is_installed("ee.cloud.control_plane")


def _dispatch_to_cloud_view(view_attr: str, request, *args, **kwargs):
    """Delegate retention requests to the billed ee.cloud view; fail closed if unavailable."""
    try:
        from ee.cloud.billing import billing_v2_views

        cloud_view_cls = getattr(billing_v2_views, view_attr)
    except Exception:  # noqa: BLE001 - optional ee.cloud view delegation boundary
        return Response(
            {
                "status": False,
                "code": "cloud_retention_unavailable",
                "result": "Cloud retention billing service is unavailable.",
            },
            status=503,
        )
    return cloud_view_cls.as_view()(request, *args, **kwargs)


def _resolve_caller_membership_and_org(request):
    """Resolve authenticated caller's membership and organization. Never trusts client org IDs."""
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return None, None
    membership = get_org_membership(user)
    if membership is None or getattr(membership, "organization", None) is None:
        return None, None
    return membership, membership.organization


def _is_org_billing_admin(membership) -> bool:
    if membership is None:
        return False
    return bool(membership.level_or_legacy >= Level.ADMIN)


class RetentionPolicyUpdateRequestSerializer(serializers.Serializer):
    """Request payload for previewing or updating org retention & gateway log storage."""

    data_type = serializers.CharField(required=False)
    stream = serializers.CharField(required=False)
    category = serializers.CharField(required=False)
    days = serializers.IntegerField(required=False, min_value=1)
    retention_days = serializers.JSONField(required=False)
    traces = serializers.IntegerField(required=False, min_value=1)
    gateway_logs = serializers.IntegerField(required=False, min_value=1)
    eval_results = serializers.IntegerField(required=False, min_value=1)
    simulation_recordings = serializers.IntegerField(required=False, min_value=1)
    sim_recordings = serializers.IntegerField(required=False, min_value=1)
    gateway_log_storage_mode = serializers.CharField(required=False)
    log_storage_mode = serializers.CharField(required=False)
    confirm_shortening = serializers.BooleanField(required=False)


class IsOrgBillingAdmin(BasePermission):
    """Requires caller to be an Organization Admin or Owner (billing admin RBAC)."""

    message = "Organization billing admin (Admin or Owner) access required."

    def has_permission(self, request, view):
        membership, _org = _resolve_caller_membership_and_org(request)
        return _is_org_billing_admin(membership)


class RetentionPolicyView(APIView):
    """GET / PATCH organization data retention policy & gateway log storage mode.

    Mounted at ``usage/retention-policy/`` (and self-hosted ``usage/v2/retention/``).
    On Cloud deployments, ``GET`` delegates to the billed ``ee.cloud``
    ``RetentionV2View`` and unbilled ``PATCH`` mutations are refused so every
    retention write goes through the billed ``/usage/v2/retention/update/`` path.
    """

    def dispatch(self, request, *args, **kwargs):
        if _cloud_retention_active():
            if request.method == "GET":
                return _dispatch_to_cloud_view(
                    "RetentionV2View", request, *args, **kwargs
                )
            if request.method in ("PATCH", "PUT", "POST"):
                # Run DRF request/response rendering cleanly via normal dispatch
                # so the view's own permission_classes + 403 refusal apply.
                return super().dispatch(request, *args, **kwargs)
        return super().dispatch(request, *args, **kwargs)

    def get_permissions(self):
        if self.request.method in ("PATCH", "PUT", "POST"):
            return [IsAuthenticated(), IsOrgBillingAdmin()]
        return [IsAuthenticated()]

    def get(self, request):
        membership, org = _resolve_caller_membership_and_org(request)
        if org is None:
            return Response(
                {"status": False, "result": "You are not a member of an organization."},
                status=403,
            )
        summary = get_org_retention_summary(
            org,
            is_admin=_is_org_billing_admin(membership),
            self_hosted=not _cloud_retention_active(),
        )
        return Response({"status": True, "result": summary}, status=200)

    @swagger_auto_schema(request_body=RetentionPolicyUpdateRequestSerializer)
    def patch(self, request):
        if _cloud_retention_active():
            return Response(
                {
                    "status": False,
                    "code": "cloud_billed_retention_required",
                    "result": (
                        "Cloud data retention changes must use the billed "
                        "/usage/v2/retention/update/ endpoint."
                    ),
                },
                status=403,
            )
        _membership, org = _resolve_caller_membership_and_org(request)
        if org is None:
            return Response(
                {"status": False, "result": "You are not a member of an organization."},
                status=403,
            )
        try:
            updated = apply_retention_change(
                org,
                request.data if isinstance(request.data, dict) else {},
                actor=request.user,
                self_hosted=True,
            )
        except RetentionPolicyError as exc:
            return Response(
                {"status": False, "code": exc.code, "result": exc.message},
                status=exc.status_code,
            )
        return Response({"status": True, "result": updated}, status=200)


class RetentionPolicyPreviewView(APIView):
    """POST ``/usage/v2/retention/preview/`` — live incremental cost & shortening preview."""

    permission_classes = [IsAuthenticated, IsOrgBillingAdmin]

    def dispatch(self, request, *args, **kwargs):
        if _cloud_retention_active():
            return _dispatch_to_cloud_view(
                "RetentionPreviewV2View", request, *args, **kwargs
            )
        return super().dispatch(request, *args, **kwargs)

    @swagger_auto_schema(request_body=RetentionPolicyUpdateRequestSerializer)
    def post(self, request):
        _membership, org = _resolve_caller_membership_and_org(request)
        if org is None:
            return Response(
                {"status": False, "result": "You are not a member of an organization."},
                status=403,
            )
        try:
            preview = preview_retention_change(
                org,
                request.data if isinstance(request.data, dict) else {},
                self_hosted=not _cloud_retention_active(),
            )
        except RetentionPolicyError as exc:
            return Response(
                {"status": False, "code": exc.code, "result": exc.message},
                status=exc.status_code,
            )
        return Response({"status": True, "result": preview}, status=200)


class RetentionPolicyUpdateView(APIView):
    """POST ``/usage/v2/retention/update/`` — persist variable retention & log storage update."""

    permission_classes = [IsAuthenticated, IsOrgBillingAdmin]

    def dispatch(self, request, *args, **kwargs):
        if _cloud_retention_active():
            return _dispatch_to_cloud_view(
                "RetentionUpdateV2View", request, *args, **kwargs
            )
        return super().dispatch(request, *args, **kwargs)

    @swagger_auto_schema(request_body=RetentionPolicyUpdateRequestSerializer)
    def post(self, request):
        _membership, org = _resolve_caller_membership_and_org(request)
        if org is None:
            return Response(
                {"status": False, "result": "You are not a member of an organization."},
                status=403,
            )
        try:
            updated = apply_retention_change(
                org,
                request.data if isinstance(request.data, dict) else {},
                actor=request.user,
                self_hosted=not _cloud_retention_active(),
            )
        except RetentionPolicyError as exc:
            return Response(
                {"status": False, "code": exc.code, "result": exc.message},
                status=exc.status_code,
            )
        return Response({"status": True, "result": updated}, status=200)
