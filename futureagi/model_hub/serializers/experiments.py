# serializers.py
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from model_hub.models.choices import OwnerChoices, ProviderLogoUrls
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)
from model_hub.serializers.results_runs import (
    CanonicalRunSerializer,
    RunsAvailabilitySerializer,
)
from model_hub.serializers.run_prompt import validate_template_format
from model_hub.utils.workspace_scope import (
    scoped_column_queryset,
    scoped_dataset_queryset,
    scoped_user_eval_metric_queryset,
)
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)
from tfc.utils.serializer_fields import (
    JsonValueField,
    StringOrArrayField,
    StringOrObjectField,
)


class ExperimentsTableSerializer(serializers.ModelSerializer):
    dataset_id = serializers.PrimaryKeyRelatedField(
        queryset=Dataset.objects.all(), source="dataset"
    )
    column_id = serializers.PrimaryKeyRelatedField(
        queryset=Column.objects.all(), source="column"
    )
    user_eval_template_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=UserEvalMetric.objects.all(), required=False
    )

    class Meta:
        model = ExperimentsTable
        fields = [
            "name",
            "dataset_id",
            "prompt_config",
            "user_eval_template_ids",
            "column_id",
        ]
        read_only_fields = ["id", "status"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request") if self.context else None
        self.fields["dataset_id"].queryset = scoped_dataset_queryset(request)
        self.fields["column_id"].queryset = scoped_column_queryset(request)
        # `user_eval_template_ids` is many=True — the per-pk lookup runs on
        # the child_relation, so scope both to keep workspace isolation
        # honest (see develop_optimisation.py for the same pattern).
        scoped_metrics = scoped_user_eval_metric_queryset(request)
        self.fields["user_eval_template_ids"].queryset = scoped_metrics
        self.fields["user_eval_template_ids"].child_relation.queryset = scoped_metrics

    def validate_prompt_config(self, value):
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            configuration = entry.get("configuration")
            if isinstance(configuration, dict):
                validate_template_format(configuration.get("template_format"))
        return value

    def to_representation(self, instance):
        """
        Add logo_url to each model's params in prompt_config.model_params.

        This keeps the stored prompt_config unchanged while enriching the
        serialized response for the frontend.
        """
        data = super().to_representation(instance)
        prompt_config = data.get("prompt_config")

        def _augment_config(config: dict):
            if not isinstance(config, dict):
                return

            model_params = config.get("model_params")
            if not isinstance(model_params, dict):
                return

            for _model_name, params in model_params.items():
                if not isinstance(params, dict):
                    continue

                if (
                    "logo_url" in params
                    or "provider" in params
                    or "providers" in params
                ):
                    continue

                provider = params.get("provider") or params.get("providers")

                if not provider:
                    model_manager = LiteLLMModelManager(
                        model_name=_model_name,
                        organization_id=(
                            get_current_organization() or instance.user.organization
                        ).id,
                    )

                    model = next(
                        model
                        for model in model_manager.models
                        if _model_name.lower() == model["model_name"].lower()
                    )

                    provider = model.get("providers")

                if not provider:
                    continue

                try:
                    params["logo_url"] = ProviderLogoUrls.get_url_by_provider(provider)
                    params["providers"] = provider
                except Exception:
                    # If we can't resolve the logo URL, skip silently
                    continue

        try:
            if isinstance(prompt_config, list):
                for cfg in prompt_config:
                    _augment_config(cfg)
            elif isinstance(prompt_config, dict):
                _augment_config(prompt_config)
        except Exception:
            # Serialization enrichment should never break the response.
            pass

        return data


class ExperimentsTableUpdateSerializer(ExperimentsTableSerializer):
    experiment_id = serializers.UUIDField()
    re_run = serializers.BooleanField(required=False, default=False)

    class Meta(ExperimentsTableSerializer.Meta):
        fields = [
            "experiment_id",
            "re_run",
            *ExperimentsTableSerializer.Meta.fields,
        ]


class ExperimentsTableGetSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExperimentsTable
        fields = ["id", "name"]


class ColumnSerializer(serializers.ModelSerializer):
    class Meta:
        model = Column
        fields = ["id", "name"]


class DerivedDatasetSerializer(serializers.ModelSerializer):
    experiment = serializers.SerializerMethodField()

    class Meta:
        model = ExperimentDatasetTable
        fields = ["id", "name", "experiment"]

    def get_experiment(self, obj):
        if obj.experiment:
            return ExperimentsTableGetSerializer(obj.experiment).data
        return None


class ExperimentDatasetTableSerializer(serializers.ModelSerializer):
    columns = ColumnSerializer(many=True, read_only=True)

    class Meta:
        model = ExperimentDatasetTable
        fields = ["id", "name", "prompt_config", "status", "columns"]


class ExperimentBasicSerializer(serializers.ModelSerializer):
    experiment_datasets = ExperimentDatasetTableSerializer(many=True, read_only=True)
    column_name = ColumnSerializer(read_only=True)

    class Meta:
        model = ExperimentsTable
        fields = [
            "id",
            "name",
            "column_name",
            "prompt_config",
            "status",
            "experiment_datasets",
        ]


class ColumnSerializer(serializers.ModelSerializer):
    class Meta:
        model = Column
        fields = ["id", "name"]


class ExperimentDatasetTableSerializer(serializers.ModelSerializer):
    columns = ColumnSerializer(many=True, read_only=True)

    class Meta:
        model = ExperimentDatasetTable
        fields = ["id", "name", "prompt_config", "status", "columns"]


class ExperimentDetailSerializer(serializers.ModelSerializer):
    experiment_datasets = ExperimentDatasetTableSerializer(many=True, read_only=True)

    class Meta:
        model = ExperimentsTable
        fields = [
            "id",
            "name",
            "column",
            "dataset",
            "prompt_config",
            "status",
            "experiment_datasets",
        ]


class ExperimentListSerializer(serializers.ModelSerializer):
    eval_templates_count = serializers.SerializerMethodField()
    models_count = serializers.SerializerMethodField()

    class Meta:
        model = ExperimentsTable
        fields = [
            "id",
            "name",
            "status",
            "eval_templates_count",
            "created_at",
            "models_count",
            "dataset",
        ]

    def get_eval_templates_count(self, obj):
        return obj.user_eval_template_ids.count()

    def get_models_count(self, obj):
        # Extract unique models from prompt_config
        models = set()
        for config in obj.prompt_config:
            model_list = config.get("model", [])
            if isinstance(model_list, list):
                for model in model_list:
                    # Handle both string and dict (ModelSpec) formats
                    if isinstance(model, dict):
                        models.add(model.get("name"))
                    else:
                        models.add(model)
            elif model_list:
                models.add(model_list)
        return len(models)


class GroupSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    data_type = serializers.CharField()
    origin = serializers.CharField()


class ColumnConfigSerializer(serializers.Serializer):
    id = serializers.CharField(source="id")
    name = serializers.CharField()
    origin_type = serializers.CharField()
    data_type = serializers.CharField()
    status = serializers.CharField()
    group = GroupSerializer(required=False, allow_null=True)


class CellValueSerializer(serializers.Serializer):
    cell_value = serializers.CharField()
    status = serializers.CharField()
    metadata = serializers.DictField()
    value_infos = serializers.DictField(required=False)


class TableRowSerializer(serializers.Serializer):
    row_id = serializers.CharField()
    # Dynamic fields will be added in __init__


class MetadataSerializer(serializers.Serializer):
    total_rows = serializers.IntegerField()
    total_pages = serializers.IntegerField()


class ExperimentSerializer(serializers.ModelSerializer):
    column_config = serializers.SerializerMethodField()
    table = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()

    class Meta:
        model = ExperimentsTable
        fields = ["column_config", "table", "metadata"]

    def get_column_config(self, obj):
        # You'll need to implement the logic to transform your columns into the required format
        columns = []
        # Add logic to populate columns based on your data
        return ColumnConfigSerializer(columns, many=True).data

    def get_table(self, obj):
        # Implement logic to transform your data into the required table format
        rows = []
        # Add logic to populate rows based on your data
        return rows

    def get_metadata(self, obj):
        return {
            "total_rows": 0,  # Replace with actual count
            "total_pages": 1,  # Calculate based on your pagination
        }


class ExperimentIdListSerializer(serializers.Serializer):
    experiment_ids = serializers.ListField(
        child=serializers.UUIDField(), required=True, allow_empty=False
    )


class RerunCellEntrySerializer(serializers.Serializer):
    """A single cell to rerun, identified by column + row."""

    column_id = serializers.UUIDField()
    row_id = serializers.UUIDField()


class ExperimentRerunCellsSerializer(serializers.Serializer):
    """Validates input for cell/column-level rerun.

    - cells: list of {column_id, row_id} — rerun specific cells.
      BE determines rerun type from column source (output, per-EDT eval, base eval).
    - source_ids: list of EDT IDs — rerun all rows for those columns (bulk)
    - user_eval_metric_ids: list of UserEvalMetric IDs — rerun only those evals (bulk)
    At least one must be provided.
    """

    source_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )
    cells = RerunCellEntrySerializer(
        many=True,
        required=False,
        default=list,
    )
    user_eval_metric_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )
    failed_only = serializers.BooleanField(
        required=False,
        default=False,
    )
    max_concurrent_rows = serializers.IntegerField(
        required=False,
        min_value=1,
        default=10,
    )

    def validate(self, attrs):
        has_source_ids = bool(attrs.get("source_ids"))
        has_cells = bool(attrs.get("cells"))
        has_eval_metrics = bool(attrs.get("user_eval_metric_ids"))

        if not has_source_ids and not has_cells and not has_eval_metrics:
            raise serializers.ValidationError(
                "At least one of source_ids, cells, or user_eval_metric_ids must be provided."
            )
        if has_eval_metrics and has_source_ids:
            raise serializers.ValidationError(
                "user_eval_metric_ids cannot be combined with source_ids."
            )
        return attrs


# ---- V2 Serializers (Input) ----


class EvalMetricEntrySerializer(serializers.Serializer):
    """Inline eval metric config for V2 experiment APIs.

    Mirrors fields from AddExperimentEvalView (views/experiments.py:2024-2034).
    On update, `id` is sent back to identify existing UserEvalMetric records.
    """

    id = serializers.UUIDField(required=False, allow_null=True)
    template_id = serializers.UUIDField()
    name = serializers.CharField(max_length=2000)
    config = (
        serializers.JSONField()
    )  # { mapping: {...}, config: {...}, reasonColumn: bool }
    model = serializers.CharField(
        max_length=255, required=False, default="", allow_blank=True
    )
    error_localizer = serializers.BooleanField(required=False, default=False)
    kb_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    # Per-binding weight overrides for composite evals. Ignored for
    # single-template metrics. See Phase 7 wiring plan.
    composite_weight_overrides = serializers.JSONField(
        required=False, allow_null=True, default=None
    )


class _ExtraFieldsMixin:
    """Pass unknown keys through both directions unchanged.

    Provides the typed-keys-plus-escape-hatch pattern:

    * ``to_internal_value`` (request input) — declared fields are validated;
      any additional provider-specific key is accepted as-is.
    * ``to_representation`` (response output) — declared fields render
      normally; any additional key present on a source dict is copied
      straight through. Without this, serializers that promise
      ``additionalProperties: True`` (e.g. ``EvalUsageTableRowSerializer``'s
      dynamic ``input_var_<name>`` cells) would silently drop those keys at
      ``.data`` time.
    """

    def to_internal_value(self, data):
        validated = super().to_internal_value(data)
        for key, value in data.items():
            if key not in self.fields:
                validated[key] = value
        return validated

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        # `instance` can be a dict (views build responses as raw dicts) or a
        # model instance. Only dicts carry surprise keys — model instances
        # already went through ORM field mapping.
        if isinstance(instance, dict):
            for key, value in instance.items():
                if key not in self.fields:
                    rep[key] = value
        return rep


