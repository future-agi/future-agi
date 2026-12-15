from rest_framework import serializers


class JudgeAgreementQuerySerializer(serializers.Serializer):
    user_eval_metric_id = serializers.UUIDField(required=False)
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=["dataset", "experiment"], required=False
    )
    include_post = serializers.BooleanField(required=False, default=False)
    limit = serializers.IntegerField(
        required=False, default=2000, min_value=1, max_value=5000
    )


class JudgeAgreementOverallSerializer(serializers.Serializer):
    n = serializers.IntegerField()
    accuracy = serializers.FloatField(allow_null=True)
    cohens_kappa = serializers.FloatField(allow_null=True)
    categories = serializers.ListField(child=serializers.CharField())
    confusion = serializers.ListField(
        child=serializers.ListField(child=serializers.IntegerField())
    )


class JudgeAgreementSliceSerializer(serializers.Serializer):
    key = serializers.CharField()
    n = serializers.IntegerField()
    accuracy = serializers.FloatField(allow_null=True)
    cohens_kappa = serializers.FloatField(allow_null=True)


class JudgeAgreementSkippedSerializer(serializers.Serializer):
    no_cell = serializers.IntegerField()
    errored_cell = serializers.IntegerField()
    unparseable = serializers.IntegerField()
    post = serializers.IntegerField()


class JudgeAgreementSlicesSerializer(serializers.Serializer):
    by_metric = JudgeAgreementSliceSerializer(many=True)
    by_source = JudgeAgreementSliceSerializer(many=True)
    by_timing = JudgeAgreementSliceSerializer(many=True)


class JudgeAgreementResultSerializer(serializers.Serializer):
    template_id = serializers.CharField()
    output_type = serializers.CharField()
    comparable = serializers.BooleanField()
    reason_if_not = serializers.CharField(allow_null=True)
    n_feedback = serializers.IntegerField()
    n_pairs = serializers.IntegerField()
    n_skipped = JudgeAgreementSkippedSerializer()
    truncated = serializers.BooleanField()
    overall = JudgeAgreementOverallSerializer(allow_null=True)
    slices = JudgeAgreementSlicesSerializer()


class JudgeAgreementResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = JudgeAgreementResultSerializer()
