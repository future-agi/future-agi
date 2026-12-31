"""Whether Ask's split by prompt version is on for an organization.

When it is on, an Instant eval run stores the prompt version of each row it
reads, and the run's answers can be split by it. When it is off, the rows are
read and stored without prompt versions.

On by default everywhere (Cloud and self-hosted), independent of PostHog.
Set ``ASK_VERSION_SPLIT=off`` to disable prompt-version storage and splits.
Calls without an organization still read as off.
"""

from django.conf import settings

from tfc.ee_loader import is_cloud_env

FLAG = "askVersionSplit"
ORGANIZATION_GROUP = "organization"


def hosted() -> bool:
    return is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def enabled_for_id(organization_id, distinct_id=None) -> bool:
    """The switch for the organization with this id."""
    if not organization_id:
        return False
    return bool(getattr(settings, "ASK_VERSION_SPLIT", True))


def enabled_for(organization, user=None) -> bool:
    if organization is None:
        return False
    return enabled_for_id(organization.pk, getattr(user, "pk", None))
