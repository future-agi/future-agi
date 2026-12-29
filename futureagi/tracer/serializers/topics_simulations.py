"""Request and response shapes of GET /tracer/topics/simulations/: what
Simulate found when it tried each topic's fix."""

from rest_framework import serializers

LENS_CHARS = 64


class TopicSimulationsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=LENS_CHARS, required=False, default="want")


class TopicSimulationSerializer(serializers.Serializer):
    topic_id = serializers.UUIDField()
    # The target cases' pass rate with the winning change, and before it (0-1).
    with_fix = serializers.FloatField(min_value=0, max_value=1)
    was = serializers.FloatField(min_value=0, max_value=1)
    # How many target cases the run compared; null when it did not say.
    cases = serializers.IntegerField(allow_null=True)
    # The sessions those cases came from, and how many of them the topic holds.
    tried = serializers.IntegerField()
    held = serializers.IntegerField()
    # The other topic whose sessions they were, by name; null for a topic's own.
    through = serializers.CharField(allow_null=True)
    finished_at = serializers.DateTimeField()
    fix_run_id = serializers.UUIDField()
    environment_id = serializers.UUIDField()


class TopicSimulationsSerializer(serializers.Serializer):
    lens = serializers.CharField()
    results = TopicSimulationSerializer(many=True)


class TopicSimulationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSimulationsSerializer()


__all__ = [
    "TopicSimulationsQuerySerializer",
    "TopicSimulationsResponseSerializer",
]
