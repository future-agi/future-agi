"""Wire contract for the read-only evaluation version impact preview."""

from rest_framework import serializers

from model_hub.services.eval_version_impact_sample import MAX_PREVIEW_SAMPLE_SIZE


class EvalVersionImpactQuerySerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    metric_id = serializers.UUIDField(required=False)
    sample_size = serializers.IntegerField(
        min_value=1,
        max_value=MAX_PREVIEW_SAMPLE_SIZE,
        required=False,
        help_text=(
            f"Run the selected version on up to {MAX_PREVIEW_SAMPLE_SIZE} stored "
            "outputs without persisting changes."
        ),
    )
    run_sample = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            f"When true and sample_size is omitted, evaluate up to "
            f"{MAX_PREVIEW_SAMPLE_SIZE} stored outputs with the selected version."
        ),
    )

    def to_internal_value(self, data):
        if hasattr(data, "getlist") and any(
            len(data.getlist(key)) != 1 for key in data
        ):
            raise serializers.ValidationError("Provide each query parameter once.")
        # QueryDict treats an optional empty UUID as an omitted HTML field.
        # A supplied query value must be validated, including an empty string.
        return super().to_internal_value({key: data[key] for key in data})


class EvalVersionImpactChangeSerializer(serializers.Serializer):
    field = serializers.CharField()
    label_text = serializers.CharField()
    from_value = serializers.CharField(allow_null=True, allow_blank=True)
    to_value = serializers.CharField(allow_null=True, allow_blank=True)

    def get_fields(self):
        # "label", "from" and "to" clash with Field.label or Python keywords,
        # so they are declared under other names and published in this order.
        fields = super().get_fields()
        return {
            "field": fields["field"],
            "label": fields["label_text"],
            "from": fields["from_value"],
            "to": fields["to_value"],
        }


class EvalVersionImpactModelSerializer(serializers.Serializer):
    model = serializers.CharField(allow_null=True)
    calls = serializers.IntegerField(min_value=0)


class EvalVersionActionSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["experiment", "external"], allow_null=True)
    metric_id = serializers.UUIDField()
    experiment_id = serializers.UUIDField(allow_null=True)
    reason = serializers.CharField(allow_null=True)


class EvalVersionImpactSampledScoreSerializer(serializers.Serializer):
    example_id = serializers.UUIDField()
    trial_number = serializers.IntegerField(min_value=1)
    row_number = serializers.IntegerField(min_value=1)
    old_score = serializers.FloatField(allow_null=True)
    old_passed = serializers.BooleanField(allow_null=True)
    new_score = serializers.FloatField(allow_null=True)
    new_passed = serializers.BooleanField(allow_null=True)
    flipped = serializers.BooleanField()
    status = serializers.ChoiceField(choices=["assessed", "not_assessed", "error"])
    explanation = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )


class EvalVersionImpactResultSerializer(serializers.Serializer):
    version_action = EvalVersionActionSerializer()
    template_id = serializers.UUIDField()
    eval_key = serializers.UUIDField()
    eval_name = serializers.CharField()
    version = serializers.CharField()
    run_id = serializers.UUIDField()
    run_label = serializers.CharField()
    run_version = serializers.CharField()
    changes = EvalVersionImpactChangeSerializer(many=True)
    would_flip = serializers.ListField(child=serializers.UUIDField())
    would_flip_rows = serializers.ListField(child=serializers.IntegerField(min_value=1))
    fail_to_pass = serializers.IntegerField(min_value=0)
    pass_to_fail = serializers.IntegerField(min_value=0)
    cells = serializers.IntegerField(min_value=0)
    kept = serializers.IntegerField(min_value=0)
    judge_calls = serializers.IntegerField(min_value=0, allow_null=True)
    by_model = EvalVersionImpactModelSerializer(many=True)
    estimate_usd = serializers.FloatField(min_value=0, allow_null=True)
    preview_complete = serializers.BooleanField()
    definition_complete = serializers.BooleanField()
    uncomputed_cells = serializers.IntegerField(min_value=0)
    unassessed_cells = serializers.IntegerField(min_value=0)
    preview_message = serializers.CharField(allow_null=True)
    sampled_cells = serializers.IntegerField(
        min_value=0, max_value=MAX_PREVIEW_SAMPLE_SIZE, required=False
    )
    sample_limit = serializers.IntegerField(
        min_value=1, max_value=MAX_PREVIEW_SAMPLE_SIZE, required=False
    )
    sampled_scores = EvalVersionImpactSampledScoreSerializer(many=True, required=False)


class EvalVersionImpactResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = EvalVersionImpactResultSerializer()