class MessageItemSerializer(_ExtraFieldsMixin, serializers.Serializer):
    """A single prompt message: role + content (string or content-parts array)."""

    role = serializers.CharField()
    # content is either a plain text string or an array of content-part objects
    # (OpenAI multi-part format). StringOrArrayField emits x-string-or-array
    # so orval generates z.union([z.string(), z.array(z.unknown())]) — the
    # correct union type instead of narrowing to object.
    content = StringOrArrayField()
    name = serializers.CharField(required=False)
    tool_calls = JsonValueField(required=False)
    tool_call_id = serializers.CharField(required=False)
    # Client-side id (getRandomId) used as React key on messages list.
    # Declared explicitly so DRF passes it through to_internal_value instead
    # of stripping it, which would cause duplicate keys on reload.
    id = serializers.CharField(required=False)

    class Meta:
        swagger_schema_fields = {"additionalProperties": True}


class PromptModelParamsSerializer(_ExtraFieldsMixin, serializers.Serializer):
    """Known LLM sampling parameters for a prompt config entry.

    Sampling-level params only (temperature, max_tokens, etc.).
    Call-level config (tools, tool_choice) lives in PromptConfigurationSerializer.
    Typed keys are validated; any additional provider-specific key is accepted
    via _ExtraFieldsMixin.  additionalProperties:true in the swagger schema
    triggers .passthrough() in the generated zod (via post-processing in
    generate-openapi-client.mjs) so unknown provider keys are not stripped.
    """

    temperature = serializers.FloatField(required=False)
    max_tokens = serializers.IntegerField(required=False)
    top_p = serializers.FloatField(required=False)
    frequency_penalty = serializers.FloatField(required=False)
    presence_penalty = serializers.FloatField(required=False)
    response_format = StringOrObjectField(required=False)

    class Meta:
        swagger_schema_fields = {"additionalProperties": True}


class PromptConfigurationSerializer(_ExtraFieldsMixin, serializers.Serializer):
    """Additional configuration for a prompt config entry.

    Typed keys are validated; any additional key is accepted via _ExtraFieldsMixin.
    """

    tool_choice = serializers.CharField(required=False, allow_blank=True)
    template_format = serializers.CharField(required=False, allow_blank=True)
    tools = serializers.ListField(child=JsonValueField(), required=False)
    output_format = serializers.CharField(required=False, allow_blank=True)
    model_type = serializers.CharField(required=False, allow_blank=True)
    model_detail = JsonValueField(required=False)
    voice_id = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        swagger_schema_fields = {"additionalProperties": True}

    def validate_template_format(self, value):
        return validate_template_format(value)


class PromptConfigEntrySerializer(serializers.Serializer):
    """
    Validates a single entry in the prompt_config array.
    Each entry is EITHER a prompt config (with prompt_id/prompt_version or messages)
    OR an agent config (with agent_id/agent_version, LLM only).
    On update, `id` identifies an existing EPC/EAC record.
    """

    id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(required=False, allow_blank=True)

    # Prompt identifiers (LLM experiments)
    prompt_id = serializers.UUIDField(required=False, allow_null=True)
    prompt_version = serializers.UUIDField(required=False, allow_null=True)

    # Agent identifiers (LLM experiments only)
    agent_id = serializers.UUIDField(required=False, allow_null=True)
    agent_version = serializers.UUIDField(required=False, allow_null=True)

    # Model config (prompt entries only — plain model name string or ModelSpec dict)
    model = StringOrObjectField(required=False, default=None)
    # Typed known keys + escape hatch for provider-specific extras
    model_params = PromptModelParamsSerializer(required=False, default=dict)
    configuration = PromptConfigurationSerializer(required=False, default=dict)
    output_format = serializers.CharField(required=False, default="string")

    # Inline messages (tts/stt/image experiments)
    messages = serializers.ListField(
        child=MessageItemSerializer(),
        required=False,
    )

    # STT-specific
    voice_input_column_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_model(self, value):
        if value is not None and not isinstance(value, (str, dict)):
            raise serializers.ValidationError(
                "model must be a string or a ModelSpec dict."
            )
        return value

    def validate(self, data):
        has_prompt = bool(data.get("prompt_id")) or bool(data.get("prompt_version"))
        has_agent = bool(data.get("agent_id")) or bool(data.get("agent_version"))

        if has_prompt and has_agent:
            raise serializers.ValidationError(
                "Each entry must be either a prompt config or an agent config, not both."
            )
        if has_agent and data.get("messages"):
            raise serializers.ValidationError("Agent entries cannot have messages.")

        if has_agent:
            if not data.get("agent_id") or not data.get("agent_version"):
                raise serializers.ValidationError(
                    "Agent entries require both agent_id and agent_version."
                )
            if data.get("model"):
                raise serializers.ValidationError("Agent entries cannot have a model.")
        elif not has_agent:
            # Prompt entry — model is required
            if not data.get("model"):
                raise serializers.ValidationError("Prompt entries require a model.")

        return data


