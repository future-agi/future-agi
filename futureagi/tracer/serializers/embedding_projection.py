from datetime import timedelta

from rest_framework import serializers

MAX_WINDOW = timedelta(days=90)


class EmbeddingProjectionQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    start_date = serializers.DateTimeField()
    end_date = serializers.DateTimeField()

    def validate(self, attrs):
        if attrs["start_date"] >= attrs["end_date"]:
            raise serializers.ValidationError("start_date must be before end_date.")
        if attrs["end_date"] - attrs["start_date"] > MAX_WINDOW:
            raise serializers.ValidationError("The window can span at most 90 days.")
        return attrs


class EmbeddingProjectionPointSerializer(serializers.Serializer):
    trace_id = serializers.CharField()
    x = serializers.FloatField()
    y = serializers.FloatField()
    cluster_id = serializers.CharField(allow_null=True)
    has_issues = serializers.BooleanField()
    eval_score = serializers.FloatField(allow_null=True)


class EmbeddingProjectionSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["pending", "ready", "failed", "busy"])
    stale = serializers.BooleanField(default=False)
    method = serializers.CharField()
    sample_size = serializers.IntegerField()
    sample_limit = serializers.IntegerField()
    points = EmbeddingProjectionPointSerializer(many=True)


class EmbeddingProjectionApiResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EmbeddingProjectionSerializer()
