"""POST /tracer/why/check/: one change's same-days check, run now ("Check
it" on a change the explanation did not settle).

The check is the explanation's own compare read for that one change
(``explanations._compare_added``): over the topic's own sessions for a
topic's measure, over the project's traces for any other number, from 3 days
before the change landed to a week after the start, inside the
explanation's window. A change the explanation never collected answers 404;
one that cannot be split on the same days (a lane with no versions, a change
that does not fit by timing, a saved report's sample or a filtered
project number) answers 400 with why.

It reads and writes nothing else, as the compare read does, so a Viewer may
run it. It needs the Insights entitlement and the explainer switch, as every
Why view does, and an explanation in the caller's scope.
"""

from __future__ import annotations

from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods
from tracer.services.why import explanations
from tracer.views._license import InsightsLicenseRequired
from tracer.views.why import (
    ERROR_RESPONSES,
    _project,
    _read,
    _scoped_explanations,
    why_gated,
)

NOT_FOUND = "Explanation not found"
NO_CHANGE = "This explanation has no such change."
NOT_READABLE = "This number can no longer be read."
NOT_COMPARABLE = "This change cannot be compared on the same days."


class WhyCheckRequestSerializer(serializers.Serializer):
    explanation_id = serializers.UUIDField()
    # The change's id, as the explanation saved it.
    event_id = serializers.CharField(max_length=255)


class WhyCheckSideSerializer(serializers.Serializer):
    # The group's level, in the number's unit; null when no day had it.
    value = serializers.FloatField(allow_null=True)
    # Sessions for a topic's measure, traces for any other number.
    n = serializers.IntegerField(min_value=0)


class WhyCheckResultSerializer(serializers.Serializer):
    without = WhyCheckSideSerializer()
    effect = serializers.FloatField(allow_null=True)
    p = serializers.FloatField(allow_null=True)
    days = serializers.IntegerField(min_value=0)
    unit = serializers.CharField(allow_blank=True)

    def get_fields(self):
        fields = super().get_fields()
        # "with" is a Python keyword, so it cannot be declared above.
        fields["with"] = WhyCheckSideSerializer()
        return fields


class WhyCheckResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyCheckResultSerializer()


def _side(found: dict | None) -> dict:
    side = found or {}
    return {"value": side.get("value"), "n": int(side.get("n") or 0)}


def answer(found: dict) -> dict:
    """The parts of a same-days comparison the chip shows; with no day on
    which both groups ran, neither group has a same-days value."""
    days = int(found.get("days") or 0)
    return {
        "with": _side(found.get("with") if days else None),
        "without": _side(found.get("without") if days else None),
        "effect": found.get("effect"),
        "p": found.get("p"),
        "days": days,
        "unit": str(found.get("unit") or ""),
    }


def _is_change(row, event_id: str) -> bool:
    """Whether a saved change is the one asked for, with its time."""
    return isinstance(row, dict) and row.get("id") == event_id and bool(row.get("at"))


def check(explanation, event: dict) -> dict | None:
    """``event``'s same-days comparison, read as the explanation's compare
    stage reads one; None when it cannot be compared."""
    change = explanations._change_back(explanation.result.get("change") or {})
    found = explanations._compare_added(explanation, change, [event])
    comparison = found.get(event["id"])
    return answer(comparison) if comparison is not None else None


@workspace_read_only
class WhyCheckView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        request_serializer=WhyCheckRequestSerializer,
        responses={200: WhyCheckResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """One change's same-days check: the explanation's number for the
        sessions or traces that had the change against those on the same
        days that did not."""
        data = request.validated_data
        explanation = (
            _scoped_explanations(request).filter(id=data["explanation_id"]).first()
        )
        if explanation is None or _project(request, explanation.project_id) is None:
            return self._gm.not_found(NOT_FOUND)
        saved = (explanation.result or {}).get("events") or []
        found = [row for row in saved if _is_change(row, data["event_id"])]
        if not found:
            return self._gm.not_found(NO_CHANGE)
        event = explanations._events_back(found[:1])[0]
        if not explanations._metric_readable(explanation):
            return self._gm.not_found(NOT_READABLE)
        read: dict = {}

        def compared():
            read["found"] = check(explanation, event)
            return read["found"]

        response = _read(self._gm, compared)
        if "found" in read and read["found"] is None:
            return self._gm.bad_request(NOT_COMPARABLE)
        return response