class ExperimentCreateV2Serializer(serializers.Serializer):
    """
    V2 experiment creation serializer.
    Accepts the unified prompt_config array where entries can be either
    prompt configs or agent configs (agents only for experiment_type=llm).

    Each prompt entry specifies a single model. Multiple models require
    multiple entries in the prompt_config array. Each entry maps 1:1 to
    an ExperimentPromptConfig record.
    """

    name = serializers.CharField(max_length=255)
    dataset_id = serializers.UUIDField()
    column_id = serializers.UUIDField(required=False, allow_null=True)
    experiment_type = serializers.ChoiceField(
        choices=["llm", "tts", "stt", "image"],
        default="llm",
    )
    prompt_config = PromptConfigEntrySerializer(many=True)
    user_eval_metrics = EvalMetricEntrySerializer(many=True)

    def validate_user_eval_metrics(self, value):
        if not value:
            raise serializers.ValidationError(
                "At least one evaluation metric is required."
            )
        return value

    def validate_prompt_config(self, value):
        if not value:
            raise serializers.ValidationError(
                "At least one prompt config entry is required."
            )
        return value

    def validate(self, data):
        experiment_type = data.get("experiment_type", "llm")

        for i, entry in enumerate(data.get("prompt_config", [])):
            is_agent = bool(entry.get("agent_id")) and bool(entry.get("agent_version"))

            if is_agent:
                # Agents are only allowed in LLM experiments
                if experiment_type != "llm":
                    raise serializers.ValidationError(
                        {
                            "prompt_config": (
                                "Agent configs are only allowed in LLM "
                                f"experiments (entry {i})."
                            )
                        }
                    )
            else:
                # Prompt entry validation based on experiment type
                if experiment_type == "llm":
                    if not entry.get("prompt_id") or not entry.get("prompt_version"):
                        raise serializers.ValidationError(
                            {
                                "prompt_config": (
                                    "LLM prompt entries require prompt_id "
                                    f"and prompt_version (entry {i})."
                                )
                            }
                        )
                else:
                    # tts/stt/image — require inline messages, no prompt refs
                    if not entry.get("messages"):
                        raise serializers.ValidationError(
                            {
                                "prompt_config": (
                                    f"{experiment_type.upper()} entries "
                                    f"require messages (entry {i})."
                                )
                            }
                        )
                    if entry.get("prompt_id") or entry.get("prompt_version"):
                        raise serializers.ValidationError(
                            {
                                "prompt_config": (
                                    f"{experiment_type.upper()} entries must "
                                    f"not have prompt_id/prompt_version (entry {i})."
                                )
                            }
                        )

                # STT requires voice_input_column_id on prompt entries
                if experiment_type == "stt" and not is_agent:
                    if not entry.get("voice_input_column_id"):
                        raise serializers.ValidationError(
                            {
                                "prompt_config": (
                                    "STT entries require "
                                    f"voice_input_column_id (entry {i})."
                                )
                            }
                        )

        return data


class ExperimentCarryOverPreviewSerializer(ExperimentCreateV2Serializer):
    """The create body without a name: what carrying over would copy, nothing written."""

    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    dataset_version_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional saved dataset version to preview carrying over onto.",
    )
    carry_over_from_experiment_id = serializers.UUIDField(
        help_text="The earlier experiment on this dataset to carry results over from.",
    )
    user_eval_metrics = EvalMetricEntrySerializer(
        many=True, required=False, default=list
    )
    error_policy = serializers.ChoiceField(
        choices=["zero", "exclude"],
        required=False,
    )
    trials = serializers.IntegerField(min_value=1, max_value=10, required=False)
    max_concurrency = serializers.IntegerField(
        min_value=1, max_value=50, required=False
    )

    def validate_user_eval_metrics(self, value):
        return value


# ---- V2 Serializers (Output) ----


