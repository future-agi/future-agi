"""Public query and response contracts for GET /model-hub/datasets/query/."""

from rest_framework import serializers

from model_hub.serializers.develop_dataset_contracts import (
    DatasetListItemSerializer,
    _StrictSerializer,
)


class DatasetQueryParamsSerializer(_StrictSerializer):
    page = serializers.IntegerField(required=False, min_value=0, default=0)
    page_size = serializers.IntegerField(
        required=False, min_value=1, max_value=100, default=25
    )
    search_text = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=""
    )
    sort = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    filters = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        max_length=65536,
    )
    group_by = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        max_length=128,
    )
    starred_first = serializers.BooleanField(required=False, default=True)


class DatasetQueryFolderSerializer(serializers.Serializer):
    path = serializers.CharField()
    count = serializers.IntegerField(min_value=0)
    total = serializers.IntegerField(min_value=0)


class DatasetQueryGroupSerializer(serializers.Serializer):
    key = serializers.CharField(allow_blank=True)
    label = serializers.CharField()
    count = serializers.IntegerField(min_value=0)
    below_baseline = serializers.IntegerField(min_value=0)
    datasets = DatasetListItemSerializer(many=True)


class DatasetQueryResultSerializer(serializers.Serializer):
    datasets = DatasetListItemSerializer(many=True)
    total_pages = serializers.IntegerField(min_value=0)
    total_count = serializers.IntegerField(min_value=0)
    groups = DatasetQueryGroupSerializer(many=True, allow_null=True)
    folders = DatasetQueryFolderSerializer(many=True)
    facets = serializers.DictField()
    metadata_types = serializers.DictField(child=serializers.CharField())
    left_out = serializers.DictField(child=serializers.IntegerField())


class DatasetQueryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetQueryResultSerializer()
