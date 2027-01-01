"""Whether the change explainer is on for an organization, decided on the
server so its write APIs agree with the frontend flag.

On by default everywhere (Cloud and self-hosted), independent of PostHog.
Set ``WHY_EXPLAINER=off`` to disable change-explainer writes and tool reads.
Requests without an organization still read as off.
"""

from django.conf import settings

from tfc.ee_loader import is_cloud_env
from tracer.utils.workspace_scope import get_request_organization

FLAG = "whyExplainer"
ORGANIZATION_GROUP = "organization"


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    return bool(getattr(settings, "WHY_EXPLAINER", True))


def why_enabled(request) -> bool:
    """The switch for the organization an authenticated request acts in."""
    return enabled_for(
        get_request_organization(request), getattr(request, "user", None)
    )
