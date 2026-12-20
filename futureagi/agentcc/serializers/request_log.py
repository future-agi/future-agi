from rest_framework import serializers

from agentcc.models import AgentccRequestLog


def _extract_cache_status(obj) -> str | None:
    meta = getattr(obj, "metadata", None)
    if isinstance(meta, dict):
        val = meta.get("cache_status")
        if isinstance(val, str) and val:
            return val
    return None


def _extract_cache_similarity(obj) -> float | None:
    meta = getattr(obj, "metadata", None)
    if isinstance(meta, dict):
        raw = meta.get("cache_similarity")
        if raw is not None and raw != "":
            try:
                return float(raw)
            except (TypeError, ValueError):
                return None
    return None


class AgentccRequestLogSerializer(serializers.ModelSerializer):
    """Lightweight serializer for list views — excludes large body fields."""

    cache_status = serializers.SerializerMethodField()
    cache_similarity = serializers.SerializerMethodField()

    def get_cache_status(self, obj) -> str | None:
        return _extract_cache_status(obj)

    def get_cache_similarity(self, obj) -> float | None:
        return _extract_cache_similarity(obj)

    class Meta:
        model = AgentccRequestLog
        fields = [
            "id",
            "request_id",
            "model",
            "provider",
            "resolved_model",
            "latency_ms",
            "started_at",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cost",
            "status_code",
            "is_stream",
            "is_error",
            "error_message",
            "cache_hit",
            "cache_status",
            "cache_similarity",
            "fallback_used",
            "guardrail_triggered",
            "api_key_id",
            "user_id",
            "session_id",
            "routing_strategy",
            "metadata",
            "organization",
            "workspace",
            "created_at",
        ]
        read_only_fields = fields


class AgentccRequestLogDetailSerializer(serializers.ModelSerializer):
    """Full serializer for detail views — includes request/response bodies."""

    cache_status = serializers.SerializerMethodField()
    cache_similarity = serializers.SerializerMethodField()

    def get_cache_status(self, obj) -> str | None:
        return _extract_cache_status(obj)

    def get_cache_similarity(self, obj) -> float | None:
        return _extract_cache_similarity(obj)

    class Meta:
        model = AgentccRequestLog
        fields = [
            "id",
            "request_id",
            "model",
            "provider",
            "resolved_model",
            "latency_ms",
            "started_at",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cost",
            "status_code",
            "is_stream",
            "is_error",
            "error_message",
            "cache_hit",
            "cache_status",
            "cache_similarity",
            "fallback_used",
            "guardrail_triggered",
            "api_key_id",
            "user_id",
            "session_id",
            "routing_strategy",
            "metadata",
            "request_body",
            "response_body",
            "request_headers",
            "response_headers",
            "guardrail_results",
            "organization",
            "workspace",
            "created_at",
        ]
        read_only_fields = fields


class AgentccSessionSerializer(serializers.Serializer):
    """Serializer for session aggregation results."""

    session_id = serializers.CharField()
    request_count = serializers.IntegerField()
    priced_request_count = serializers.IntegerField(default=0)
    unpriced_request_count = serializers.IntegerField(default=0)
    total_cost = serializers.DecimalField(
        max_digits=12, decimal_places=6, allow_null=True
    )
    total_tokens = serializers.IntegerField()
    avg_latency = serializers.FloatField()
    first_request_at = serializers.DateTimeField()
    last_request_at = serializers.DateTimeField()
    error_count = serializers.IntegerField()
    models = serializers.ListField(child=serializers.CharField())
    providers = serializers.ListField(child=serializers.CharField())


class AgentccRequestLogMetadataValuesSerializer(serializers.Serializer):
    """Filter options observed in recent gateway request logs."""

    provider = serializers.ListField(child=serializers.CharField())
    model = serializers.ListField(child=serializers.CharField())
    application = serializers.ListField(child=serializers.CharField())
    service = serializers.ListField(child=serializers.CharField())
    tags = serializers.ListField(
        child=serializers.CharField(),
        help_text="key:value pairs, for keys declared as custom properties.",
    )


class AgentccRequestLogMetadataValuesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccRequestLogMetadataValuesSerializer()
