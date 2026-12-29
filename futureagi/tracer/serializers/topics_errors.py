"""E16 GET /tracer/topics/<topic_id>/errors/: how many of a topic's sessions
carried an error, whether it fails silently, and the Error Feed issue most of
those errors fall into."""

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=93)


class TopicErrorsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Defaults: end now, start seven days before end.
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)

    def validate(self, attrs):
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError("Start must be before end.")
        if end - start > MAX_WINDOW:
            raise serializers.ValidationError("Pick a range of 3 months or less.")
        attrs["start"] = start
        attrs["end"] = end
        return attrs


class TopicErrorsSerializer(serializers.Serializer):
    sessions = serializers.IntegerField()
    sessions_with_errors = serializers.IntegerField()
    silent = serializers.BooleanField()
    # The Error Feed issue page, or null when none holds these errors.
    error_feed_url = serializers.CharField(allow_null=True)


class TopicErrorsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicErrorsSerializer()
