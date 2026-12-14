from django.core.validators import RegexValidator
from rest_framework import serializers

from model_hub.serializers.contracts import (
    DATASET_COLUMN_ROLES,
    DatasetBehaviorRequestSerializer,
    DerivedVariableDetailSerializer,
)
from model_hub.serializers.dataset_row_read import (
    DatasetRowContextSerializer,
    DatasetRowReadMetaSerializer,
)
from model_hub.serializers.develop_dataset import ColumnSerializer, DatasetSerializer
from tfc.utils.serializer_fields import JsonValueField


class _StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if hasattr(data, "keys"):
            unknown = sorted(set(data.keys()) - set(self.fields.keys()))
            if unknown:
                raise serializers.ValidationError(
                    {key: ["Unknown field."] for key in unknown}
                )
        return super().to_internal_value(data)


class DevelopDatasetMessageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.CharField()


class AddUserEvalResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    column_id = serializers.UUIDField(allow_null=True)


class AddUserEvalResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AddUserEvalResultSerializer()


class UserEvalStatusCellsSerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0)
    passed = serializers.IntegerField(min_value=0)
    error = serializers.IntegerField(min_value=0)
    running = serializers.IntegerField(min_value=0)

    def get_fields(self):
        fields = super().get_fields()
        # The wire key is a Python keyword, matching CellStatus.PASS.value.
        fields["pass"] = fields.pop("passed")
        return fields


class UserEvalStatusResultSerializer(serializers.Serializer):
    status = serializers.CharField()
    cells = UserEvalStatusCellsSerializer()
    updated_at = serializers.DateTimeField(allow_null=True)


class UserEvalStatusResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = UserEvalStatusResultSerializer()


class DatasetAddRowsResponseSerializer(DevelopDatasetMessageResponseSerializer):
    created = serializers.IntegerField(
        required=False, help_text="Rows created. Present for mode=upsert."
    )
    updated = serializers.IntegerField(
        required=False, help_text="Existing rows updated. Present for mode=upsert."
    )


class DatasetCopyResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField()


class DatasetCopyResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetCopyResultSerializer()


class ManualDatasetCreateResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    dataset_id = serializers.UUIDField()
    rows_created = serializers.IntegerField()
    columns_created = serializers.IntegerField()


class ManualDatasetCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ManualDatasetCreateResultSerializer()


class _DatasetTextField(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class _DatasetMetadataPatchField(serializers.JSONField):
    """Keep input types until the scoped view validates against the locked row."""

    class Meta:
        swagger_schema_fields = {"type": "object", "x-nullable": False}

    def to_internal_value(self, data):
        # Do not coerce containers or values. Validation (including top-level
        # null) happens in merge_metadata, after tenant lookup, so the editor
        # receives its exact sentence and the key limit uses the current map.
        return data


class _AgentUUIDField(serializers.UUIDField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid", value=data)
        return super().to_internal_value(data)


class DatasetSettingsRequestSerializer(
    _StrictSerializer, DatasetBehaviorRequestSerializer
):
    # Deltas, merged under the dataset lock: a stale view can only add or
    # remove what it names, never detach another writer's attachments.
    attach_agent_ids = serializers.ListField(
        child=_AgentUUIDField(),
        required=False,
        allow_empty=True,
        max_length=20,
        help_text="Graph ids to attach; attached ids are kept.",
    )
    detach_agent_ids = serializers.ListField(
        child=_AgentUUIDField(),
        required=False,
        allow_empty=True,
        max_length=20,
        help_text="Graph ids to detach; unknown or deleted ids are accepted.",
    )

    def _unique_agent_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Agent ids must be unique.")
        return value

    def validate_attach_agent_ids(self, value):
        return self._unique_agent_ids(value)

    def validate_detach_agent_ids(self, value):
        return self._unique_agent_ids(value)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        both = set(attrs.get("attach_agent_ids", [])) & set(
            attrs.get("detach_agent_ids", [])
        )
        if both:
            raise serializers.ValidationError(
                {
                    "detach_agent_ids": [
                        "An agent can't be attached and detached in one save."
                    ]
                }
            )
        return attrs

    DATASET_CONFIG_KEYS = (
        *DatasetBehaviorRequestSerializer.DATASET_CONFIG_KEYS,
        "environment_labels",
    )

    def validate_dataset_config(self, value):
        value = super().validate_dataset_config(value)
        if "environment_labels" in value:
            labels = serializers.ListField(
                child=_DatasetTextField(
                    validators=[
                        RegexValidator(r"^[a-z0-9][a-z0-9._-]{0,29}$"),
                    ]
                ),
                max_length=100,
            ).run_validation(value["environment_labels"])
            if len(labels) != len(set(labels)):
                raise serializers.ValidationError("Environment names must be unique.")
            value["environment_labels"] = labels
        return value

    # Keep existing generated client imports when extending the request contract.
    swagger_retained_serializers = (DatasetBehaviorRequestSerializer,)

    class Meta:
        ref_name = "DatasetBehaviorRequest"

    metadata = _DatasetMetadataPatchField(
        required=False,
        allow_null=True,  # Preserve explicit null for the view's object error.
        help_text=(
            "Merge a flat metadata object. Null values delete keys; omitted or "
            "empty metadata preserves existing keys. Top-level null is invalid. "
            "At most 30 resulting keys; text up to 200 characters, finite numbers "
            "and booleans only."
        ),
    )
    description = _DatasetTextField(required=False, allow_blank=True, max_length=500)
    tags = serializers.ListField(
        child=_DatasetTextField(
            max_length=30,
            validators=[RegexValidator(r"^[a-z0-9][a-z0-9._-]{0,29}$")],
        ),
        required=False,
        allow_empty=True,
        max_length=20,
    )

    def validate_tags(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Tags must be unique.")
        return value


class DatasetDetailsSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    tags = serializers.ListField(child=serializers.CharField())
    metadata = serializers.DictField(child=serializers.JSONField())


class DatasetDetailsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetDetailsSerializer()


class DatasetStarRequestSerializer(_StrictSerializer):
    pass


class DatasetStarResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    starred = serializers.BooleanField()


class DatasetStarResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetStarResultSerializer()


class DatasetAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class DatasetListItemSerializer(DatasetDetailsSerializer):
    agent_ids = serializers.ListField(child=serializers.UUIDField())
    agents = DatasetAgentSerializer(many=True)
    folder = serializers.CharField(allow_blank=True)
    folder_id = serializers.UUIDField(allow_null=True)
    starred = serializers.BooleanField()
    kind = serializers.CharField(required=False)
    number_of_datapoints = serializers.IntegerField()
    number_of_experiments = serializers.IntegerField()
    number_of_optimisations = serializers.IntegerField()
    derived_datasets = serializers.IntegerField()
    # Metadata stays optional for deployments that explicitly disable it.
    created_by = serializers.UUIDField(required=False, allow_null=True)
    created_by_name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    source = serializers.CharField(required=False)
    updated_at = serializers.DateTimeField(required=False)
    created_at = serializers.CharField()
    dataset_type = serializers.CharField()
    updated_at = serializers.DateTimeField()

    def get_fields(self) -> dict[str, serializers.Field]:
        # A class attribute named ``source`` would shadow Field.source, so the
        # field is added here, after dataset_type.
        fields: dict[str, serializers.Field] = {}
        for name, field in super().get_fields().items():
            if name == "updated_at":
                fields["source"] = serializers.CharField(
                    help_text="Where the dataset came from: build, sdk, observe, "
                    "demo, experiment_snapshot, scenario, knowledge_base or graph."
                )
            fields[name] = field
        return fields

    def get_fields(self):  # noqa: F811
        from tfc.utils.default_on import on_unless_turned_off

        fields = super().get_fields()
        if not on_unless_turned_off("DATASET_LIST_COLUMNS_ENABLED"):
            # Preserve validation when metadata is explicitly disabled.
            for name in ("created_by", "created_by_name", "source", "updated_at"):
                fields.pop(name)
        return fields


class DatasetListQuerySerializer(_StrictSerializer):
    folder_path = serializers.CharField(
        required=False, allow_blank=True, max_length=500
    )
    starred = serializers.BooleanField(required=False, default=False)
    search_text = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
    )
    page = serializers.IntegerField(required=False, min_value=0, default=0)
    page_size = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=100,
        default=10,
    )
    sort = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
    )


class DatasetListResultSerializer(serializers.Serializer):
    datasets = DatasetListItemSerializer(many=True)
    total_pages = serializers.IntegerField()
    total_count = serializers.IntegerField()


class DatasetListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetListResultSerializer()


class DatasetTableMetadataSerializer(serializers.Serializer):
    counts = serializers.JSONField(required=False)
    dataset_name = serializers.CharField()
    experiment_id = serializers.UUIDField(required=False)
    experiment_name = serializers.CharField(required=False)
    total_rows = serializers.IntegerField(required=False)
    total_pages = serializers.IntegerField(required=False)
    page_size = serializers.IntegerField(
        required=False, help_text="Row limit used for this page."
    )
    current_page_index = serializers.IntegerField(
        required=False, help_text="Zero-based page index returned by the server."
    )
    has_more = serializers.BooleanField(
        required=False, help_text="Whether an exact continuation page remains."
    )
    next_page_index = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Next zero-based page index, or null at exact exhaustion.",
    )
    next_cursor = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Signed exact continuation cursor, or null at exhaustion.",
    )
    is_exact = serializers.BooleanField(
        required=False,
        help_text="True only for a successful exact, revision-bound page.",
    )
    snapshot_bound = serializers.BooleanField(
        required=False,
        help_text="Whether this page is bound to the signed MVCC revision.",
    )
    error_messages = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    status = serializers.JSONField(required=False, allow_null=True)
    counts = serializers.JSONField(required=False)


class DatasetTableColumnSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    data_type = serializers.CharField(allow_null=True)
    is_visible = serializers.BooleanField()
    is_frozen = serializers.BooleanField(allow_null=True)
    source_type = serializers.CharField()
    origin_type = serializers.CharField(allow_null=True)
    source_id = serializers.CharField(allow_null=True)
    order_index = serializers.IntegerField()
    status = serializers.CharField(allow_null=True)
    average_score = serializers.FloatField(allow_null=True)
    reason_column = serializers.BooleanField()
    is_numeric_eval = serializers.BooleanField()
    is_numeric_eval_percentage = serializers.BooleanField()
    eval_tag = serializers.ListField(child=serializers.CharField(), default=list)
    metadata = serializers.JSONField()
    choices_map = serializers.JSONField()
    # A user column's stored role (null: none); generated columns carry none.
    role = serializers.ChoiceField(
        choices=DATASET_COLUMN_ROLES, required=False, allow_null=True
    )


class DatasetTableRowSerializer(DatasetRowContextSerializer):
    row_id = serializers.UUIDField()
    order = serializers.IntegerField(required=False)
    row_meta = DatasetRowReadMetaSerializer(required=False)

    class Meta:
        swagger_schema_fields = {"additionalProperties": True}


class DatasetTableResultSerializer(serializers.Serializer):
    metadata = DatasetTableMetadataSerializer(required=False)
    column_config = DatasetTableColumnSerializer(many=True)
    table = serializers.ListField(child=DatasetTableRowSerializer(), required=False)
    dataset_config = serializers.JSONField(required=False)
    synthetic_dataset = serializers.BooleanField(required=False)
    synthetic_dataset_percentage = serializers.FloatField(
        required=False,
        allow_null=True,
    )
    synthetic_regenerate = serializers.BooleanField(required=False)
    is_processing_data = serializers.BooleanField(required=False)


class DatasetTableResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetTableResultSerializer()


class DatasetRowNavigationSerializer(serializers.Serializer):
    row_id = serializers.ListField(child=serializers.UUIDField(), required=False)


class DatasetRowDataResultSerializer(serializers.Serializer):
    class PositionSerializer(serializers.Serializer):
        index = serializers.IntegerField(min_value=0)
        total = serializers.IntegerField(min_value=0)

        class Meta:
            ref_name = "DatasetRowPosition"

    next = DatasetRowNavigationSerializer()
    current = DatasetTableRowSerializer(
        help_text=("The current row also contains dynamic column-UUID cell entries.")
    )
    prev = DatasetRowNavigationSerializer(required=False)
    position = PositionSerializer(required=False)


class DatasetRowDataResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetRowDataResultSerializer()


class DatasetNameItemSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    name = serializers.CharField()
    model_type = serializers.CharField(required=False, allow_blank=True)
    row_count = serializers.IntegerField(required=False)
    kind = serializers.CharField(required=False)
    environment = serializers.DictField(
        child=JsonValueField(allow_null=True),
        required=False,
        allow_null=True,
    )
    datasetId = serializers.UUIDField(required=False, help_text="Legacy SDK alias")
    modelType = serializers.CharField(
        required=False, allow_blank=True, help_text="Legacy SDK alias"
    )


class DatasetNamesResultSerializer(serializers.Serializer):
    datasets = DatasetNameItemSerializer(many=True)


class DatasetNamesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetNamesResultSerializer()


class DatasetColumnsMutationResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    data = ColumnSerializer(many=True, required=False)


class DatasetColumnsMutationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetColumnsMutationResultSerializer()


class DatasetCellInnerMetadataSerializer(serializers.Serializer):
    explanation = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    error_analysis = serializers.JSONField(required=False, allow_null=True)
    selected_input_key = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class DatasetCellMetadataSerializer(serializers.Serializer):
    response_time_ms = serializers.FloatField(required=False, allow_null=True)
    token_count = serializers.IntegerField(required=False, allow_null=True)
    cost = serializers.JSONField(required=False, allow_null=True)
    cell_metadata = DatasetCellInnerMetadataSerializer(required=False)
    reason = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class DatasetCellValueSerializer(serializers.Serializer):
    cell_value = serializers.JSONField(allow_null=True, required=False)
    cell_diff_value = serializers.JSONField(required=False, allow_null=True)
    status = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    value_infos = serializers.JSONField(required=False, allow_null=True)
    feedback_info = serializers.JSONField(required=False, allow_null=True)
    metadata = DatasetCellMetadataSerializer(required=False)


class DatasetCellDataResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.DictField(
        child=serializers.DictField(child=DatasetCellValueSerializer())
    )


class DatasetSdkRowsCodeSerializer(serializers.Serializer):
    python_add_row = serializers.CharField()
    python_add_col = serializers.CharField()
    typescript_add_col = serializers.CharField()
    typescript_add_row = serializers.CharField()
    curl_add_col = serializers.CharField()
    curl_add_row = serializers.CharField()


class DatasetSdkRowsResultSerializer(serializers.Serializer):
    api_keys = serializers.JSONField()
    dataset = DatasetSerializer()
    code = DatasetSdkRowsCodeSerializer()


class DatasetSdkRowsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetSdkRowsResultSerializer()


class ColumnTypeConversionResultSerializer(serializers.Serializer):
    message = serializers.CharField(required=False)
    column_id = serializers.UUIDField(required=False)
    new_data_type = serializers.CharField(required=False)
    status = serializers.CharField(required=False)
    invalid_count = serializers.IntegerField(required=False)
    invalid_values = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    valid_conversion_samples = serializers.JSONField(required=False)


class ColumnTypeConversionResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ColumnTypeConversionResultSerializer()


class DynamicColumnCreateResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    new_column_id = serializers.UUIDField()
    new_column_name = serializers.CharField()


class DynamicColumnCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DynamicColumnCreateResultSerializer()


class DynamicColumnMessageResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class DynamicColumnMessageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DynamicColumnMessageResultSerializer()


class PreviewDatasetOperationResultItemSerializer(serializers.Serializer):
    row_id = serializers.UUIDField()
    input = serializers.JSONField(required=False, allow_null=True)
    output = serializers.JSONField(required=False, allow_null=True)
    details = serializers.JSONField(required=False, allow_null=True)


class PreviewDatasetOperationResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    preview_results = PreviewDatasetOperationResultItemSerializer(many=True)
    sample_size = serializers.IntegerField()


class PreviewDatasetOperationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PreviewDatasetOperationResultSerializer()


class RunPromptColumnPreviewResultSerializer(serializers.Serializer):
    responses = serializers.ListField(child=serializers.JSONField())
    token_usage = serializers.JSONField()
    cost = serializers.JSONField()


class RunPromptColumnPreviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = RunPromptColumnPreviewResultSerializer()


class DatasetDerivedVariablesResultSerializer(serializers.Serializer):
    derived_variables = serializers.DictField(child=DerivedVariableDetailSerializer())


class DatasetDerivedVariablesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetDerivedVariablesResultSerializer()


class EvalFunctionListResultSerializer(serializers.Serializer):
    functions = serializers.ListField(child=serializers.JSONField())


class EvalFunctionListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = EvalFunctionListResultSerializer()


class EvalListResultSerializer(serializers.Serializer):
    evals = serializers.ListField(child=serializers.JSONField())
    eval_recommendations = serializers.ListField(
        child=serializers.CharField(), required=False
    )


class EvalListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = EvalListResultSerializer()


class EvalStructureSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    template_id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(required=False, allow_blank=True)
    instance_description = serializers.CharField(required=False, allow_blank=True)
    eval_tags = serializers.ListField(child=serializers.CharField(), required=False)
    template_name = serializers.CharField(required=False)
    required_keys = serializers.ListField(child=serializers.CharField(), required=False)
    optional_keys = serializers.ListField(child=serializers.CharField(), required=False)
    variable_keys = serializers.ListField(child=serializers.CharField(), required=False)
    run_prompt_column = serializers.BooleanField(required=False)
    mapping = serializers.JSONField(required=False)
    config = serializers.JSONField(required=False)
    params = serializers.JSONField(required=False)
    function_params_schema = serializers.JSONField(required=False)
    eval_type_id = serializers.CharField(required=False, allow_blank=True)
    eval_type = serializers.CharField(required=False, allow_blank=True)
    reason_column = serializers.BooleanField(required=False)
    models = serializers.JSONField(required=False)
    selected_model = serializers.CharField(required=False, allow_blank=True)
    output = serializers.JSONField(required=False)
    config_params_desc = serializers.JSONField(required=False)
    config_params_option = serializers.JSONField(required=False)
    kb_id = serializers.UUIDField(required=False, allow_null=True)
    error_localizer = serializers.BooleanField(required=False)
    choices = serializers.JSONField(required=False, allow_null=True)
    api_key_available = serializers.BooleanField(required=False)
    run_config = serializers.JSONField(required=False)


class EvalStructureResultSerializer(serializers.Serializer):
    eval = EvalStructureSerializer()


class EvalStructureResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = EvalStructureResultSerializer()


class EvalPreviewResultSerializer(serializers.Serializer):
    responses = serializers.ListField(child=serializers.JSONField())


class EvalPreviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = EvalPreviewResultSerializer()


class ProviderStatusItemSerializer(serializers.Serializer):
    provider = serializers.CharField()
    display_name = serializers.CharField()
    has_key = serializers.BooleanField()
    masked_key = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    logo_url = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    type = serializers.CharField()
    id = serializers.UUIDField(required=False, allow_null=True)
    auth_failed_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "When the provider last rejected the saved key; null once it is "
            "accepted or replaced, or when no key is saved."
        ),
    )


class ProviderStatusResultSerializer(serializers.Serializer):
    providers = ProviderStatusItemSerializer(many=True)


class ProviderStatusResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ProviderStatusResultSerializer()


class DatasetCreateStartedResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField()
    dataset_model_type = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    datasetId = serializers.UUIDField(required=False, help_text="Legacy SDK alias")
    datasetName = serializers.CharField(required=False, help_text="Legacy SDK alias")
    datasetModelType = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Legacy SDK alias",
    )


class DatasetCreateStartedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetCreateStartedResultSerializer()


class LocalFileDatasetCreateStartedResultSerializer(
    DatasetCreateStartedResultSerializer
):
    processing_status = serializers.CharField()
    estimated_rows = serializers.IntegerField()
    estimated_columns = serializers.IntegerField()


class LocalFileDatasetCreateStartedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = LocalFileDatasetCreateStartedResultSerializer()


class DatasetCreationProgressResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField()
    processing_status = serializers.CharField()
    is_processing = serializers.BooleanField()
    is_completed = serializers.BooleanField()
    is_failed = serializers.BooleanField()
    media_dispatch_status = serializers.ChoiceField(
        choices=["pending", "dispatched", "failed"], required=False, allow_null=True
    )
    media_dispatch_attempts = serializers.IntegerField(required=False, min_value=0)
    media_dispatch_last_error_class = serializers.CharField(
        required=False, allow_null=True
    )
    media_processing_message = serializers.CharField(required=False, allow_null=True)
    original_filename = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    estimated_rows = serializers.IntegerField(required=False, allow_null=True)
    estimated_columns = serializers.IntegerField(required=False, allow_null=True)
    queued_at = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    started_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    completed_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    failed_at = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    error_message = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class DatasetCreationProgressResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetCreationProgressResultSerializer()


class HuggingFaceDatasetConfigResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    dataset_info = serializers.JSONField()


class HuggingFaceDatasetConfigResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = HuggingFaceDatasetConfigResultSerializer()


class SyntheticDatasetCreateStartedResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    data = DatasetSerializer()


class SyntheticDatasetCreateStartedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SyntheticDatasetCreateStartedResultSerializer()


class SyntheticDatasetConfigPayloadSerializer(serializers.Serializer):
    reference_row_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False
    )
    generation_mode = serializers.ChoiceField(choices=["append"], required=False)
    model = serializers.CharField(required=False)
    num_rows = serializers.IntegerField(required=False)
    columns = serializers.ListField(child=serializers.JSONField(), required=False)
    dataset = serializers.JSONField(required=False)
    kb_id = serializers.UUIDField(required=False, allow_null=True)


class SyntheticDatasetConfigResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    data = SyntheticDatasetConfigPayloadSerializer()


class SyntheticDatasetConfigResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SyntheticDatasetConfigResultSerializer()


class SyntheticDatasetUpdateDataSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField()
    num_rows = serializers.IntegerField(required=False)
    num_columns = serializers.IntegerField(required=False)


class SyntheticDatasetUpdateResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    data = SyntheticDatasetUpdateDataSerializer()


class SyntheticDatasetUpdateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SyntheticDatasetUpdateResultSerializer()


class DatasetRowsImportedResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    rows_added = serializers.IntegerField()


class DatasetRowsImportedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetRowsImportedResultSerializer()


class DatasetRowsImportMessageResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class DatasetRowsImportMessageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetRowsImportMessageResultSerializer()


class DuplicateRowsResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    source_rows = serializers.IntegerField()
    copies_per_row = serializers.IntegerField()
    total_new_rows = serializers.IntegerField()
    new_row_ids = serializers.ListField(child=serializers.UUIDField())


class DuplicateRowsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DuplicateRowsResultSerializer()


class DuplicateDatasetResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    new_dataset_id = serializers.UUIDField()
    new_dataset_name = serializers.CharField()
    columns_copied = serializers.IntegerField()
    rows_copied = serializers.IntegerField()


class DuplicateDatasetResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DuplicateDatasetResultSerializer()


class MergeDatasetResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    rows_added = serializers.IntegerField()
    new_columns_created = serializers.IntegerField()
    columns_mapped = serializers.IntegerField()


class MergeDatasetResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = MergeDatasetResultSerializer()


class CompareDatasetMetadataSerializer(serializers.Serializer):
    compare_id = serializers.UUIDField()
    total_rows = serializers.IntegerField()
    total_pages = serializers.IntegerField()


class CompareDatasetResultSerializer(serializers.Serializer):
    metadata = CompareDatasetMetadataSerializer(required=False)
    column_config = serializers.ListField(child=serializers.JSONField(), required=False)
    table = serializers.ListField(child=serializers.JSONField(), required=False)


class CompareDatasetResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = CompareDatasetResultSerializer()


class CompareDatasetRowResultSerializer(serializers.Serializer):
    prev_row_id = serializers.UUIDField(required=False, allow_null=True)
    next_row_id = serializers.UUIDField(required=False, allow_null=True)
    table = serializers.ListField(child=serializers.JSONField())


class CompareDatasetRowResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = CompareDatasetRowResultSerializer()


class CompareDatasetDeleteResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class CompareDatasetDeleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = CompareDatasetDeleteResultSerializer()


class CompareDatasetStatsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.DictField(
        child=serializers.ListField(child=serializers.JSONField())
    )


class CompareEvalListResultSerializer(serializers.Serializer):
    evals = serializers.ListField(child=serializers.JSONField())


class CompareEvalListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = CompareEvalListResultSerializer()


class DeleteUserEvalRequestSerializer(serializers.Serializer):
    delete_column = serializers.BooleanField(required=False, default=False)
    experiment_id = serializers.UUIDField(required=False, allow_null=True)


class DatasetColumnRunsStatusQuerySerializer(_StrictSerializer):
    column_ids = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional comma-separated list of column UUIDs to inspect (max 100).",
    )
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=("all", "prompt", "eval", "dynamic"),
        required=False,
        default="all",
        help_text="Filter by column run category: all, prompt, eval, or dynamic.",
    )


class DatasetColumnRunItemSerializer(serializers.Serializer):
    column_id = serializers.UUIDField()
    name = serializers.CharField()
    source = serializers.CharField()  # type: ignore[assignment]
    source_id = serializers.CharField(allow_null=True, allow_blank=True)
    status = serializers.CharField()
    total_cells = serializers.IntegerField()
    completed_cells = serializers.IntegerField()
    running_cells = serializers.IntegerField()
    failed_cells = serializers.IntegerField()
    pending_cells = serializers.IntegerField()


class DatasetColumnRunsStatusResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    status = serializers.CharField()
    total_columns = serializers.IntegerField()
    running_columns = serializers.IntegerField()
    completed_columns = serializers.IntegerField()
    failed_columns = serializers.IntegerField()
    columns = DatasetColumnRunItemSerializer(many=True)


class DatasetColumnRunsStatusResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetColumnRunsStatusResultSerializer()
