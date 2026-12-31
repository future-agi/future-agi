"""Request and response serializers for Connected Accounts (`/agentcc/account-pools*`)."""

from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField


class AccountPoolItemSerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    auth_type = serializers.CharField(required=False, allow_blank=True)
    scope = serializers.CharField(required=False, allow_blank=True)
    owner_user_id = serializers.CharField(required=False, allow_blank=True)
    paused = serializers.BooleanField(required=False)
    models = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    user_models = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    discovered_models = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    models_verified = serializers.BooleanField(required=False, default=False)
    models_status = serializers.CharField(required=False, allow_blank=True)
    # "pending" while the first model list of a new account is on its way.
    models_sync = serializers.CharField(required=False, allow_blank=True)
    oauth_provider = serializers.CharField(required=False, allow_blank=True)
    owner_name = serializers.CharField(required=False, allow_blank=True)
    owner_email = serializers.CharField(required=False, allow_blank=True)
    priority = serializers.IntegerField(required=False)
    weight = serializers.IntegerField(required=False)
    daily_token_cap = serializers.IntegerField(required=False)
    monthly_usd_cap = serializers.FloatField(required=False)
    needs_reconnect = serializers.BooleanField(required=False)
    quota = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, allow_null=True
    )
    status = serializers.CharField(required=False, allow_blank=True)
    reauth_required = serializers.BooleanField(required=False)
    key_fingerprint = serializers.CharField(required=False, allow_blank=True)
    plan_type = serializers.CharField(required=False, allow_blank=True)
    email = serializers.CharField(required=False, allow_blank=True)
    token_expires_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    last_models_sync_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    last_models_sync_error = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    created_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class AccountPoolUsageSnapshotSerializer(serializers.Serializer):
    """Usage/quota snapshot returned by the gateway account-pool proxy."""

    id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    status = serializers.CharField(required=False, allow_blank=True)
    paused = serializers.BooleanField(required=False)
    quota = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, allow_null=True
    )
    usage = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, allow_null=True
    )
    updated_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    last_updated_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class AccountPoolsListResponseSerializer(serializers.Serializer):
    accounts = AccountPoolItemSerializer(many=True, required=False, default=list)
    rehydrated = serializers.BooleanField(required=False)
    source = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    oauth_client_configs = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
        default=list,
    )


class AccountPoolCreateRequestSerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    auth_type = serializers.CharField(required=False, allow_blank=True)
    scope = serializers.CharField(required=False, allow_blank=True, default="personal")
    owner_user_id = serializers.CharField(required=False, allow_blank=True)
    credentials = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, allow_null=True
    )
    models = serializers.ListField(child=serializers.CharField(), required=False)
    user_models = serializers.ListField(child=serializers.CharField(), required=False)
    oauth_provider = serializers.CharField(required=False, allow_blank=True)
    oauth_access_token = serializers.CharField(required=False, write_only=True)
    access_token = serializers.CharField(required=False, write_only=True)
    oauth_refresh_token = serializers.CharField(required=False, write_only=True)
    refresh_token = serializers.CharField(required=False, write_only=True)
    oauth_expires_at = serializers.CharField(
        required=False, write_only=True, allow_null=True
    )
    token_expires_at = serializers.CharField(
        required=False, write_only=True, allow_null=True
    )


class AccountPoolUpdateRequestSerializer(serializers.Serializer):
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    auth_type = serializers.CharField(required=False, allow_blank=True)
    scope = serializers.CharField(required=False, allow_blank=True)
    paused = serializers.BooleanField(required=False)
    models = serializers.ListField(child=serializers.CharField(), required=False)
    user_models = serializers.ListField(child=serializers.CharField(), required=False)
    oauth_provider = serializers.CharField(required=False, allow_blank=True)
    priority = serializers.IntegerField(required=False)
    weight = serializers.IntegerField(required=False)
    daily_token_cap = serializers.IntegerField(required=False, min_value=0)
    monthly_usd_cap = serializers.FloatField(required=False, min_value=0)
    strategy = serializers.CharField(required=False, allow_blank=True)


class AccountPoolMutationResponseSerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True)
    status = serializers.CharField(required=False, allow_blank=True)
    account = AccountPoolItemSerializer(required=False)


class AccountPoolRefreshModelsSerializer(serializers.Serializer):
    status = serializers.CharField(required=False, allow_blank=True)
    count = serializers.IntegerField(required=False)
    added = serializers.ListField(child=serializers.CharField(), required=False)
    removed = serializers.ListField(child=serializers.CharField(), required=False)
    error = serializers.CharField(required=False, allow_blank=True)


class AccountPoolRefreshUsageSerializer(serializers.Serializer):
    status = serializers.CharField(required=False, allow_blank=True)
    error = serializers.CharField(required=False, allow_blank=True)


class AccountPoolRefreshedAccountSerializer(serializers.Serializer):
    """What a refresh can change on an account."""

    id = serializers.CharField(required=False)
    status = serializers.CharField(required=False, allow_blank=True)
    models = serializers.ListField(child=serializers.CharField(), required=False)
    discovered_models = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    models_verified = serializers.BooleanField(required=False)
    models_sync = serializers.CharField(required=False, allow_blank=True)
    last_models_sync_at = serializers.CharField(required=False, allow_null=True)
    last_models_sync_error = serializers.CharField(required=False, allow_blank=True)
    quota = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, allow_null=True
    )


class AccountPoolRefreshResponseSerializer(serializers.Serializer):
    """One refreshed account, with a result for each part of the refresh."""

    account = AccountPoolRefreshedAccountSerializer(required=False)
    credentials = serializers.CharField(required=False, allow_blank=True)
    models = AccountPoolRefreshModelsSerializer(required=False)
    usage = AccountPoolRefreshUsageSerializer(required=False)


class AccountPoolLimitResetCreditSerializer(serializers.Serializer):
    type = serializers.CharField(required=False, allow_blank=True)
    status = serializers.CharField(required=False, allow_blank=True)
    granted_at = serializers.CharField(required=False, allow_null=True)
    expires_at = serializers.CharField(required=False, allow_null=True)
    title = serializers.CharField(required=False, allow_blank=True)


class AccountPoolLimitResetStatusSerializer(serializers.Serializer):
    """The limit resets a provider gave an account, apart from its windows,
    which reset by themselves."""

    supported = serializers.BooleanField(required=False)
    state = serializers.CharField(required=False, allow_blank=True)
    can_reset = serializers.BooleanField(required=False)
    available_count = serializers.IntegerField(required=False, allow_null=True)
    next_expires_at = serializers.CharField(required=False, allow_null=True)
    next_available_at = serializers.CharField(required=False, allow_null=True)
    credits = AccountPoolLimitResetCreditSerializer(many=True, required=False)
    synced_at = serializers.CharField(required=False, allow_null=True)


class AccountPoolLimitResetConsumeRequestSerializer(serializers.Serializer):
    # Repeating an ID asks about the same attempt and never spends another reset.
    redeem_request_id = serializers.UUIDField()


class AccountPoolLimitResetResultSerializer(serializers.Serializer):
    outcome = serializers.CharField(required=False)
    # The attempt to repeat while the outcome is "unconfirmed". It is another one
    # than was sent when an earlier attempt has to be finished first.
    redeem_request_id = serializers.UUIDField(required=False)
    windows_reset = serializers.IntegerField(required=False)
    available_count = serializers.IntegerField(required=False)
    reason = serializers.CharField(required=False, allow_blank=True)
    limit_reset = AccountPoolLimitResetStatusSerializer(required=False)
    code = serializers.CharField(required=False)
    detail = serializers.CharField(required=False)


class AccountPoolsHealthResponseSerializer(serializers.Serializer):
    status = serializers.CharField(required=False, allow_blank=True)
    accounts = AccountPoolItemSerializer(many=True, required=False, default=list)


class AccountPoolPolicyRequestSerializer(serializers.Serializer):
    strategy = serializers.CharField(required=False, allow_blank=True)
    allow_personal_accounts = serializers.BooleanField(required=False)
    allow_workspace_accounts = serializers.BooleanField(required=False)
    require_admin_approval = serializers.BooleanField(required=False)
    fallback_to_byok = serializers.BooleanField(required=False)
    fallback_to_credits = serializers.BooleanField(required=False)
    allow_shared_codex_subscriptions = serializers.BooleanField(required=False)
    managed_prompt_caching = serializers.BooleanField(required=False)
    soft_balance_cap_pct = serializers.FloatField(
        required=False, min_value=10, max_value=100
    )
    sticky_affinity_ttl_sec = serializers.IntegerField(
        required=False, min_value=30, max_value=86400
    )


class AccountPoolPolicyResponseSerializer(serializers.Serializer):
    strategy = serializers.CharField(required=False, allow_blank=True)
    allow_personal_accounts = serializers.BooleanField(required=False)
    allow_workspace_accounts = serializers.BooleanField(required=False)
    require_admin_approval = serializers.BooleanField(required=False)
    fallback_to_byok = serializers.BooleanField(required=False)
    fallback_to_credits = serializers.BooleanField(required=False)
    allow_shared_codex_subscriptions = serializers.BooleanField(required=False)
    managed_prompt_caching = serializers.BooleanField(required=False)
    soft_balance_cap_pct = serializers.FloatField(
        required=False, min_value=10, max_value=100
    )
    sticky_affinity_ttl_sec = serializers.IntegerField(
        required=False, min_value=30, max_value=86400
    )
    source = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]


class AccountPoolOAuthStartRequestSerializer(serializers.Serializer):
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    scope = serializers.CharField(required=False, allow_blank=True, default="personal")
    redirect_uri = serializers.CharField(required=False, allow_blank=True)
    callback_url = serializers.CharField(required=False, allow_blank=True)
    client_id = serializers.CharField(required=False, allow_blank=True)
    base_url = serializers.CharField(required=False, allow_blank=True)
    strategy = serializers.CharField(required=False, allow_blank=True)
    flow = serializers.CharField(required=False, allow_blank=True)
    auth_url = serializers.CharField(required=False, allow_blank=True)
    token_url = serializers.CharField(required=False, allow_blank=True)
    scopes = serializers.ListField(child=serializers.CharField(), required=False)


class AccountPoolOAuthStartResponseSerializer(serializers.Serializer):
    flow = serializers.CharField(required=False, allow_blank=True)
    verification_uri = serializers.CharField(required=False, allow_blank=True)
    verification_uri_complete = serializers.CharField(required=False, allow_blank=True)
    user_code = serializers.CharField(required=False, allow_blank=True)
    device_code = serializers.CharField(required=False, allow_blank=True)
    expires_in = serializers.IntegerField(required=False)
    interval = serializers.IntegerField(required=False)
    authorization_url = serializers.CharField(required=False, allow_blank=True)
    state = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    redirect_uri = serializers.CharField(required=False, allow_blank=True)
    needs_manual_callback = serializers.BooleanField(required=False)


class AccountPoolOAuthExchangeRequestSerializer(serializers.Serializer):
    code = serializers.CharField(required=False, allow_blank=True)
    state = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    scope = serializers.CharField(required=False, allow_blank=True, default="personal")
    redirect_uri = serializers.CharField(required=False, allow_blank=True)
    callback_url = serializers.CharField(required=False, allow_blank=True)


class AccountPoolOAuthClientConfigRequestSerializer(serializers.Serializer):
    provider = serializers.CharField(required=False, allow_blank=True)
    client_id = serializers.CharField(required=False, allow_blank=True)
    client_secret = serializers.CharField(required=False, allow_blank=True)
    redirect_uri = serializers.CharField(required=False, allow_blank=True)
    auth_url = serializers.CharField(required=False, allow_blank=True)
    token_url = serializers.CharField(required=False, allow_blank=True)
    scopes = serializers.ListField(child=serializers.CharField(), required=False)


class AccountPoolOAuthClientConfigResponseSerializer(serializers.Serializer):
    provider = serializers.CharField(required=False, allow_blank=True)
    client_id = serializers.CharField(required=False, allow_blank=True)
    has_client_secret = serializers.BooleanField(required=False)
    has_secret = serializers.BooleanField(required=False)
    redirect_uri = serializers.CharField(required=False, allow_blank=True)
    auth_url = serializers.CharField(required=False, allow_blank=True)
    token_url = serializers.CharField(required=False, allow_blank=True)
    scopes = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    configured = serializers.BooleanField(required=False)
    updated_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class AccountPoolOAuthClientConfigListResponseSerializer(serializers.Serializer):
    object = serializers.CharField(required=False, allow_blank=True)
    configs = AccountPoolOAuthClientConfigResponseSerializer(
        many=True, required=False, default=list
    )
    data = AccountPoolOAuthClientConfigResponseSerializer(  # type: ignore[assignment]
        many=True, required=False, default=list
    )


