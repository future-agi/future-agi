"""E48 POST /tracer/why/replay/: replay a change explanation's conversations
in Simulate with the old and the new setting.

Simulate cannot play back recorded tool replies yet (CONTRACT §7), so this
endpoint has one honest answer: 409 ``replay_unavailable``, with what a
replay of the sample would take, so the page can say so beside its disabled
button. Nothing is started, written or billed.

It needs the Insights entitlement and the explainer switch, as every Why
view does, and an explanation in the caller's scope (404 otherwise). It is
not read-only: a replay would spend credits, so Viewers get the workspace
write check's 403.
"""

from __future__ import annotations

import math

from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.views._license import InsightsLicenseRequired
from tracer.views.why import (
    ERROR_RESPONSES,
    _project,
    _scoped_explanations,
    why_gated,
)

REPLAY_SAMPLE = 200
MIN_SAMPLE = 20
MAX_SAMPLE = 500
REPLAY_UNAVAILABLE = "Replays need Simulate to play back recorded tool replies."
REPLAY_REFUSED = "replay_unavailable"


def estimate(sample: int) -> dict:
    """What a replay of ``sample`` conversations would take: about 0.9 s and
    0.2 credits a conversation, at least one minute. 200 take 3 minutes and
    40 credits."""
    return {
        "minutes": max(1, math.ceil(sample * 9 / 600)),
        "credits": round(sample / 5),
    }


class WhyReplayRequestSerializer(serializers.Serializer):
    explanation_id = serializers.UUIDField()
    # Conversations replayed on each side.
    sample = serializers.IntegerField(
        min_value=MIN_SAMPLE, max_value=MAX_SAMPLE, default=REPLAY_SAMPLE
    )


class WhyReplayEstimateSerializer(serializers.Serializer):
    minutes = serializers.IntegerField(min_value=1)
    credits = serializers.IntegerField(min_value=0)


class WhyReplayUnavailableSerializer(serializers.Serializer):
    estimate = WhyReplayEstimateSerializer()
    message = serializers.CharField()


class WhyReplayUnavailableResponseSerializer(ApiErrorResponseSerializer):
    result = WhyReplayUnavailableSerializer()  # type: ignore[assignment]


# Not read-only: a replay spends credits, so Viewers get the workspace write
# check's 403.
class WhyReplayView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        request_serializer=WhyReplayRequestSerializer,
        responses={409: WhyReplayUnavailableResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """Replay an explanation's change in Simulate. Not available yet: the
        answer is 409 ``replay_unavailable`` with the replay's estimate."""
        data = request.validated_data
        explanation = (
            _scoped_explanations(request).filter(id=data["explanation_id"]).first()
        )
        if explanation is None or _project(request, explanation.project_id) is None:
            return self._gm.not_found("Explanation not found")
        return self._gm.custom_error_response(
            409,
            {"message": REPLAY_UNAVAILABLE, "estimate": estimate(data["sample"])},
            code=REPLAY_REFUSED,
        )
