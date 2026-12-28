"""Contracts of the public custom model price routes (``model-prices``).

Prices are USD per 1M tokens, exactly as the model stores them; the field
names carry the unit. Cache-read, cache-write, and reasoning rates are stored
and returned on price history entries, but are not yet applied to trace span
costs (only input and output rates are used during span pricing).
"""

from rest_framework import serializers

from model_hub.serializers.contracts import _TokenPriceField

# (public field, stored column)
RATE_FIELDS = (
    ("input_price_per_million", "input_token_cost"),
    ("output_price_per_million", "output_token_cost"),
    ("cache_read_price_per_million", "cache_read_token_cost"),
    ("cache_write_price_per_million", "cache_write_token_cost"),
    ("reasoning_price_per_million", "reasoning_token_cost"),
)


class PublicModelPriceWriteSerializer(serializers.Serializer):
    """Append one effective-dated price to an existing custom model."""

    model_name = serializers.CharField(
        help_text="The custom model's name, matched exactly."
    )
    input_price_per_million = _TokenPriceField()
    output_price_per_million = _TokenPriceField()
    cache_read_price_per_million = _TokenPriceField(required=False, allow_null=True)
    cache_write_price_per_million = _TokenPriceField(required=False, allow_null=True)
    reasoning_price_per_million = _TokenPriceField(required=False, allow_null=True)
    effective_from = serializers.DateTimeField(
        required=False,
        help_text="Defaults to now. A price dated more than a few minutes in the "
        "past is refused unless late_spans_only is true.",
    )
    late_spans_only = serializers.BooleanField(required=False, default=False)


class PublicModelPriceEntrySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    effective_from = serializers.DateTimeField()
    input_price_per_million = serializers.FloatField()
    output_price_per_million = serializers.FloatField()
    cache_read_price_per_million = serializers.FloatField(allow_null=True)
    cache_write_price_per_million = serializers.FloatField(allow_null=True)
    reasoning_price_per_million = serializers.FloatField(allow_null=True)
    created_at = serializers.DateTimeField()


class PublicModelPriceSerializer(serializers.Serializer):
    """A custom model with the price in effect now and its full history."""

    id = serializers.UUIDField()
    model_name = serializers.CharField()
    match_pattern = serializers.CharField(allow_blank=True)
    match_priority = serializers.IntegerField()
    provider = serializers.CharField()
    input_price_per_million = serializers.FloatField()
    output_price_per_million = serializers.FloatField()
    cache_read_price_per_million = serializers.FloatField(allow_null=True)
    cache_write_price_per_million = serializers.FloatField(allow_null=True)
    reasoning_price_per_million = serializers.FloatField(allow_null=True)
    effective_from = serializers.DateTimeField()
    created_at = serializers.DateTimeField()
    history = PublicModelPriceEntrySerializer(many=True)


class PublicModelPriceListResponseSerializer(serializers.Serializer):
    data = PublicModelPriceSerializer(many=True)  # type: ignore[assignment]


class PublicModelPriceResponseSerializer(serializers.Serializer):
    data = PublicModelPriceSerializer()  # type: ignore[assignment]


class PublicModelPriceEntryResponseSerializer(serializers.Serializer):
    data = PublicModelPriceEntrySerializer()  # type: ignore[assignment]


class PublicModelPriceListQuerySerializer(serializers.Serializer):
    """The list takes no parameters."""
