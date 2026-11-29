from rest_framework import serializers

from model_hub.services.human_agreement import SLICE_DIMENSIONS
from tracer.serializers.filters import StrictInputSerializer


class HumanAgreementQuerySerializer(StrictInputSerializer):
    slice_by = serializers.ChoiceField(choices=SLICE_DIMENSIONS, required=False)
    window = serializers.RegexField(
        r"^[1-9][0-9]{0,2}[dw]$",
        required=False,
        help_text="Rolling observation window, e.g. 7d or 4w. Omit for all history.",
    )
    label_id = serializers.UUIDField(required=False)


class AgreementMatrixCellSerializer(serializers.Serializer):
    judge = serializers.CharField()
    human = serializers.CharField()
    count = serializers.IntegerField()


class HumanAgreementMetricsSerializer(serializers.Serializer):
    accuracy = serializers.FloatField(allow_null=True)
    kappa = serializers.FloatField(allow_null=True)
    n = serializers.IntegerField()
    confusion_matrix = AgreementMatrixCellSerializer(many=True)
    excluded = serializers.DictField(child=serializers.IntegerField())


class HumanAgreementSliceSerializer(HumanAgreementMetricsSerializer):
    value = serializers.CharField(allow_null=True)


class HumanAgreementReportSerializer(HumanAgreementMetricsSerializer):
    slice_by = serializers.ChoiceField(choices=SLICE_DIMENSIONS, allow_null=True)
    slices = HumanAgreementSliceSerializer(many=True)


class _NullableHumanAgreementResultSerializer(HumanAgreementReportSerializer):
    class Meta:
        # Swagger 2 references cannot carry field-level nullability.
        ref_name = None


class HumanAgreementResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = _NullableHumanAgreementResultSerializer(allow_null=True)
