"""Rate-limit budgets for harness upload, credential comparison, and conversation event actions."""

from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle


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
