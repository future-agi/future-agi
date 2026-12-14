import json
import re
import uuid
from typing import Any

import django_filters
import structlog
import yaml
from django.db.models import Q
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from model_hub.models.choices import OwnerChoices, ProviderLogoUrls
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.prompt_folders import PromptFolder
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
    SchemaTypeChoices,
    UserResponseSchema,
)
from model_hub.utils.utils import get_model_mode
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace_filter,
    workspace_filter,
)
from tfc.utils.serializer_fields import JsonValueField

logger = structlog.get_logger(__name__)


def visible_prompt_evaluators(template: PromptTemplate, *, request: Any = None):
    """Use the same evaluator scope for binding targets and stored results."""
    active = EvalTemplate.no_workspace_objects.filter(
        Q(workspace__isnull=True) | Q(workspace__is_active=True),
        deleted=False,
    )
    system_scope = Q(owner=OwnerChoices.SYSTEM.value) & (
        Q(organization_id__isnull=True) | Q(organization_id=template.organization_id)
    )
    if template.organization_id is None:
        return active.filter(system_scope)

    caller_scope: Q = request_workspace_filter(request)
    if template.workspace_id is not None:
        target_scope: Q = workspace_filter(template.workspace)
    else:
        target_scope = Q(workspace__isnull=True) | Q(
            workspace__is_default=True,
            workspace__organization_id=template.organization_id,
        )

    user_scope = (
        Q(owner=OwnerChoices.USER.value, organization_id=template.organization_id)
        & caller_scope
        & target_scope
    )
    return active.filter(system_scope | user_scope)


def _eval_binding_scope_q(template: PromptTemplate, *, request: Any = None) -> Q:
    evaluators = visible_prompt_evaluators(template, request=request)
    return Q(eval_template_id__in=evaluators.values("id"))


def evaluation_result_key(key: Any) -> str | None:
    if not isinstance(key, str):
        return None
    try:
        return str(uuid.UUID(key))
    except ValueError:
        return None


def normalized_evaluation_results(raw_results: Any) -> dict[str, Any]:
    """Canonical UUID keys take precedence over alternate spellings."""
    results: dict[str, Any] = {}
    if isinstance(raw_results, dict):
        for key, value in raw_results.items():
            canonical = evaluation_result_key(key)
            if canonical is not None:
                results[canonical] = raw_results.get(canonical, value)
    return results


def filter_prompt_version_evaluation_results(
    version: PromptVersion,
    raw_results: Any,
    *,
    request: Any = None,
    binding_cache: dict[uuid.UUID, set[str]] | None = None,
) -> Any:
    """Keep only evaluation results from bindings visible in the version's scope."""
    if raw_results is None:
        return None
    results = normalized_evaluation_results(raw_results)
    if not results:
        return {}

    try:
        template = version.original_template
    except PromptTemplate.DoesNotExist:
        return {}
    if template is None:
        return {}

    caller_org = request_organization(request)
    if (
        caller_org is not None
        and template.organization_id is not None
        and caller_org.id != template.organization_id
    ):
        return {}

    if binding_cache is None:
        binding_cache = {}
    if template.id not in binding_cache:
        binding_cache[template.id] = {
            str(binding_id)
            for binding_id in PromptEvalConfig.no_workspace_objects.filter(
                _eval_binding_scope_q(template, request=request),
                prompt_template_id=template.id,
                deleted=False,
            ).values_list("id", flat=True)
        }
    allowed_ids = binding_cache[template.id]
    return {key: value for key, value in results.items() if key in allowed_ids}


class VersionDefaultSerializer(serializers.Serializer):
    version_name = serializers.CharField(required=True)

    def validate(self, data):
        version = data.get("version_name")
        pattern = r"^v\d+$"  # Match v1, v2, v3, etc.
        if not re.match(pattern, version):
            raise serializers.ValidationError(
                {"version": "Version must be in the format 'v{version_num}'."}
            )

        return data


class UserResponseSchemaSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserResponseSchema
        fields = ["id", "name", "description", "schema", "organization", "schema_type"]
        read_only_fields = ["id", "organization"]

    def _request_organization(self):
        request = self.context.get("request")
        if request is None:
            return None
        return getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )

    def _request_workspace(self):
        request = self.context.get("request")
        if request is None:
            return None
        return getattr(request, "workspace", None)

    def _workspace_scope(self, workspace, organization):
        if workspace is None:
            return Q(workspace__isnull=True)

        scope = Q(workspace=workspace)
        if getattr(workspace, "is_default", False):
            scope |= Q(workspace__isnull=True)
            if organization is not None:
                scope |= Q(
                    workspace__is_default=True,
                    workspace__organization=organization,
                )
        return scope

    def _normalize_schema(self, schema, schema_type):
        if schema_type == SchemaTypeChoices.YAML.value:
            try:
                return yaml.safe_load(schema)
            except Exception:
                raise serializers.ValidationError("Invalid Yaml Uploaded")  # noqa: B904

        if schema_type == SchemaTypeChoices.JSON.value:
            try:
                if isinstance(schema, str):
                    schema = json.loads(schema)
                    if isinstance(schema, list):
                        raise serializers.ValidationError("Invalid Json")
                    return schema
                elif isinstance(schema, dict):
                    return schema
                else:
                    raise serializers.ValidationError("Invalid JSON")
            except Exception as e:
                logger.exception(f"Error: {e}")
                raise serializers.ValidationError("Invalid Json")  # noqa: B904

        raise serializers.ValidationError("Invalid schema type")

    def validate(self, attrs):
        organization = self._request_organization()
        workspace = self._request_workspace()

        schema_type = attrs.get(
            "schema_type",
            getattr(self.instance, "schema_type", None) or SchemaTypeChoices.JSON.value,
        )
        attrs["schema_type"] = schema_type

        if "schema" in attrs:
            attrs["schema"] = self._normalize_schema(attrs["schema"], schema_type)

        name = attrs.get("name", getattr(self.instance, "name", None))
        if organization is not None and name:
            duplicate_qs = UserResponseSchema.no_workspace_objects.filter(
                self._workspace_scope(workspace, organization),
                organization=organization,
                name__iexact=name,
            )
            if self.instance is not None:
                duplicate_qs = duplicate_qs.exclude(id=self.instance.id)

            if duplicate_qs.exists():
                raise serializers.ValidationError(
                    {"name": "A response schema with this name already exists."}
                )

        return attrs

    def create(self, validated_data):
        organization = self._request_organization()
        workspace = self._request_workspace()
        if organization is not None:
            validated_data["organization"] = organization
        if workspace is not None:
            validated_data["workspace"] = workspace
        return super().create(validated_data)

    def update(self, instance, validated_data):
        organization = self._request_organization()
        workspace = self._request_workspace()
        if organization is not None:
            validated_data["organization"] = organization
        if workspace is not None:
            validated_data["workspace"] = workspace
        return super().update(instance, validated_data)


class CommitSerializer(serializers.Serializer):
    message = serializers.CharField(required=True, allow_blank=True)
    is_draft = serializers.BooleanField(required=False, default=False)
    set_default = serializers.BooleanField(required=False, default=False)
    version_name = serializers.CharField(required=True)

    def validate(self, data):
        set_default = data.get("set_default", False)
        version = data.get("version_name")

        # Make version required when set_default is True
        if set_default and not version:
            raise serializers.ValidationError(
                {"version": "Version is required when set_default is True"}
            )

        # Validate version format if provided
        if version is not None:
            pattern = r"^v\d+$"  # Match v1, v2, v3, etc.
            if not re.match(pattern, version):
                raise serializers.ValidationError(
                    {"version": "Version must be in the format 'v{version_num}'."}
                )

        return data


class DraftSerializer(serializers.Serializer):
    prompt_config = serializers.ListField()
    variable_names = serializers.DictField()
    evaluation_configs = serializers.ListField()
    metadata = serializers.JSONField(required=False, default=dict)


class MultipleDraftSerializer(serializers.Serializer):
    new_prompts = serializers.ListField(child=DraftSerializer(), required=True)


class UploadFileSerializer(serializers.Serializer):
    files = serializers.ListField(child=serializers.FileField(), required=False)
    links = serializers.ListField(child=serializers.URLField(), required=False)
    type = serializers.ChoiceField(
        choices=["image", "audio", "pdf", "text"], required=True
    )

    def validate(self, data):
        files = data.get("files")
        links = data.get("links")

        if not files and not links:
            raise serializers.ValidationError(
                "Either 'files' or 'links' must be provided."
            )
        if files and links:
            raise serializers.ValidationError(
                "Provide only one of 'files' or 'links', not both."
            )
        return data


class CompareVersionsSerializer(serializers.Serializer):
    versions = serializers.ListField(child=serializers.CharField(), required=True)
    is_run = serializers.CharField(required=False)

    def validate(self, data):
        versions = data.get("versions")
        if len(versions) > 3:
            raise serializers.ValidationError("You can only compare upto 3 versions")
        return data


class PromptTemplateSerializer(serializers.ModelSerializer):
    # A list of names on a new template (the model default), a dict of name to
    # values once a run has stored them (views/prompt_template.py run paths).
    # Same JSONField behaviour as the model-derived field; documented as any
    # JSON value instead of an object.
    variable_names = JsonValueField(required=False, allow_null=True)

    class Meta:
        model = PromptTemplate
        fields = [
            "id",
            "name",
            "description",
            "variable_names",
            "organization",
            "prompt_folder",
            "placeholders",
            "created_by",
        ]
        read_only_fields = ["id", "organization", "created_by"]

    def validate_prompt_folder(self, value):
        if value is None:
            return value

        request = self.context.get("request")
        organization = request_organization(request)
        if organization is None:
            raise serializers.ValidationError("Prompt folder not found")

        if not PromptFolder.no_workspace_objects.filter(
            request_workspace_filter(request),
            organization=organization,
            deleted=False,
            id=value.id,
        ).exists():
            raise serializers.ValidationError("Prompt folder not found")

        return value


