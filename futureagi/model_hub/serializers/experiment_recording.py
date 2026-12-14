from rest_framework import serializers


class RecordRunRequestSerializer(serializers.Serializer):
    pass


class RecordRunResultSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    label = serializers.CharField(allow_null=True)
    recorded = serializers.BooleanField()
    listed = serializers.BooleanField()


class RecordRunResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = RecordRunResultSerializer()
