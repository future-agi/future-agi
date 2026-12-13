"""Request and response shapes of GET /tracer/topics/rate/ (E37): Topics'
own rate of a measure, which Ask sets beside a Yes/No answer's share."""

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

DEFAULT_LENS = "want"
DEFAULT_MEASURE = "resolution_rate"
# A window left out is the past week; a longer one than this is refused.
DEFAULT_SPAN = timedelta(days=7)
MAX_SPAN = timedelta(days=92)
START_AFTER_END = "Start must be before end."
SPAN_TOO_LONG = "Pick a range of 92 days or less."
RATE_SOURCES = ("live", "insights_report")


def rate_window(start, end, now=None) -> tuple:
    """The window a request reads: its own ends, else the week to now."""
    end = end or now or timezone.now()
    start = start or end - DEFAULT_SPAN
    return start, end


class TopicsRateQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.RegexField(
        r"^[a-z0-9][a-z0-9_-]{0,63}$", required=False, default=DEFAULT_LENS
    )
    # A topic's id: a uuid on live Topics, a report's category id on the
    # bridge.
    topic_id = serializers.CharField(max_length=64, required=False)
    measure = serializers.CharField(
        max_length=128, required=False, default=DEFAULT_MEASURE
    )
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)

    def validate(self, attrs):
        start, end = rate_window(attrs.get("start"), attrs.get("end"))
        if start >= end:
            raise serializers.ValidationError({"start": START_AFTER_END})
        if end - start > MAX_SPAN:
            raise serializers.ValidationError({"start": SPAN_TOO_LONG})
        attrs["start"] = start
        attrs["end"] = end
        return attrs


class TopicsRateSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    n = serializers.IntegerField(min_value=0)
    margin95 = serializers.FloatField(allow_null=True)
    source = serializers.ChoiceField(choices=RATE_SOURCES, allow_null=True)  # type: ignore[assignment]  # the API field is named source, as Field's own


class TopicsRateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicsRateSerializer()
