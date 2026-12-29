"""Whether Ask's split by prompt version is on for an organization.

When it is on, an Instant eval run stores the prompt version of each row it
reads, and the run's answers can be split by it. When it is off, the rows are
read and stored exactly as before.

- Self-hosted: on only when the ``ASK_VERSION_SPLIT`` setting is on.
- Hosted (``CLOUD_DEPLOYMENT`` names a region): on only when the
  ``askVersionSplit`` PostHog flag is on for the organization's group.

Anything that cannot be decided reads as off: no organization, PostHog not
configured, or a flag call that fails.
"""

import structlog
from django.conf import settings

from tfc.ee_loader import is_cloud_env

FLAG = "askVersionSplit"
ORGANIZATION_GROUP = "organization"

logger = structlog.get_logger(__name__)


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for_id(organization_id, distinct_id=None) -> bool:
    """The switch for the organization with this id."""
    if not organization_id:
        return False
    if not hosted():
        return bool(getattr(settings, "ASK_VERSION_SPLIT", False))
    try:
        from analytics.posthog_util import posthog_tracker

        return bool(
            posthog_tracker.is_feature_enabled(
                FLAG,
                distinct_id or organization_id,
                groups={ORGANIZATION_GROUP: str(organization_id)},
            )
        )
    except Exception:
        # The flag service is an external call: any failure leaves the split
        # off.
        logger.exception(
            "ask_version_split_flag_unavailable", organization_id=str(organization_id)
        )
        return False


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    return enabled_for_id(organization.pk, getattr(user, "pk", None))
