"""Whether the change explainer is on for an organization, decided on the
server so its write APIs agree with the frontend flag.

- Self-hosted: on only when the ``WHY_EXPLAINER`` setting is on.
- Hosted (``CLOUD_DEPLOYMENT`` names a region): on only when the
  ``whyExplainer`` PostHog flag is on for the organization's group.

Anything that cannot be decided reads as off: no organization, PostHog not
configured, or a flag call that fails.
"""

import structlog
from django.conf import settings

from tfc.ee_loader import is_cloud_env
from tracer.utils.workspace_scope import get_request_organization

FLAG = "whyExplainer"
ORGANIZATION_GROUP = "organization"

logger = structlog.get_logger(__name__)


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    if not hosted():
        return bool(getattr(settings, "WHY_EXPLAINER", False))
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
        # The flag service is an external call: any failure leaves the
        # explainer off.
        logger.exception("why_flag_unavailable", organization_id=str(organization.pk))
        return False


def why_enabled(request) -> bool:
    """The switch for the organization an authenticated request acts in."""
    return enabled_for(
        get_request_organization(request), getattr(request, "user", None)
    )
