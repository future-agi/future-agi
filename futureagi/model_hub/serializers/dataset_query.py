"""Public query and response contracts for GET /model-hub/datasets/query/."""

from rest_framework import serializers

from model_hub.serializers.develop_dataset_contracts import _StrictSerializer
from tfc.utils.default_on import on_unless_turned_off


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
    include_facets = serializers.BooleanField(
        required=False,
        default=True,
        help_text=(
            "False leaves out the filter values, which are read from every "
            "matching dataset; the list page asks for them only when it needs them."
        ),
    )


class DatasetAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class DatasetQueryItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    tags = serializers.ListField(child=serializers.CharField())
    metadata = serializers.DictField(child=serializers.JSONField())
    kind = serializers.CharField(required=False)
    starred = serializers.BooleanField()
    agent_ids = serializers.ListField(child=serializers.UUIDField())
    agents = DatasetAgentSerializer(many=True)
    folder = serializers.CharField(allow_blank=True)
    folder_id = serializers.UUIDField(allow_null=True)
    number_of_datapoints = serializers.IntegerField()
    number_of_experiments = serializers.IntegerField()
    number_of_optimisations = serializers.IntegerField()
    derived_datasets = serializers.IntegerField()
    created_by = serializers.UUIDField(required=False, allow_null=True)
    created_by_name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    updated_at = serializers.DateTimeField(required=False)
    created_at = serializers.CharField()
    dataset_type = serializers.CharField()

    def get_fields(self) -> dict[str, serializers.Field]:
        # A class attribute named ``source`` would shadow Field.source, so the
        # field is added here dynamically.
        columns_enabled = on_unless_turned_off("DATASET_LIST_COLUMNS_ENABLED")
        fields: dict[str, serializers.Field] = {}
        for name, field in super().get_fields().items():
            if not columns_enabled and name in (
                "created_by",
                "created_by_name",
                "updated_at",
            ):
                continue
            if name == "updated_at":
                fields["source"] = serializers.CharField(
                    required=False,
                    help_text="Where the dataset came from: build, sdk, observe, "
                    "demo, experiment_snapshot, scenario, knowledge_base or graph.",
                )
            fields[name] = field
        return fields


class DatasetQueryFolderSerializer(serializers.Serializer):
    path = serializers.CharField()
    count = serializers.IntegerField(min_value=0)
    total = serializers.IntegerField(min_value=0)


class DatasetQueryGroupSerializer(serializers.Serializer):
    key = serializers.CharField(allow_blank=True)
    count = serializers.IntegerField(min_value=0)
    below_baseline = serializers.IntegerField(min_value=0)
    datasets = DatasetQueryItemSerializer(many=True)

    def get_fields(self) -> dict[str, serializers.Field]:
        # Defining ``label`` as a class attribute collides with Field.label in drf-stubs.
        fields: dict[str, serializers.Field] = {}
        for name, field in super().get_fields().items():
            if name == "count":
                fields["label"] = serializers.CharField()
            fields[name] = field
        return fields


class DatasetQueryResultSerializer(serializers.Serializer):
    datasets = DatasetQueryItemSerializer(many=True)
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
