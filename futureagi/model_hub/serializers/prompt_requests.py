"""Request contracts for prompt-template operations."""

from typing import Any

from rest_framework import serializers

from model_hub.serializers.experiments import (
    MessageItemSerializer,
    PromptConfigurationSerializer,
    PromptModelParamsSerializer,
)
from model_hub.serializers.prompt_template import (
    PROMPT_NAME_MAX_LENGTH,
    PromptHistoryExecutionSerializer,
    PromptTemplateSerializer,
    normalize_prompt_variable_names,
)
from tfc.utils.serializer_fields import JsonValueField, StringOrObjectField


class PromptTemplatePatchSerializer(PromptTemplateSerializer):
    class Meta(PromptTemplateSerializer.Meta):
        extra_kwargs = {"name": {"required": False}}


class PromptRunModelConfigurationSerializer(
    PromptConfigurationSerializer, PromptModelParamsSerializer
):
    model = StringOrObjectField(required=False)

    def get_fields(self):
        fields = super().get_fields()
        # The workbench sends null for unset provider options.
        for name, field in fields.items():
            if name != "model":
                field.allow_null = True
        return fields


class PromptRunConfigurationSerializer(serializers.Serializer):
    messages = MessageItemSerializer(many=True, required=False)
    configuration = PromptRunModelConfigurationSerializer(required=False)


class PromptRunRequestSerializer(serializers.Serializer):
    name = serializers.CharField(required=False)
    version = serializers.CharField(required=False)
    prompt_config = PromptRunConfigurationSerializer(
        many=True, required=False, allow_empty=False
    )
    variable_names = serializers.DictField(child=JsonValueField(), required=False)
    placeholders = JsonValueField(required=False, allow_null=True)
    evaluation_configs = serializers.ListField(child=JsonValueField(), required=False)
    source = serializers.CharField(required=False)
    is_run = JsonValueField(
        required=False,
        allow_null=True,
        help_text='Use "prompt" (or true) to run the LLM, "eval" for evaluations, or false to save configuration.',
    )
    is_sdk = serializers.BooleanField(required=False)
    run_index = serializers.IntegerField(required=False, allow_null=True, min_value=0)

    def validate_variable_names(self, value):
        return normalize_prompt_variable_names(value)

    def validate_name(self, value):
        if isinstance(value, str) and len(value) > PROMPT_NAME_MAX_LENGTH:
            raise serializers.ValidationError(
                f"Ensure this field has no more than {PROMPT_NAME_MAX_LENGTH} characters."
            )
        return value

    def validate_is_run(self, value):
        if value is None or value is False:
            return False
        if value is True:
            return "prompt"
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in ("", "false", "draft"):
                return False
            if normalized == "true":
                return "prompt"
            if normalized in ("prompt", "eval", "evaluation"):
                return normalized
        raise serializers.ValidationError(
            'is_run must be "prompt", "eval", "evaluation", "draft", true, or false.'
        )

    def validate(self, data):
        if not data.get("version") and not data.get("prompt_config"):
            raise serializers.ValidationError(
                "Supply a version or a nonempty prompt_config."
            )
        return data


class PromptVersionsQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(required=False, min_value=1)
    # The versions list never capped `limit`; documenting it must not start
    # rejecting callers that already passed values above 100.
    limit = serializers.IntegerField(required=False, min_value=1)


class PromptRunStatusQuerySerializer(serializers.Serializer):
    template_version = serializers.CharField(required=False, allow_blank=True)


class PromptRunStatusResultSerializer(serializers.Serializer):
    status = serializers.CharField(allow_null=True)
    error_message = serializers.CharField(allow_null=True, allow_blank=True)
    executions_result = PromptHistoryExecutionSerializer()


class PromptRunStatusResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PromptRunStatusResultSerializer()


class PromptVersionLabelSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()


class PromptSetDefaultResultSerializer(PromptHistoryExecutionSerializer):
    """The new default version. Describes the answer only.

    The stored JSON of a version is a list, an object or null, which the base
    serializer documents as an object.
    """

    output = JsonValueField(allow_null=True)
    prompt_config_snapshot = JsonValueField(allow_null=True)  # type: ignore[assignment]
    metadata = JsonValueField(allow_null=True)
    evaluation_results = JsonValueField(allow_null=True)
    evaluation_configs = JsonValueField(allow_null=True)
    placeholders = JsonValueField(allow_null=True)
    labels = PromptVersionLabelSerializer(many=True)  # type: ignore[assignment]

    class Meta(PromptHistoryExecutionSerializer.Meta):
        # As in PromptCreateDraftResultSerializer: the row already exists.
        validators: list[Any] = []


class PromptSetDefaultResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PromptSetDefaultResultSerializer()


class _FilteredDateTimeField(serializers.DateTimeField):
    """Described here; ``PromptTemplateFilter`` reads it and refuses a wrong one."""

    def to_internal_value(self, value):
        return value


class PromptTemplateListQuerySerializer(serializers.Serializer):
    modality = serializers.ListField(child=serializers.CharField(), required=False)
    created_at_after = _FilteredDateTimeField(required=False)
    created_at_before = _FilteredDateTimeField(required=False)


class PromptCreateDraftRequestSerializer(serializers.Serializer):
    prompt_config = serializers.ListField(
        child=JsonValueField(), required=True, allow_empty=False
    )
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
    )
    is_draft = serializers.BooleanField(required=False, default=True)
    # The view stores both values as given, so keep them open JSON objects
    # (the shape dev already documents) rather than narrowing their values.
    variable_names = serializers.JSONField(
        required=False, allow_null=True, default=dict
    )
    description = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=""
    )
    metadata = serializers.JSONField(required=False, allow_null=True, default=dict)
    prompt_base_template = serializers.UUIDField(
        required=False, allow_null=True, default=None
    )
    prompt_folder = serializers.UUIDField(required=False, allow_null=True, default=None)

    def validate_name(self, value):
        if isinstance(value, str) and len(value) > PROMPT_NAME_MAX_LENGTH:
            raise serializers.ValidationError(
                f"Ensure this field has no more than {PROMPT_NAME_MAX_LENGTH} characters."
            )
        return value

    def validate_variable_names(self, value):
        # A list of names is saved as sent.
        if not isinstance(value, dict):
            return value or {}
        return normalize_prompt_variable_names(value)

    def validate(self, attrs):
        # An omitted or empty name asks for an automatic one. The field strips
        # spaces, so a name made of spaces only shows in the data as sent.
        sent = self.initial_data.get("name")
        if isinstance(sent, str) and sent and not sent.strip():
            raise serializers.ValidationError(
                {"name": serializers.CharField.default_error_messages["blank"]},
                code="blank",
            )
        return attrs


class PromptCreateDraftResultSerializer(PromptHistoryExecutionSerializer):
    """The new draft's v1 version details plus the template fields create_draft adds.

    ``id`` and ``root_template`` are the new template's id.
    """

    created_version = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True, allow_null=True)
    root_template = serializers.UUIDField()

    class Meta(PromptHistoryExecutionSerializer.Meta):
        fields = [
            *PromptHistoryExecutionSerializer.Meta.fields,
            "created_version",
            "name",
            "description",
            "root_template",
        ]
        # This only describes a response, so skip the model's
        # (original_template, template_version) uniqueness check: the row it
        # describes already exists.
        validators: list[Any] = []


class PromptCreateDraftResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PromptCreateDraftResultSerializer()
