"""Whether the Topics map is on for an organization, decided on the server so
its APIs agree with the frontend ``topicsMap`` flag.

The map needs Topics itself (``gate.enabled_for``). Then:

- Self-hosted: on only when the ``TOPICS_MAP`` setting is on.
- Future AGI Cloud: on only when the ``topicsMap`` PostHog flag is on for the
  organization's group.

Anything that cannot be decided reads as off. Users: the map read (E33), the
map's explain (E34) and mini-map (E35) routes, the drain's "What the AI did"
reading and the config's ``did`` lens entry.
"""

from functools import wraps

import structlog
from django.conf import settings

from tfc.utils.general_methods import GeneralMethods
from tracer.services.topics import gate
from tracer.utils.workspace_scope import get_request_organization

FLAG = "topicsMap"

logger = structlog.get_logger(__name__)


def map_enabled(organization, user=None) -> bool:
    if organization is None:
        return False
    if not gate.enabled_for(organization, user):
        return False
    if not gate.hosted():
        return bool(getattr(settings, "TOPICS_MAP", False))
    try:
        from analytics.posthog_util import posthog_tracker

        distinct_id = getattr(user, "pk", None) or organization.pk
        return bool(
            posthog_tracker.is_feature_enabled(
                FLAG,
                distinct_id,
                groups={gate.ORGANIZATION_GROUP: str(organization.pk)},
            )
        )
    except Exception:
        # A call into PostHog: log it and fail closed.
        logger.exception(
            "topics_map_flag_unavailable", organization_id=str(organization.pk)
        )
        return False


def map_on_for_request(request) -> bool:
    """The map switch for the organization an authenticated request acts in."""
    return map_enabled(
        get_request_organization(request), getattr(request, "user", None)
    )


def map_gated(handler):
    """Answers 404 while the map is off for the caller's organization.

    For a view method: wrap ``validated_request`` from outside, inside
    ``topics_gated``, so it runs after authentication and the licence check
    and before the request is validated or a project is looked up.
    """

    @wraps(handler)
    def gated(self, request, *args, **kwargs):
        if not map_on_for_request(request):
            return GeneralMethods(request).not_found("Not found")
        return handler(self, request, *args, **kwargs)

    return gated
