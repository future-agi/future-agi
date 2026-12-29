"""Customer-facing API view for custom billing contracts & category-scoped credits.

Endpoint: ``GET /ee/usage/custom-billing/`` (mounted under ``usage/`` -> ``custom-billing/``).
- Requires ``IsAuthenticated``.
- Always resolves the caller's organization from membership (never from request params).
- Strictly returns customer-safe summary via ``get_org_custom_billing_summary``
  (never exposes ``internal_notes``).
"""

from __future__ import annotations

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ee.usage.services.scoped_credits import get_org_custom_billing_summary

logger = structlog.get_logger(__name__)


def _resolve_caller_org(request):
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return None
    try:
        from tfc.permissions.utils import get_org_membership

        membership = get_org_membership(user)
        if (
            membership is not None
            and getattr(membership, "organization", None) is not None
        ):
            return membership.organization
    except Exception:  # noqa: BLE001 - fallback to user.organization attribute
        logger.debug("custom_billing_org_membership_lookup_failed", exc_info=True)
    return getattr(user, "organization", None)


_FORBIDDEN_INTERNAL_KEYS = frozenset(
    {"internal_notes", "bank_account_note", "mercury_account_note"}
)


def _sanitize_custom_billing_summary(summary: dict) -> dict:
    """Defense-in-depth strip of internal-only fields before returning to customers."""
    cleaned = dict(summary or {})
    contract = cleaned.get("custom_contract")
    if isinstance(contract, dict):
        cleaned["custom_contract"] = {
            k: v for k, v in contract.items() if k not in _FORBIDDEN_INTERNAL_KEYS
        }
    return cleaned


def enrich_billing_summary_payload(
    organization, payload: dict | None = None, *, now=None
) -> dict:
    """Merge customer-safe ``custom_contract`` and ``scoped_credits`` into a billing/pricing payload.

    Always excludes ``internal_notes``, ``bank_account_note``, and ``mercury_account_note``.
    """
    result = dict(payload or {})
    if organization is None:
        result.setdefault("custom_contract", None)
        result.setdefault(
            "scoped_credits",
            {"total_remaining_usd": 0.0, "total_monthly_usd": 0.0, "grants": []},
        )
        return result
    summary = _sanitize_custom_billing_summary(
        get_org_custom_billing_summary(organization, now=now)
    )
    result["custom_contract"] = summary.get("custom_contract")
    result["scoped_credits"] = summary.get("scoped_credits")
    return result


class CustomBillingSummaryView(APIView):
    """GET custom billing contract & category-scoped monthly credits for caller's org."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        org = _resolve_caller_org(request)
        if org is None:
            return Response(
                {
                    "type": "permission_error",
                    "code": "permission_denied",
                    "detail": "You are not a member of an organization.",
                },
                status=403,
            )
        summary = _sanitize_custom_billing_summary(get_org_custom_billing_summary(org))
        return Response(summary, status=200)
