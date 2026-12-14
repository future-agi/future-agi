"""Public declared-schema request and response contracts."""

from rest_framework import serializers

from model_hub.services.dataset_schema import validate_definition
from model_hub.services.dataset_transforms import TRANSFORM_KINDS, validate_transforms
from tfc.utils.api_serializers import StrictInputSerializer


class DatasetSchemaTransformSerializer(StrictInputSerializer):
    column = serializers.CharField(max_length=255)
    kind = serializers.ChoiceField(choices=TRANSFORM_KINDS)


class DatasetSchemaWriteSerializer(StrictInputSerializer):
    declared = serializers.JSONField()
    enforce = serializers.ChoiceField(choices=("off", "check", "reject"))
    preset = serializers.CharField(max_length=100, allow_blank=True, default="")
    transforms = DatasetSchemaTransformSerializer(
        many=True,
        required=False,
        help_text=(
            "Transformations run on rows as they are added. Omit to keep the "
            "stored list."
        ),
    )

    def validate_declared(self, value):
        return validate_definition(value)

    def validate_transforms(self, value):
        return validate_transforms([dict(item) for item in value])


class DatasetSchemaResultSerializer(serializers.Serializer):
    declared = serializers.JSONField(help_text="Empty until a row schema is declared.")
    enforce = serializers.ChoiceField(choices=("off", "check", "reject"))
    preset = serializers.CharField(allow_blank=True)
    transforms = DatasetSchemaTransformSerializer(many=True, required=False)


class DatasetSchemaResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetSchemaResultSerializer()
