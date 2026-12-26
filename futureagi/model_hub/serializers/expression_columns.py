"""Request and response contracts for computed dataset columns."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer


class ExpressionColumnRequestSerializer(StrictInputSerializer):
    new_column_name = serializers.CharField(
        max_length=255, allow_blank=True, required=False
    )
    name = serializers.CharField(max_length=255, allow_blank=True, required=False)
    expr = serializers.CharField(max_length=2000, allow_blank=True)
    reads = serializers.ListField(
        child=serializers.UUIDField(), max_length=1000, default=list
    )
    dry_run = serializers.BooleanField(default=False)
    first_n_rows = serializers.IntegerField(min_value=1, max_value=100, default=3)
    column_id = serializers.UUIDField(required=False)
    scope = serializers.ChoiceField(choices=("all", "changed", "failed"), default="all")

    def validate(self, attrs):
        if "name" in attrs and "new_column_name" in attrs:
            if attrs["name"] != attrs["new_column_name"]:
                raise serializers.ValidationError("Column names must agree.")
        return attrs


class ExpressionPreviewCellSerializer(serializers.Serializer):
    row_id = serializers.UUIDField()
    row_number = serializers.IntegerField()
    output = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(choices=("pass", "error"))
    error = serializers.CharField(allow_null=True)


class ExpressionColumnResultSerializer(serializers.Serializer):
    data_type = serializers.ChoiceField(
        choices=("text", "integer", "float", "boolean", "json")
    )
    preview_results = ExpressionPreviewCellSerializer(many=True, required=False)
    message = serializers.CharField(required=False)
    column_id = serializers.UUIDField(required=False)
    cells = serializers.IntegerField(required=False)
    name = serializers.CharField(required=False)
    scope = serializers.ChoiceField(
        choices=("all", "changed", "failed"), required=False
    )
    rows = serializers.IntegerField(required=False)


class ExpressionColumnResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ExpressionColumnResultSerializer()


class ExpressionColumnErrorSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.CharField()
