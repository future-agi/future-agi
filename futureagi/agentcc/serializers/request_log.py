from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agentcc.models import AgentccRequestAttempt, AgentccRequestLog
from agentcc.serializers.request_queries import GatewayRequestLogQuerySerializer
from agentcc.services.request_log_facts import (
    FACTS_KEY,
    agent_context_of,
    agent_recorded,
    error_fact_of,
    read_facts,
)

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


# Keys of the detail's agent and routing blocks: the column that holds each.
_AGENT_COLUMNS = {
    "framework": "agent_framework",
    "agent_id": "agent_id",
    "agent_version": "agent_version",
    "run_id": "agent_run_id",
    "parent_run_id": "agent_parent_run_id",
    "root_run_id": "agent_root_run_id",
    "task_id": "agent_task_id",
    "workflow": "agent_workflow",
    "step": "agent_step",
    "step_source": "agent_step_source",
    "turn": "agent_turn",
    "env": "agent_env",
    "budget_scope": "budget_scope",
    "identity_source": "agent_identity_source",
}
_ROUTING_COLUMNS = {
    "policy_version": "policy_version",
    "policy_variant": "policy_variant",
    "catalog_snapshot_id": "catalog_snapshot_id",
    "auto_routed": "auto_routed",
}


# What the gateway recorded about a request is in the row's columns. A row that
# was stored before the columns has it only among the facts in its metadata
# (request_log_facts), so each reader below takes the column first.
def _recorded_columns(log, columns) -> dict:
    values = {key: getattr(log, column) for key, column in columns.items()}
    return {key: value for key, value in values.items() if value not in (None, "")}


def _agent_of(log) -> dict:
    return {
        **agent_context_of(log.metadata),
        **_recorded_columns(log, _AGENT_COLUMNS),
    }


def _routing_of(log) -> dict:
    facts = read_facts(log.metadata)
    kept = {
        key: facts[key] for key in ("policy_version", "policy_variant") if key in facts
    }
    return {**kept, **_recorded_columns(log, _ROUTING_COLUMNS)}


def _billing_mode_of(log) -> str | None:
    billing_mode = getattr(log, "billing_mode", None)
    if isinstance(billing_mode, str) and billing_mode:
        return billing_mode
    metadata = log.metadata if isinstance(log.metadata, dict) else {}
    value = metadata.get("billing_mode")
    return value if isinstance(value, str) else None


class _RecordedField(serializers.CharField):
    """One value the gateway recorded; null when the row has none."""

    def __init__(self, read, **kwargs):
        self._read = read
        super().__init__(source="*", read_only=True, allow_null=True, **kwargs)

    def to_representation(self, value):
        return self._read(value) or None


def _agent_field(name, **kwargs):
    return _RecordedField(lambda log: _agent_of(log).get(name), **kwargs)


def _error_field(name, **kwargs):
    return _RecordedField(
        lambda log: getattr(log, name) or error_fact_of(log.metadata, name), **kwargs
    )


class _AgentRecordedField(serializers.BooleanField):
    def __init__(self, **kwargs):
        super().__init__(source="*", read_only=True, allow_null=True, **kwargs)

    def to_representation(self, value):
        return True if _agent_of(value) else agent_recorded(value.metadata)


class _ErrorClassesField(serializers.ListField):
    def __init__(self, **kwargs):
        super().__init__(
            source="metadata", read_only=True, child=serializers.CharField(), **kwargs
        )

    def to_representation(self, value):
        return list(read_facts(value).get("error_classes") or [])


class RequestFactsSerializer(serializers.Serializer):
    """What the gateway recorded about a request, beside the caller's metadata.

    The facts that are stored inside ``metadata`` (request_log_facts) are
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
    policy_version = _RecordedField(lambda log: _routing_of(log).get("policy_version"))
    policy_variant = _RecordedField(
        lambda log: _routing_of(log).get("policy_variant"),
        help_text="The routing policy variant that served it: stable or candidate.",
    )
    billing_mode = _RecordedField(
        _billing_mode_of, help_text="managed or byok, as the gateway stamped it."
    )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        metadata = data.get("metadata")
        if isinstance(metadata, dict) and FACTS_KEY in metadata:
            data["metadata"] = {
                key: value for key, value in metadata.items() if key != FACTS_KEY
            }
        return data


# What the gateway recorded, returned by the list and the detail beside the
# error fields. A row stored before log entry v2 has null in each
# (attempt_count keeps its default of 1, error_classes is empty) unless its
# metadata holds the value.
V2_LIST_FIELDS = (
    "agent_recorded",
    "error_classes",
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
            # What the checks did and why, for the list of matched requests.
            "guardrail_results",
            "organization",
            "workspace",
            "created_at",
            # What the request explorer lists and filters on.
            *V2_LIST_FIELDS,
        ]
        read_only_fields = fields


class AgentccRequestBillingSerializer(serializers.Serializer):
    """How a request was billed."""

    mode = _RecordedField(_billing_mode_of)
    credential_type = serializers.CharField(allow_null=True)
    billed = serializers.DecimalField(source="cost", max_digits=12, decimal_places=6)
    cost_source = serializers.CharField(allow_null=True)
    usage_estimated = serializers.BooleanField(allow_null=True)


class AgentccRequestAgentSerializer(serializers.Serializer):
    """The agent context a request carried; only the fields it had are present."""

    framework = serializers.CharField(required=False)
    agent_id = serializers.CharField(required=False)
    agent_version = serializers.CharField(required=False)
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
    identity_source = serializers.CharField(required=False)


class AgentccRequestRoutingSerializer(serializers.Serializer):
    """The routing policy and catalog a request was decided under; only the
    fields the gateway reported are present."""

    policy_version = serializers.CharField(required=False)
    policy_variant = serializers.CharField(required=False)
    catalog_snapshot_id = serializers.CharField(required=False)
    auto_routed = serializers.BooleanField(required=False)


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


class AgentccRequestLogDetailSerializer(
    RequestFactsSerializer, serializers.ModelSerializer
):
    """Full serializer for detail views — includes request/response bodies,
    the attempts in order, and the billing, agent and routing blocks."""

    cache_status = serializers.SerializerMethodField()
    cache_similarity = serializers.SerializerMethodField()
    attempts = serializers.SerializerMethodField()
    billing = AgentccRequestBillingSerializer(source="*", read_only=True)
    # Null when the request had none, or it was stored before they were kept.
    agent = serializers.SerializerMethodField()
    routing = serializers.SerializerMethodField()

    @swagger_serializer_method(AgentccRequestAgentSerializer(allow_null=True))
    def get_agent(self, obj):
        return _agent_of(obj) or None

    @swagger_serializer_method(AgentccRequestRoutingSerializer(allow_null=True))
    def get_routing(self, obj):
        return _routing_of(obj) or None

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
