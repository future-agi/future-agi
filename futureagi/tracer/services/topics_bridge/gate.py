"""Whether the Topics explore reads are on for an organization, decided on the
server so its APIs agree with the frontend flag.

On by default everywhere (Cloud and self-hosted), independent of PostHog.
Set ``TOPICS_EXPLORE=off`` to disable explore reads. Requests without an
organization still read as off.
"""

from functools import wraps

from django.conf import settings

from tfc.ee_loader import is_cloud_env
from tracer.utils.workspace_scope import get_request_organization

FLAG = "topicsExplore"
ORGANIZATION_GROUP = "organization"


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    return bool(getattr(settings, "TOPICS_EXPLORE", True))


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
