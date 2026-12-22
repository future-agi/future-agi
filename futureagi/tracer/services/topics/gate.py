"""Whether Topics is on for an organization, decided on the server so its APIs
agree with the frontend flag.

- Self-hosted: on only when the ``TOPICS_LIVE`` setting is on.
- Future AGI Cloud (the deployment location the capability service resolved
  at startup): on only when the ``topicsLive`` PostHog flag is on for the
  organization's group.

Anything that cannot be decided reads as off: no organization, PostHog not
configured, or a flag call that fails.
"""

from functools import wraps

import structlog
from django.conf import settings

from tfc.utils.general_methods import GeneralMethods
from tracer.utils.workspace_scope import get_request_organization

FLAG = "topicsLive"
ORGANIZATION_GROUP = "organization"

logger = structlog.get_logger(__name__)


def hosted() -> bool:
    """Whether this is Future AGI Cloud, as the entitlement checks see it."""
    from tfc.capabilities import service as capability_service
    from tfc.licensing.types import DeploymentLocation

    return capability_service.get_deployment_location() == DeploymentLocation.CLOUD


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    if not hosted():
        return bool(getattr(settings, "TOPICS_TAB", False))
    try:
        from analytics.posthog_util import posthog_tracker

        distinct_id = getattr(user, "pk", None) or organization.pk
        return bool(
            posthog_tracker.is_feature_enabled(
                FLAG,
                distinct_id,
                groups={ORGANIZATION_GROUP: str(organization.pk)},
            )
        )
    except Exception:
        # A call into PostHog: log it and fail closed.
        logger.exception(
            "topics_flag_unavailable", organization_id=str(organization.pk)
        )
        return False


def topics_enabled(request) -> bool:
    """The switch for the organization an authenticated request acts in."""
    return enabled_for(
        get_request_organization(request), getattr(request, "user", None)
    )


def topics_gated(handler):
    """Answers 404 while Topics is off for the caller's organization.

    For a view method: wrap ``validated_request`` from outside, so it runs
    after authentication and the licence check and before the request is
    validated or a project is looked up. Every Topics view is gated, so the
    request also reads under ``pg_memory.parallel_fallback``: a query the
    database has no shared memory for is read again with parallel workers
    off rather than failing the request.
    """

    @wraps(handler)
    def gated(self, request, *args, **kwargs):
        if not topics_enabled(request):
            return GeneralMethods(request).not_found("Not found")
        from tracer.services.topics import pg_memory

        with pg_memory.parallel_fallback():
            return handler(self, request, *args, **kwargs)

    return gated
