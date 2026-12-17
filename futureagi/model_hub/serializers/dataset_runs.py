"""Contracts for a dataset's baseline pin (SRV-4)."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer


class DatasetBaselineSerializer(serializers.Serializer):
    baseline_run_id = serializers.UUIDField(allow_null=True)
    label = serializers.CharField(allow_null=True)
    pinned_by = serializers.CharField(
        allow_null=True, help_text="Name, else email, of who pinned it."
    )
    pinned_at = serializers.DateTimeField(allow_null=True)


class DatasetBaselinePinRequestSerializer(StrictInputSerializer):
    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    run_id = serializers.UUIDField()


class DatasetBaselineResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetBaselineSerializer()
