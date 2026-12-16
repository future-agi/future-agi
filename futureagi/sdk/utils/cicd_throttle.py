"""Rate limit for reading CI/CD evaluation runs.

CI jobs poll GET /sdk/api/v1/evaluate-pipeline/ until their evaluations
finish, and every poll aggregates the runs' results. No default DRF throttle
rates are configured, so this one carries its own rate, read from the
SDK_CICD_EVALUATIONS_READ_THROTTLE_RATE setting, and is keyed by organization
and API key, so one busy key cannot use up another key's allowance.
"""

from django.conf import settings
from rest_framework.throttling import SimpleRateThrottle

DEFAULT_CICD_EVALUATIONS_READ_RATE = "120/min"


class CICDEvaluationsReadThrottle(SimpleRateThrottle):
    """Throttle GET and HEAD requests per organization and API key (or user for JWT)."""

    scope = "sdk_cicd_evaluations_read"

    def get_rate(self):
        return getattr(
            settings,
            "SDK_CICD_EVALUATIONS_READ_THROTTLE_RATE",
            DEFAULT_CICD_EVALUATIONS_READ_RATE,
        )

    def get_cache_key(self, request, view):
        # Submitting a run is not polled, so only reads are limited.
        if request.method not in ("GET", "HEAD"):
            return None
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return None

        organization = getattr(request, "organization", None)
        organization_id = getattr(organization, "pk", None) or getattr(
            user, "organization_id", None
        )
        org_api_key = getattr(request, "org_api_key", None)
        if org_api_key is not None:
            # The key's primary key, never the key string, goes into the cache key.
            caller = f"key:{org_api_key.pk}"
        else:
            caller = f"user:{user.pk}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": f"org:{organization_id}:{caller}",
        }
