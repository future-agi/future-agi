from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

from rest_framework import serializers

from agentic_eval.core.utils.reasoning_capabilities import (
    REASONING_EFFORT_LEVELS,
)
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
# The largest timeout or pool size a provider's integer columns hold.
MAX_PROVIDER_LIMIT = 2_147_483_647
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


class GatewayConfigDeliverySerializer(serializers.Serializer):
    skipped = serializers.BooleanField(
        help_text=(
            "Whether the gateway's last config sync left out the "
            "organization's active config, so the gateway is not running it."
        )
    )
    error = serializers.CharField(
        allow_null=True,
        help_text="Why the config was skipped, or null.",
    )


class GatewaySummaryResultSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    base_url = serializers.URLField()
    status = serializers.CharField()
    last_health_check = serializers.DateTimeField(
        help_text=(
            "Completion time of this request's live health probe, including "
            "unreachable results."
        )
    )
    provider_count = serializers.IntegerField(required=False)
    model_count = serializers.IntegerField(required=False)
    delegated_batch_available = serializers.BooleanField(
        required=False,
        help_text="Whether this console can submit a batch job through the gateway.",
    )
    config_delivery = GatewayConfigDeliverySerializer(
        required=False,
        help_text="Whether the gateway skipped the organization's active config.",
    )


class GatewayDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewaySummaryResultSerializer()


class AgentccListResultResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.ListField(child=serializers.JSONField())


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


class GatewayConfigProviderKeyHintSerializer(serializers.Serializer):
    fragment = serializers.CharField(allow_null=True)
    added_by_role = serializers.CharField(allow_null=True, required=False)
    added_at = serializers.DateTimeField(allow_null=True, required=False)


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
    is_active = serializers.BooleanField()
    default_timeout = serializers.IntegerField(allow_null=True)
    max_concurrent = serializers.IntegerField(allow_null=True)
    conn_pool_size = serializers.IntegerField(allow_null=True)
    pass_unknown_options = serializers.BooleanField(
        required=False,
        help_text=(
            "Every field of a picture, speech or transcription request goes to this "
            "provider as it came. Left out when this is off."
        ),
    )
    has_api_key = serializers.BooleanField(required=False)
    key_hint = GatewayConfigProviderKeyHintSerializer(required=False, allow_null=True)


class GatewayStatusSerializer(serializers.Serializer):
    status = serializers.CharField()
    deployment_profile = serializers.ChoiceField(
        choices=["hosted", "self-hosted"], required=False
    )
    mcp_enabled = serializers.BooleanField(required=False)
    tools_enabled = serializers.BooleanField(required=False)
    triggers_enabled = serializers.BooleanField(required=False)
    max_request_timeout_ms = serializers.IntegerField(required=False, allow_null=True)
    default_request_timeout_ms = serializers.IntegerField(
        required=False, allow_null=True
    )


class GatewayConfigLoggingSerializer(serializers.Serializer):
    request_logging = serializers.BooleanField()
    storage_mode = serializers.CharField()
    level = serializers.CharField(required=False, allow_blank=True)
    include_bodies = serializers.BooleanField(required=False)
    content_mode = serializers.CharField(required=False, allow_blank=True)


class GatewayGuardrailPipelineSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    fail_open = serializers.BooleanField(required=False)
    mode = serializers.CharField(required=False)


class GatewayLogRetentionSerializer(serializers.Serializer):
    days = serializers.IntegerField(
        allow_null=True,
        help_text="privacy.retention.request_log_days of the settings, or null.",
    )
    deletes = serializers.BooleanField(
        help_text=(
            "Whether gateway logs older than these days are deleted every night. False "
            "for a number that was entered before logs were deleted by it, until "
            "somebody saves it again."
        )
    )
    oldest_log_at = serializers.DateTimeField(
        allow_null=True, help_text="When the oldest gateway log is from."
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
    cost_tracking = serializers.JSONField(required=False)
    ip_acl = serializers.JSONField(required=False)
    alerting = serializers.JSONField(required=False)
    privacy = serializers.JSONField(required=False)
    tool_policy = serializers.JSONField(required=False)
    mcp = serializers.JSONField(required=False)
    a2a = serializers.JSONField(required=False)
    audit = serializers.JSONField(required=False)
    model_database = serializers.JSONField(required=False)
    model_map = serializers.JSONField(required=False)
    is_active = serializers.BooleanField(required=False)
    created_by = serializers.UUIDField(required=False, allow_null=True)
    change_description = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    created_at = serializers.DateTimeField(required=False)
    updated_at = serializers.DateTimeField(required=False)
    providers = serializers.DictField(child=GatewayConfigProviderSerializer())
    logging = GatewayConfigLoggingSerializer(required=False)
    guardrail_pipeline = GatewayGuardrailPipelineSerializer(required=False)
    log_retention = GatewayLogRetentionSerializer(required=False)
    waiting_tag_budgets = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "The tag budgets of budgets.tags that count every request with their tag, "
            "but block or throttle by that only after somebody has saved them again."
        ),
    )
    gateway = GatewayStatusSerializer()


class GatewayConfigResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayConfigResultSerializer()


class GatewayBatchSubmitResultSerializer(serializers.Serializer):
    batch_id = serializers.CharField()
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


class GatewayBatchCountsSerializer(serializers.Serializer):
    completed = serializers.IntegerField()
    failed = serializers.IntegerField()
    cancelled = serializers.IntegerField()


class GatewayBatchDetailResultSerializer(GatewayBatchSubmitResultSerializer):
    counts = GatewayBatchCountsSerializer(required=False)
    completed_at = serializers.DateTimeField(required=False)
    expires_at = serializers.DateTimeField(required=False)
    error_code = serializers.CharField(required=False)
    results = serializers.ListField(child=serializers.JSONField(), required=False)
    summary = GatewayBatchSummarySerializer(required=False)


class GatewayBatchCancelResultSerializer(serializers.Serializer):
    batch_id = serializers.CharField()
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
    request_count = serializers.IntegerField(required=False)
    avg_latency = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="In milliseconds; null when none of the requests reached the provider.",
    )
    error_rate = serializers.FloatField(required=False)
    recent_calls = serializers.IntegerField(
        required=False,
        help_text="Your organization's own requests to the provider in the last 5 minutes.",
    )
    recent_failures = serializers.IntegerField(
        required=False, help_text="How many of recent_calls failed at the provider."
    )
    pushed = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether the config sent to the gateway includes this provider. "
            "It does not confirm that the gateway has applied it."
        ),
    )
    status_reason = serializers.CharField(
        required=False,
        help_text="Why the provider is left out; present only when pushed is false.",
    )


class GatewayProvidersResultSerializer(serializers.Serializer):
    providers = GatewayProviderStatusSerializer(many=True)
    gateway_models = serializers.ListField(
        child=serializers.JSONField(), required=False
    )


class GatewayProvidersResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayProvidersResultSerializer()


class GatewayMCPFeaturesSerializer(serializers.Serializer):
    approvals = serializers.BooleanField(required=False)
    approval_store = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether the gateway has a store for tool approvals. False: every "
            "call that needs approval is refused, and an approval rule cannot "
            "be switched on. Left out when the gateway does not say."
        ),
    )
    virtual_servers = serializers.BooleanField(
        help_text=(
            "Whether this deployment saves and serves Virtual MCP servers "
            "(the switch the virtual-bundle save checks)."
        )
    )
    catalog = serializers.BooleanField(required=False)
    credential_vault = serializers.BooleanField(required=False)
    client_oauth = serializers.BooleanField(required=False)
    upstream_oauth = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether people can sign in to connector apps and MCP servers with "
            "an account at the vendor."
        ),
    )
    k2_apps = serializers.BooleanField(
        required=False,
        help_text="Whether the Google and Microsoft sign-in apps are offered.",
    )
    connector_oauth_callback_v2 = serializers.BooleanField(
        required=False,
        help_text="Whether a finished sign-in leads back to the app it was for.",
    )
    client_installs = serializers.BooleanField(
        required=False,
        help_text="Whether the console offers setup text for MCP clients.",
    )
    tool_call_explorer = serializers.BooleanField(
        required=False,
        help_text="Whether this deployment lists MCP tool calls in the Call log.",
    )
    tool_call_download = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether the Call log can be exported as a file. Off when the Call "
            "log is off."
        ),
    )
    siem_export = serializers.BooleanField(required=False)


class GatewayMCPStatusResultSerializer(serializers.Serializer):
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
            "Organization server configurations, each with an id and status. "
            "A server the gateway has called also has healthy, tool_count, "
            "last_error and last_refreshed_at; without healthy it is only saved."
        ),
    )
    reason = serializers.CharField(required=False)
    deployment_profile = serializers.ChoiceField(
        choices=["hosted", "self-hosted"], required=False
    )
    gateway_mcp_enabled = serializers.BooleanField(required=False)
    live_status_unavailable = serializers.BooleanField(required=False)
    access_default = serializers.CharField(required=False, allow_blank=True)
    gateway_tools_enabled = serializers.BooleanField(required=False)
    gateway_triggers_enabled = serializers.BooleanField(required=False)
    features = GatewayMCPFeaturesSerializer(required=False)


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
    code = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Set when the tool's result is not here. mcp_run_unconfirmed: the "
            "tool may have run. mcp_result_withheld: it ran and the gateway "
            "withheld the result. Any other code is the gateway's own."
        ),
    )
    server = serializers.CharField(required=False, allow_blank=True)
    server_id = serializers.CharField(required=False, allow_blank=True)
    rule = serializers.CharField(required=False, allow_blank=True)


class GatewayMCPToolTestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMCPToolTestResultSerializer()


class GatewayMCPServedToolsQuerySerializer(serializers.Serializer):
    """Optional narrowing of the served-tools read; blank means none."""

    vs = serializers.CharField(required=False, allow_blank=True, max_length=256)
    key_id = serializers.CharField(required=False, allow_blank=True, max_length=256)
    server_id = serializers.CharField(required=False, allow_blank=True, max_length=256)


class GatewayMCPServedToolIdentitySerializer(serializers.Serializer):
    platform = serializers.ChoiceField(choices=("composio", "pipedream", "other"))
    toolkit_slug = serializers.CharField(allow_blank=True)
    toolkit_name = serializers.CharField(allow_blank=True)
    # Serializer.source is a base attribute; here it is the identity's field.
    source = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]


class GatewayMCPServedToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    server_id = serializers.CharField()
    upstream_name = serializers.CharField()
    revision = serializers.CharField(required=False, allow_blank=True)
    quarantined = serializers.BooleanField()
    identity = GatewayMCPServedToolIdentitySerializer()


class GatewayMCPServedToolsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMCPServedToolSerializer(many=True)


class GatewayPlaygroundTestResultSerializer(serializers.Serializer):
    status_code = serializers.IntegerField()
    body = serializers.JSONField()
    guardrail_headers = serializers.DictField(child=serializers.CharField())
    model = serializers.CharField()
    blocked = serializers.BooleanField()
    warned = serializers.BooleanField()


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
    guardrail_notes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Saved checks with a mistake, and what each does all the same.",
    )
    budget = serializers.CharField(required=False, allow_blank=True)
    budget_warning = serializers.CharField(
        required=False,
        help_text="The key budgets that no gateway API key matches: not in force.",
    )
    period = serializers.CharField(
        required=False,
        help_text=(
            "Period that the saved Organization or Hard limit counts over. One that "
            "is sent without a period keeps the one that counted before."
        ),
    )
    server = serializers.CharField(required=False, allow_blank=True)
    enabled = serializers.BooleanField(required=False)


class GatewayMutationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMutationResultSerializer()


class GatewayMCPServerUpdateResultSerializer(GatewayMutationResultSerializer):
    config_saved = serializers.BooleanField()
    gateway_synced = serializers.BooleanField(
        help_text="Configuration sync only; this does not confirm an MCP connection."
    )
    connection_state = serializers.ChoiceField(
        choices=("configured", "connecting", "connected", "error", "not_attempted")
    )
    mcp_enabled = serializers.BooleanField(required=False)
    mcp_turned_on = serializers.BooleanField(required=False)


class GatewayMCPServerUpdateResponseSerializer(GatewayMutationResponseSerializer):
    result = GatewayMCPServerUpdateResultSerializer()


class GatewayConfigPatchRequestSerializer(serializers.Serializer):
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
    budgets = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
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
        child=JsonValueField(allow_null=True), required=False
    )
    tool_policy = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    mcp = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    a2a = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    audit = serializers.DictField(child=JsonValueField(allow_null=True), required=False)
    # Object values only, on purpose: the section's one key is the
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
    # The config version the patch was made from. When a section in the patch
    # has changed since that version, the save is refused with 409.
    expected_version = serializers.IntegerField(required=False, min_value=1)
    change_description = serializers.CharField(
        required=False, allow_blank=True, max_length=500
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
            if not isinstance(value, (int, float, Decimal)):
                continue
            if value > MAX_PROVIDER_LIMIT:
                return {
                    "config": serializers.ValidationError(
                        {key: f"Must be {MAX_PROVIDER_LIMIT} or less."}
                    ).detail
                }
            if value < 0:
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


class GatewayAlertChannelFieldsSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.ChoiceField(
        choices=("webhook", "slack", "teams", "google_chat", "pagerduty", "log")
    )
    url = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)
    headers = serializers.DictField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False),
        required=False,
    )
    signing_secret = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False, write_only=True
    )
    routing_key = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False, write_only=True
    )


