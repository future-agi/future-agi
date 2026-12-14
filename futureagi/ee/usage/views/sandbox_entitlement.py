"""GET /usage/v2/sandbox-entitlement/ endpoint for hosted sandbox admission.

Authenticated by ``LedgerServiceCredential`` (``Bearer fa_ledger_...``) with
strict ``credential.bindings`` org authorization (fail-closed when unbound).
Returns the exact contract expected by ``omega-ee``'s ``fa-sandbox-billing-port``.
"""

from __future__ import annotations

from typing import Any

import structlog
from django.db import DatabaseError
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.organization import Organization
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    OrganizationBillingContract,
)
from ee.usage.models.usage import OrganizationSubscription, PlanChoices
from ee.usage.services import managed_credits, usage_ingest
from ee.usage.services.ledger_reads import error_body
from ee.usage.services.money_freeze import freeze_reason_of

logger = structlog.get_logger(__name__)

_PAID_PLANS = frozenset(
    {
        PlanChoices.PAYG,
        PlanChoices.STARTUP,
        PlanChoices.BOOST,
        PlanChoices.SCALE,
        PlanChoices.ENTERPRISE,
        PlanChoices.CUSTOM,
    }
)

_DEFAULT_CONCURRENCY_BY_PLAN: dict[str, int] = {
    PlanChoices.FREE: 1,
    PlanChoices.PAYG: 5,
    PlanChoices.STARTUP: 10,
    PlanChoices.BOOST: 10,
    PlanChoices.SCALE: 25,
    PlanChoices.ENTERPRISE: 50,
    PlanChoices.CUSTOM: 50,
}


def _err(code: str, message: str, status_code: int) -> Response:
    return Response(error_body(code, message), status=status_code)


def _credential_authorized_for_org(credential: Any, org_id: str) -> bool:
    """Fail-closed org authorization via LedgerCredentialBinding."""
    bindings_mgr = getattr(credential, "bindings", None)
    if bindings_mgr is None or not hasattr(bindings_mgr, "filter"):
        return False
    return bool(bindings_mgr.filter(organization_id=org_id).exists())


def resolve_sandbox_entitlement_payload(org: Organization) -> dict[str, Any]:
    """Compute hosted sandbox entitlement payload for ``org``."""
    org_id = str(org.pk)
    sub = (
        OrganizationSubscription.objects.filter(organization=org, deleted=False)
        .order_by("-created_at")
        .first()
    )
    plan_id = str(getattr(sub, "plan", "") or PlanChoices.FREE).lower()
    plan_name = plan_id.capitalize()
    has_paid_plan = plan_id in _PAID_PLANS
    concurrency_limit = _DEFAULT_CONCURRENCY_BY_PLAN.get(plan_id, 1)

    active_contract = (
        OrganizationBillingContract.objects.filter(
            organization=org,
            deleted=False,
            status=ContractStatusChoices.ACTIVE,
        )
        .order_by("-created_at")
        .first()
    )
    if active_contract is not None:
        has_paid_plan = True
        plan_name = str(
            getattr(active_contract, "plan_display_name", "") or "Enterprise"
        )
        custom_limits = getattr(active_contract, "custom_limits", None) or {}
        if isinstance(custom_limits, dict) and custom_limits.get("sandbox_concurrency"):
            try:
                concurrency_limit = max(1, int(custom_limits["sandbox_concurrency"]))
            except (TypeError, ValueError):
                pass

    # Prefer Cloud V2 effective limits & state when ee.cloud overlay is installed.
    try:
        from ee.cloud.billing import entitlements_v2 as ev2

        eff = ev2.effective_limits_for_org(org)
        if isinstance(eff, dict):
            v2_plan = str(eff.get("plan") or "").lower()
            if v2_plan:
                plan_id = v2_plan
                plan_name = str(eff.get("plan_display_name") or v2_plan.capitalize())
                if v2_plan not in ("free", "developer"):
                    has_paid_plan = True
            limits = eff.get("limits") or {}
            if (
                isinstance(limits, dict)
                and limits.get("sandbox_concurrency") is not None
            ):
                concurrency_limit = max(0, int(limits["sandbox_concurrency"]))
    except ImportError:
        logger.debug("sandbox_entitlement_cloud_overlay_absent", org_id=org_id)
    except (DatabaseError, LookupError, TypeError, ValueError, RuntimeError) as exc:
        logger.warning(
            "sandbox_entitlement_cloud_limits_fallback",
            org_id=org_id,
            error=str(exc),
        )

    bal = managed_credits.balance(org)
    available_micros = int(
        bal.get("ledger_available_micros", bal.get("available_micros", 0)) or 0
    )
    balance_cents = available_micros // 10_000

    freeze_reason = freeze_reason_of(org_id)
    if freeze_reason:
        return {
            "status": "depleted",
            "allowed": False,
            "can_run_sandboxes": False,
            "has_paid_plan": has_paid_plan,
            "org_id": org_id,
            "plan_id": plan_id,
            "plan_name": plan_name,
            "balance_cents": balance_cents,
            "sandbox_concurrency_limit": concurrency_limit,
            "reason": freeze_reason,
        }

    allowed = bool(concurrency_limit > 0 and (has_paid_plan or balance_cents > 0))
    payload: dict[str, Any] = {
        "status": "allowed" if allowed else "depleted",
        "allowed": allowed,
        "can_run_sandboxes": allowed,
        "has_paid_plan": has_paid_plan,
        "org_id": org_id,
        "plan_id": plan_id,
        "plan_name": plan_name,
        "balance_cents": balance_cents,
        "sandbox_concurrency_limit": concurrency_limit,
    }
    if not allowed:
        payload["reason"] = (
            "sandbox_concurrency_zero"
            if concurrency_limit <= 0
            else "insufficient_credits"
        )
    return payload


class SandboxEntitlementView(APIView):
    """Service-credential endpoint for hosted sandbox billing admission."""

    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request):
        header = request.META.get("HTTP_AUTHORIZATION", "")
        scheme, _, token = header.partition(" ")
        if scheme != "Bearer" or not token.startswith(usage_ingest.TOKEN_PREFIX):
            return _err(
                "unauthenticated",
                "A ledger service credential is required.",
                401,
            )
        try:
            credential = usage_ingest.authenticate(token.strip())
        except DatabaseError:
            return _err("unavailable", "The billing ledger is unavailable.", 503)
        if credential is None:
            return _err("unauthenticated", "Unknown credential.", 401)
        if not getattr(credential, "enabled", True):
            return _err("forbidden", "This credential is disabled.", 403)

        org_id = str(
            request.query_params.get("org_id")
            or request.query_params.get("organization_id")
            or ""
        ).strip()
        if not org_id:
            return _err("invalid_request", "org_id query parameter is required.", 400)

        if not _credential_authorized_for_org(credential, org_id):
            return _err(
                "org_not_permitted",
                "This credential is not authorized for the requested organization.",
                403,
            )

        org = Organization.objects.filter(pk=org_id).first()
        if org is None:
            return _err("not_found", "Organization not found.", 404)

        payload = resolve_sandbox_entitlement_payload(org)
        return Response(payload, status=200)
