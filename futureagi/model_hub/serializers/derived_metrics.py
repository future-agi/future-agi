"""Strict request and nested response contracts for dataset run metrics."""

from uuid import UUID

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer


class DerivedMetricsQuerySerializer(StrictInputSerializer):
    runs = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    formula = serializers.CharField(required=False, allow_blank=True, max_length=2000)

    def validate_runs(self, value):
        parts = [part.strip() for part in value.split(",") if part.strip()]
        if len(parts) > 50:
            raise serializers.ValidationError("Select at most 50 distinct runs.")
        try:
            ids = [str(UUID(part)) for part in parts]
        except ValueError as exc:
            raise serializers.ValidationError("Run IDs must be UUIDs.") from exc
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError("Run IDs must be unique.")
        return ids


class DerivedMetricSerializer(StrictInputSerializer):
    id = serializers.CharField(required=False, max_length=100)
    name = serializers.RegexField(
        r"^[a-z][a-z0-9_]{0,39}$",
        max_length=40,
        error_messages={
            "invalid": (
                "Use lowercase letters, digits and _ (start with a letter, max 40)."
            )
        },
    )
    formula = serializers.CharField(
        max_length=2000,
        error_messages={"blank": "Write a formula."},
    )
    format = serializers.ChoiceField(
        choices=("percent", "number", "usd", "ms"),
        error_messages={"invalid_choice": "Pick a format."},
    )
    higher_is_better = serializers.BooleanField(required=False)

    class Meta:
        ref_name = "ModelHubDerivedMetric"


class DerivedMetricsRequestSerializer(StrictInputSerializer):
    metrics = DerivedMetricSerializer(
        many=True,
        max_length=50,
        error_messages={"not_a_list": "Send {{metrics: [...]}}."},
    )


class DerivedMetricValueSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    parts = serializers.DictField(child=serializers.FloatField(allow_null=True))


class DerivedMetricResultSerializer(DerivedMetricSerializer):
    id = serializers.CharField()
    # Invalid draft expressions are echoed with errors.draft.
    formula = serializers.CharField(allow_blank=True)

    class Meta:
        ref_name = "ModelHubDerivedMetricResult"


class DerivedMetricsResultSerializer(serializers.Serializer):
    metrics = DerivedMetricResultSerializer(many=True)
    values = serializers.DictField(
        child=serializers.DictField(child=DerivedMetricValueSerializer()),
        required=False,
    )
    errors = serializers.DictField(child=serializers.CharField(), required=False)


class DerivedMetricsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DerivedMetricsResultSerializer()
