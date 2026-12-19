from rest_framework import serializers


class BulkDeleteUserEvalsRequestSerializer(serializers.Serializer):
    eval_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=200,
        allow_empty=False,
    )
    delete_column = serializers.BooleanField(required=False, default=False)
    experiment_id = serializers.UUIDField(required=False, allow_null=True)


class BulkDeletePromptEvalConfigsRequestSerializer(serializers.Serializer):
    eval_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=200,
        allow_empty=False,
    )


class BulkDeleteUserEvalsFailedItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    error = serializers.CharField()


class BulkDeleteUserEvalsResultSerializer(serializers.Serializer):
    deleted_ids = serializers.ListField(child=serializers.CharField())
    failed = BulkDeleteUserEvalsFailedItemSerializer(many=True)


class BulkDeleteUserEvalsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = BulkDeleteUserEvalsResultSerializer()
