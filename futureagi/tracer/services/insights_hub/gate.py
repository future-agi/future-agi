"""Whether the Insights hub is on for an organization, decided on the server
so the reads only the hub makes agree with the frontend flag.

- Self-hosted: on only when the ``INSIGHTS_HUB`` setting is on.
- Hosted (``CLOUD_DEPLOYMENT`` names a region): on only when the
  ``insightsHub`` PostHog flag is on for the organization's group.

Anything that cannot be decided reads as off: no organization, PostHog not
configured, or a flag call that fails.
"""

import structlog
from django.conf import settings

from tfc.ee_loader import is_cloud_env
from tracer.utils.workspace_scope import get_request_organization

FLAG = "insightsHub"
ORGANIZATION_GROUP = "organization"

logger = structlog.get_logger(__name__)


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    if not hosted():
        return bool(getattr(settings, "INSIGHTS_HUB", False))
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
    except Exception:  # noqa: BLE001 - any flag service failure turns the hub off for this request
        logger.warning(
            "insights_hub_flag_unavailable", organization_id=str(organization.pk)
        )
        return False


def insights_hub_enabled(request) -> bool:
    """The switch for the organization an authenticated request acts in."""
    return enabled_for(
        get_request_organization(request), getattr(request, "user", None)
    )
