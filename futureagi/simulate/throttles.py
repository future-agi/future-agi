"""Rate-limit budgets for harness upload, credential comparison, conversation event actions,
and a chat endpoint's connection check."""

import math

from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle

from model_hub.throttles import (
    ORGANIZATION,
    PlatformFeatureThrottle,
    PlatformFeatureThrottled,
)


class HarnessBundleUploadThrottle(UserRateThrottle):
    scope = "harness_bundle_upload"
    rate = "6/min"


class HarnessSecretCompareThrottle(UserRateThrottle):
    scope = "harness_secret_compare"
    rate = "30/min"


class HarnessConversationEventsThrottle(SimpleRateThrottle):
    """Per-conversation burst guard for hosted conversation event batches."""

    scope = "harness_conversation_events"
    rate = "240/min"

    def get_cache_key(self, request, view):
        conversation = getattr(request, "auth", None)
        conversation_id = getattr(conversation, "id", None)
        ident = (
            str(conversation_id)
            if conversation_id is not None
            else self.get_ident(request)
        )
        if not ident:
            return None
        return self.cache_format % {"scope": self.scope, "ident": ident}


class ChatEndpointCheckThrottle(PlatformFeatureThrottle):
    """ "Check connection" on a chat endpoint: one budget per organization and one per user
    in it (``CHAT_ENDPOINT_CHECK_ORG_THROTTLE_RATE``, ``CHAT_ENDPOINT_CHECK_USER_THROTTLE_RATE``).
    Each check calls an outside URL from a web worker, for up to two turns."""

    scope = "simulate_chat_endpoint_check"
    organization_rate = ("CHAT_ENDPOINT_CHECK_ORG_THROTTLE_RATE", "30/min")
    user_rate = ("CHAT_ENDPOINT_CHECK_USER_THROTTLE_RATE", "10/min")

    def refusal(self, wait: float) -> PlatformFeatureThrottled | None:
        if self.refused_by is None:
            return None
        seconds = math.ceil(wait)
        who = (
            "Your organization has"
            if self.budgets[self.refused_by] == ORGANIZATION
            else "You have"
        )
        unit = "second" if seconds == 1 else "seconds"
        return PlatformFeatureThrottled(
            f"{who} checked many agent connections in a short time. "
            f"Try again in {seconds} {unit}.",
            seconds,
        )