class GatewayAlertChannelUpdateRequestSerializer(serializers.Serializer):
    name = serializers.CharField(
        help_text="The channel's current name, as rules refer to it."
    )
    channel = GatewayAlertChannelFieldsSerializer(
        help_text=(
            "The channel's new fields. A URL or header value sent back as a "
            "read shows it keeps the stored value while the type and URL stay "
            "as stored."
        )
    )


class GatewayAlertChannelTestRequestSerializer(serializers.Serializer):
    name = serializers.CharField()


class GatewayAlertChannelTestResultSerializer(serializers.Serializer):
    channel = serializers.CharField()
    type = serializers.CharField(allow_blank=True)
    delivered = serializers.BooleanField()
    status_code = serializers.IntegerField(
        help_text="HTTP status the destination answered; 0 when none came."
    )
    refused = serializers.BooleanField(
        help_text="The gateway's egress guard refused the destination's address."
    )
    error = serializers.CharField(allow_blank=True)
    response_body = serializers.CharField(allow_blank=True)


class GatewayAlertChannelTestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayAlertChannelTestResultSerializer()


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
    temperature = serializers.FloatField(required=False, min_value=0.0, max_value=2.0)
    max_tokens = serializers.IntegerField(required=False, min_value=1)
    top_p = serializers.FloatField(required=False, min_value=0.0, max_value=1.0)
    reasoning_effort = serializers.ChoiceField(
        choices=list(REASONING_EFFORT_LEVELS),
        required=False,
        allow_null=True,
    )
    tools = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()),
        required=False,
    )
    tool_choice = JsonValueField(required=False, allow_null=True)


class GatewayBudgetSetRequestSerializer(serializers.Serializer):
    level = serializers.CharField()
    config = serializers.DictField(child=JsonValueField())


class GatewayBudgetRemoveRequestSerializer(serializers.Serializer):
    level = serializers.CharField()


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
    add_only = serializers.BooleanField(
        required=False,
        help_text=(
            "True for a new server: the save is refused with 409 when a server "
            "with this ID exists. Otherwise the server is added, or replaced."
        ),
    )


class GatewayMCPServerRemoveRequestSerializer(serializers.Serializer):
    server_id = serializers.CharField()


class GatewayMCPGuardrailsUpdateRequestSerializer(serializers.Serializer):
    """MCP guardrail settings. NUL and non-UTF-8 text is refused."""

    config = serializers.DictField(child=JsonValueField())
    base = serializers.DictField(
        child=JsonValueField(), required=False, allow_null=True
    )


class GatewayMCPToolTestRequestSerializer(serializers.Serializer):
    name = serializers.CharField()
    arguments = serializers.DictField(
        child=JsonValueField(), required=False, default=dict
    )


class GatewayMCPResourceReadRequestSerializer(serializers.Serializer):
    uri = serializers.CharField(max_length=2048)


class GatewayMCPResourceContentSerializer(serializers.Serializer):
    """One MCP resources/read content item: text or a base64 blob."""

    uri = serializers.CharField()
    mimeType = serializers.CharField(required=False, allow_blank=True)
    text = serializers.CharField(required=False, allow_blank=True)
    blob = serializers.CharField(required=False, allow_blank=True)


class GatewayMCPResourceReadResultSerializer(serializers.Serializer):
    contents = GatewayMCPResourceContentSerializer(many=True, required=False)
    error = serializers.CharField(required=False, allow_blank=True)


class GatewayMCPResourceReadResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMCPResourceReadResultSerializer()


class GatewayMCPPromptGetRequestSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=512)
    arguments = serializers.DictField(
        child=serializers.CharField(allow_blank=True), required=False, default=dict
    )


class GatewayMCPPromptMessageSerializer(serializers.Serializer):
    """One rendered MCP prompt message; content is an MCP content block."""

    role = serializers.CharField()
    content = serializers.DictField(child=JsonValueField())


class GatewayMCPPromptGetResultSerializer(serializers.Serializer):
    description = serializers.CharField(required=False, allow_blank=True)
    messages = GatewayMCPPromptMessageSerializer(many=True, required=False)
    error = serializers.CharField(required=False, allow_blank=True)


class GatewayMCPPromptGetResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMCPPromptGetResultSerializer()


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


MAX_CEL_EXPRESSION_LENGTH = 4096
_CEL_EXPRESSION_TOO_LONG = (
    f"Expression must be at most {MAX_CEL_EXPRESSION_LENGTH} characters."
)


class ValidateCELRequestSerializer(serializers.Serializer):
    expression = serializers.CharField()

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            raw = data.get("expression")
            if isinstance(raw, str) and len(raw) > MAX_CEL_EXPRESSION_LENGTH:
                raise serializers.ValidationError(
                    {"expression": [_CEL_EXPRESSION_TOO_LONG]}
                )
        return super().to_internal_value(data)

    def validate_expression(self, value: str) -> str:
        if len(value) > MAX_CEL_EXPRESSION_LENGTH:
            raise serializers.ValidationError(_CEL_EXPRESSION_TOO_LONG)
        return value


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
    key_type = serializers.ChoiceField(choices=["byok", "internal"], required=False)
    id = serializers.CharField()
    name = serializers.CharField()
    owner = serializers.CharField(allow_blank=True)
    key_hash = serializers.CharField()
    key_prefix = serializers.CharField(allow_blank=True)
    models = serializers.ListField(child=serializers.CharField())
    providers = serializers.ListField(child=serializers.CharField())
    allowed_ips = serializers.ListField(child=serializers.CharField(), required=False)
    metadata = serializers.DictField()
    metadata_enforcement = serializers.ChoiceField(
        choices=["off", "log_only", "reject"], default="off"
    )
    created_at = serializers.DateTimeField(allow_null=True, required=False)
    expires_at = serializers.DateTimeField(allow_null=True)
    # Secret rotation (TH-14033): present once the key was rotated.
    previous_key_hash = serializers.CharField(required=False)
    previous_key_expires_at = serializers.DateTimeField(required=False)


class APIKeyBulkResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = APIKeyBulkItemSerializer(many=True)
    complete = serializers.BooleanField(
        required=False,
        help_text="True after a successful full export with no live hashless keys. "
        "An explicit empty result then represents an empty control-plane key set. "
        "Omitted while live hashless keys exist or by older control planes.",
    )
    next_after_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Primary-key cursor for the next page when limit is provided and more live keys remain.",
    )
    versions = serializers.DictField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        help_text="The sync_version of each key in result, by its id. The version "
        "rises with every change to what the gateway loads of the key; the gateway "
        "keeps a key it holds at a higher version rather than load an older row.",
    )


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
    privacy = serializers.JSONField()
    tool_policy = serializers.JSONField()
    mcp = serializers.JSONField()
    a2a = serializers.JSONField()
    audit = serializers.JSONField()
    model_database = serializers.JSONField()
    model_map = serializers.JSONField()


ORG_CONFIG_BULK_MAX_PAGE_SIZE = 500


class OrgConfigBulkQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=ORG_CONFIG_BULK_MAX_PAGE_SIZE,
        help_text="Most orgs to return in one page. Without it, every org is "
        "returned in one answer.",
    )
    after_id = serializers.UUIDField(
        required=False,
        help_text="Return the orgs after this org id: the next_after_id of the "
        "page before. Needs limit.",
    )

    def validate(self, attrs):
        # Without limit the answer is the full list, which a gateway reads as
        # every org there is, so it must not start in the middle.
        if "after_id" in attrs and "limit" not in attrs:
            raise serializers.ValidationError(
                {"limit": "limit is required with after_id."}
            )
        return attrs


class OrgConfigBulkResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.DictField(child=OrgConfigBulkItemSerializer())
    unbuilt_org_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text="Orgs with an active config that could not be built. The "
        "gateway keeps their last good config instead of dropping them.",
    )
    next_after_id = serializers.UUIDField(
        required=False,
        help_text="The after_id of the next page. Sent only with limit, while "
        "more orgs remain.",
    )


class SpendSummaryQuerySerializer(serializers.Serializer):
    period = serializers.ChoiceField(
        choices=("daily", "weekly", "monthly", "total"), required=False
    )
    org_id = serializers.UUIDField(
        required=False,
        help_text="Answer for this organization only. orgs is empty when it has no spend.",
    )
    since = serializers.DateTimeField(
        required=False,
        help_text="Count only the requests of the period that started at this time or later.",
    )
    until = serializers.DateTimeField(
        required=False,
        help_text="Count only the requests of the period that started before this time.",
    )
    page_size = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=1000,
        help_text="The most organizations in one answer. Without it, one answer has all of them.",
    )
    cursor = serializers.UUIDField(
        required=False,
        help_text="next_cursor of the previous page. Needs page_size.",
    )

    def validate(self, attrs):
        if "cursor" in attrs and "page_size" not in attrs:
            raise serializers.ValidationError({"cursor": "Needs page_size."})
        if "since" in attrs and "until" in attrs and attrs["since"] >= attrs["until"]:
            raise serializers.ValidationError({"until": "Has to be after since."})
        return attrs


class SpendSummaryOrgSerializer(serializers.Serializer):
    total_spend = serializers.FloatField()
    per_key = serializers.DictField(child=serializers.FloatField())
    per_user = serializers.DictField(child=serializers.FloatField())
    per_model = serializers.DictField(child=serializers.FloatField())


class SpendSummaryResultSerializer(serializers.Serializer):
    period = serializers.ChoiceField(choices=("daily", "weekly", "monthly", "total"))
    period_start = serializers.DateTimeField()
    since = serializers.DateTimeField(
        required=False, help_text="As in the query, when it was sent."
    )
    until = serializers.DateTimeField(
        required=False, help_text="As in the query, when it was sent."
    )
    orgs = serializers.DictField(child=SpendSummaryOrgSerializer())
    organization_spend = serializers.FloatField(
        required=False,
        help_text=(
            "What the whole organization spent. Sent to a member who reads the "
            "organization's requests in Analytics; orgs has the member's own only."
        ),
    )
    tag_spend = serializers.DictField(
        child=serializers.FloatField(),
        required=False,
        help_text=(
            "What the gateway counted for each tag budget of the organization over "
            "this period, by its tag. Sent to an Owner or Admin whose organization "
            "has one. A budget whose spend is not known is left out."
        ),
    )
    tag_spend_since = serializers.DictField(
        child=serializers.DateTimeField(),
        required=False,
        help_text=(
            "For a tag budget whose spend is not known: since when the gateway counts "
            "it. A gateway without a shared store counts from its own start on."
        ),
    )
    next_cursor = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Sent when page_size is set. Empty on the last page.",
    )


class SpendSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SpendSummaryResultSerializer()


class AgentccDecisionModelPricingSerializer(serializers.Serializer):
    input_per_mtok = serializers.FloatField()
    output_per_mtok = serializers.FloatField()


class AgentccDecisionModelSerializer(serializers.Serializer):
    id = serializers.CharField()
    object = serializers.CharField()
    provider = serializers.CharField(help_text=PROVIDER_KEY_HELP_TEXT)
    format = serializers.CharField()
    pricing = AgentccDecisionModelPricingSerializer(
        required=False,
        help_text="Absent when the gateway has no price for the model.",
    )
    credential_mode = serializers.ChoiceField(
        choices=("byok", "managed", "unavailable"),
        required=False,
        allow_null=True,
    )
    payer = serializers.ChoiceField(
        choices=("own_provider_key", "future_agi_credits"),
        required=False,
        allow_null=True,
    )


class AgentccDecisionModelListSerializer(serializers.Serializer):
    object = serializers.CharField()
    data = AgentccDecisionModelSerializer(many=True)  # type: ignore[assignment]


class AgentccDecisionModelListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccDecisionModelListSerializer()


class GuardrailRuleSerializer(serializers.Serializer):
    rule = serializers.CharField()
    trigger_count = serializers.IntegerField()
    block_count = serializers.IntegerField()
    warn_count = serializers.IntegerField()
    avg_latency_ms = serializers.FloatField(
        allow_null=True,
        help_text="Null when no check of the rule reported its latency.",
    )


class GuardrailRulesResultSerializer(serializers.Serializer):
    rules = GuardrailRuleSerializer(many=True)
    note = serializers.CharField(
        required=False,
        help_text=(
            "Only in answers to agents: why this workspace cannot show the "
            "gateway's traffic."
        ),
    )


class GuardrailRulesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GuardrailRulesResultSerializer()
