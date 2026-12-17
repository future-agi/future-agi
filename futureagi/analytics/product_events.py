"""Server-side product events, sent to PostHog.

These events went to Mixpanel until TH-11673. They keep the same event names
and the same properties; only the destination changed. Nothing is sent, and
no network call is made, unless POSTHOG_API_KEY is set (see
analytics.posthog_util): self-hosted installs leave it empty.

How the Mixpanel calls map onto PostHog:

- An event goes out as one PostHog ``capture`` with the event name and the
  properties unchanged. The distinct id is the ``$user_id`` property (the
  user's UUID, which is also what the frontend passes to ``posthog.identify``),
  or the literal ``"unknown"`` when the event has no user, as with Mixpanel.
  When the properties carry an ``org_id`` list, the event is also attached to
  the PostHog ``organization`` group (the group type the middleware and the
  frontend use).
- A ``time`` property (epoch seconds) was the event time on Mixpanel. It is
  passed as the capture timestamp, and kept as a property too.
- As on Mixpanel, an event that carries both ``org_id`` and ``org_name`` also
  fills in the profiles: the organization group gets its name (and the
  subscription tier, when the event had a ``subscription``, which is taken
  out of the event as Mixpanel did), and the user (when the event has one)
  gets ``org_id``, set once. Mixpanel's writes were set-once; PostHog has no
  set-once for groups, so each process writes a given organization's group
  from events only once. ``set_details`` (at signup) and
  ``update_org_details`` (on an organization rename, when the renaming user
  is known) always write.
- PostHog records every group write as a ``$groupidentify`` event against a
  person, so group writes go under the acting user's id only. An event
  without a user, and a rename without a user, do not write the group (and
  an event that skipped it leaves it unwritten for a later event with a
  user); the frontend's ``posthog.group()`` and ``set_details`` at signup
  still set it.
- Profile property keys are renamed on purpose to the PostHog ones the
  frontend and ``PostHogTracker.set_organization`` already use: the person's
  ``$email`` and ``$name`` (Mixpanel's reserved names) are ``email`` and
  ``name``; the group's ``Organization Name`` and ``Subscription Tier`` are
  ``name`` and ``subscription_tier``. Event properties are not renamed.

Properties are passed through untransformed: no credential scrubbing or other
rewriting was applied on the Mixpanel path, and none is added here.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

import analytics.posthog_util as posthog_util
from tfc.middleware.workspace_context import get_current_organization

if TYPE_CHECKING:
    from accounts.models import User
    from analytics.posthog_util import PostHogTracker

logger = structlog.get_logger(__name__)


def _load_organization_subscription() -> Any:
    """The subscription model, or None when ee is absent."""
    try:
        from ee.usage.models.usage import OrganizationSubscription as model
    except ImportError:
        return None
    return model


OrganizationSubscription: Any = _load_organization_subscription()

# PostHog group type for organizations; shared with the API middleware and
# the frontend.
ORGANIZATION_GROUP = "organization"
# Distinct id of an event that has no user, as Mixpanel received it.
UNKNOWN_DISTINCT_ID = "unknown"
# How many organizations (and user/org pairs) a process remembers having
# written from events before it starts over; bounds the memory.
PROFILE_CACHE_LIMIT = 10_000


def _group_properties(org_name: Any, subscription: Any) -> dict[str, Any]:
    # Same keys as PostHogTracker.set_organization and the frontend's
    # posthog.group("organization", ...).
    properties: dict[str, Any] = {"name": org_name}
    if subscription is not None:
        properties["subscription_tier"] = subscription
    return properties


def _organization_group(properties: dict[str, Any]) -> dict[str, str]:
    org_ids = properties.get("org_id")
    if isinstance(org_ids, (list, tuple)) and org_ids and org_ids[0] is not None:
        return {ORGANIZATION_GROUP: str(org_ids[0])}
    return {}


def _event_timestamp(properties: dict[str, Any]) -> datetime | None:
    """The event time Mixpanel read from ``time`` (epoch seconds), or None to
    let PostHog stamp the event when it is captured."""
    event_time = properties.get("time")
    if isinstance(event_time, bool) or not isinstance(event_time, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(event_time, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


class ProductEventTracker:
    """Product events and profiles over the PostHog client. Never raises."""

    def __init__(self, posthog: PostHogTracker | None = None):
        self._posthog = posthog
        # Profiles already written from events in this process (see the
        # module docstring). Background senders share the tracker.
        self._profiles_lock = threading.Lock()
        self._groups_written: set[str] = set()
        self._people_written: set[tuple[str, str]] = set()

    @property
    def posthog(self) -> PostHogTracker:
        # Looked up on use, so patching posthog_tracker (or its client) in
        # tests reaches this tracker too.
        if self._posthog is not None:
            return self._posthog
        return posthog_util.posthog_tracker

    @property
    def client(self):
        return self.posthog.client

    def _is_enabled(self) -> bool:
        # The tracker's check includes a self-hosted install's off switch.
        return self.posthog.is_enabled

    def reset_profile_cache(self) -> None:
        """Forget which profiles events have written (for tests)."""
        with self._profiles_lock:
            self._groups_written.clear()
            self._people_written.clear()

    def _written(self, written: set, key) -> bool:
        with self._profiles_lock:
            return key in written

    def _remember(self, written: set, key) -> None:
        with self._profiles_lock:
            if len(written) >= PROFILE_CACHE_LIMIT:
                written.clear()
            written.add(key)

    def update_org_details(self, org_id, org_name, subscription, *, user_id=None):
        """Set the organization group's name and subscription tier.

        The write needs ``user_id``, the user who made the change: PostHog
        records every group write against a person, so it is sent under that
        user's distinct id. Without a user nothing is written (and the group
        is not remembered as written, so a later event with a user still
        writes it)."""
        if not self._is_enabled() or user_id is None:
            return
        client = self.client
        try:
            client.group_identify(
                group_type=ORGANIZATION_GROUP,
                group_key=str(org_id),
                properties=_group_properties(org_name, subscription),
                distinct_id=str(user_id),
            )
            self._remember(self._groups_written, str(org_id))
        except Exception:  # noqa: BLE001 - best-effort analytics never raises
            logger.exception("product_analytics_update_org_details_failed")

    def set_details(self, user: User):
        """Set the user's profile and their organization group. Never raises:
        this runs inline on signup, which must not fail because analytics did."""
        if not self._is_enabled():
            return
        try:
            self._set_details(user)
        except Exception:  # noqa: BLE001 - best-effort analytics never raises
            logger.exception("product_analytics_set_details_failed")

    def _set_details(self, user: User):
        from accounts.utils import get_user_organization

        org = get_current_organization() or get_user_organization(user)
        if not org:
            logger.warning(
                "set_details: no organization found for user", user_id=str(user.id)
            )
            return
        if OrganizationSubscription is None:
            # No subscription model when ee is absent.
            subscription = "self-hosted"
        else:
            try:
                subscription = OrganizationSubscription.objects.get(
                    organization=org
                ).get_subscription_name()
            except OrganizationSubscription.DoesNotExist:
                subscription = "Unknown"
        org_name = org.display_name or org.name
        client = self.client
        client.group_identify(
            group_type=ORGANIZATION_GROUP,
            group_key=str(org.id),
            properties=_group_properties(org_name, subscription),
            distinct_id=str(user.id),
        )
        self._remember(self._groups_written, str(org.id))
        # Set once, as the Mixpanel profile was: a later signup path for the
        # same user does not overwrite what the first one recorded.
        client.set_once(
            distinct_id=str(user.id),
            properties={
                "id": str(user.id),
                "email": user.email,
                "name": user.name,
                "org_id": [str(org.id)],
                "org_name": org_name,
            },
        )

    def _write_event_profiles(self, properties: dict[str, Any], subscription: Any):
        """Mixpanel's per-event profile writes: the organization group's name
        (and tier), and the user's org_id. Never raises, so a rejected write
        does not stop the event itself. The group is written only under the
        event's user; without one it is skipped and not remembered, so a
        later event with a user still writes it."""
        client = self.client
        group_key = _organization_group(properties).get(ORGANIZATION_GROUP)
        org_name = properties.get("org_name")
        user_id = properties.get("$user_id")
        if (
            group_key is not None
            and org_name is not None
            and user_id is not None
            and not self._written(self._groups_written, group_key)
        ):
            try:
                client.group_identify(
                    group_type=ORGANIZATION_GROUP,
                    group_key=group_key,
                    properties=_group_properties(org_name, subscription),
                    distinct_id=str(user_id),
                )
                self._remember(self._groups_written, group_key)
            except Exception:  # noqa: BLE001 - best-effort analytics never raises
                logger.exception("product_analytics_event_group_write_failed")
        if user_id is None:
            # Mixpanel wrote this to a "None" profile; there is no user here.
            return
        org_ids = properties.get("org_id")
        person_key = (str(user_id), str(org_ids))
        if self._written(self._people_written, person_key):
            return
        try:
            client.set_once(distinct_id=str(user_id), properties={"org_id": org_ids})
            self._remember(self._people_written, person_key)
        except Exception:  # noqa: BLE001 - best-effort analytics never raises
            logger.exception("product_analytics_event_person_write_failed")

    def track_event(self, event_name, properties=None, raise_on_error=False):
        """Send one product event with exactly the given properties, filling
        in the organization and user profiles as Mixpanel did."""
        if not self._is_enabled():
            return False
        try:
            properties = properties or {}
            if "org_id" in properties and "org_name" in properties:
                # Mixpanel took "subscription" out of the event and put it on
                # the group profile instead, so the event never carried it.
                subscription = properties.pop("subscription", None)
                self._write_event_profiles(properties, subscription)
            distinct_id = str(properties.get("$user_id", UNKNOWN_DISTINCT_ID))
            self.posthog.capture(
                distinct_id,
                event_name,
                properties=dict(properties),
                groups=_organization_group(properties),
                timestamp=_event_timestamp(properties),
            )
            return True
        except Exception:  # noqa: BLE001 - best-effort analytics never raises
            logger.exception("product_analytics_track_event_failed")
            if raise_on_error:
                raise
            return False


product_event_tracker = ProductEventTracker()
