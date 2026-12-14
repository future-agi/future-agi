"""Request and response serializers for Connected Accounts (`/agentcc/account-pools*`)."""

from rest_framework import serializers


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
    oauth_provider = serializers.CharField(required=False, allow_blank=True)
    owner_name = serializers.CharField(required=False, allow_blank=True)
    owner_email = serializers.CharField(required=False, allow_blank=True)
    priority = serializers.IntegerField(required=False)
    weight = serializers.IntegerField(required=False)
    daily_token_cap = serializers.IntegerField(required=False)
    monthly_usd_cap = serializers.FloatField(required=False)
    needs_reconnect = serializers.BooleanField(required=False)
    created_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class AccountPoolsListResponseSerializer(serializers.Serializer):
    accounts = AccountPoolItemSerializer(many=True, required=False, default=list)
    rehydrated = serializers.BooleanField(required=False)
    source = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]


class AccountPoolCreateRequestSerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    auth_type = serializers.CharField(required=False, allow_blank=True)
    scope = serializers.CharField(required=False, allow_blank=True, default="personal")
    owner_user_id = serializers.CharField(required=False, allow_blank=True)
    credentials = serializers.DictField(required=False, allow_null=True)
    models = serializers.ListField(child=serializers.CharField(), required=False)
    user_models = serializers.ListField(child=serializers.CharField(), required=False)
    oauth_provider = serializers.CharField(required=False, allow_blank=True)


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


class AccountPoolPolicyResponseSerializer(serializers.Serializer):
    strategy = serializers.CharField(required=False, allow_blank=True)
    allow_personal_accounts = serializers.BooleanField(required=False)
    allow_workspace_accounts = serializers.BooleanField(required=False)
    require_admin_approval = serializers.BooleanField(required=False)
    fallback_to_byok = serializers.BooleanField(required=False)
    fallback_to_credits = serializers.BooleanField(required=False)
    allow_shared_codex_subscriptions = serializers.BooleanField(required=False)
    source = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]


class AccountPoolOAuthStartRequestSerializer(serializers.Serializer):
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    scope = serializers.CharField(required=False, allow_blank=True, default="personal")
    redirect_uri = serializers.CharField(required=False, allow_blank=True)
    auth_url = serializers.CharField(required=False, allow_blank=True)
    token_url = serializers.CharField(required=False, allow_blank=True)
    scopes = serializers.ListField(child=serializers.CharField(), required=False)


class AccountPoolOAuthStartResponseSerializer(serializers.Serializer):
    authorization_url = serializers.CharField(required=False, allow_blank=True)
    state = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)


class AccountPoolOAuthExchangeRequestSerializer(serializers.Serializer):
    code = serializers.CharField(required=False, allow_blank=True)
    state = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]
    scope = serializers.CharField(required=False, allow_blank=True, default="personal")
    redirect_uri = serializers.CharField(required=False, allow_blank=True)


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


class AccountPoolsAnalyticsByAccountSerializer(serializers.Serializer):
    account_pool_id = serializers.CharField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    provider = serializers.CharField(allow_blank=True)
    scope = serializers.CharField(allow_blank=True)
    requests = serializers.IntegerField()
    tokens = serializers.IntegerField()
    cost_usd = serializers.FloatField()
    error_rate_pct = serializers.FloatField()
    top_model = serializers.CharField(allow_blank=True)


class AccountPoolsAnalyticsByUserSerializer(serializers.Serializer):
    user_id = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    name = serializers.CharField(allow_blank=True)
    requests = serializers.IntegerField()
    tokens = serializers.IntegerField()
    cost_usd = serializers.FloatField()
    error_rate_pct = serializers.FloatField()
    account_count = serializers.IntegerField()


class AccountPoolsAnalyticsByApiKeySerializer(serializers.Serializer):
    api_key_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    key_prefix = serializers.CharField(allow_blank=True)
    requests = serializers.IntegerField()
    tokens = serializers.IntegerField()
    cost_usd = serializers.FloatField()
    error_rate_pct = serializers.FloatField()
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


class AccountPoolsModelsResponseSerializer(serializers.Serializer):
    models = serializers.ListField(child=serializers.DictField(), required=False)
    accounts = serializers.ListField(child=serializers.DictField(), required=False)
    count = serializers.IntegerField(required=False)


class AccountPoolsModelsRefreshResponseSerializer(serializers.Serializer):
    status = serializers.CharField(required=False)
    refreshed = serializers.IntegerField(required=False)
    live_model_count = serializers.IntegerField(required=False)
    static_model_count = serializers.IntegerField(required=False)
    failed = serializers.IntegerField(required=False)
    skipped = serializers.IntegerField(required=False)
    model_count = serializers.IntegerField(required=False)
    models = serializers.ListField(child=serializers.DictField(), required=False)
    accounts = serializers.ListField(child=serializers.DictField(), required=False)


class AccountPoolsTestRequestSerializer(serializers.Serializer):
    model = serializers.CharField(required=False, allow_blank=True)
    account_id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    prompt = serializers.CharField(required=False, allow_blank=True)
    max_tokens = serializers.IntegerField(required=False, min_value=1, max_value=4096)


class AccountPoolsTestResponseSerializer(serializers.Serializer):
    status = serializers.CharField(required=False)
    ok = serializers.BooleanField(required=False)
    model = serializers.CharField(required=False, allow_blank=True)
    account_id = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True)
    latency_ms = serializers.FloatField(required=False)
    content = serializers.CharField(required=False, allow_blank=True)
    error = serializers.CharField(required=False, allow_blank=True)


class AccountPoolsModelsRefreshRequestSerializer(serializers.Serializer):
    account_ids = serializers.ListField(child=serializers.CharField(), required=False)
