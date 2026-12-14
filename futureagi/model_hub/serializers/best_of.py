"""Strict inputs and the two Best-of GET result shapes."""

from uuid import UUID

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer


def distinct_ids(values, *, runs=False):
    values = [str(value) for value in values]
    if runs and not 2 <= len(values) <= 8:
        raise serializers.ValidationError("Pick 2 to 8 runs.")
    if len(values) != len(set(values)):
        message = "Pick distinct runs." if runs else "Pick distinct rows."
        raise serializers.ValidationError(message)
    return values


class BestOfQuerySerializer(StrictInputSerializer):
    id = serializers.UUIDField(required=False)
    example_id = serializers.UUIDField(required=False)
    runs = serializers.CharField(required=False, max_length=8 * 37)
    row_ids = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=10000 * 37,
    )

    def validate_runs(self, value):
        return distinct_ids(self._ids(value), runs=True)

    def validate_row_ids(self, value):
        return distinct_ids(self._ids(value) if value else [])

    def _ids(self, value):
        try:
            return [str(UUID(part.strip())) for part in value.split(",")]
        except (ValueError, TypeError, AttributeError) as exc:
            raise serializers.ValidationError(
                "Expected comma-separated UUIDs."
            ) from exc

    def validate(self, attrs):
        if "id" in attrs and any(
            key in attrs for key in ("runs", "row_ids", "example_id")
        ):
            raise serializers.ValidationError("Pass id or runs, not both.")
        if "id" not in attrs and "runs" not in attrs:
            raise serializers.ValidationError("Pass runs when reading options.")
        return attrs


class BestOfWriteSerializer(StrictInputSerializer):
    run_ids = serializers.ListField(child=serializers.UUIDField(), max_length=8)
    eval_id = serializers.CharField(max_length=128)
    mode = serializers.ChoiceField(
        choices=["max_score"],
        default="max_score",
        error_messages={
            "invalid_choice": "Only stored-score mode (max_score) is supported.",
        },
    )
    row_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=10000,
    )

    def validate_run_ids(self, value):
        return distinct_ids(value, runs=True)

    def validate_row_ids(self, value):
        return distinct_ids(value)


class BestOfEvalSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    output_type = serializers.ChoiceField(choices=["score", "pass_fail"])
    judge = serializers.BooleanField()
    judge_model = serializers.CharField(allow_null=True)


class BestOfIntervalSerializer(serializers.Serializer):
    low = serializers.FloatField()
    high = serializers.FloatField()


class BestOfShareSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    wins = serializers.IntegerField(min_value=0)
    ties = serializers.IntegerField(min_value=0)
    share = serializers.FloatField()
    ci = BestOfIntervalSerializer()


class BestOfRowSerializer(serializers.Serializer):
    example_id = serializers.UUIDField()
    row_order = serializers.IntegerField(min_value=1)
    order = serializers.ListField(child=serializers.UUIDField())
    scores = serializers.DictField(child=serializers.FloatField())
    winner = serializers.CharField(allow_null=True)
    tied = serializers.ListField(child=serializers.UUIDField())
    skipped = serializers.BooleanField()


class BestOfSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    dataset_id = serializers.UUIDField()
    run_ids = serializers.ListField(child=serializers.UUIDField())
    eval_key = serializers.CharField()
    eval_name = serializers.CharField()
    output_type = serializers.ChoiceField(choices=["score", "pass_fail"])
    mode = serializers.ChoiceField(choices=["max_score"])
    row_ids = serializers.ListField(child=serializers.UUIDField(), allow_null=True)
    status = serializers.ChoiceField(choices=["completed"])
    judge_model = serializers.CharField(allow_null=True)
    judge_calls = serializers.IntegerField(min_value=0)
    judge_cost_usd = serializers.FloatField()
    n = serializers.IntegerField(min_value=0)
    skipped = serializers.IntegerField(min_value=0)
    ties = serializers.IntegerField(min_value=0)
    shares = BestOfShareSerializer(many=True)
    created_at = serializers.DateTimeField()


class BestOfResultSerializer(BestOfSummarySerializer):
    rows = BestOfRowSerializer(many=True)


class BestOfOptionsSerializer(serializers.Serializer):
    evals = BestOfEvalSerializer(many=True)
    rows = serializers.IntegerField(min_value=0)
    outputs = serializers.IntegerField(min_value=0)
    history = BestOfSummarySerializer(many=True)


class BestOfReadResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.DictField()

    def validate_result(self, value):
        # Swagger 2 cannot express a union. Validate both branches explicitly.
        shape = BestOfResultSerializer if "id" in value else BestOfOptionsSerializer
        serializer = shape(data=value)
        serializer.is_valid(raise_exception=True)
        return value


class BestOfCreatedSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=["completed"])


class BestOfCreatedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = BestOfCreatedSerializer()
