from decimal import Decimal, InvalidOperation

from rest_framework import serializers

from agentcc.serializers.cap_contract import AdmissionCapsPatchField
from agentcc.trace_content import DISCLOSURE
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    EmptyRequestSerializer,
    StrictInputSerializer,
)
from tfc.utils.serializer_fields import JsonValueField

API_FORMAT_HELP_TEXT = (
    "Gateway protocol adapter name. This intentionally remains a string because "
    "self-hosted/custom providers may register adapters outside the built-in "
    "openai/anthropic/gemini/google set."
)
PROVIDER_KEY_HELP_TEXT = "Provider key/name used by the gateway, not a database UUID."

# Keep response wrappers explicit even when the envelope is just status/result:
# the generated OpenAPI component names stay stable and each endpoint owns its
# result schema without hiding contracts behind serializer factories.


class AgentccErrorResponseSerializer(ApiErrorResponseSerializer):
    """Named AgentCC error envelope.

    The common base defines type, code, attr, details, and legacy message/error
    fields; this subclass keeps a stable AgentccErrorResponse OpenAPI component.
    """


class AgentccEmptyRequestSerializer(EmptyRequestSerializer):
    """No-body AgentCC action request; rejects any submitted body fields."""


LAST_HEALTH_CHECK_HELP_TEXT = (
    "When a member of the org last ran Check Health (ISO 8601), or null when "
    "no check is recorded."
)
LAST_HEALTH_CHECK_STATUS_HELP_TEXT = (
    "What the org's last health check found: healthy or unreachable."
)
DELEGATED_PLAYGROUND_AVAILABLE_HELP_TEXT = (
    "Whether this deployment runs console test requests (model Try it and "
    "Guardrail test). When false, test-playground and test-playground-stream "
    "refuse with 409 feature_unavailable_733 before any gateway call."
)
DELEGATED_BATCH_AVAILABLE_HELP_TEXT = (
    "Whether this deployment accepts console batch submissions. When false, "
    "submit-batch refuses with 409 feature_unavailable_733 before any gateway "
    "call; opening and cancelling an existing batch are unaffected."
)


class GatewaySummaryResultSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    base_url = serializers.URLField(allow_blank=True)
    status = serializers.CharField()
    last_health_check = serializers.DateTimeField(
        help_text=(
            "Completion time of this request's live health probe, including "
            "unreachable results."
        )
    )
    provider_count = serializers.IntegerField(required=False)
    model_count = serializers.IntegerField(required=False)
    last_health_check = serializers.DateTimeField(
        required=False, allow_null=True, help_text=LAST_HEALTH_CHECK_HELP_TEXT
    )
    last_health_check_status = serializers.CharField(
        required=False, allow_null=True, help_text=LAST_HEALTH_CHECK_STATUS_HELP_TEXT
    )
    delegated_playground_available = serializers.BooleanField(
        required=False, help_text=DELEGATED_PLAYGROUND_AVAILABLE_HELP_TEXT
    )
    delegated_batch_available = serializers.BooleanField(
        required=False, help_text=DELEGATED_BATCH_AVAILABLE_HELP_TEXT
    )


class GatewayDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewaySummaryResultSerializer()


class AgentccListResultResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.ListField(child=serializers.JSONField())


class AgentccDecisionModelPricingSerializer(serializers.Serializer):
    input_per_mtok = serializers.FloatField(help_text="USD per million input tokens.")
    output_per_mtok = serializers.FloatField(help_text="USD per million output tokens.")


class AgentccDecisionModelSerializer(serializers.Serializer):
    id = serializers.CharField()
    object = serializers.CharField()
    provider = serializers.CharField(help_text=PROVIDER_KEY_HELP_TEXT)
    format = serializers.CharField()
    pricing = AgentccDecisionModelPricingSerializer(
        required=False,
        help_text="Absent when the gateway has no price for the model.",
    )


class AgentccDecisionModelListSerializer(serializers.Serializer):
    object = serializers.CharField()
    data = AgentccDecisionModelSerializer(many=True)


class AgentccDecisionModelListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccDecisionModelListSerializer()


class GatewayListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewaySummaryResultSerializer(many=True)


class GatewayConfiguredProviderSerializer(serializers.Serializer):
    name = serializers.CharField()
    display_name = serializers.CharField(required=False, allow_blank=True)
    models = serializers.ListField(child=serializers.JSONField(), required=False)
    status = serializers.CharField(required=False, allow_blank=True)


class GatewayConfiguredProvidersSerializer(serializers.Serializer):
    providers = GatewayConfiguredProviderSerializer(many=True)


class GatewayHealthResultSerializer(serializers.Serializer):
    status = serializers.CharField()
    last_health_check = serializers.DateTimeField(
        help_text="Completion time of this request's live health probe."
    )
    health = serializers.JSONField(required=False)
    providers = GatewayConfiguredProvidersSerializer()
    provider_count = serializers.IntegerField()
    model_count = serializers.IntegerField()
    org_configs_pushed = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether this check re-pushed every org's config to the gateway. "
            "Only an Owner or Admin's check does, at most once per 5 minutes."
        ),
    )
    last_health_check = serializers.DateTimeField(
        required=False, allow_null=True, help_text=LAST_HEALTH_CHECK_HELP_TEXT
    )
    last_health_check_status = serializers.CharField(
        required=False, allow_null=True, help_text=LAST_HEALTH_CHECK_STATUS_HELP_TEXT
    )


class GatewayHealthResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayHealthResultSerializer()


class GatewayHealthErrorResultSerializer(serializers.Serializer):
    """Legacy string error or the typed result of a failed live probe."""

    status = serializers.ChoiceField(choices=["unreachable"])
    error = serializers.CharField(allow_blank=True)
    last_health_check = serializers.DateTimeField(
        help_text="Completion time of this request's failed live health probe."
    )

    def to_internal_value(self, data):
        if isinstance(data, str):
            return data
        return super().to_internal_value(data)

    def to_representation(self, instance):
        if isinstance(instance, str):
            return instance
        return super().to_representation(instance)

    class Meta:
        swagger_schema_fields = {"x-string-or-object": True}


class GatewayHealthErrorResponseSerializer(AgentccErrorResponseSerializer):
    result = GatewayHealthErrorResultSerializer()

    class Meta:
        swagger_schema_fields = {
            "description": (
                "Failed probes return a result object with status (unreachable), "
                "error, and last_health_check (ISO 8601 completion time). Request "
                "validation and other errors return a string result without a "
                "probe timestamp."
            )
        }


class GatewayConfigProviderSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField()
    base_url = serializers.CharField(allow_blank=True, allow_null=True)
    api_format = serializers.CharField(
        allow_blank=True,
        allow_null=True,
        help_text=API_FORMAT_HELP_TEXT,
    )
    api_path_prefix = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    models = serializers.ListField(child=serializers.JSONField())
    dropped_model_count = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "How many saved model IDs this read leaves out because they match "
            "the provider's credential. A count only; the IDs are not shown."
        ),
    )
    is_active = serializers.BooleanField()
    default_timeout = serializers.IntegerField(allow_null=True)
    max_concurrent = serializers.IntegerField(allow_null=True)
    conn_pool_size = serializers.IntegerField(allow_null=True)


class GatewayStatusSerializer(serializers.Serializer):
    status = serializers.CharField()
    config_read = serializers.ChoiceField(
        choices=["ok", "failed"],
        required=False,
        help_text=(
            "Whether this read got the gateway's GET /-/config: ok, or failed "
            "(unreachable, an error, or not an object). When failed, the "
            "gateway's blocks (org_sections_enforced and the rest) are absent."
        ),
    )


# The blocks of the gateway's GET /-/config the config action passes through
# unchanged (NG-30, contracts K8 and K2). A block the gateway does not report
# is absent from the result.
# Restored from c2.5 candidate 69c68d83 (c2.6 union fidelity repair: the dev-side contracts.py dropped these while views still import them).
class GatewayServerSettingsSerializer(serializers.Serializer):
    host = serializers.CharField(required=False, allow_blank=True)
    port = serializers.IntegerField(required=False)
    read_timeout_ms = serializers.IntegerField(required=False)
    write_timeout_ms = serializers.IntegerField(required=False)
    idle_timeout_ms = serializers.IntegerField(required=False)
    max_request_timeout_ms = serializers.IntegerField(required=False)


class GatewayLoggingSettingsSerializer(serializers.Serializer):
    level = serializers.CharField(required=False, allow_blank=True)
    request_logging = serializers.BooleanField(required=False)
    include_bodies = serializers.BooleanField(required=False)
    content_mode = serializers.CharField(required=False, allow_blank=True)


class GatewayGuardrailPipelineSerializer(serializers.Serializer):
    """How the gateway node runs an organization's guardrail checks (GET
    /-/config guardrail_pipeline). An org's own saved fail_open and
    pipeline_mode decide for its checks; the push sends fail_open false for an
    org that never saved it, so only an unsaved pipeline_mode follows this
    node."""

    enabled = serializers.BooleanField(
        help_text="guardrails.enabled on the node: without it no org check runs."
    )
    fail_open = serializers.BooleanField(
        help_text=(
            "The node's guardrails.fail_open: an org check that errors or "
            "times out lets the request through when true."
        )
    )
    mode = serializers.CharField(
        help_text=(
            "sequential: org checks run in turn and the first block stops the rest."
        )
    )


class GatewayBatchSettingsSerializer(serializers.Serializer):
    storage = serializers.CharField(
        required=False, help_text="Where batches live: memory (the node's)."
    )
    default_max_concurrency = serializers.IntegerField(
        required=False,
        help_text="The concurrency a submission that sets none runs at.",
    )
    max_body_bytes = serializers.IntegerField(
        required=False, help_text="The largest submit body the gateway reads."
    )


class GatewayConfigResultSerializer(serializers.Serializer):
    id = serializers.UUIDField(required=False)
    organization = serializers.UUIDField(required=False)
    version = serializers.IntegerField(required=False)
    guardrails = serializers.JSONField(required=False)
    routing = serializers.JSONField(required=False)
    cache = serializers.JSONField(required=False)
    rate_limiting = serializers.JSONField(required=False)
    budgets = serializers.JSONField(required=False)
    cap_accounting = serializers.JSONField(
        read_only=True,
        help_text="Admission cap activation, UTC day boundary and model-spend coverage.",
    )
    admission_cap_ledger = serializers.ChoiceField(
        choices=["ready", "absent", "unavailable", "unknown"],
        read_only=True,
        help_text=(
            "Runtime spend-ledger availability, as the org config read reports it."
        ),
    )
    cost_tracking = serializers.JSONField(required=False)
    ip_acl = serializers.JSONField(required=False)
    alerting = serializers.JSONField(required=False)
    privacy = serializers.JSONField(
        required=False,
        help_text="privacy.trace_content is the tool-span capture opt-in. "
        + DISCLOSURE,
    )
    tool_policy = serializers.JSONField(required=False)
    mcp = serializers.JSONField(required=False)
    a2a = serializers.JSONField(required=False)
    audit = serializers.JSONField(required=False)
    model_database = serializers.JSONField(required=False)
    model_map = serializers.JSONField(required=False)
    managed_models = serializers.JSONField(required=False)
    tools = serializers.JSONField(required=False)
    identity = serializers.JSONField(required=False)
    is_active = serializers.BooleanField(required=False)
    created_by = serializers.UUIDField(required=False, allow_null=True)
    change_description = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    created_at = serializers.DateTimeField(required=False)
    updated_at = serializers.DateTimeField(required=False)
    secrets_set = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "JSON pointers of the infrastructure secrets stored in the active "
            "org config. Each one reads as a mask, never its value."
        ),
    )
    providers = serializers.DictField(child=GatewayConfigProviderSerializer())
    refused_provider_count = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "How many of these providers the config push leaves out; the "
            "providers action says why for each."
        ),
    )
    gateway = GatewayStatusSerializer()
    server = GatewayServerSettingsSerializer(required=False)
    logging = GatewayLoggingSettingsSerializer(required=False)
    batch = GatewayBatchSettingsSerializer(required=False)
    org_sections_enforced = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "The org config sections this gateway node enforces, from alerting, "
            "budgets, cache, ip_acl, rate_limiting and tool_policy. Absent: the "
            "gateway did not say."
        ),
    )
    guardrail_pipeline = GatewayGuardrailPipelineSerializer(required=False)
    org_sections_not_enforced = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Org config section -> why this gateway node does not enforce it. "
            "Absent: no such section, or the gateway did not say."
        ),
    )
    last_health_check = serializers.DateTimeField(
        required=False, allow_null=True, help_text=LAST_HEALTH_CHECK_HELP_TEXT
    )
    last_health_check_status = serializers.CharField(
        required=False, allow_null=True, help_text=LAST_HEALTH_CHECK_STATUS_HELP_TEXT
    )


class GatewayConfigResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayConfigResultSerializer()


_BATCH_ORG_HELP_TEXT = (
    "The organization the batch runs as: every item is a request "
    "authenticated by a key minted for it."
)


class GatewayBatchSubmitResultSerializer(serializers.Serializer):
    batch_id = serializers.CharField()
    org_id = serializers.CharField(help_text=_BATCH_ORG_HELP_TEXT)
    key_id = serializers.CharField(
        required=False,
        help_text="The gateway id of the key the batch's items run as.",
    )
    status = serializers.CharField()
    total = serializers.IntegerField()
    max_concurrency = serializers.IntegerField()
    created_at = serializers.DateTimeField()


class GatewayBatchSummarySerializer(serializers.Serializer):
    total_cost = serializers.FloatField()
    total_input_tokens = serializers.IntegerField()
    total_output_tokens = serializers.IntegerField()
    completed = serializers.IntegerField()
    failed = serializers.IntegerField()
    cancelled = serializers.IntegerField()


class GatewayBatchDetailResultSerializer(GatewayBatchSubmitResultSerializer):
    max_concurrency = serializers.IntegerField(
        required=False,
        help_text="Absent when the gateway no longer holds the batch (see error).",
    )
    completed_at = serializers.DateTimeField(required=False)
    results = serializers.ListField(child=serializers.JSONField(), required=False)
    summary = GatewayBatchSummarySerializer(required=False)
    outcome = serializers.CharField(
        required=False,
        help_text=(
            "unknown: the gateway lost the batch before it was seen to end "
            "(status failed)."
        ),
    )
    error = serializers.CharField(
        required=False,
        help_text=(
            "Set when the gateway no longer holds the batch: the answer is the "
            "status recorded when it finished, without results or summary."
        ),
    )


class GatewayBatchCancelResultSerializer(serializers.Serializer):
    batch_id = serializers.CharField()
    org_id = serializers.CharField(help_text=_BATCH_ORG_HELP_TEXT)
    status = serializers.CharField()


class GatewayBatchSubmitResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayBatchSubmitResultSerializer()


class GatewayBatchDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayBatchDetailResultSerializer()


class GatewayBatchCancelResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayBatchCancelResultSerializer()


class GatewayProviderStatusSerializer(serializers.Serializer):
    id = serializers.CharField(help_text=PROVIDER_KEY_HELP_TEXT)
    name = serializers.CharField()
    status = serializers.CharField()
    healthy = serializers.BooleanField()
    circuit_state = serializers.CharField()
    display_name = serializers.CharField(required=False, allow_blank=True)
    base_url = serializers.CharField(required=False, allow_blank=True)
    api_format = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=API_FORMAT_HELP_TEXT,
    )
    models = serializers.ListField(child=serializers.JSONField(), required=False)
    dropped_model_count = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "How many saved model IDs this read leaves out because they match "
            "the provider's credential. A count only; the IDs are not shown."
        ),
    )
    request_count = serializers.IntegerField(required=False)
    avg_latency = serializers.FloatField(required=False)
    error_rate = serializers.FloatField(required=False)
    status_reason = serializers.CharField(
        required=False,
        help_text=(
            "Why the status is what it is: the org's own error rate over the "
            "last 24 h (unhealthy at 50% or more, degraded at 10% or more, "
            "both from 5 requests), or why the provider is not pushed."
        ),
    )
    pushed = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether the config push sends this provider to the gateway. "
            "False for a stored credential the push cannot use."
        ),
    )
    recent_calls = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "The org's own calls to this provider in the last 5 minutes, "
            "counted as the 24 h status counts them."
        ),
    )
    recent_failures = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="How many of recent_calls failed.",
    )


class GatewayProvidersResultSerializer(serializers.Serializer):
    providers = GatewayProviderStatusSerializer(many=True)
    refused_provider_count = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "How many of the org's providers the config push leaves out; each "
            "says why in status_reason and has pushed false."
        ),
    )


class GatewayProvidersResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayProvidersResultSerializer()


class MCPFeaturesSerializer(serializers.Serializer):
    catalog = serializers.BooleanField()
    credential_vault = serializers.BooleanField()
    virtual_servers = serializers.BooleanField()
    upstream_oauth = serializers.BooleanField()
    connector_oauth_callback_v2 = serializers.BooleanField(
        help_text="Whether the Console callback reports saved sign-ins without claiming readiness.",
    )
    client_oauth = serializers.BooleanField()
    k2_apps = serializers.BooleanField()
    client_installs = serializers.BooleanField()
    tool_call_explorer = serializers.BooleanField()
    tool_call_download = serializers.BooleanField()
    siem_export = serializers.BooleanField()
    approvals = serializers.BooleanField(
        help_text="Whether the console offers MCP tool approvals.",
    )


class GatewayMCPStatusResultSerializer(serializers.Serializer):
    features = MCPFeaturesSerializer()
    enabled = serializers.BooleanField(
        help_text="The organization MCP configuration flag, not connection health."
    )
    sessions = serializers.IntegerField()
    tools = serializers.IntegerField()
    resources = serializers.IntegerField()
    prompts = serializers.IntegerField()
    servers = serializers.ListField(
        child=serializers.JSONField(),
        help_text=(
            "The gateway's MCP server statuses (mcp-admin-status-v1, keyed by "
            "server_id), limited to the org's own servers."
        ),
    )
    # Why MCP reads as disabled when the gateway's status call failed (M6), or
    # when its status is not org-scoped (gateway_not_org_scoped).
    reason = serializers.ChoiceField(
        choices=(
            "gateway_mcp_disabled",
            "gateway_unreachable",
            "gateway_not_org_scoped",
        ),
        required=False,
    )


class GatewayMCPStatusResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMCPStatusResultSerializer()


class GatewayMCPToolTestContentSerializer(serializers.Serializer):
    type = serializers.CharField()
    text = serializers.CharField(required=False, allow_blank=True)
    data = serializers.CharField(required=False, allow_blank=True)
    mimeType = serializers.CharField(required=False, allow_blank=True)


class GatewayMCPToolTestResultSerializer(serializers.Serializer):
    content = GatewayMCPToolTestContentSerializer(many=True, required=False)
    is_error = serializers.BooleanField(required=False)
    duration_ms = serializers.FloatField(required=False)
    guardrail_pre = serializers.ChoiceField(
        choices=("pass", "blocked", "skipped"), required=False
    )
    guardrail_post = serializers.ChoiceField(
        choices=("pass", "blocked", "skipped"), required=False
    )
    error = serializers.CharField(required=False, allow_blank=True)
    server = serializers.CharField(required=False, allow_blank=True)


class GatewayMCPToolTestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMCPToolTestResultSerializer()


class GatewayPlaygroundTestResultSerializer(serializers.Serializer):
    status_code = serializers.IntegerField()
    body = serializers.JSONField()
    guardrail_headers = serializers.DictField(child=serializers.CharField())
    model = serializers.CharField()
    blocked = serializers.BooleanField(
        help_text="HTTP 403 with error.type guardrail_error: a check blocked."
    )
    warned = serializers.BooleanField(
        help_text=(
            "A 2xx with x-agentcc-guardrail-triggered: true: a check warned or "
            "logged and the request went through."
        )
    )
    guardrail_action = serializers.ChoiceField(
        choices=("warn", "log"),
        required=False,
        allow_null=True,
        help_text="x-agentcc-guardrail-action on a warned answer, when sent.",
    )
    triggered_checks = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "The check names in x-agentcc-guardrails-triggered on a warned "
            "answer; empty when the gateway does not send the header."
        ),
    )


class GatewayPlaygroundTestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayPlaygroundTestResultSerializer()


class GatewayMutationResultSerializer(serializers.Serializer):
    status = serializers.BooleanField(required=False)
    version = serializers.IntegerField(required=False)
    gateway_synced = serializers.BooleanField(required=False)
    gateway_warning = serializers.CharField(required=False, allow_blank=True)
    action = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    guardrail = serializers.CharField(required=False, allow_blank=True)
    budget = serializers.CharField(required=False, allow_blank=True)
    server = serializers.CharField(required=False, allow_blank=True)
    enabled = serializers.BooleanField(required=False)
    # update-config: the writer's warnings, e.g. {code, param, message} for a
    # routing key the gateway does not run.
    warnings = serializers.ListField(child=serializers.DictField(), required=False)


class GatewayMutationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMutationResultSerializer()


class GatewayConfigMutationResultSerializer(GatewayMutationResultSerializer):
    # Warnings can include boolean from/to fields, not just strings.
    warnings = serializers.ListField(child=serializers.JSONField(), required=False)
    policy_revision = serializers.IntegerField(
        min_value=0,
        help_text="Saved cap revision for the next edit; 0 before any policy exists.",
    )


class GatewayConfigMutationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayConfigMutationResultSerializer()


class CapPolicyRevisionConflictSerializer(serializers.Serializer):
    code = serializers.ChoiceField(choices=["cap_policy_revision_conflict"])
    policy_revision = serializers.IntegerField(
        min_value=0, help_text="Current cap revision; 0 means no policy has been saved."
    )


class CapActivationConflictSerializer(CapPolicyRevisionConflictSerializer):
    """Swagger 2 envelope for the two distinct, code-discriminated 409 bodies.

    A revision conflict has only code and policy_revision. A ledger refusal has
    only code, message and ledger_status. Neither alternative replaces the other.
    """

    code = serializers.ChoiceField(
        choices=["cap_policy_revision_conflict", "admission_cap_ledger_unavailable"]
    )
    policy_revision = serializers.IntegerField(
        min_value=0,
        required=False,
        help_text="Required only for cap_policy_revision_conflict; current cap revision.",
    )
    message = serializers.ChoiceField(
        choices=[
            "Daily caps can't be turned on in this release. "
            "Budgets in Gateway > Budgets still limit spend."
        ],
        required=False,
        help_text="Required only for admission_cap_ledger_unavailable.",
    )
    ledger_status = serializers.ChoiceField(
        choices=["absent", "unavailable", "unknown"],
        required=False,
        help_text=(
            "Required only for admission_cap_ledger_unavailable. Off-to-on activation "
            "requires a fresh ready signal; disabling and already-on edits are unaffected."
        ),
    )


class GatewayMCPServerUpdateResultSerializer(GatewayMutationResultSerializer):
    config_saved = serializers.BooleanField()
    gateway_synced = serializers.BooleanField(
        help_text="Configuration sync only; this does not confirm an MCP connection."
    )
    connection_state = serializers.ChoiceField(choices=("not_attempted",))


class GatewayMCPServerUpdateResponseSerializer(GatewayMutationResponseSerializer):
    result = GatewayMCPServerUpdateResultSerializer()


class GatewayConfigPatchRequestSerializer(serializers.Serializer):
    """Child nulls delete keys; whole sections still require objects."""

    guardrails = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    routing = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    cache = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    rate_limiting = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    budgets = AdmissionCapsPatchField(
        child=JsonValueField(allow_null=True),
        required=False,
        help_text=(
            "Cap edits require policy_revision from the last read (a nonnegative integer). "
            "Omit or send 0 to expect no saved policy; disabled policies retain a positive "
            "revision. Stale edits return 409 cap_policy_revision_conflict with the current "
            "policy_revision. While a policy exists, routing.agents.key_bindings and "
            "routing.agents.max_run_usd edits/clears also require this revision. "
            "Every config write after the first policy advances it; the 200 "
            "result.policy_revision returns the new value. Other edits need no revision."
        ),
    )
    cost_tracking = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    ip_acl = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    alerting = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    privacy = serializers.DictField(
        child=JsonValueField(allow_null=True),
        required=False,
        help_text="privacy.trace_content is the tool-span capture opt-in. "
        + DISCLOSURE,
    )
    tool_policy = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    mcp = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    a2a = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    audit = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    # Preserve the object contract after merge (null deletes a child key):
    # the section's one key is the
    # `overrides` map (the gateway's ModelDatabaseOrgConfig, and
    # OrgConfigSerializer.validate_model_database requires an object).
    model_database = serializers.DictField(
        child=serializers.JSONField(allow_null=True), required=False
    )
    model_map = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    managed_models = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    tools = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    identity = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )


class GatewayProviderUpdateRequestSerializer(serializers.Serializer):
    name = serializers.CharField()
    config = serializers.DictField(child=JsonValueField())

    def validate_config(self, config):
        # If the name field rejects its input, there can be no stored row to
        # compare against. Report the config error alongside the name error.
        name_field = self.fields["name"]
        try:
            name_field.run_validation(name_field.get_value(self.initial_data))
        except serializers.ValidationError:
            if errors := self.limit_errors(config, None):
                raise serializers.ValidationError(errors["config"]) from None
        return config

    def validate(self, attrs):
        # Unknown fields stop the request before the view's row-aware check.
        # Include its diagnostic in that response, but not for a stored echo.
        if self.initial_data.keys() - self.fields.keys():
            config = attrs["config"]
            if errors := self.limit_errors(config, None):
                providers = self.context.get("active_providers")
                if providers is not None:
                    stored = providers.filter(provider_name=attrs["name"]).first()
                    errors = self.limit_errors(config, stored)
                if errors:
                    raise serializers.ValidationError(errors)
        return attrs

    @staticmethod
    def limit_errors(config, stored):
        """Allow a negative only when the same provider already stores it."""
        for key in (
            "default_timeout",
            "default_timeout_seconds",
            "max_concurrent",
            "conn_pool_size",
        ):
            value = config.get(key)
            if isinstance(value, str):
                try:
                    value = Decimal(value)
                except InvalidOperation:
                    continue
                if not value.is_finite():
                    continue
            if isinstance(value, (int, float, Decimal)) and value < 0:
                column = "default_timeout_seconds" if key == "default_timeout" else key
                if stored is None or value != getattr(stored, column):
                    return {
                        "config": serializers.ValidationError(
                            {key: "Must be greater than or equal to zero."}
                        ).detail
                    }
                # Persist the already-stored integer, not a raw JSON number/string.
                config[key] = getattr(stored, column)
        return None


class GatewayNameRequestSerializer(serializers.Serializer):
    name = serializers.CharField()


class GatewayToggleGuardrailRequestSerializer(serializers.Serializer):
    name = serializers.CharField()
    enabled = serializers.BooleanField()


class GatewayNamedConfigRequestSerializer(serializers.Serializer):
    name = serializers.CharField()
    config = serializers.DictField(child=JsonValueField())


class GatewayPlaygroundTestRequestSerializer(serializers.Serializer):
    prompt = serializers.CharField(trim_whitespace=False)
    model = serializers.CharField(required=False, allow_blank=True)
    system_prompt = serializers.CharField(required=False, allow_blank=True)
    # Sampling parameters, sent to the model only when given (else its defaults).
    temperature = serializers.FloatField(required=False, min_value=0, max_value=2)
    max_tokens = serializers.IntegerField(
        required=False, min_value=1, max_value=1_000_000
    )
    top_p = serializers.FloatField(required=False, min_value=0, max_value=1)
    tools = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()), required=False
    )
    tool_choice = JsonValueField(required=False)


