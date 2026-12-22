"""Requests and responses of GET /tracer/topics/org-filter-fields/ (E22): the
System fields an organization's projects share, for the All projects filter
panel."""

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=30)
ENDS_BEFORE_START = "The date range ends before it starts."


class TopicsOrgFilterFieldsQuerySerializer(serializers.Serializer):
    # The past week by default; a longer range reads its last 30 days.
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)

    def validate(self, attrs):
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError(ENDS_BEFORE_START)
        attrs["start"] = max(start, end - MAX_WINDOW)
        attrs["end"] = end
        return attrs


class TopicsOrgFilterValueSerializer(serializers.Serializer):
    v = serializers.CharField(allow_blank=True)
    # Traces carrying the value, over every project that sent it.
    count = serializers.IntegerField()


class TopicsOrgFilterFieldSerializer(serializers.Serializer):
    column_id = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    type = serializers.ChoiceField(choices=["string", "number"])
    # Projects that sent the field in the window.
    projects = serializers.IntegerField()
    values = TopicsOrgFilterValueSerializer(many=True)
    # Present (true) when the counts are estimates: a large project's spans
    # were read over a sample of the window's hours, and the counts rounded.
    approximate = serializers.BooleanField(required=False)


class TopicsOrgFilterFieldsResultSerializer(serializers.Serializer):
    fields = TopicsOrgFilterFieldSerializer(many=True)  # type: ignore[assignment]  # the API field is named fields, as Serializer's own


class TopicsOrgFilterFieldsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicsOrgFilterFieldsResultSerializer()
