from rest_framework import serializers


class TraceToGraphRequestSerializer(serializers.Serializer):
    trace_id = serializers.UUIDField()
    # The drawer's project. A trace id can be held by several projects; without
    # it the newest copy in the caller's projects wins, as in trace detail.
    project_id = serializers.UUIDField(required=False)


class TraceToGraphResultSerializer(serializers.Serializer):
    graph_id = serializers.UUIDField()
    version_id = serializers.UUIDField()


class TraceToGraphResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TraceToGraphResultSerializer()
