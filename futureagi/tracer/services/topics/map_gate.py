"""Whether the Topics map is on for an organization, decided on the server.

The map needs Topics itself (``gate.enabled_for``). On by default everywhere
(Cloud and self-hosted), independent of PostHog; set ``TOPICS_MAP=off`` (or
empty) to disable live projection and map reads.

Users: the map read (E33), the map's explain (E34) and mini-map (E35) routes,
the drain's "What the AI did" reading and the config's ``did`` lens entry.
"""

from functools import wraps

from django.conf import settings

from tfc.utils.general_methods import GeneralMethods
from tracer.services.topics import gate
from tracer.utils.workspace_scope import get_request_organization

FLAG = "topicsMap"


def map_enabled(organization, user=None) -> bool:
    if organization is None:
        return False
    if not gate.enabled_for(organization, user):
        return False
    return bool(getattr(settings, "TOPICS_MAP", True))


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
