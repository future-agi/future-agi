"""Customer-facing API view for custom billing contracts & category-scoped credits.

Endpoint: ``GET /ee/usage/custom-billing/`` (mounted under ``usage/`` -> ``custom-billing/``).
- Requires ``IsAuthenticated``.
- Always resolves the caller's organization from membership (never from request params).
- Strictly returns customer-safe summary via ``get_org_custom_billing_summary``
  (never exposes ``internal_notes``).
"""

from __future__ import annotations

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ee.usage.services.scoped_credits import get_org_custom_billing_summary


def _resolve_caller_org(request):
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return None
    try:
        from tfc.permissions.utils import get_org_membership

        membership = get_org_membership(user)
        if membership is not None and getattr(membership, "organization", None) is not None:
            return membership.organization
    except Exception:
        pass
    return getattr(user, "organization", None)


class CustomBillingSummaryView(APIView):
    """GET custom billing contract & category-scoped monthly credits for caller's org."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        org = _resolve_caller_org(request)
        if org is None:
            return Response(
                {"detail": "You are not a member of an organization."},
                status=403,
            )
        summary = get_org_custom_billing_summary(org)
        return Response(summary, status=200)
