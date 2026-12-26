import os
import time

import structlog
from posthog import Posthog

logger = structlog.get_logger(__name__)

_token_warning_logged = False

# Seconds a feature flag's answer is used before PostHog is asked again, how
# soon it is asked again after giving none, and how long its last answer then
# stands. A flag turned off in PostHog reads as off within FLAG_FRESH_S; one
# deleted or disabled there gives no answer, so within FLAG_KEPT_S.
FLAG_FRESH_S = 60
FLAG_RETRY_S = 10
FLAG_KEPT_S = 600
FLAGS_HELD = 20_000


def _error_http_status(error) -> int | None:
    """Extract an integer HTTP status code from an upload error, if present."""
    response = getattr(error, "response", None)
    candidates = (
        getattr(error, "status", None),
        getattr(error, "status_code", None),
        getattr(response, "status_code", None) if response is not None else None,
    )
    for candidate in candidates:
        if isinstance(candidate, bool):
            continue
        if isinstance(candidate, int):
            if 100 <= candidate <= 599:
                return candidate
            continue
        if isinstance(candidate, str) and candidate.strip().isdigit():
            parsed = int(candidate.strip())
            if 100 <= parsed <= 599:
                return parsed
    return None


def _log_upload_failure(error, batch=None):
    """``on_error`` callback for the PostHog client.

    The SDK calls it on its consumer thread for a batch it has dropped after
    its own retries. Log only counts, the error class, and any integer HTTP
    status: the batch holds event and person properties (including email), and
    the error text can repeat request details. Never raises, so it cannot
    disturb the consumer thread.
    """
    try:
        try:
            batch_size = len(batch) if batch is not None else 0
        except TypeError:
            batch_size = None
        extra = {}
        status_code = _error_http_status(error)
        if status_code is not None:
            extra["status_code"] = status_code
        logger.warning(
            "posthog_upload_failed",
            error_class=type(error).__name__,
            batch_size=batch_size,
            **extra,
        )
    except Exception:  # noqa: BLE001, S110 - consumer-thread callback; must never raise
        pass


class PostHogTracker:
    """Server-side PostHog events. Off, with no network call, unless
    POSTHOG_API_KEY is set — self-hosted installs leave it empty."""

    def __init__(self):
        self.api_key = (os.getenv("POSTHOG_API_KEY") or "").strip() or None
        self.host = os.getenv("POSTHOG_HOST") or "https://us.i.posthog.com"
        self.client = None
        # {(flag, person, groups): (answer, answered at, ask again at)}
        self._flags = {}
        self._init_client()

    def _init_client(self):
        global _token_warning_logged
        if not self.api_key:
            if not _token_warning_logged:
                # Running without PostHog is the normal self-hosted setup.
                logger.debug("posthog_disabled", reason="POSTHOG_API_KEY not set")
                _token_warning_logged = True
            return
        self.client = Posthog(
            self.api_key, host=self.host, on_error=_log_upload_failure
        )

    @property
    def is_enabled(self) -> bool:
        if self.client is None:
            return False
        from tfc.deployment_telemetry.config import (
            is_self_hosted_deployment,
            telemetry_is_disabled,
        )

        # A self-hosted install's analytics off switch covers this tracker too.
        return not (telemetry_is_disabled() and is_self_hosted_deployment())

    # ---- User Identification (v7: use set/set_once instead of identify) ----

    def identify_user(self, user, org=None, workspace_id=None):
        """Set person properties for a user."""
        if not self.is_enabled:
            return
        try:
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

            # Key the person by user id, as the frontend's posthog.identify()
            # does; email stays a person property.
            self.client.set(distinct_id=str(user.id), properties=properties)
        except Exception as e:
            logger.exception("PostHog identify error", error=str(e))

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

    def capture(
        self, user_id, event_name, properties=None, groups=None, timestamp=None
    ):
        """Capture an event. groups = {"organization": org_id, "workspace": ws_id}

        timestamp (a timezone-aware datetime) sets the event time; without it
        PostHog stamps the event when it is captured.
        """
        if not self.is_enabled:
            return
        try:
            extra = {} if timestamp is None else {"timestamp": timestamp}
            self.client.capture(
                event_name,
                distinct_id=str(user_id),
                properties=properties or {},
                groups=groups or {},
                **extra,
            )
        except Exception as e:
            logger.exception("PostHog capture error", error=str(e))

    # ---- Feature Flags ----

    def is_feature_enabled(self, flag_name, user_id, groups=None):
        """Check if a feature flag is enabled for a user.

        Pages and background jobs ask on every request and every batch, so an
        answer is used for FLAG_FRESH_S. When PostHog gives none, the last one
        stands for FLAG_KEPT_S: a short fault there must not end a customer's
        running job. After that, and with no earlier answer, it is off.
        """
        if not self.is_enabled:
            return False
        key = (flag_name, str(user_id), tuple(sorted((groups or {}).items())))
        now = time.monotonic()
        answer, answered_at, ask_again_at = self._flags.get(key, (False, None, now))
        if answered_at is not None and now - answered_at >= FLAG_KEPT_S:
            answer, answered_at = False, None
        if now < ask_again_at:
            return answer
        try:
            asked = self.client.feature_enabled(
                flag_name,
                str(user_id),
                groups=groups or {},
            )
        except Exception as e:
            logger.exception("PostHog feature flag error", error=str(e))
            asked = None
        if asked is None:
            ask_again_at = now + FLAG_RETRY_S
        else:
            answer, answered_at = bool(asked), now
            ask_again_at = now + FLAG_FRESH_S
        if len(self._flags) >= FLAGS_HELD:
            self._flags.clear()
        self._flags[key] = (answer, answered_at, ask_again_at)
        return answer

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
