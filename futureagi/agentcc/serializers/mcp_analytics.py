"""OpenAPI serializers for AgentCC MCP analytics endpoints."""

from rest_framework import serializers

from tfc.utils.api_serializers import ApiErrorObjectSerializer


class MCPAnalyticsQuerySerializer(serializers.Serializer):
    range = serializers.CharField(
        required=False,
        default="7d",
        help_text="Time window: one of 24h, 7d, 30d.",
    )
    scope = serializers.CharField(
        required=False,
        default="all",
        help_text="Credential scope filter: one of all, personal, workspace.",
    )
    connector_id = serializers.CharField(required=False, allow_blank=True)
    server_id = serializers.CharField(required=False, allow_blank=True)
    api_key_id = serializers.CharField(required=False, allow_blank=True)
    user_id = serializers.CharField(required=False, allow_blank=True)
    gateway_id = serializers.CharField(required=False, allow_blank=True)


class MCPAnalyticsSummarySerializer(serializers.Serializer):
    total_calls = serializers.IntegerField()
    success_rate = serializers.FloatField()
    p50_latency_ms = serializers.IntegerField()
    p95_latency_ms = serializers.IntegerField()
    guardrail_blocks = serializers.IntegerField()
    errors = serializers.IntegerField()  # type: ignore[assignment]
    error_count = serializers.IntegerField()
    unique_users = serializers.IntegerField()
    unique_api_keys = serializers.IntegerField()
    active_connectors = serializers.IntegerField()
    estimated_spend_usd = serializers.FloatField()
    byo_calls = serializers.IntegerField()
    managed_oauth_calls = serializers.IntegerField()


class MCPAnalyticsBucketSerializer(serializers.Serializer):
    ts = serializers.CharField(allow_null=True)
    label = serializers.CharField()  # type: ignore[assignment]
    total_calls = serializers.IntegerField()
    success_calls = serializers.IntegerField()
    errors = serializers.IntegerField()  # type: ignore[assignment]
    guardrail_blocks = serializers.IntegerField()
    p50_latency_ms = serializers.IntegerField()
    p95_latency_ms = serializers.IntegerField()


class MCPAnalyticsAppSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    scope = serializers.CharField()
    calls = serializers.IntegerField()
    success_rate = serializers.FloatField()
    p50_latency_ms = serializers.IntegerField()
    p95_latency_ms = serializers.IntegerField()
    guardrail_blocks = serializers.IntegerField()
    errors = serializers.IntegerField()  # type: ignore[assignment]
    top_tool = serializers.CharField(allow_blank=True)
    unique_users = serializers.IntegerField()
    unique_api_keys = serializers.IntegerField()


class MCPAnalyticsClientSerializer(serializers.Serializer):
    client_id = serializers.CharField()
    name = serializers.CharField()
    calls = serializers.IntegerField()
    success_rate = serializers.FloatField()
    errors = serializers.IntegerField()  # type: ignore[assignment]
    guardrail_blocks = serializers.IntegerField()
    p50_latency_ms = serializers.IntegerField()
    p95_latency_ms = serializers.IntegerField()


class MCPAnalyticsUserSerializer(serializers.Serializer):
    user_id = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    display_name = serializers.CharField(allow_blank=True)
    calls = serializers.IntegerField()
    success_rate = serializers.FloatField()
    errors = serializers.IntegerField()  # type: ignore[assignment]
    guardrail_blocks = serializers.IntegerField()
    top_connector = serializers.CharField(allow_blank=True)
    top_tool = serializers.CharField(allow_blank=True)
    last_called_at = serializers.CharField(allow_null=True, allow_blank=True)


class MCPAnalyticsApiKeySerializer(serializers.Serializer):
    api_key_id = serializers.CharField()
    key_name = serializers.CharField(allow_blank=True)
    key_prefix = serializers.CharField(allow_blank=True)
    calls = serializers.IntegerField()
    success_rate = serializers.FloatField()
    errors = serializers.IntegerField()  # type: ignore[assignment]
    guardrail_blocks = serializers.IntegerField()
    top_connector = serializers.CharField(allow_blank=True)
    top_tool = serializers.CharField(allow_blank=True)
    last_called_at = serializers.CharField(allow_null=True, allow_blank=True)


class MCPAnalyticsRecentCallSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    created_at = serializers.CharField(allow_null=True, allow_blank=True)
    connector_id = serializers.CharField()
    connector_name = serializers.CharField()
    tool_name = serializers.CharField(allow_blank=True)
    api_key_id = serializers.CharField(allow_blank=True)
    api_key_name = serializers.CharField(allow_blank=True)
    user_id = serializers.CharField(allow_blank=True)
    user_email = serializers.CharField(allow_blank=True)
    status = serializers.CharField()
    decision = serializers.CharField()
    latency_ms = serializers.IntegerField()
    error_code = serializers.CharField(allow_blank=True)


class MCPAnalyticsResponseSerializer(serializers.Serializer):
    source = serializers.CharField()  # type: ignore[assignment]
    range = serializers.CharField()
    scope = serializers.CharField()
    gateway_id = serializers.CharField(required=False, allow_blank=True)
    summary = MCPAnalyticsSummarySerializer()
    buckets = MCPAnalyticsBucketSerializer(many=True)
    apps = MCPAnalyticsAppSerializer(many=True)
    top_apps = MCPAnalyticsAppSerializer(many=True)
    top_clients = MCPAnalyticsClientSerializer(many=True)
    by_user = MCPAnalyticsUserSerializer(many=True)
    by_api_key = MCPAnalyticsApiKeySerializer(many=True)
    recent_calls = MCPAnalyticsRecentCallSerializer(many=True)


class MCPAnalyticsErrorResponseSerializer(serializers.Serializer):
    type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    code = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    detail = serializers.CharField(required=True, allow_blank=True)
    error = ApiErrorObjectSerializer(required=False)