class ExperimentPromptConfigOutputSerializer(serializers.ModelSerializer):
    prompt_id = serializers.UUIDField(
        source="prompt_template_id", read_only=True, allow_null=True
    )
    prompt_version = serializers.UUIDField(
        source="prompt_version_id", read_only=True, allow_null=True
    )
    prompt_name = serializers.SerializerMethodField()
    prompt_version_name = serializers.SerializerMethodField()
    voice_input_column_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = ExperimentPromptConfig
        fields = [
            "id",
            "name",
            "prompt_id",
            "prompt_name",
            "prompt_version",
            "prompt_version_name",
            "model",
            "model_display_name",
            "model_config",
            "model_params",
            "configuration",
            "output_format",
            "messages",
            "voice_input_column_id",
            "order",
        ]

    def get_prompt_name(self, obj):
        return obj.prompt_template.name if obj.prompt_template_id else None

    def get_prompt_version_name(self, obj):
        return obj.prompt_version.template_version if obj.prompt_version_id else None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        model_name = instance.model
        model_params = instance.model_params or {}

        if not model_params.get("logo_url") and not model_params.get("providers"):
            provider = model_params.get("provider") or model_params.get("providers")

            if not provider:
                try:
                    # Use context if available, otherwise the experiment's own
                    # organization (its dataset's), not its creator's legacy
                    # User.organization FK, which can name another one.
                    organization_id = self.context.get("organization_id")
                    if not organization_id:
                        experiment = instance.experiment_dataset.experiment
                        organization_id = experiment.dataset.organization_id

                    model_manager = LiteLLMModelManager(
                        model_name=model_name,
                        organization_id=organization_id,
                    )
                    matched = next(
                        (
                            m
                            for m in model_manager.models
                            if model_name.lower() == m["model_name"].lower()
                        ),
                        None,
                    )
                    if matched:
                        provider = matched.get("providers")
                except Exception:
                    pass

            if provider:
                try:
                    data["logo_url"] = ProviderLogoUrls.get_url_by_provider(provider)
                    data["providers"] = provider
                except Exception:
                    pass

        # Convert column UUIDs to names in messages for display
        snapshot_dataset_id = self.context.get("snapshot_dataset_id")
        if data.get("messages") and snapshot_dataset_id:
            from model_hub.views.run_prompt import convert_uuids_to_column_names

            data["messages"] = convert_uuids_to_column_names(
                data["messages"], snapshot_dataset_id
            )

        return data


class ExperimentAgentConfigOutputSerializer(serializers.ModelSerializer):
    agent_id = serializers.UUIDField(source="graph_id", read_only=True)
    agent_version = serializers.UUIDField(source="graph_version_id", read_only=True)
    agent_name = serializers.SerializerMethodField()
    agent_version_name = serializers.SerializerMethodField()

    class Meta:
        model = ExperimentAgentConfig
        fields = [
            "id",
            "name",
            "agent_id",
            "agent_name",
            "agent_version",
            "agent_version_name",
            "order",
        ]

    def get_agent_name(self, obj):
        return obj.graph.name if obj.graph_id else None

    def get_agent_version_name(self, obj):
        return obj.graph_version.version_number if obj.graph_version_id else None


class ExperimentDetailV2Serializer(serializers.ModelSerializer):
    prompt_configs = serializers.SerializerMethodField()
    agent_configs = serializers.SerializerMethodField()
    user_eval_metrics = serializers.SerializerMethodField()
    dataset_id = serializers.UUIDField(read_only=True)
    column_id = serializers.UUIDField(read_only=True, allow_null=True)
    snapshot_dataset_id = serializers.UUIDField(read_only=True, allow_null=True)
    runs = serializers.SerializerMethodField()
    runs_total = serializers.SerializerMethodField()
    runs_has_more = serializers.SerializerMethodField()
    runs_next = serializers.SerializerMethodField()
    runs_availability = serializers.SerializerMethodField()

    class Meta:
        model = ExperimentsTable
        fields = [
            "id",
            "name",
            "dataset_id",
            "column_id",
            "experiment_type",
            "status",
            "snapshot_dataset_id",
            "prompt_configs",
            "agent_configs",
            "user_eval_metrics",
            "created_at",
            "runs",
            "runs_total",
            "runs_has_more",
            "runs_next",
            "runs_availability",
        ]

    def _results_projection(self, obj):
        cache = getattr(self, "_results_projection_cache", None)
        if cache is None:
            cache = {}
            self._results_projection_cache = cache
        key = obj.pk
        if key not in cache:
            precomputed = self.context.get("results_projection")
            if isinstance(precomputed, dict):
                cache[key] = precomputed
            else:
                from model_hub.services.results_catalog import (
                    ResultsReadError,
                    detail_results_projection,
                )

                try:
                    cache[key] = detail_results_projection(
                        self.context.get("request"), obj
                    )
                except ResultsReadError as exc:
                    cache[key] = {
                        "runs": None,
                        "runs_total": None,
                        "runs_has_more": None,
                        "runs_next": None,
                        "runs_availability": {
                            "available": False,
                            "status": exc.status,
                            "reason": str(exc),
                        },
                    }
        return cache[key]

    @swagger_serializer_method(
        serializer_or_field=CanonicalRunSerializer(many=True, allow_null=True)
    )
    def get_runs(self, obj):
        return self._results_projection(obj)["runs"]

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_runs_total(self, obj):
        return self._results_projection(obj)["runs_total"]

    @swagger_serializer_method(
        serializer_or_field=serializers.BooleanField(allow_null=True)
    )
    def get_runs_has_more(self, obj):
        return self._results_projection(obj)["runs_has_more"]

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_runs_next(self, obj):
        return self._results_projection(obj)["runs_next"]

    @swagger_serializer_method(serializer_or_field=RunsAvailabilitySerializer())
    def get_runs_availability(self, obj):
        return self._results_projection(obj)["runs_availability"]

    def get_prompt_configs(self, obj):
        # Collect EPCs from prefetched experiment_datasets
        epcs = []
        for edt in obj.experiment_datasets.all():
            try:
                epcs.append(edt.prompt_config)
            except ExperimentPromptConfig.DoesNotExist:
                continue
        epcs.sort(key=lambda x: x.order)
        ctx = {
            **self.context,
            "snapshot_dataset_id": (
                str(obj.snapshot_dataset_id) if obj.snapshot_dataset_id else None
            ),
        }
        return ExperimentPromptConfigOutputSerializer(epcs, many=True, context=ctx).data

    def get_agent_configs(self, obj):
        # Collect EACs from prefetched experiment_datasets
        eacs = []
        for edt in obj.experiment_datasets.all():
            try:
                eacs.append(edt.agent_config)
            except ExperimentAgentConfig.DoesNotExist:
                continue
        eacs.sort(key=lambda x: x.order)
        return ExperimentAgentConfigOutputSerializer(
            eacs, many=True, context=self.context
        ).data

    def _template_is_readable(self, obj, template):
        if template is None or template.deleted:
            return False
        if (
            template.owner == OwnerChoices.SYSTEM.value
            and template.organization_id is None
            and template.workspace_id is None
        ):
            return True
        request = self.context.get("request")
        organization = (
            (getattr(request, "organization", None) if request else None)
            or (getattr(request.user, "organization", None) if request else None)
            or get_current_organization()
            or getattr(getattr(obj, "dataset", None), "organization", None)
        )
        if organization is None or template.organization_id != organization.id:
            return False
        if request is not None:
            workspace = getattr(request, "workspace", None)
        else:
            workspace = get_current_workspace()
        if workspace is None:
            if request is not None:
                return bool(request.user.has_global_workspace_access(organization))
            return True
        if workspace.organization_id != organization.id:
            return False
        if getattr(workspace, "is_default", False):
            return (
                template.workspace_id is None
                or template.workspace_id == workspace.id
                or (
                    template.workspace is not None
                    and template.workspace.is_default
                    and template.workspace.organization_id == workspace.organization_id
                )
            )
        return template.workspace_id == workspace.id

    def get_user_eval_metrics(self, obj):
        # Single query: M2M JOIN + select_related for template/workspace FKs
        metrics = obj.user_eval_template_ids.select_related(
            "template", "template__workspace"
        ).filter(deleted=False)
        results = []
        for m in metrics:
            readable = bool(
                m.template_id and self._template_is_readable(obj, m.template)
            )
            results.append(
                {
                    "id": str(m.id),
                    "template_id": str(m.template_id),
                    "template_details": (
                        {
                            "id": str(m.template.id),
                            "name": m.template.name,
                            "description": m.template.description,
                            "config": m.template.config,
                            "criteria": m.template.criteria,
                            "type": (
                                "user_built"
                                if m.template.owner == "user"
                                else "futureagi_built"
                            ),
                        }
                        if readable
                        else None
                    ),
                    "name": m.name,
                    "config": m.config if readable else None,
                    "model": m.model,
                    "error_localizer": m.error_localizer,
                    "kb_id": str(m.kb_id) if m.kb_id else None,
                }
            )
        return results


class ExperimentListV2Serializer(serializers.ModelSerializer):
    """V2 list serializer — counts come from structured config models."""

    eval_templates_count = serializers.SerializerMethodField()
    models_count = serializers.SerializerMethodField()
    agents_count = serializers.SerializerMethodField()

    class Meta:
        model = ExperimentsTable
        fields = [
            "id",
            "name",
            "status",
            "experiment_type",
            "eval_templates_count",
            "created_at",
            "models_count",
            "agents_count",
            "dataset",
        ]

    def get_eval_templates_count(self, obj):
        return obj.user_eval_template_ids.count()

    def get_models_count(self, obj):
        if hasattr(obj, "models_count"):
            return obj.models_count
        return obj.experiment_datasets.filter(
            deleted=False, prompt_config__isnull=False
        ).count()

    def get_agents_count(self, obj):
        if hasattr(obj, "agents_count"):
            return obj.agents_count
        return obj.experiment_datasets.filter(
            deleted=False, agent_config__isnull=False
        ).count()


class ExperimentUpdateV2Serializer(serializers.Serializer):
    """V2 experiment update serializer. All fields are optional (partial update).

    Editable: column_id, prompt_config, user_eval_metrics.
    NOT editable: name, experiment_type (set at creation time).
    """

    column_id = serializers.UUIDField(required=False, allow_null=True)
    prompt_config = PromptConfigEntrySerializer(many=True, required=False)
    user_eval_metrics = EvalMetricEntrySerializer(many=True, required=False)


class _HttpStrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = set(data) - set(self.fields)
            if unknown:
                raise serializers.ValidationError(
                    dict.fromkeys(sorted(unknown), "Unknown HTTP source field.")
                )
        return super().to_internal_value(data)


class HttpExperimentHeaderSerializer(_HttpStrictSerializer):
    name = serializers.RegexField(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$", max_length=255)
    value = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False, max_length=16384
    )
    secret = serializers.CharField(required=False, allow_blank=True, max_length=255)
    secret_ref = serializers.CharField(required=False, allow_blank=True, max_length=255)
    scheme = serializers.ChoiceField(
        choices=["bearer"],
        required=False,
        help_text="bearer sends the secret's value as 'Bearer <value>'. Needs a secret reference.",
    )

    def validate(self, data):
        refs = [data[key] for key in ("secret", "secret_ref") if data.get(key)]
        if len(set(refs)) > 1 or (refs and data.get("value")):
            raise serializers.ValidationError(
                "Choose one header value or secret reference."
            )
        if data.get("scheme") and not refs:
            raise serializers.ValidationError(
                "A bearer header takes its token from a workspace secret. Pick the secret."
            )
        if any(char in data.get("value", "") for char in ("\r", "\n", "\0")):
            raise serializers.ValidationError(
                "Header values cannot contain control characters."
            )
        if data["name"].lower() in {
            "host",
            "content-length",
            "transfer-encoding",
            "connection",
            "proxy-authorization",
            "proxy-connection",
            "accept-encoding",
        }:
            raise serializers.ValidationError(
                "This header is managed by the HTTP transport."
            )
        return data


class HttpExperimentSettingsSerializer(_HttpStrictSerializer):
    # Required unless protocol is "voice" (a voice agent has no URL).
    url = serializers.CharField(max_length=4096, required=False)
    method = serializers.ChoiceField(
        choices=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        default="POST",
    )
    headers = HttpExperimentHeaderSerializer(  # type: ignore[call-arg]
        many=True, required=False, default=list, max_length=64
    )
    body_template = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        trim_whitespace=False,
        max_length=2 * 1024 * 1024,
    )
    output_path = serializers.CharField(
        required=False, default="$.reply", allow_blank=True
    )
    streaming = serializers.BooleanField(required=False, default=False)
    audio = serializers.ChoiceField(choices=["text"], required=False, default="text")
    timeout_seconds = serializers.IntegerField(
        required=False, min_value=1, max_value=30
    )
    # Absent on plain HTTP sources (no default), so their stored settings and
    # readback do not change. "a2a": an A2A agent saved from its agent card.
    # "mcp_tool": an MCP Streamable HTTP server tool (tools/call).
    protocol = serializers.ChoiceField(
        choices=["a2a", "voice", "mcp_tool"],
        required=False,
        help_text=(
            "a2a: each row sends one A2A JSON-RPC message/send; the reply's text is the output. "
            "mcp_tool: each row sends one MCP JSON-RPC tools/call; the tool result is the output. "
            "voice: each row starts one simulated call to the voice agent; the transcript is the output."
        ),
    )
    mcp_tool = serializers.DictField(
        child=JsonValueField(),
        required=False,
        help_text="mcp_tool only: tool name and argument bindings for MCP tools/call.",
    )
    agent_definition_id = serializers.UUIDField(
        required=False,
        help_text="voice only: the voice agent definition each row's call goes to.",
    )
    scenario_id = serializers.UUIDField(
        required=False,
        help_text="voice only: the scenario the simulated caller follows.",
    )

    def validate(self, data):
        if data.get("protocol") == "voice":
            if "mcp_tool" in data:
                raise serializers.ValidationError(
                    {"mcp_tool": "Only an MCP tool source takes this setting."}
                )
            if "agent_definition_id" not in data:
                raise serializers.ValidationError(
                    {"agent_definition_id": "Pick the voice agent to call."}
                )
            if data.get("url"):
                raise serializers.ValidationError(
                    {
                        "url": "A voice agent is called through its agent definition, not a URL."
                    }
                )
            # Stored as JSON on the source: keep the ids as text.
            return {
                **data,
                **{
                    name: str(data[name])
                    for name in ("agent_definition_id", "scenario_id")
                    if name in data
                },
            }
        for name in ("agent_definition_id", "scenario_id"):
            if name in data:
                raise serializers.ValidationError(
                    {name: "Only a voice agent takes this setting."}
                )
        if data.get("protocol") != "mcp_tool" and "mcp_tool" in data:
            raise serializers.ValidationError(
                {"mcp_tool": "Only an MCP tool source takes this setting."}
            )
        if not data.get("url"):
            raise serializers.ValidationError({"url": "This field is required."})
        if data.get("protocol") == "a2a" and data.get("method", "POST") != "POST":
            raise serializers.ValidationError(
                {"method": "A2A agents take POST requests."}
            )
        if data.get("protocol") == "mcp_tool":
            if data.get("method", "POST") != "POST":
                raise serializers.ValidationError(
                    {"method": "MCP tool servers take POST requests."}
                )
            mcp = data.get("mcp_tool")
            if (
                not isinstance(mcp, dict)
                or not isinstance(mcp.get("tool"), str)
                or not mcp["tool"].strip()
                or not isinstance(mcp.get("arguments"), dict)
            ):
                raise serializers.ValidationError(
                    {"mcp_tool": "Pick an MCP tool and valid argument bindings."}
                )
        return data

    def validate_url(self, value):
        from urllib.parse import urlsplit

        from model_hub.services.http_experiment_source import VARIABLE

        try:
            parsed = urlsplit(value)
            valid = (
                parsed.scheme in ("http", "https")
                and parsed.hostname
                and parsed.port != 0
                and parsed.username is None
                and parsed.password is None
                and not parsed.fragment
                and "{" not in parsed.netloc
                and "}" not in parsed.netloc
                and not any(
                    char.isspace() or ord(char) < 32
                    for char in VARIABLE.sub("value", value)
                )
            )
        except ValueError:
            valid = False
        if not valid:
            raise serializers.ValidationError(
                "Use a public HTTP(S) URL with a fixed host and no embedded credentials."
            )
        return value

    def validate_output_path(self, value):
        from model_hub.services.http_experiment_source import path_tokens

        if value:
            if not value.startswith("$"):
                raise serializers.ValidationError(
                    "Use an output path beginning with $."
                )
            try:
                path_tokens(value)
            except (ValueError, SyntaxError) as exc:
                raise serializers.ValidationError(str(exc)) from exc
        return value

    def validate_streaming(self, value):
        if value:
            raise serializers.ValidationError(
                "HTTP experiment runs currently require a non-streaming JSON response."
            )
        return value

    def validate_headers(self, value):
        names = [header["name"].lower() for header in value]
        if len(names) != len(set(names)):
            raise serializers.ValidationError("Header names must be unique.")
        return value


