from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agentcc.models import AgentccRequestLog
from agentcc.serializers.request_queries import GatewayRequestLogQuerySerializer
from agentcc.services.request_log_facts import (
    FACTS_KEY,
    agent_context_of,
    agent_recorded,
    error_fact_of,
    read_facts,
)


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


class _FactField(serializers.CharField):
    """One value the gateway recorded; null when the row has none."""

    def __init__(self, read, **kwargs):
        self._read = read
        super().__init__(source="metadata", read_only=True, allow_null=True, **kwargs)

    def to_representation(self, value):
        return self._read(value) or None


def _agent_field(name, **kwargs):
    return _FactField(
        lambda metadata: agent_context_of(metadata).get(name),
        **kwargs,
    )


def _error_field(name, **kwargs):
    return _FactField(lambda metadata: error_fact_of(metadata, name), **kwargs)


class _AgentRecordedField(serializers.BooleanField):
    def __init__(self, **kwargs):
        super().__init__(source="metadata", read_only=True, allow_null=True, **kwargs)

    def to_representation(self, value):
        return agent_recorded(value)


class _ErrorClassesField(serializers.ListField):
    def __init__(self, **kwargs):
        super().__init__(
            source="metadata", read_only=True, child=serializers.CharField(), **kwargs
        )

    def to_representation(self, value):
        return list(read_facts(value).get("error_classes") or [])


class RequestFactsSerializer(serializers.Serializer):
    """What the gateway recorded about a request, beside the caller's metadata.

    The facts are stored inside ``metadata`` (request_log_facts); they are
    answered as fields of their own and left out of ``metadata``, which stays
    the caller's and the gateway's plain key-value properties.
    """

    agent_recorded = _AgentRecordedField(
        help_text=(
            "true: the request's agent context is kept. false: it sent one before "
            "agent context was kept, so it is not recorded. null: the gateway "
            "marked none on it."
        )
    )
    agent_id = _agent_field("agent_id")
    agent_run_id = _agent_field(
        "run_id", help_text="The x-agentcc-run-id it came with."
    )
    agent_parent_run_id = _agent_field("parent_run_id")
    agent_root_run_id = _agent_field("root_run_id")
    agent_step = _agent_field("step")
    agent_workflow = _agent_field("workflow")
    agent_env = _agent_field("env")
    agent_framework = _agent_field("framework")
    error_category = _error_field(
        "error_category",
        help_text="Who stopped a failed request: denied, budget, rate_limit or provider.",
    )
    error_source = _error_field(
        "error_source",
        help_text="Whose words the error message is: gateway, provider or client.",
    )
    error_code = _error_field("error_code")
    error_classes = _ErrorClassesField(
        help_text="The classes its failed upstream attempts had, each once."
    )
    policy_variant = _FactField(
        lambda metadata: read_facts(metadata).get("policy_variant"),
        help_text="The routing policy variant that served it: stable or candidate.",
    )
    billing_mode = _FactField(
        lambda metadata: (
            metadata.get("billing_mode") if isinstance(metadata, dict) else None
        ),
        help_text="managed or byok, as the gateway stamped it.",
    )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        metadata = data.get("metadata")
        if isinstance(metadata, dict) and FACTS_KEY in metadata:
            data["metadata"] = {
                key: value for key, value in metadata.items() if key != FACTS_KEY
            }
        return data


REQUEST_FACT_FIELDS = [
    "agent_recorded",
    "agent_id",
    "agent_run_id",
    "agent_parent_run_id",
    "agent_root_run_id",
    "agent_step",
    "agent_workflow",
    "agent_env",
    "agent_framework",
    "error_category",
    "error_source",
    "error_code",
    "error_classes",
    "policy_variant",
    "billing_mode",
]


class RequestAgentContextSerializer(serializers.Serializer):
    """The agent context a request carried; only the fields it sent are present."""

    agent_id = serializers.CharField(required=False)
    agent_version = serializers.CharField(required=False)
    framework = serializers.CharField(required=False)
    run_id = serializers.CharField(required=False)
    parent_run_id = serializers.CharField(required=False)
    root_run_id = serializers.CharField(required=False)
    task_id = serializers.CharField(required=False)
    trace_id = serializers.CharField(required=False)
    workflow = serializers.CharField(required=False)
    step = serializers.CharField(required=False)
    step_source = serializers.CharField(required=False)
    turn = serializers.IntegerField(required=False)
    env = serializers.CharField(required=False)
    budget_scope = serializers.CharField(required=False)


class RequestRoutingContextSerializer(serializers.Serializer):
    policy_version = serializers.CharField(required=False)
    policy_variant = serializers.CharField(required=False)


class AgentccRequestLogSerializer(RequestFactsSerializer, serializers.ModelSerializer):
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
            # What the checks did and why, for the list of matched requests.
            "guardrail_results",
            "organization",
            "workspace",
            "created_at",
            *REQUEST_FACT_FIELDS,
        ]
        read_only_fields = fields


class AgentccRequestLogDetailSerializer(
    RequestFactsSerializer, serializers.ModelSerializer
):
    """Full serializer for detail views — includes request/response bodies."""

    cache_status = serializers.SerializerMethodField()
    cache_similarity = serializers.SerializerMethodField()
    agent = serializers.SerializerMethodField()
    routing = serializers.SerializerMethodField()

    @swagger_serializer_method(RequestAgentContextSerializer(allow_null=True))
    def get_agent(self, obj):
        return agent_context_of(obj.metadata) or None

    @swagger_serializer_method(RequestRoutingContextSerializer(allow_null=True))
    def get_routing(self, obj):
        facts = read_facts(obj.metadata)
        routing = {
            key: facts[key]
            for key in ("policy_version", "policy_variant")
            if key in facts
        }
        return routing or None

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
            *REQUEST_FACT_FIELDS,
            "agent",
            "routing",
        ]
        read_only_fields = fields


class AgentccRunSerializer(serializers.Serializer):
    """One agent run: the requests of the window that carried its run id."""

    run_id = serializers.CharField()
    agent_id = serializers.CharField(allow_null=True)
    workflow = serializers.CharField(allow_null=True)
    env = serializers.CharField(allow_null=True)
    parent_run_id = serializers.CharField(allow_null=True)
    steps = serializers.ListField(
        child=serializers.CharField(), help_text="In the order the run first used them."
    )
    models = serializers.ListField(
        child=serializers.CharField(), help_text="In the order the run first used them."
    )
    request_count = serializers.IntegerField()
    error_count = serializers.IntegerField()
    unpriced_request_count = serializers.IntegerField()
    total_cost = serializers.DecimalField(
        max_digits=18,
        decimal_places=6,
        allow_null=True,
        help_text="Of the priced requests; null when none has a price.",
    )
    total_tokens = serializers.IntegerField()
    first_request_at = serializers.DateTimeField()
    last_request_at = serializers.DateTimeField()
    duration_ms = serializers.IntegerField(
        help_text="From the first request's start to the last answer's end."
    )


class AgentccRunListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Runs in the window.")
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    unrecorded_request_count = serializers.IntegerField(
        help_text=(
            "Agent requests in the window stored before run ids were kept: they "
            "belong to no listed run."
        )
    )
    results = AgentccRunSerializer(many=True)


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
