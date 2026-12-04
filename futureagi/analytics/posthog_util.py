import structlog
from posthog import Posthog

from analytics.self_hosted import (
    resolve_posthog_settings,
    scrub_properties,
    self_hosted_properties,
)

logger = structlog.get_logger(__name__)

_token_warning_logged = False


class PostHogTracker:
    """Server-side PostHog events. Off, with no network call, when there is
    no key to send with: on the hosted service, unless POSTHOG_API_KEY is
    set; on a self-hosted install, when FUTURE_AGI_TELEMETRY_DISABLED is set
    or no project key is configured (analytics/self_hosted.py)."""

    def __init__(self):
        settings = resolve_posthog_settings()
        self.api_key = settings.api_key
        self.host = settings.host
        self.self_hosted = settings.self_hosted
        self.client = None
        self._init_client()

    def _init_client(self):
        global _token_warning_logged
        if not self.api_key:
            if not _token_warning_logged:
                logger.debug("posthog_disabled", reason="no PostHog project key")
                _token_warning_logged = True
            return
        self.client = Posthog(self.api_key, host=self.host)

    @property
    def is_enabled(self) -> bool:
        return self.client is not None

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
            properties = properties or {}
            if self.self_hosted:
                properties = {
                    **scrub_properties(properties),
                    **self_hosted_properties(),
                }
            self.client.capture(
                event_name,
                distinct_id=str(user_id),
                properties=properties,
                groups=groups or {},
                **extra,
            )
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