class HttpExperimentEntrySerializer(_HttpStrictSerializer):
    id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    target_type = serializers.ChoiceField(choices=["http"])
    http = HttpExperimentSettingsSerializer()
    variable_mapping = serializers.DictField(
        child=JsonValueField(), required=False, default=dict
    )

    def validate_variable_mapping(self, value):
        from uuid import UUID

        from model_hub.services.http_experiment_source import path_tokens

        for name, binding in value.items():
            if not name.strip() or name != name.strip():
                raise serializers.ValidationError(
                    "Mapping names must be non-empty and trimmed."
                )
            if isinstance(binding, str) and binding:
                column, separator, path = binding.partition("::")
                try:
                    UUID(column)
                    if separator:
                        path_tokens(path)
                except (ValueError, SyntaxError) as exc:
                    raise serializers.ValidationError(
                        "Map to a column UUID with an optional key/index path."
                    ) from exc
            elif (
                isinstance(binding, dict)
                and binding.get("kind") == "empty"
                and set(binding) == {"kind"}
            ):
                continue
            elif (
                isinstance(binding, dict)
                and binding.get("kind") == "constant"
                and set(binding) <= {"kind", "value"}
                and isinstance(binding.get("value", ""), str)
            ):
                continue
            else:
                raise serializers.ValidationError(
                    "Use a column reference, a text constant, or an explicit empty value."
                )
        return value


class HarnessLimitsSerializer(_HttpStrictSerializer):
    max_turns = serializers.IntegerField(required=False, min_value=1, max_value=10000)
    timeout_s = serializers.IntegerField(required=False, min_value=1, max_value=86400)
    max_cost_usd = serializers.FloatField(required=False, min_value=0, max_value=100000)


class HarnessConfigSerializer(_HttpStrictSerializer):
    """What the Agent harness card describes about the user's own harness.

    The harness runs outside Future AGI; this is the recipe it was given, kept
    with the experiment. Unknown keys are refused.
    """

    name = serializers.CharField(required=False, allow_blank=True, max_length=200)
    model = serializers.CharField(required=False, allow_blank=True, max_length=200)
    sandbox = serializers.DictField(
        child=JsonValueField(), required=False, allow_null=True
    )
    mcp_servers = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()),
        required=False,
        max_length=64,
    )
    user_sim = serializers.DictField(
        child=JsonValueField(), required=False, allow_null=True
    )
    limits = HarnessLimitsSerializer(required=False)
    instructions = serializers.CharField(
        required=False, allow_blank=True, max_length=200000, trim_whitespace=False
    )
    secrets = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()),
        required=False,
        max_length=64,
    )


class HarnessExperimentEntrySerializer(HttpExperimentEntrySerializer):
    """A harness variant: it runs elsewhere and uploads through an external run."""

    target_type = serializers.ChoiceField(choices=["harness"])
    harness_config = HarnessConfigSerializer()
    r4 = serializers.DictField(child=JsonValueField(), required=False)
    http = None  # type: ignore[assignment]


class HttpExperimentConfigOutputSerializer(HttpExperimentEntrySerializer):
    order = serializers.IntegerField(read_only=True)


def _a2a_jsonrpc_url(card):
    """The card's JSON-RPC URL: `url` when its preferred transport is JSON-RPC
    (the A2A 0.3 default), else a JSONRPC entry of additionalInterfaces."""
    transport = str(card.get("preferredTransport") or "JSONRPC").upper()
    if (
        transport == "JSONRPC"
        and isinstance(card.get("url"), str)
        and card["url"].strip()
    ):
        return card["url"].strip()
    for interface in card.get("additionalInterfaces") or []:
        if (
            isinstance(interface, dict)
            and str(interface.get("transport") or "").upper() == "JSONRPC"
            and isinstance(interface.get("url"), str)
            and interface["url"].strip()
        ):
            return interface["url"].strip()
    raise serializers.ValidationError(
        {
            "card": (
                "This agent card names no JSON-RPC URL. Future AGI sends A2A message/send over JSON-RPC: "
                "use an agent that offers it."
            )
        }
    )


def _a2a_auth_headers(auth, *, target_label="A2A agents"):
    """Header settings for endpoint/A2A/MCP auth. Secret names only."""
    if not auth:
        return []
    if not isinstance(auth, dict):
        raise serializers.ValidationError("Choose an auth from the list.")
    kind, secret, header = (
        auth.get("kind"),
        str(auth.get("secret") or "").strip(),
        auth.get("header"),
    )
    if not kind:
        # The older {name, secret} pair: Authorization reads as Bearer, any other header as an API key.
        name = str(auth.get("name") or "").strip()
        if not secret:
            return []
        kind, header = (
            ("bearer", None)
            if not name or name.lower() == "authorization"
            else ("api_key", name)
        )
    if kind == "none":
        return []
    if kind in ("basic", "oauth2"):
        raise serializers.ValidationError(
            f"Basic and OAuth 2 sign-in for {target_label} aren't available in this release. "
            "Choose Bearer token, API key header or None."
        )
    if kind not in ("bearer", "api_key"):
        raise serializers.ValidationError("Choose an auth from the list.")
    if not secret:
        raise serializers.ValidationError("Pick the workspace secret this auth sends.")
    if kind == "bearer":
        return [{"name": "Authorization", "secret_ref": secret, "scheme": "bearer"}]
    return [{"name": str(header or "").strip() or "X-Api-Key", "secret_ref": secret}]
