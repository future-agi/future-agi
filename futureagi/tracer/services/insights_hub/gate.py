"""Whether the Insights hub is on for an organization, decided on the server
so the reads only the hub makes agree with the frontend flag.

On by default everywhere (Cloud and self-hosted), independent of PostHog.
Set ``INSIGHTS_HUB=off`` to disable the hub's reads. Requests without an
organization still read as off.
"""

from django.conf import settings

from tfc.ee_loader import is_cloud_env
from tracer.utils.workspace_scope import get_request_organization

FLAG = "insightsHub"
ORGANIZATION_GROUP = "organization"


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    return bool(getattr(settings, "INSIGHTS_HUB", True))


def insights_hub_enabled(request) -> bool:
    """The switch for the organization an authenticated request acts in."""
    return enabled_for(
        get_request_organization(request), getattr(request, "user", None)
    )
