from rest_framework import serializers


class ManagedCatalogModelSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    created = serializers.IntegerField(required=False)
    provider = serializers.CharField()
    vendor = serializers.CharField(allow_blank=True)
    context_length = serializers.IntegerField(required=False)
    max_output_tokens = serializers.IntegerField(required=False)
    input_modalities = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    output_modalities = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    supported_parameters = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    input_per_mtok = serializers.FloatField(required=False)
    output_per_mtok = serializers.FloatField(required=False)
    cache_read_per_mtok = serializers.FloatField(required=False)
    billed_input_per_mtok = serializers.FloatField(required=False)
    billed_output_per_mtok = serializers.FloatField(required=False)
    dynamic_price = serializers.BooleanField(required=False)


class ManagedCatalogProviderSerializer(serializers.Serializer):
    provider = serializers.CharField()
    # The API field is named source, as Field's own attribute is.
    source = serializers.CharField()  # type: ignore[assignment]
    fetched_at = serializers.CharField()
    models = serializers.IntegerField()
    endpoints = serializers.IntegerField(required=False)


class ManagedCatalogPriceCardExpirySerializer(serializers.Serializer):
    provider = serializers.CharField()
    as_of = serializers.CharField()
    days_until_stale = serializers.IntegerField()
    near_stale = serializers.BooleanField()
    stale = serializers.BooleanField()
    warning_banner = serializers.CharField(required=False, allow_blank=True)


class ManagedCatalogResultSerializer(serializers.Serializer):
    available = serializers.BooleanField(
        required=False,
        help_text=(
            "False when the gateway offers no managed models, as GET "
            "/agentcc/managed-models/ reports: providers and models are empty. "
            "Absent otherwise."
        ),
    )
    snapshot_id = serializers.CharField(required=False, allow_blank=True)
    stale = serializers.BooleanField(required=False)
    age_seconds = serializers.FloatField(required=False)
    providers = ManagedCatalogProviderSerializer(many=True)
    models = ManagedCatalogModelSerializer(many=True)
    price_card_expiry = ManagedCatalogPriceCardExpirySerializer(
        many=True,
        required=False,
        help_text=(
            "Freshness status for each loaded bundled provider price card so "
            "the console can warn before a card goes stale."
        ),
    )


class ManagedCatalogResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ManagedCatalogResultSerializer()


class ManagedModelsStatusResultSerializer(serializers.Serializer):
    available = serializers.BooleanField(
        help_text="The gateway offers managed models (it has managed providers)."
    )
    enabled = serializers.BooleanField(
        help_text="This organization has enabled managed models on its usage balance."
    )
    balance_usd = serializers.FloatField(allow_null=True)
    allow_data_collection = serializers.BooleanField(required=False)


class ManagedModelsStatusResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ManagedModelsStatusResultSerializer()
