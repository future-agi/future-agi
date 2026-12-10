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

from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from tfc.constants.levels import Level
from tfc.permissions.utils import get_org_membership

from ee.usage.services.retention_policy import (
    RetentionPolicyError,
    apply_retention_change,
    get_org_retention_summary,
    preview_retention_change,
)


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
    return membership.level_or_legacy >= Level.ADMIN


class IsOrgBillingAdmin(BasePermission):
    """Requires caller to be an Organization Admin or Owner (billing admin RBAC)."""

    message = "Organization billing admin (Admin or Owner) access required."

    def has_permission(self, request, view):
        membership, _org = _resolve_caller_membership_and_org(request)
        return _is_org_billing_admin(membership)


class RetentionPolicyView(APIView):
    """GET / PATCH organization data retention policy & gateway log storage mode.

    Mounted at both ``usage/retention-policy/`` and ``usage/v2/retention/``.
    """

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
        )
        return Response({"status": True, "result": summary}, status=200)

    def patch(self, request):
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
            )
        except RetentionPolicyError as exc:
            return Response(
                {"status": False, "code": exc.code, "result": exc.message},
                status=exc.status_code,
            )
        return Response({"status": True, "result": updated}, status=200)
