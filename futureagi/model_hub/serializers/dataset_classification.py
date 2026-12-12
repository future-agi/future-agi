"""Strict setup, preview and classification response contracts."""

import json

from rest_framework import serializers

from model_hub.serializers.results_analysis import ResultsAnalysisQuerySerializer
from tfc.utils.api_serializers import StrictInputSerializer

PREDICTED_MESSAGE = "Predicted is `output` or a path into it, like output.intent."


def predicted_field(**kwargs):
    return serializers.RegexField(
        regex=r"\Aoutput(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z",
        max_length=512,
        error_messages={
            "invalid": PREDICTED_MESSAGE,
            "blank": PREDICTED_MESSAGE,
            "required": PREDICTED_MESSAGE,
        },
        **kwargs,
    )


class ClassificationSetupSerializer(StrictInputSerializer):
    truth_column = serializers.UUIDField(
        error_messages={
            "invalid": "Pick the truth column.",
            "required": "Pick the truth column.",
            "null": "Pick the truth column.",
        }
    )
    predicted = predicted_field()
    positive = serializers.CharField(
        required=False,
        default=None,
        allow_null=True,
        allow_blank=True,
        max_length=512,
    )
    label_map = serializers.DictField(
        child=serializers.CharField(max_length=512, allow_blank=True),
        required=False,
        default=dict,
        allow_null=True,
    )

    def validate_positive(self, value):
        return (value.strip().lower() or None) if value is not None else None

    def validate_label_map(self, value):
        if value is None:
            return {}
        if len(value) > 256 or any(len(key) > 512 for key in value):
            raise serializers.ValidationError("Label map exceeds the read bound.")
        return {
            key.strip().lower(): label.strip().lower()
            for key, label in value.items()
            if key.strip()
            and label.strip()
            and key.strip().lower() != label.strip().lower()
        }


class ClassificationQuerySerializer(StrictInputSerializer):
    runs = serializers.CharField(required=False, allow_blank=True, max_length=8 * 37)
    truth_column = serializers.UUIDField(required=False)
    predicted = predicted_field(required=False, default="output")
    positive = serializers.CharField(required=False, allow_blank=True, max_length=512)
    label_map = serializers.CharField(required=False, max_length=16384)

    def validate_runs(self, value):
        if not value:
            return []
        return ResultsAnalysisQuerySerializer().validate_runs(value)

    def validate_label_map(self, value):
        try:
            raw = json.loads(value)
        except (ValueError, RecursionError) as exc:
            raise serializers.ValidationError(
                "label_map must be a JSON object.",
            ) from exc
        field = ClassificationSetupSerializer().fields["label_map"]
        clean = field.run_validation(raw)
        return ClassificationSetupSerializer().validate_label_map(clean)


class ClassificationColumnSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    data_type = serializers.CharField(allow_null=True)


class ClassificationIntervalSerializer(serializers.Serializer):
    low = serializers.FloatField()
    high = serializers.FloatField()


class ClassificationAccuracySerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    ci = ClassificationIntervalSerializer(allow_null=True)


class ClassificationPositiveSerializer(serializers.Serializer):
    label = serializers.CharField()
    precision = serializers.FloatField()
    recall = serializers.FloatField()
    f1 = serializers.FloatField()
    support = serializers.IntegerField(min_value=0)


class ClassificationClassSerializer(ClassificationPositiveSerializer):
    predicted = serializers.IntegerField(min_value=0)


class ClassificationCellSerializer(serializers.Serializer):
    truth = serializers.CharField()
    predicted = serializers.CharField()
    count = serializers.IntegerField(min_value=0)
    row_ids = serializers.ListField(child=serializers.UUIDField())


class ClassificationMatrixSerializer(serializers.Serializer):
    labels = serializers.ListField(child=serializers.CharField())
    cells = ClassificationCellSerializer(many=True)


class ClassificationRunSerializer(serializers.Serializer):
    n = serializers.IntegerField(min_value=0)
    unparsed = serializers.IntegerField(min_value=0)
    correct = serializers.IntegerField(min_value=0)
    accuracy = ClassificationAccuracySerializer()
    macro_f1 = serializers.FloatField(allow_null=True)
    classes = ClassificationClassSerializer(many=True)
    positive = ClassificationPositiveSerializer(allow_null=True)
    matrix = ClassificationMatrixSerializer()


class ClassificationResultSerializer(serializers.Serializer):
    setup = ClassificationSetupSerializer(allow_null=True)
    columns = ClassificationColumnSerializer(many=True)
    runs = serializers.DictField(child=ClassificationRunSerializer(), required=False)
    truth_labels = serializers.ListField(child=serializers.CharField(), required=False)
    predicted_labels = serializers.ListField(
        child=serializers.CharField(),
        required=False,
    )


class ClassificationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ClassificationResultSerializer()


class ClassificationSavedResultSerializer(serializers.Serializer):
    setup = ClassificationSetupSerializer()


class ClassificationSavedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ClassificationSavedResultSerializer()
