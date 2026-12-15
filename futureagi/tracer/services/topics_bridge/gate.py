"""Whether the Topics explore reads are on for an organization, decided on the
server so its APIs agree with the frontend flag.

- Self-hosted: on only when the ``TOPICS_EXPLORE`` setting is on.
- Hosted (``CLOUD_DEPLOYMENT`` names a region): on only when the
  ``topicsExplore`` PostHog flag is on for the organization's group.

Anything that cannot be decided reads as off: no organization, PostHog not
configured, a flag that is missing, or a flag call that fails.
"""

from functools import wraps

import structlog
from django.conf import settings

from tfc.ee_loader import is_cloud_env
from tracer.utils.workspace_scope import get_request_organization

FLAG = "topicsExplore"
ORGANIZATION_GROUP = "organization"

logger = structlog.get_logger(__name__)


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    if not hosted():
        return bool(getattr(settings, "TOPICS_EXPLORE", False))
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
        # The flag service is an external call: any failure leaves the reads off.
        logger.exception(
            "topics_explore_flag_unavailable", organization_id=str(organization.pk)
        )
        return False


def topics_explore_enabled(request) -> bool:
    """The switch for the organization an authenticated request acts in."""
    return enabled_for(
        get_request_organization(request), getattr(request, "user", None)
    )


def topics_explore_gated(handler):
    """Answers 404 while the Topics explore reads are off for the caller's
    organization.

    Wraps ``validated_request`` from outside, so it runs after authentication
    and the licence check and before the request is validated or a project is
    looked up.
    """

    @wraps(handler)
    def gated(self, request, *args, **kwargs):
        if not topics_explore_enabled(request):
            gm = getattr(self, "_gm", None)
            if gm is None:
                from tfc.utils.general_methods import GeneralMethods

                gm = GeneralMethods(request)
            return gm.not_found("Not found")
        return handler(self, request, *args, **kwargs)

    return gated
