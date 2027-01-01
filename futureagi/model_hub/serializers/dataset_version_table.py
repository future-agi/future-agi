from rest_framework import serializers

from model_hub.serializers.contracts import (
    DatasetGridFilterListQueryParamField,
    DatasetSortListQueryParamField,
)
from tracer.serializers.filters import (
    StrictInputSerializer,
    json_object_query_param_field,
)


class DatasetVersionTableQuerySerializer(StrictInputSerializer):
    page_size = serializers.IntegerField(default=30, min_value=1, max_value=500)
    current_page_index = serializers.IntegerField(
        default=0, min_value=0, max_value=2147483647
    )
    row_ids = serializers.CharField(required=False, allow_blank=True, default="")
    # A CharField to the stubs, but its value is a list.
    filters = DatasetGridFilterListQueryParamField(required=False, default=list)  # type: ignore[arg-type]
    sort = DatasetSortListQueryParamField(required=False, default=list)
    search = json_object_query_param_field(required=False, default=dict)
    compare = serializers.ChoiceField(choices=["since", "in", "none"], default="since")
    change = serializers.ChoiceField(
        choices=["added", "modified", "deleted"], required=False
    )

    def validate(self, attrs):
        if attrs["compare"] == "none" and attrs.get("change"):
            raise serializers.ValidationError(
                {
                    "change": "A change filter requires compare=since or compare=in.",
                }
            )
        return attrs

    def validate_row_ids(self, value):
        return [
            str(serializers.UUIDField().run_validation(v))
            for v in value.split(",")
            if v
        ]

    def validate_sort(self, value):
        if any(
            not isinstance(item["column_id"], str) or not item["column_id"]
            for item in value
        ):
            raise serializers.ValidationError("Sort column_id must be text.")
        return value

    def validate_search(self, value):
        if (
            not isinstance(value.get("key", ""), str)
            or not isinstance(value.get("type", []), list)
            or any(not isinstance(t, str) for t in value.get("type", []))
        ):
            raise serializers.ValidationError("Expected a text key and type list.")
        return value


class DatasetVersionTableMetadataSerializer(serializers.Serializer):
    dataset_name = serializers.CharField()
    total_rows = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    page_size = serializers.IntegerField()
    current_page_index = serializers.IntegerField()
    has_more = serializers.BooleanField()
    next_page_index = serializers.IntegerField(allow_null=True)
    next_cursor = serializers.CharField(allow_null=True)
    is_exact = serializers.BooleanField()
    snapshot_bound = serializers.BooleanField()
    error_messages = serializers.ListField(child=serializers.CharField())
    status = serializers.DictField()
    as_of = serializers.DictField()
    splits = serializers.ListField(child=serializers.DictField())


class DatasetVersionTableResultSerializer(serializers.Serializer):
    metadata = DatasetVersionTableMetadataSerializer()
    column_config = serializers.ListField(child=serializers.DictField())
    table = serializers.ListField(child=serializers.DictField())
    dataset_config = serializers.DictField()
    synthetic_dataset = serializers.BooleanField()
    is_processing_data = serializers.BooleanField()


class DatasetVersionTableResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVersionTableResultSerializer()
