from rest_framework import serializers


class MCPUsageTimelineSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField()
    call_count = serializers.IntegerField()
    error_count = serializers.IntegerField(default=0)
    rate_limited_count = serializers.IntegerField(default=0)
    avg_latency_ms = serializers.FloatField(default=0.0)


class MCPUsageSummarySerializer(serializers.Serializer):
    total_calls = serializers.IntegerField()
    total_sessions = serializers.IntegerField()
    avg_latency_ms = serializers.FloatField()
    p50_latency_ms = serializers.FloatField()
    p95_latency_ms = serializers.FloatField()
    error_count = serializers.IntegerField()
    error_rate = serializers.FloatField()
    rate_limited_count = serializers.IntegerField(default=0)
    active_sessions = serializers.IntegerField()
    buckets = MCPUsageTimelineSerializer(many=True)


class MCPUsageToolBreakdownSerializer(serializers.Serializer):
    tool_name = serializers.CharField()
    call_count = serializers.IntegerField()
    avg_latency_ms = serializers.FloatField()
    error_rate = serializers.FloatField()
    rate_limited_count = serializers.IntegerField(default=0)