_LEGACY_BUDGET_LEVEL_HELP = (
    "Legacy non-cap budget level. admission_caps_enabled, agents, key_ids and "
    "policy_revision (including camelCase aliases) are refused with 400; use "
    "update-config with budgets.policy_revision for cap edits."
)


class GatewayBudgetSetRequestSerializer(serializers.Serializer):
    level = serializers.CharField(help_text=_LEGACY_BUDGET_LEVEL_HELP)
    config = serializers.DictField(child=JsonValueField())


class GatewayBudgetRemoveRequestSerializer(serializers.Serializer):
    level = serializers.CharField(help_text=_LEGACY_BUDGET_LEVEL_HELP)


class GatewayBatchSubmitRequestSerializer(serializers.Serializer):
    requests = serializers.ListField(
        child=serializers.DictField(child=JsonValueField())
    )
    max_concurrency = serializers.IntegerField(required=False, min_value=1, default=5)


class GatewayBatchRequestSerializer(serializers.Serializer):
    batch_id = serializers.CharField()


class GatewayMCPServerUpdateRequestSerializer(serializers.Serializer):
    server_id = serializers.CharField()
    config = serializers.DictField(child=JsonValueField())


class GatewayMCPServerRemoveRequestSerializer(serializers.Serializer):
    server_id = serializers.CharField()


class GatewayMCPGuardrailsUpdateRequestSerializer(serializers.Serializer):
    """MCP guardrail settings. NUL and non-UTF-8 text is refused."""

    config = serializers.DictField(child=JsonValueField())
    base = serializers.DictField(
        child=JsonValueField(),
        required=False,
        allow_null=True,
        help_text=(
            "The stored mcp.guardrails this save was made on, as the config read "
            "returned them; omit it or send null when nothing was stored. When "
            "the stored guardrails differ (another save changed them since), "
            "nothing is written: 409 mcp_guardrails_changed. Read them again, "
            "then save on that version. A stored value that is not an object "
            "and not empty is refused the same way; update-config replaces it."
        ),
    )


class GatewayMCPToolTestRequestSerializer(serializers.Serializer):
    name = serializers.CharField()
    arguments = serializers.DictField(
        child=JsonValueField(), required=False, default=dict
    )


class PIIEntitySerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    category = serializers.CharField()


class PIIEntitiesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PIIEntitySerializer(many=True)


class TopicCategorySerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    subcategories = serializers.ListField(child=serializers.CharField())


class TopicCategoriesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TopicCategorySerializer(many=True)


class ValidateCELRequestSerializer(serializers.Serializer):
    expression = serializers.CharField()


class ValidateCELResultSerializer(serializers.Serializer):
    expression = serializers.CharField()
    valid = serializers.BooleanField()
    error = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class ValidateCELResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ValidateCELResultSerializer()


class WebhookLogsRequestSerializer(StrictInputSerializer):
    gateway_id = serializers.CharField(required=False, allow_blank=True)
    logs = serializers.ListField(child=serializers.DictField(), required=False)


class ShadowResultsWebhookRequestSerializer(StrictInputSerializer):
    results = serializers.ListField(child=serializers.DictField(), required=False)


class WebhookIngestResultSerializer(serializers.Serializer):
    ingested = serializers.IntegerField()


class WebhookIngestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WebhookIngestResultSerializer()


class APIKeyBulkItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    owner = serializers.CharField(allow_blank=True)
    key_hash = serializers.CharField()
    key_prefix = serializers.CharField(allow_blank=True)
    models = serializers.ListField(child=serializers.CharField())
    providers = serializers.ListField(child=serializers.CharField())
    metadata = serializers.DictField()
    expires_at = serializers.DateTimeField(allow_null=True)


class KeySnapshotSerializer(serializers.Serializer):
    complete = serializers.BooleanField()
    issued_ever = serializers.IntegerField(min_value=0)


class RetiredGatewayKeySerializer(serializers.Serializer):
    id = serializers.CharField()
    key_hash = serializers.RegexField(r"^[0-9a-fA-F]{64}$")


class DelegatedGatewayMemberSerializer(serializers.Serializer):
    org_id = serializers.UUIDField()
    user_id = serializers.UUIDField()
    workspace_id = serializers.RegexField(
        r"^(?:-|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
    )


class DelegationSnapshotSerializer(serializers.Serializer):
    complete = serializers.BooleanField()
    fetched_at = serializers.DateTimeField()
    members = DelegatedGatewayMemberSerializer(many=True)
    revoked_grants = serializers.ListField(
        child=serializers.RegexField(r"^[0-9a-f]{32}$")
    )


class APIKeyBulkResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = APIKeyBulkItemSerializer(many=True)
    snapshot = KeySnapshotSerializer()
    retired = RetiredGatewayKeySerializer(many=True)
    config_conflicts = serializers.ListField(
        child=serializers.RegexField(r"^[0-9a-fA-F]{64}$")
    )
    delegation = DelegationSnapshotSerializer()


class OrgConfigBulkItemSerializer(serializers.Serializer):
    providers = serializers.DictField(child=serializers.JSONField())
    guardrails = serializers.JSONField()
    routing = serializers.JSONField()
    cache = serializers.JSONField()
    rate_limiting = serializers.JSONField()
    budgets = serializers.JSONField()
    cost_tracking = serializers.JSONField()
    ip_acl = serializers.JSONField()
    alerting = serializers.JSONField()
    privacy = serializers.JSONField(
        help_text="privacy.trace_content is the tool-span capture opt-in. " + DISCLOSURE
    )
    tool_policy = serializers.JSONField()
    mcp = serializers.JSONField()
    a2a = serializers.JSONField()
    audit = serializers.JSONField()
    model_database = serializers.JSONField()
    model_map = serializers.JSONField()
    managed_models = serializers.JSONField(required=False)
    tools = serializers.JSONField(required=False)
    identity = serializers.JSONField(required=False)


class OrgConfigBulkResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.DictField(child=OrgConfigBulkItemSerializer())
    unbuilt_org_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text="Orgs with an active config that could not be built. The "
        "gateway keeps their last good config instead of dropping them.",
    )


class SpendSummaryQuerySerializer(serializers.Serializer):
    period = serializers.ChoiceField(
        choices=("daily", "weekly", "monthly", "total"), required=False
    )
    page_size = serializers.IntegerField(
        min_value=1,
        max_value=1000,
        required=False,
        help_text="Orgs a page. Absent: the whole summary in one answer.",
    )
    cursor = serializers.CharField(
        required=False,
        max_length=1024,
        help_text="The previous page's result.next_cursor. Absent: the first "
        "page. Valid only for the same caller, period and period_start.",
    )


class SpendSummaryOrgSerializer(serializers.Serializer):
    total_spend = serializers.FloatField()
    per_key = serializers.DictField(child=serializers.FloatField())
    per_user = serializers.DictField(child=serializers.FloatField())
    per_model = serializers.DictField(child=serializers.FloatField())
    per_team = serializers.DictField(child=serializers.FloatField())
    per_tag = serializers.DictField(child=serializers.FloatField())


class SpendSummaryResultSerializer(serializers.Serializer):
    period = serializers.ChoiceField(choices=("daily", "weekly", "monthly", "total"))
    period_start = serializers.DateTimeField()
    orgs = serializers.DictField(child=SpendSummaryOrgSerializer())
    next_cursor = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text='Paged answers only: the cursor of the next page, "" on the last.',
    )


class SpendSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SpendSummaryResultSerializer()


class CapDailyQuerySerializer(serializers.Serializer):
    # Optional here so a missing or malformed day is the view's one
    # ``invalid_day`` answer, the same as the gateway's.
    day = serializers.CharField(required=False, allow_blank=True)
    organization_id = serializers.UUIDField(
        required=False,
        help_text="Admin token only: the organization to read.",
    )


class CapDailyLevelSerializer(serializers.Serializer):
    level = serializers.CharField(help_text="agent:<id> or key_id:<id>.")
    kind = serializers.ChoiceField(choices=("agent", "key"))
    limit_micros = serializers.IntegerField(
        allow_null=True,
        help_text="The saved config's daily limit in micro-USD; null when the "
        "level is no longer configured.",
    )
    admitted_micros = serializers.IntegerField(
        help_text="Model spend the cap admitted on the day, in micro-USD."
    )
    held_micros = serializers.IntegerField(
        help_text="Spend held by requests still in flight, in micro-USD."
    )
    activated_at = serializers.CharField(allow_null=True)
    refusals = serializers.IntegerField(
        help_text="Calls this org's request log shows refused at this level "
        "(org_budget_exceeded) on the UTC day."
    )
    last_refusal_at = serializers.CharField(allow_null=True)


class CapDailyResponseSerializer(serializers.Serializer):
    day = serializers.CharField(help_text="The UTC day, YYYY-MM-DD.")
    enabled = serializers.BooleanField()
    revision = serializers.IntegerField(
        help_text="The saved policy revision; 0 when none."
    )
    levels = CapDailyLevelSerializer(many=True)