class AccountPoolsAnalyticsQuerySerializer(serializers.Serializer):
    range = serializers.CharField(required=False, default="7d")
    scope = serializers.CharField(required=False, default="all")
    account_pool_id = serializers.CharField(required=False, allow_blank=True)
    api_key_id = serializers.CharField(required=False, allow_blank=True)
    user_id = serializers.CharField(required=False, allow_blank=True)


class AccountPoolsAnalyticsSummarySerializer(serializers.Serializer):
    total_requests = serializers.IntegerField()
    total_tokens = serializers.IntegerField()
    cached_tokens = serializers.IntegerField()
    total_cost_usd = serializers.FloatField()
    error_count = serializers.IntegerField()
    error_rate_pct = serializers.FloatField()
    avg_latency_ms = serializers.FloatField()
    unique_users = serializers.IntegerField()
    unique_api_keys = serializers.IntegerField()
    active_accounts = serializers.IntegerField()


class AccountPoolsAnalyticsByAccountSerializer(serializers.Serializer):
    account_pool_id = serializers.CharField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    provider = serializers.CharField(allow_blank=True)
    scope = serializers.CharField(allow_blank=True)
    requests = serializers.IntegerField()
    tokens = serializers.IntegerField()
    cached_tokens = serializers.IntegerField()
    cost_usd = serializers.FloatField()
    error_count = serializers.IntegerField()
    error_rate_pct = serializers.FloatField()
    last_used_at = serializers.CharField(allow_null=True)
    top_model = serializers.CharField(allow_blank=True)


class AccountPoolsAnalyticsByUserSerializer(serializers.Serializer):
    user_id = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    name = serializers.CharField(allow_blank=True)
    requests = serializers.IntegerField()
    tokens = serializers.IntegerField()
    cached_tokens = serializers.IntegerField()
    cost_usd = serializers.FloatField()
    error_count = serializers.IntegerField()
    error_rate_pct = serializers.FloatField()
    last_used_at = serializers.CharField(allow_null=True)
    account_count = serializers.IntegerField()


class AccountPoolsAnalyticsByApiKeySerializer(serializers.Serializer):
    api_key_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    key_prefix = serializers.CharField(allow_blank=True)
    requests = serializers.IntegerField()
    tokens = serializers.IntegerField()
    cached_tokens = serializers.IntegerField()
    cost_usd = serializers.FloatField()
    error_count = serializers.IntegerField()
    error_rate_pct = serializers.FloatField()
    last_used_at = serializers.CharField(allow_null=True)
    account_count = serializers.IntegerField()


class AccountPoolsAnalyticsLogSerializer(serializers.Serializer):
    id = serializers.CharField()
    timestamp = serializers.CharField(allow_null=True)
    account_pool_id = serializers.CharField()
    account_label = serializers.CharField(allow_blank=True)
    provider = serializers.CharField(allow_blank=True)
    model = serializers.CharField(allow_blank=True)
    user_id = serializers.CharField(allow_blank=True)
    api_key_id = serializers.CharField(allow_blank=True)
    status_code = serializers.IntegerField()
    total_tokens = serializers.IntegerField()
    cost_usd = serializers.FloatField()
    latency_ms = serializers.IntegerField()


class AccountPoolsAnalyticsResponseSerializer(serializers.Serializer):
    range = serializers.CharField()
    scope = serializers.CharField()
    summary = AccountPoolsAnalyticsSummarySerializer()
    by_account = AccountPoolsAnalyticsByAccountSerializer(many=True)
    by_user = AccountPoolsAnalyticsByUserSerializer(many=True)
    by_api_key = AccountPoolsAnalyticsByApiKeySerializer(many=True)
    recent_logs = AccountPoolsAnalyticsLogSerializer(many=True)


class AccountPoolModelSummarySerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    account_count = serializers.IntegerField(required=False)
    active_accounts = serializers.IntegerField(required=False)
    cooling_accounts = serializers.IntegerField(required=False)
    headroom_pct = serializers.FloatField(required=False)
    scopes = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    auth_types = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    quota = serializers.DictField(child=JsonValueField(allow_null=True), required=False)


class AccountPoolsModelsResponseSerializer(serializers.Serializer):
    object = serializers.CharField(required=False, allow_blank=True)
    models = AccountPoolModelSummarySerializer(many=True, required=False, default=list)
    data = AccountPoolModelSummarySerializer(many=True, required=False, default=list)  # type: ignore[assignment]


class AccountPoolRefreshErrorSerializer(serializers.Serializer):
    account_id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    error = serializers.CharField(required=False, allow_blank=True)


class AccountPoolProviderCatalogEntrySerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)
    auth_modes = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    oauth_provider = serializers.CharField(required=False, allow_blank=True)
    default_base_url = serializers.CharField(required=False, allow_blank=True)
    models = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    category = serializers.CharField(required=False, allow_blank=True)


class AccountPoolsModelsRefreshResponseSerializer(serializers.Serializer):
    last_refreshed_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    last_attempt_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    model_count = serializers.IntegerField(required=False)
    live_model_count = serializers.IntegerField(required=False)
    static_fallback_count = serializers.IntegerField(required=False)
    catalog_model_count = serializers.IntegerField(required=False)
    provider_count = serializers.IntegerField(required=False)
    connected_provider_count = serializers.IntegerField(required=False)
    live_synced = serializers.IntegerField(required=False)
    live_failed = serializers.IntegerField(required=False)
    errors = AccountPoolRefreshErrorSerializer(many=True, required=False, default=list)  # type: ignore[assignment]
    providers = AccountPoolProviderCatalogEntrySerializer(
        many=True, required=False, default=list
    )
    models = AccountPoolModelSummarySerializer(many=True, required=False, default=list)


class AccountPoolTestRequestSerializer(serializers.Serializer):
    model = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    account_id = serializers.CharField(required=False, allow_blank=True)
    prompt = serializers.CharField(required=False, allow_blank=True)
    system = serializers.CharField(required=False, allow_blank=True)
    max_tokens = serializers.IntegerField(required=False, min_value=0)


class AccountPoolTestAccountSerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    provider = serializers.CharField(required=False, allow_blank=True)
    scope = serializers.CharField(required=False, allow_blank=True)
    auth_type = serializers.CharField(required=False, allow_blank=True)
    key_fingerprint = serializers.CharField(required=False, allow_blank=True)


class AccountPoolTestUsageSerializer(serializers.Serializer):
    prompt_tokens = serializers.IntegerField(required=False)
    completion_tokens = serializers.IntegerField(required=False)
    total_tokens = serializers.IntegerField(required=False)
    cache_read_tokens = serializers.IntegerField(required=False)
    cache_write_tokens = serializers.IntegerField(required=False)


class AccountPoolTestResponseSerializer(serializers.Serializer):
    status = serializers.CharField(required=False, allow_blank=True)
    requested_model = serializers.CharField(required=False, allow_blank=True)
    model = serializers.CharField(required=False, allow_blank=True)
    reply = serializers.CharField(required=False, allow_blank=True)
    finish_reason = serializers.CharField(required=False, allow_blank=True)
    routed_account = AccountPoolTestAccountSerializer(required=False, allow_null=True)
    latency_ms = serializers.IntegerField(required=False)
    usage = AccountPoolTestUsageSerializer(required=False)
    cache_read_tokens = serializers.IntegerField(required=False)
    sticky_account_hit = serializers.BooleanField(required=False)
    strategy = serializers.CharField(required=False, allow_blank=True)
    attempts = serializers.IntegerField(required=False)


class AccountPoolOAuthCallbackQuerySerializer(serializers.Serializer):
    state = serializers.CharField(required=False, allow_blank=True)
    code = serializers.CharField(required=False, allow_blank=True)
    error = serializers.CharField(required=False, allow_blank=True)


class AccountPoolOAuthCallbackResponseSerializer(serializers.Serializer):
    account = AccountPoolItemSerializer(required=False)
    provider = serializers.CharField(required=False, allow_blank=True)
    state = serializers.CharField(required=False, allow_blank=True)
