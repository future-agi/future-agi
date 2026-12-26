from __future__ import annotations

import structlog
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DatabaseError
from django.http import JsonResponse

logger = structlog.get_logger(__name__)

RATE_LIMIT_SKIP_PREFIXES = (
    "/health",
    "/ready",
    "/v1/health",
    "/admin/",
    "/api/health/",
    "/api/ready/",
    "/api/public/health",
    "/api/usage/webhooks/stripe/",
    "/swagger/",
    "/redoc/",
    "/static/",
)


def check_org_api_rate_limit(request, organization):
    """Enforce the per-organization API rate limit once per request.

    Returns the denied ``RateLimitResult`` when the caller is over limit, or
    ``None`` when allowed, exempt, or already checked earlier in the request.
    """
    if organization is None:
        return None
    if getattr(request, "method", None) == "OPTIONS":
        return None
    path = getattr(request, "path", "") or ""
    if any(path.startswith(p) for p in RATE_LIMIT_SKIP_PREFIXES):
        return None

    http_req = getattr(request, "_request", request)
    if getattr(http_req, "_org_api_rate_limit_checked", False):
        return None
    http_req._org_api_rate_limit_checked = True

    try:
        from ee.usage.services import rate_limiter as rate_limiter_mod

        rate_limiter_cls = getattr(rate_limiter_mod, "RateLimiter", None)
        if rate_limiter_cls is None:
            return None
        result = rate_limiter_cls.check(str(organization.id), "api")
        if not result.allowed:
            return result
    except ImportError:
        pass
    return None


def _resolve_user_membership_organization(user):
    """Resolve an active organization via membership when user.organization is None."""
    user_pk = getattr(user, "pk", None)
    if user_pk is None:
        return None
    try:
        from accounts.models.organization_membership import OrganizationMembership

        membership = (
            OrganizationMembership.no_workspace_objects.filter(
                user_id=user_pk, is_active=True
            )
            .select_related("organization")
            .order_by("created_at", "pk")
            .first()
        )
        return membership.organization if membership is not None else None
    except (
        DatabaseError,
        ObjectDoesNotExist,
        ValidationError,
        AttributeError,
        TypeError,
        ValueError,
    ):
        return None


class RateLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == "OPTIONS":
            return self.get_response(request)

        if any(request.path.startswith(p) for p in RATE_LIMIT_SKIP_PREFIXES):
            return self.get_response(request)

        if not getattr(request, "user", None) or not request.user.is_authenticated:
            return self.get_response(request)

        org = getattr(request, "organization", None)
        if not org:
            org = getattr(request.user, "organization", None)
        if not org:
            org = _resolve_user_membership_organization(request.user)
        if not org:
            return self.get_response(request)

        denied = check_org_api_rate_limit(request, org)
        if denied is not None:
            response = JsonResponse(
                {
                    "status": False,
                    "result": {
                        "code": "RATE_LIMITED",
                        "message": denied.reason,
                        "retry_after": denied.retry_after,
                    },
                },
                status=429,
            )
            response["Retry-After"] = str(denied.retry_after)
            return response

        return self.get_response(request)
