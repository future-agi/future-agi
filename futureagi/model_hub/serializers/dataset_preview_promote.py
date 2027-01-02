"""Request and response contracts for promoting a dataset preview into a ranked ExperimentRun."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer


class DatasetPreviewPromoteRequestSerializer(StrictInputSerializer):
    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    eval_template_id = serializers.UUIDField(
        required=False, allow_null=True, default=None
    )
    custom_eval_config_id = serializers.UUIDField(
        required=False, allow_null=True, default=None
    )
    dataset_version_id = serializers.UUIDField(
        required=False, allow_null=True, default=None
    )
    column_mapping = serializers.DictField(
        child=serializers.CharField(max_length=255, allow_blank=False),
        required=False,
        default=dict,
    )
    row_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_null=True,
        default=None,
        max_length=500,
    )
    run_id = serializers.UUIDField(required=False, allow_null=True, default=None)

    def validate_column_mapping(self, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 100 or any(not key.strip() or len(key) > 128 for key in value):
            raise serializers.ValidationError(
                "column_mapping allows at most 100 non-empty keys up to 128 chars."
            )
        return value

    def validate(self, attrs: dict) -> dict:
        if not attrs.get("eval_template_id") and not attrs.get("custom_eval_config_id"):
            raise serializers.ValidationError(
                "Either eval_template_id or custom_eval_config_id is required."
            )
        return attrs


class DatasetPreviewPromoteProgressQuerySerializer(serializers.Serializer):
    run_id = serializers.UUIDField()


class DatasetPreviewPromoteProgressSerializer(serializers.Serializer):
    status = serializers.CharField()
    total_rows = serializers.IntegerField()
    scored_rows = serializers.IntegerField()
    failed_rows = serializers.IntegerField()
    pending_rows = serializers.IntegerField()
    percent_complete = serializers.FloatField()
    # No row finished for hours: sending run_id again resumes the run.
    stalled = serializers.BooleanField()


class DatasetPreviewPromoteResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    run_id = serializers.UUIDField()
    ordinal = serializers.IntegerField(allow_null=True)
    label = serializers.CharField(allow_null=True)  # type: ignore[assignment]  # type: ignore[assignment]
    name = serializers.CharField()
    status = serializers.CharField()
    dataset_id = serializers.UUIDField()
    dataset_version_id = serializers.UUIDField()
    evaluator_metric_id = serializers.UUIDField()
    evaluator_version_id = serializers.UUIDField()
    metric_key = serializers.CharField(allow_blank=True)
    app_url = serializers.CharField()
    persisted_score = serializers.FloatField(allow_null=True)
    progress = DatasetPreviewPromoteProgressSerializer()


class DatasetPreviewPromoteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetPreviewPromoteResultSerializer()
