from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField


class CodeTestRunRequestSerializer(serializers.Serializer):
    # Keyed by input port name, as the node receives them in a run.
    inputs = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, default=dict
    )


class CodeTestRunResultSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
    output = serializers.JSONField(allow_null=True)
    error = serializers.CharField(allow_null=True)
    stdout = serializers.CharField(allow_blank=True)
    stderr = serializers.CharField(allow_blank=True)
    execution_time = serializers.FloatField(allow_null=True)


class CodeTestRunResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = CodeTestRunResultSerializer()
