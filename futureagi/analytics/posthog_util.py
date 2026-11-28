import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from functools import lru_cache
from pathlib import Path
from threading import Lock
from uuid import uuid4

import structlog
from django.core.cache import cache
from posthog import Posthog
from redis.exceptions import LockNotOwnedError

logger = structlog.get_logger(__name__)

IDENTITY_CACHE_TIMEOUT = 400 * 24 * 60 * 60
_IDENTITY_LEASE_SECONDS = 60
_local_claim_lock = Lock()
_token_warning_logged = False


@contextmanager
def _pending_identity_claim(key: str) -> Iterator[bool]:
    make_lock = getattr(cache, "lock", None)
    if make_lock is not None:
        lock = make_lock(key, timeout=_IDENTITY_LEASE_SECONDS)
        acquired = lock.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                # Redis checks ownership, even if a later login now holds the lease.
                with suppress(LockNotOwnedError):
                    lock.release()
        return

    # The in-process cache has no lock API. Fence release against a new owner.
    owner = uuid4().hex
    with _local_claim_lock:
        acquired = bool(cache.add(key, owner, timeout=_IDENTITY_LEASE_SECONDS))
    try:
        yield acquired
    finally:
        if acquired:
            with _local_claim_lock:
                if cache.get(key) == owner:
                    cache.delete(key)


def queue_identity_once(key: str, enqueue: Callable[[], bool]) -> bool | None:
    """Return the enqueue result, or None if completed or claimed by another login."""
    if cache.get(key):
        return None
    with _pending_identity_claim(f"{key}:pending") as claimed:
        if not claimed or cache.get(key):
            return None
        if not enqueue():
            return False
        cache.set(key, True, timeout=IDENTITY_CACHE_TIMEOUT)
        return True


@lru_cache(maxsize=1)
def _legacy_alias_owners(path: Path, _stamp: tuple[int, int]) -> dict[str, str | None]:
    """Read a trusted pre-migration snapshot of aliasable UUID<TAB>email pairs.

    Never derive this list from current user emails. Already-identified emails
    require a separate migration; conflicting owners are ineligible as well.
    """
    owners: dict[str, str | None] = {}
    with path.open(encoding="utf-8") as snapshot:
        for row in snapshot:
            owner, email = row.rstrip("\n").split("\t")
            owners[email] = owner if owners.get(email, owner) == owner else None
    return owners


class PostHogTracker:
    """Server-side PostHog events. Off, with no network call, unless
    POSTHOG_API_KEY is set — self-hosted installs leave it empty."""

    def __init__(self):
        self.api_key = (os.getenv("POSTHOG_API_KEY") or "").strip() or None
        self.host = os.getenv("POSTHOG_HOST") or "https://us.i.posthog.com"
        self.client = None
        self._init_client()

    def _init_client(self):
        global _token_warning_logged
        if not self.api_key:
            if not _token_warning_logged:
                # Running without PostHog is the normal self-hosted setup.
                logger.debug("posthog_disabled", reason="POSTHOG_API_KEY not set")
                _token_warning_logged = True
            return
        self.client = Posthog(self.api_key, host=self.host)

    @property
    def is_enabled(self) -> bool:
        return self.client is not None

    # ---- User Identification (v7: use set/set_once instead of identify) ----

    def alias_legacy_email(self, user) -> bool:
        """Queue a verified alias once; return True if no alias is needed."""
        if self.client is None:
            return False
        snapshot = os.environ.get("POSTHOG_LEGACY_ALIAS_FILE")
        if not snapshot or not user.email:
            return True

        path = Path(snapshot)
        try:
            stat = path.stat()
        except FileNotFoundError:
            logger.warning("posthog_legacy_alias_snapshot_missing")
            return True
        # An atomically replaced snapshot can qualify a previously unlisted pair.
        owners = _legacy_alias_owners(path, (stat.st_ino, stat.st_mtime_ns))
        distinct_id = str(user.id)
        if owners.get(user.email) != distinct_id:
            return True
        client = self.client

        def enqueue():
            event = client.alias(previous_id=distinct_id, distinct_id=user.email)
            return event is not None

        queued = queue_identity_once(f"posthog:email-alias:{distinct_id}", enqueue)
        return queued is not False

    def identify_user(self, user, org=None, workspace_id=None) -> bool:
        """Link the legacy email and report whether all required work was queued."""
        if self.client is None:
            return False
        try:
            distinct_id = str(user.id)
            properties = {
                "email": user.email,
                "name": getattr(user, "name", ""),
            }
            if org:
                properties["organization_id"] = str(org.id)
                properties["organization_name"] = (
                    getattr(org, "display_name", None) or org.name
                )
            if workspace_id:
                properties["workspace_id"] = str(workspace_id)

            try:
                alias_queued = self.alias_legacy_email(user)
            finally:
                # A cache or alias failure must not suppress the profile update.
                profile_event = self.client.set(
                    distinct_id=distinct_id, properties=properties
                )
            return alias_queued and profile_event is not None
        except Exception:
            logger.warning("posthog_identify_failed", exc_info=True)
            return False

    # ---- Group Analytics ----

    def set_organization(self, org, subscription=None):
        """Set organization group properties."""
        if not self.is_enabled or not org:
            return
        try:
            properties = {
                "name": getattr(org, "display_name", None) or org.name,
            }
            if subscription:
                properties["subscription_tier"] = subscription
            self.client.group_identify("organization", str(org.id), properties)
        except Exception as e:
            logger.exception("PostHog org group error", error=str(e))

    def set_workspace(self, workspace_id, org_id=None, properties=None):
        """Set workspace group properties."""
        if not self.is_enabled or not workspace_id:
            return
        try:
            props = properties or {}
            if org_id:
                props["organization_id"] = str(org_id)
            self.client.group_identify("workspace", str(workspace_id), props)
        except Exception as e:
            logger.exception("PostHog workspace group error", error=str(e))

    # ---- Event Tracking (v7: event name first, distinct_id as kwarg) ----

    def capture(self, user_id, event_name, properties=None, groups=None):
        """Capture an event. groups = {"organization": org_id, "workspace": ws_id}"""
        if not self.is_enabled:
            return
        try:
            kwargs = {"properties": properties or {}, "groups": groups or {}}
            if user_id is not None:
                kwargs["distinct_id"] = str(user_id)
            self.client.capture(event_name, **kwargs)
        except Exception as e:
            logger.exception("PostHog capture error", error=str(e))

    # ---- Feature Flags ----

    def is_feature_enabled(self, flag_name, user_id, groups=None):
        """Check if a feature flag is enabled for a user."""
        if not self.is_enabled:
            return False
        try:
            return self.client.feature_enabled(
                flag_name,
                str(user_id),
                groups=groups or {},
            )
        except Exception as e:
            logger.exception("PostHog feature flag error", error=str(e))
            return False

    def get_feature_flag_payload(self, flag_name, user_id, groups=None):
        """Get feature flag payload for multivariate flags."""
        if not self.is_enabled:
            return None
        try:
            return self.client.get_feature_flag_payload(
                flag_name,
                str(user_id),
                groups=groups or {},
            )
        except Exception as e:
            logger.exception("PostHog feature flag payload error", error=str(e))
            return None

    def shutdown(self):
        """Flush and close the client."""
        if self.client:
            self.client.shutdown()


posthog_tracker = PostHogTracker()
