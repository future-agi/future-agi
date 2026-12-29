"""The aggregate contract consumed by the Results Paths screen."""

from rest_framework import serializers


class RunPathsQuerySerializer(serializers.Serializer):
    compare = serializers.UUIDField(required=False)

    def to_internal_value(self, data):
        # DRF treats an optional blank HTML field as omitted.
        if data.get("compare") == "":
            raise serializers.ValidationError(
                {
                    "compare": "Must be a valid UUID.",
                }
            )
        return super().to_internal_value(data)


class PathStepSerializer(serializers.Serializer):
    name = serializers.CharField()
    repeat = serializers.IntegerField(min_value=1)
    failing_checks = serializers.DictField(
        child=serializers.IntegerField(min_value=0),
        required=False,
    )


class ExecutionPathSerializer(serializers.Serializer):
    id = serializers.CharField()
    key = serializers.CharField()
    steps = PathStepSerializer(many=True)
    attempts = serializers.IntegerField(min_value=0)
    failed = serializers.IntegerField(min_value=0)
    share = serializers.FloatField(min_value=0, max_value=1)
    fail_share = serializers.FloatField(min_value=0, max_value=1)
    example_rows = serializers.ListField(child=serializers.UUIDField(), max_length=6)
    example_labels = serializers.ListField(
        child=serializers.CharField(allow_null=True),
        max_length=6,
    )
    example_count = serializers.IntegerField(min_value=0)


class PathNodeSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    type = serializers.CharField()
    span_count = serializers.IntegerField(min_value=0)
    avg_latency_ms = serializers.FloatField(min_value=0)
    total_tokens = serializers.FloatField(min_value=0)
    total_cost = serializers.FloatField(min_value=0)
    error_count = serializers.IntegerField(min_value=0)
    trace_count = serializers.IntegerField(min_value=0)
    failing_checks = serializers.DictField(child=serializers.IntegerField(min_value=0))


class PathEdgeSerializer(serializers.Serializer):
    source = serializers.CharField()  # type: ignore[assignment]
    target = serializers.CharField()
    transition_count = serializers.IntegerField(min_value=0)
    avg_latency_ms = serializers.FloatField(min_value=0)
    total_tokens = serializers.FloatField(min_value=0)
    total_cost = serializers.FloatField(min_value=0)
    error_count = serializers.IntegerField(min_value=0)
    trace_count = serializers.IntegerField(min_value=0)
    is_self_loop = serializers.BooleanField()


class PathGraphSerializer(serializers.Serializer):
    nodes = PathNodeSerializer(many=True)
    edges = PathEdgeSerializer(many=True)
    path_edges = PathEdgeSerializer(many=True)


class PathAggregateSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    label = serializers.CharField(allow_null=True)  # type: ignore[assignment]
    scored = serializers.IntegerField(min_value=0)
    attempts = serializers.IntegerField(min_value=0)
    failed = serializers.IntegerField(min_value=0)
    node_source = serializers.ChoiceField(choices=["graph_nodes", "span_names"])
    paths = ExecutionPathSerializer(many=True)
    graph = PathGraphSerializer()


class RunPathsResultSerializer(PathAggregateSerializer):
    compare = PathAggregateSerializer(required=False)


class RunPathsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = RunPathsResultSerializer()
