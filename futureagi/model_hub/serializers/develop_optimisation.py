# serializers.py
import re

from rest_framework import serializers

try:
    from evaluations.run_settings import run_settings
except ImportError:
    from model_hub._compat.eval_run_settings import run_settings
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.utils.optimization_scope import optimization_metrics
from model_hub.utils.workspace_scope import (
    scoped_column_queryset,
    scoped_dataset_queryset,
    scoped_user_eval_metric_queryset,
)
from tfc.utils.functions import calculate_column_average


def get_optimization_link_errors(dataset, column=None, user_eval_template_ids=None):
    errors = {}
    if dataset is not None and column is not None and column.dataset_id != dataset.id:
        errors["column_id"] = ["Column must belong to the selected dataset."]

    mismatched_metric_ids = [
        str(metric.id)
        for metric in user_eval_template_ids or []
        if dataset is not None and metric.dataset_id != dataset.id
    ]
    if mismatched_metric_ids:
        errors["user_eval_template_ids"] = [
            "Evaluation metrics must belong to the selected dataset."
        ]
    elif user_eval_template_ids:
        from model_hub.services.external_metrics import external_execution_refusal

        # The metrics are already scoped to the request by the serializer.
        refusal = external_execution_refusal(
            [metric.id for metric in user_eval_template_ids]
        )
        if refusal:
            errors["user_eval_template_ids"] = [refusal]

    return errors


class OptimizationDatasetSerializer(serializers.ModelSerializer):
    _LEGACY_ALIASES = frozenset({"optimization_name", "prompt_column_name"})

    dataset_id = serializers.PrimaryKeyRelatedField(
        queryset=Dataset.objects.all(), source="dataset"
    )
    column_id = serializers.PrimaryKeyRelatedField(
        queryset=Column.objects.all(), source="column", required=False, allow_null=True
    )
    user_eval_template_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=UserEvalMetric.objects.all(), required=False
    )
    model_config = serializers.JSONField()

    class Meta:
        model = OptimizationDataset
        fields = [
            "id",
            "name",
            "dataset_id",
            "column_id",
            "messages",
            "user_eval_template_ids",
            "model_config",
            "optimize_type",
            "user_eval_template_mapping",
            "prompt_name",
            "created_at",
            "status",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request") if self.context else None
        self.fields["dataset_id"].queryset = scoped_dataset_queryset(request)
        self.fields["column_id"].queryset = scoped_column_queryset(request)
        # `user_eval_template_ids` is many=True → the outer ManyRelatedField
        # only stores queryset for validation of the list wrapper; the actual
        # per-pk lookup runs on `child_relation`. Assign the scoped queryset
        # to both so cross-request workspace scoping is enforced.
        scoped_metrics = scoped_user_eval_metric_queryset(request)
        self.fields["user_eval_template_ids"].queryset = scoped_metrics
        self.fields["user_eval_template_ids"].child_relation.queryset = scoped_metrics

    def _accepts_legacy_aliases(self):
        # The older SDK field names are accepted on create only. Updates are
        # validated with partial=True (or against an instance) and keep
        # rejecting them as unknown fields.
        return self.instance is None and not self.partial

    def allows_unknown_field(self, field_name):
        return field_name in self._LEGACY_ALIASES and self._accepts_legacy_aliases()

    def to_internal_value(self, data):
        self._legacy_prompt_column_name = None
        legacy_keys = (
            self._LEGACY_ALIASES & data.keys()
            if self._accepts_legacy_aliases() and isinstance(data, dict)
            else set()
        )
        if legacy_keys and hasattr(data, "getlist"):
            # The older SDKs send JSON; form bodies get the unknown-field
            # response for these names.
            raise serializers.ValidationError(
                {key: ["Unknown field."] for key in sorted(legacy_keys)}
            )
        if legacy_keys:
            data = dict(data)
            legacy_name = data.pop("optimization_name", None)
            legacy_column = data.pop("prompt_column_name", None)
            if "name" not in data and legacy_name is not None:
                data["name"] = legacy_name
            if legacy_column not in (None, ""):
                data.setdefault("prompt_name", legacy_column)
                if "column_id" not in data:
                    self._legacy_prompt_column_name = legacy_column
            if "model_config" not in data:
                data["model_config"] = {}
        return super().to_internal_value(data)

    def validate_messages(self, value):
        for message in value:
            if "role" not in message or "content" not in message:
                raise serializers.ValidationError(
                    "Each message must contain 'role' and 'content' keys."
                )
        return value

    def validate(self, attrs):
        legacy_column = getattr(self, "_legacy_prompt_column_name", None)
        if legacy_column:
            dataset = attrs.get("dataset")
            if dataset is None:
                raise serializers.ValidationError(
                    {
                        "prompt_column_name": [
                            "dataset_id is required with prompt_column_name."
                        ]
                    }
                )
            column = (
                self.fields["column_id"]
                .queryset.filter(dataset=dataset, name=legacy_column, deleted=False)
                .first()
            )
            if column is None:
                raise serializers.ValidationError(
                    {"prompt_column_name": ["Column not found in this dataset."]}
                )
            attrs["column"] = column
        attrs = super().validate(attrs)
        errors = get_optimization_link_errors(
            attrs.get("dataset"),
            attrs.get("column"),
            attrs.get("user_eval_template_ids"),
        )
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    # def validate_model_config(self, value):
    #     required_fields = ['model_name', 'temperature', 'frequency_penalty', 'presence_penalty', 'max_tokens', 'top_p', 'response_format', 'tool_choice', 'tools']
    #     for field in required_fields:
    #         if field not in value:
    #             raise serializers.ValidationError(f"'{field}' is required in model_config.")
    #     return value


class OptimizationDatasetGetSerializer(serializers.ModelSerializer):
    class Meta:
        model = OptimizationDataset
        fields = [
            "id",
            "name",
            "dataset",
            "column",
            "messages",
            "user_eval_template_ids",
            "model_config",
            "optimize_type",
            "status",
            "created_at",
            "optimized_k_prompts",
            "user_eval_template_mapping",
            "prompt_name",
        ]
        read_only_fields = ["id", "status", "created_at"]


class OptimizationDetailSerializer(serializers.ModelSerializer):
    optimized_columns = serializers.SerializerMethodField()
    evaluation_columns = serializers.SerializerMethodField()
    optimized_k_prompts = serializers.SerializerMethodField()
    user_eval_template_ids = serializers.SerializerMethodField()

    class Meta:
        model = OptimizationDataset
        fields = [
            "id",
            "created_at",
            "optimized_k_prompts",
            "user_eval_template_ids",
            "user_eval_template_mapping",
            "optimized_columns",
            "evaluation_columns",
        ]

    def get_optimized_columns(self, obj):
        columns = Column.objects.filter(
            source=SourceChoices.OPTIMISATION.value,
            source_id=str(obj.id),
            dataset=obj.dataset,
        )
        return [{"id": col.id, "name": col.name} for col in columns]

    def get_evaluation_columns(self, obj):
        # Dictionary to group columns by eval_id
        eval_groups = {}

        for eval_metric in optimization_metrics(obj):
            eval_id = eval_metric.id
            columns = Column.objects.filter(
                source=SourceChoices.OPTIMISATION_EVALUATION.value,
                source_id=f"{obj.id}-sourceid-{eval_id}",
                dataset=obj.dataset,
            )

            # Get eval metric details
            output_type = eval_metric.template.config.get("output")

            # Initialize group for this eval_id
            if eval_id not in eval_groups:
                eval_groups[eval_id] = {
                    "eval_id": eval_id,
                    "new_prompt": None,
                    "old_prompt": None,
                    "eval_name": eval_metric.name,
                }

            # Process each column
            for col in columns:
                avg_value = calculate_column_average(col.id)
                column_data = {"average": avg_value, "output_type": output_type}

                # Determine if it's old or new prompt based on column name
                if "old-prompt" in col.name:
                    eval_groups[eval_id]["old_prompt"] = column_data
                elif "new-prompt" in col.name:
                    eval_groups[eval_id]["new_prompt"] = column_data

        # Convert dictionary to list
        return list(eval_groups.values())

    def get_optimized_k_prompts(self, obj):
        updated_prompts = []
        try:
            for prompt in obj.optimized_k_prompts:
                # Find all placeholders in the prompt
                placeholders = re.findall(r"\{\{(.*?)\}\}", prompt)
                for placeholder in placeholders:
                    try:
                        # Fetch the column name using the placeholder as the column ID
                        column = Column.objects.filter(
                            id=placeholder, dataset=obj.dataset
                        ).first()
                        if column:
                            # Replace the placeholder with the column name
                            prompt = prompt.replace(
                                f"{{{{{placeholder}}}}}", f"{{{{{column.name}}}}}"
                            )
                    except Exception:
                        pass
                updated_prompts.append(prompt)
        except Exception:
            pass
        return updated_prompts

    def get_user_eval_template_ids(self, obj):
        return [
            str(metric_id)
            for metric_id in optimization_metrics(obj).values_list("id", flat=True)
        ]


class EvalTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = EvalTemplate
        fields = ["description", "config", "name", "criteria", "id"]


class UserEvalMetricSerializer(serializers.ModelSerializer):
    template_details = EvalTemplateSerializer(source="template", read_only=True)
    eval_group = serializers.SerializerMethodField()

    class Meta:
        model = UserEvalMetric
        fields = [
            "id",
            "name",
            "organization",
            "template_details",
            "dataset",
            "config",
            "status",
            "show_in_sidebar",
            "eval_group",
            "composite_weight_overrides",
            "error_localizer",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "config" in data:
            data["config"] = run_settings(data["config"])
        return data

    def get_eval_group(self, obj):
        if obj.eval_group:
            return obj.eval_group.name
        return obj.organization.name if obj.organization else None
