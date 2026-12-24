from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agentcc.models import AgentccRequestAttempt, AgentccRequestLog
from agentcc.serializers.request_queries import GatewayRequestLogQuerySerializer

# Landed cost is what a managed request cost FutureAGI, upstream and card fees
# included. It is never returned to customers.
STAFF_ONLY_ATTEMPT_FIELDS = (
    "landed_cost_micros",
    "upstream_fee_bps",
    "processing_fee_bps",
)


def _is_staff(context):
    user = getattr(context.get("request"), "user", None)
    return bool(getattr(user, "is_staff", False))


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


# Log entry v2 columns returned by the list and the detail. Each is NULL on a
# row stored before log entry v2 (attempt_count keeps its default of 1).
V2_LIST_FIELDS = (
    "generation_id",
    "attempt_count",
    "billing_mode",
    "credential_type",
    "cost_source",
    "usage_estimated",
    "agent_framework",
    "agent_id",
    "agent_run_id",
    "agent_parent_run_id",
    "agent_root_run_id",
    "agent_workflow",
    "agent_step",
    "agent_env",
    "policy_version",
    "policy_variant",
    "auto_routed",
)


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
            "error_code",
            "error_source",
            "error_category",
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
            # Log entry v2 columns the request explorer lists and filters on.
            *V2_LIST_FIELDS,
        ]
        read_only_fields = fields


class AgentccRequestBillingSerializer(serializers.Serializer):
    """How a request was billed."""

    mode = serializers.CharField(source="billing_mode", allow_null=True)
    credential_type = serializers.CharField(allow_null=True)
    billed = serializers.DecimalField(source="cost", max_digits=12, decimal_places=6)
    cost_source = serializers.CharField(allow_null=True)
    usage_estimated = serializers.BooleanField(allow_null=True)


class AgentccRequestAgentSerializer(serializers.Serializer):
    """The agent context a request carried."""

    framework = serializers.CharField(source="agent_framework", allow_null=True)
    agent_id = serializers.CharField(allow_null=True)
    agent_version = serializers.CharField(allow_null=True)
    run_id = serializers.CharField(source="agent_run_id", allow_null=True)
    parent_run_id = serializers.CharField(source="agent_parent_run_id", allow_null=True)
    root_run_id = serializers.CharField(source="agent_root_run_id", allow_null=True)
    task_id = serializers.CharField(source="agent_task_id", allow_null=True)
    workflow = serializers.CharField(source="agent_workflow", allow_null=True)
    step = serializers.CharField(source="agent_step", allow_null=True)
    step_source = serializers.CharField(source="agent_step_source", allow_null=True)
    turn = serializers.IntegerField(source="agent_turn", allow_null=True)
    env = serializers.CharField(source="agent_env", allow_null=True)
    budget_scope = serializers.CharField(allow_null=True)
    identity_source = serializers.CharField(
        source="agent_identity_source", allow_null=True
    )


class AgentccRequestRoutingSerializer(serializers.Serializer):
    """The routing policy and catalog a request was decided under."""

    policy_version = serializers.CharField(allow_null=True)
    policy_variant = serializers.CharField(allow_null=True)
    catalog_snapshot_id = serializers.CharField(allow_null=True)
    auto_routed = serializers.BooleanField(allow_null=True)


class AgentccRequestAttemptSerializer(serializers.ModelSerializer):
    """One upstream attempt; landed cost is staff-only."""

    class Meta:
        model = AgentccRequestAttempt
        fields = [
            "attempt_id",
            "index",
            "kind",
            "reason",
            "provider",
            "model",
            "endpoint_id",
            "upstream_provider",
            "served_upstream_provider",
            "upstream_key_id",
            "credential_type",
            "status_code",
            "outcome",
            "error_class",
            "error_origin",
            "error_message",
            "started_at",
            "latency_ms",
            "ttfb_ms",
            "prompt_tokens",
            "completion_tokens",
            "cached_tokens",
            "cache_write_tokens",
            "reasoning_tokens",
            "upstream_cost_micros",
            "billed_cost_micros",
            *STAFF_ONLY_ATTEMPT_FIELDS,
            "cost_source",
            "usage_estimated",
            "billable",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not _is_staff(self.context):
            for field in STAFF_ONLY_ATTEMPT_FIELDS:
                data.pop(field, None)
        return data


class AgentccRequestLogDetailSerializer(serializers.ModelSerializer):
    """Full serializer for detail views — includes request/response bodies,
    the attempts in order, and the billing, agent and routing blocks."""

    cache_status = serializers.SerializerMethodField()
    cache_similarity = serializers.SerializerMethodField()
    attempts = serializers.SerializerMethodField()
    billing = AgentccRequestBillingSerializer(source="*", read_only=True)
    agent = AgentccRequestAgentSerializer(source="*", read_only=True)
    routing = AgentccRequestRoutingSerializer(source="*", read_only=True)

    def get_cache_status(self, obj) -> str | None:
        return _extract_cache_status(obj)

    def get_cache_similarity(self, obj) -> float | None:
        return _extract_cache_similarity(obj)

    @staticmethod
    def get_attempts_queryset(log):
        """The log's attempts, matched on (organization, request_id), by index."""
        if not log.request_id:
            return AgentccRequestAttempt.objects.none()
        return AgentccRequestAttempt.objects.filter(
            organization_id=log.organization_id, request_id=log.request_id
        ).order_by("index", "attempt_id")

    @swagger_serializer_method(
        serializer_or_field=AgentccRequestAttemptSerializer(many=True)
    )
    def get_attempts(self, obj):
        return AgentccRequestAttemptSerializer(
            self.get_attempts_queryset(obj), many=True, context=self.context
        ).data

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
            "error_code",
            "error_source",
            "error_category",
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
            *V2_LIST_FIELDS,
            "cached_tokens",
            "cache_write_tokens",
            "reasoning_tokens",
            "served_upstream_provider",
            "content_mode",
            "app_title",
            "app_referer",
            "end_user",
            "tags",
            "attempts",
            "billing",
            "agent",
            "routing",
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


class AgentccRequestVolumeQuerySerializer(GatewayRequestLogQuerySerializer):
    """Query parameters for the request-log volume strip.

    The strip counts the rows the list would show, so it takes every list
    filter (the view applies them through the same queryset), plus its own
    window, bucket size and zone.
    """

    error_category = serializers.CharField(
        required=False,
        help_text="Comma-separated error categories to count, as in the Errors view.",
    )

    start = serializers.DateTimeField(
        required=False, help_text="Window start; 24 hours before end by default."
    )
    end = serializers.DateTimeField(
        required=False, help_text="Window end; now by default."
    )
    granularity = serializers.ChoiceField(
        required=False,
        choices=["minute", "hour", "day", "week", "month"],
        help_text="Bucket size; hour by default.",
    )
    tz = serializers.CharField(
        required=False,
        max_length=64,
        help_text="IANA zone day buckets start in (the viewer's); UTC by default.",
    )


class AgentccRequestVolumePointSerializer(serializers.Serializer):
    bucket = serializers.DateTimeField()
    request_count = serializers.IntegerField()
    error_count = serializers.IntegerField(
        help_text=(
            "Errors in the bucket. A request the gateway refused is in "
            "refused_count, not here."
        )
    )
    refused_count = serializers.IntegerField(
        help_text=(
            "Requests the gateway refused (error_category denied, budget or "
            "rate_limit): their own bucket, never an error."
        )
    )


class AgentccRequestVolumeSerializer(serializers.Serializer):
    granularity = serializers.CharField()
    time_zone = serializers.CharField(
        help_text="The zone day buckets start in: the tz asked for, or UTC."
    )
    series = AgentccRequestVolumePointSerializer(many=True)


class AgentccRequestVolumeResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccRequestVolumeSerializer()