class PromptExecutionSerializer(serializers.ModelSerializer):
    model = serializers.SerializerMethodField()
    model_detail = serializers.SerializerMethodField()
    collaborators = serializers.SerializerMethodField()
    prompt_folder_name = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()

    class Meta:
        model = PromptTemplate
        fields = [
            "id",
            "name",
            "updated_at",
            "model",
            "collaborators",
            "model_detail",
            "prompt_folder",
            "is_sample",
            "prompt_folder_name",
            "created_by",
        ]
        read_only_fields = ["is_sample"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.model_manager = LiteLLMModelManager(model_name="", organization_id=None)

    def get_latest_execution(self, obj):
        """
        Fetch the latest execution for the given template.
        """
        return (
            obj.prefetched_versions[0]
            if hasattr(obj, "prefetched_versions") and obj.prefetched_versions
            else None
        )

    def get_model_and_details(self, latest_execution):
        """
        Extract model and model_detail from prompt_config_snapshot.
        """
        if latest_execution:
            prompt_config_snapshot = latest_execution.prompt_config_snapshot or {}
            if isinstance(prompt_config_snapshot, list):
                prompt_config_snapshot = (
                    prompt_config_snapshot[0] if prompt_config_snapshot else {}
                )
            if isinstance(prompt_config_snapshot, dict):
                config = prompt_config_snapshot.get("configuration", {})
            else:
                config = {}
            return config.get("model"), config.get("model_detail")
        return None, None

    def get_model(self, obj):
        latest_execution = self.get_latest_execution(obj)
        model, _ = self.get_model_and_details(latest_execution)
        return model

    def get_model_detail(self, obj):
        latest_execution = self.get_latest_execution(obj)
        _, model_detail = self.get_model_and_details(latest_execution)

        # If model_detail is not available, generate it from the model name
        if model_detail is None:
            model_name = self.get_model(obj)
            if model_name:
                # Get the provider from the model manager
                try:
                    # Initialize model manager with the specific model name
                    model_manager = LiteLLMModelManager(
                        model_name=model_name, organization_id=None
                    )
                    provider = model_manager.get_provider(model_name=model_name)

                    # Generate model detail structure
                    model_detail = {
                        "logo_url": ProviderLogoUrls.get_url_by_provider(provider),
                        "providers": provider,
                        "model_name": model_name,
                        "is_available": True,  # Default to True since we can't check API keys here
                        "type": get_model_mode(model_name),
                    }
                except Exception as e:
                    logger.warning(
                        f"Could not generate model detail for {model_name}: {str(e)}"
                    )
                    # Fallback model detail
                    model_detail = {
                        "logo_url": None,
                        "providers": "unknown",
                        "model_name": model_name,
                        "is_available": False,
                        "type": "chat",
                    }

        return model_detail

    def get_collaborators(self, obj):
        collaborators = obj.collaborators.all()
        return [{"email": user.email, "name": user.name} for user in collaborators]

    def get_prompt_folder_name(self, obj):
        """
        Return the name of the prompt folder if it exists.
        Returns None if prompt_folder is None.
        """
        if obj.prompt_folder:
            return obj.prompt_folder.name
        return None

    def get_created_by(self, obj):
        """
        Return the name of the user who created this template.
        Returns None if created_by is None.
        """
        if obj.created_by:
            return obj.created_by.name
        return obj.organization.name if obj.organization else None


class PromptTemplateFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    version = django_filters.CharFilter(lookup_expr="iexact")
    created_at = django_filters.DateTimeFromToRangeFilter()
    # is_default = django_filters.BooleanFilter()

    class Meta:
        model = PromptTemplate
        fields = ["name", "version", "created_at"]


class PromptExecutionFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")

    class Meta:
        model = PromptTemplate
        fields = [
            "name",
        ]


class PromptHistoryTemplateAddonSerializer(serializers.ModelSerializer):
    template_name = serializers.SerializerMethodField()
    output = serializers.SerializerMethodField()
    prompt_config_snapshot = serializers.SerializerMethodField()
    original_template = serializers.SerializerMethodField()
    evaluation_results = serializers.SerializerMethodField()
    template_version = serializers.SerializerMethodField()

    class Meta:
        model = PromptTemplate
        fields = [
            "id",
            "template_version",
            "output",
            "prompt_config_snapshot",
            "template_name",
            "original_template",
            "variable_names",
            "evaluation_results",
            "evaluation_configs",
            "created_at",
            "is_default",
            "is_draft",
            "updated_at",
        ]

    def get_template_name(self, obj):
        return obj.name

    def get_output(self, obj):
        return []

    def get_prompt_config_snapshot(self, obj):
        if isinstance(obj.prompt_config, list):
            return obj.prompt_config[0]
        else:
            return obj.prompt_config

    def get_original_template(self, obj):
        return str(obj.root_template.id)

    def get_evaluation_results(self, obj):
        return {}

    def get_template_version(self, obj):
        return obj.version


class PromptVersionLabelSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()


class _ScopedPromptVersionSerializer(serializers.ModelSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # DRF reuses one child serializer for a list. Never share this cache
        # with another serializer or request.
        self._binding_cache: dict[uuid.UUID, set[str]] = {}

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "evaluation_results" in data:
            data["evaluation_results"] = filter_prompt_version_evaluation_results(
                instance,
                data["evaluation_results"],
                request=self.context.get("request"),
                binding_cache=self._binding_cache,
            )
        return data


class PromptHistoryExecutionSerializer(_ScopedPromptVersionSerializer):
    template_name = serializers.SerializerMethodField()
    variable_names = serializers.SerializerMethodField()
    prompt_config_snapshot = serializers.SerializerMethodField()
    labels = serializers.SerializerMethodField()

    # PromptVersion.output defaults to a list; it is any JSON value.
    output = JsonValueField(read_only=True, allow_null=True)
    metadata = serializers.JSONField(read_only=True, allow_null=True)
    evaluation_configs = serializers.JSONField(read_only=True, allow_null=True)

    class Meta:
        model = PromptVersion
        fields = [
            "id",
            "template_version",
            "output",
            "prompt_config_snapshot",
            "template_name",
            "original_template",
            "metadata",
            "variable_names",
            "evaluation_results",
            "evaluation_configs",
            "created_at",
            "is_default",
            "commit_message",
            "updated_at",
            "is_draft",
            "labels",
            "placeholders",
            "prompt_base_template",
        ]
        read_only_fields = ["id", "output", "created_at", "updated_at"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.model_manager = LiteLLMModelManager(model_name="", organization_id=None)

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_template_name(self, obj):
        return obj.original_template.name

    @swagger_serializer_method(serializer_or_field=serializers.JSONField())
    def get_prompt_config_snapshot(self, obj):
        """
        Get prompt_config_snapshot with backward compatibility for modelDetail.
        If modelDetail is missing from configuration, generate it from the model name.
        """
        config_snapshot = obj.prompt_config_snapshot

        # Handle both list and dict formats
        if isinstance(config_snapshot, list):
            # Process each config in the list
            for config in config_snapshot:
                if isinstance(config, dict):
                    self._ensure_model_detail(config)
        elif isinstance(config_snapshot, dict):
            self._ensure_model_detail(config_snapshot)

        return config_snapshot

    @swagger_serializer_method(
        serializer_or_field=PromptVersionLabelSerializer(many=True)
    )
    def get_labels(self, obj):
        # Single optimized query: join through table with PromptLabel
        # Uses values() to avoid ORM object instantiation overhead
        # Filters deleted=False to match no_workspace_objects behavior (bypasses workspace filtering)
        labels_data = obj.labels.through.objects.filter(
            promptversion_id=obj.id, promptlabel__deleted=False
        ).values("promptlabel__id", "promptlabel__name", "promptlabel__type")

        return [
            {
                "id": str(item["promptlabel__id"]),
                "name": item["promptlabel__name"],
                "type": item["promptlabel__type"],
            }
            for item in labels_data
        ]

    def _ensure_model_detail(self, config):
        """
        Ensure model_detail is present in the configuration.
        If missing, generate it from the model name.
        """
        if "configuration" in config:
            configuration = config["configuration"]
            if "model" in configuration and "model_detail" not in configuration:
                model_name = configuration["model"]
                if model_name:
                    try:
                        # Initialize model manager with the specific model name
                        model_manager = LiteLLMModelManager(
                            model_name=model_name, organization_id=None
                        )
                        provider = model_manager.get_provider(model_name=model_name)

                        # Generate model detail structure
                        model_detail = {
                            "logo_url": ProviderLogoUrls.get_url_by_provider(provider),
                            "providers": provider,
                            "model_name": model_name,
                            "is_available": True,  # Default to True since we can't check API keys here
                            "type": get_model_mode(model_name),
                        }
                        configuration["model_detail"] = model_detail
                    except Exception as e:
                        logger.warning(
                            f"Could not generate model detail for {model_name}: {str(e)}"
                        )
                        # Fallback model detail
                        configuration["model_detail"] = {
                            "logo_url": None,
                            "providers": "unknown",
                            "model_name": model_name,
                            "is_available": False,
                            "type": "chat",
                        }

    @swagger_serializer_method(serializer_or_field=serializers.JSONField())
    def get_variable_names(self, obj):
        # Versioned runs use these saved inputs, not the parent template's latest
        # values. Do not pad the arrays or mutate the snapshot while reading it.
        return obj.variable_names if isinstance(obj.variable_names, dict) else {}


class PromptVersionHistoryPageSerializer(serializers.Serializer):
    """Paginated response for GET /model-hub/prompt-templates/{id}/versions/.

    ``versions()`` answers ``ExtendedPageNumberPagination``'s page directly.
    """

    count = serializers.IntegerField(read_only=True)
    next = serializers.CharField(read_only=True, allow_null=True)
    previous = serializers.CharField(read_only=True, allow_null=True)
    results = PromptHistoryExecutionSerializer(many=True, read_only=True)
    total_pages = serializers.IntegerField(read_only=True)
    current_page = serializers.IntegerField(read_only=True)


class PromptVersionSerializer(_ScopedPromptVersionSerializer):
    class Meta:
        model = PromptVersion
        fields = [
            "id",
            "template_version",
            "output",
            "prompt_config_snapshot",
            "template_name",
            "original_template",
            "metadata",
            "variable_names",
            "evaluation_results",
            "evaluation_configs",
            "created_at",
            "is_default",
            "commit_message",
            "updated_at",
            "is_draft",
            "prompt_base_template",
        ]
        read_only_fields = ["id", "output", "created_at", "updated_at"]


class PromptHistoryExecutionFilter(django_filters.FilterSet):
    template_name = django_filters.CharFilter(lookup_expr="icontains")
    template_version = django_filters.CharFilter(lookup_expr="iexact")
    created_at = django_filters.DateTimeFromToRangeFilter()

    class Meta:
        model = PromptVersion
        fields = ["template_name", "template_version", "created_at"]


class SavePromptTemplateSerializer(serializers.Serializer):
    prompt_config = serializers.ListField(child=serializers.DictField(), required=True)
    name = serializers.CharField(max_length=255, required=False)
    variable_names = serializers.JSONField(required=False)
    description = serializers.CharField(max_length=255, required=False)


class SaveNewVersionSerializer(serializers.Serializer):
    prompt_id = serializers.UUIDField(required=True)
    is_draft = serializers.BooleanField(required=False, default=False)
    prompt_config = serializers.ListField(child=serializers.DictField(), required=False)
    set_default = serializers.BooleanField(required=False, default=False)
    version_name = serializers.CharField(required=False)

    def validate(self, data):
        set_default = data.get("set_default", False)
        version = data.get("version_name")

        # Make version required when set_default is True
        if set_default and not version:
            raise serializers.ValidationError(
                {"version": "Version is required when set_default is True"}
            )

        # Validate version format if provided
        if version is not None:
            pattern = r"^v\d+$"  # Match v1, v2, v3, etc.
            if not re.match(pattern, version):
                raise serializers.ValidationError(
                    {"version": "Version must be in the format 'v{version_num}'."}
                )

        return data


class SingleEvaluationConfigSerializer(serializers.Serializer):
    """Serializer for a single evaluation configuration in PromptTemplate"""

    id = serializers.CharField(required=True)
    name = serializers.CharField(required=True)
    config = serializers.JSONField(required=False, default=dict)
    mapping = serializers.JSONField(required=False, default=dict)
    params = serializers.JSONField(required=False, default=dict)
    error_localizer = serializers.BooleanField(required=False, default=False)
    kb_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, default=None
    )

    def validate(self, data):
        """Validate the evaluation configuration"""
        if not data.get("id"):
            raise serializers.ValidationError(
                "Evaluation configuration must contain an 'id' field"
            )

        if not data.get("name"):
            raise serializers.ValidationError(
                "Evaluation configuration must contain a 'name' field"
            )

        self._validate_choice_score_override(data)
        return data

    def _validate_choice_score_override(self, data):
        """Refuse an invalid per-evaluation Choices score override at save.

        Checked against the template the caller may use (a system template or
        one of the caller's organization); an id naming no such template is
        left to the view, which refuses it.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError

        from model_hub.models.choices import OwnerChoices
        from model_hub.models.evals_metric import EvalTemplate
        from model_hub.utils.scoring import (
            ChoiceScoreOverrideError,
            validate_choice_score_override,
        )

        organization = request_organization(self.context.get("request"))
        usable = Q(owner=OwnerChoices.SYSTEM.value)
        if organization is not None:
            usable |= Q(owner=OwnerChoices.USER.value, organization=organization)
        try:
            template = EvalTemplate.no_workspace_objects.filter(
                usable, id=data["id"]
            ).first()
        except (DjangoValidationError, ValueError):
            return
        if template is None:
            return
        try:
            validate_choice_score_override(template, data.get("config"))
        except ChoiceScoreOverrideError as e:
            raise serializers.ValidationError({"config": [str(e)]}) from e
