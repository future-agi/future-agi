import re

from rest_framework import serializers

from model_hub.models.choices import DataTypeChoices, EvalTemplateType, OwnerChoices
from model_hub.serializers.experiments import EvalMetricEntrySerializer
from tfc.utils.serializer_fields import JsonValueField


def _validate_legacy_choice_labels(value):
    """Reject ambiguous or underspecified legacy ``choices_map`` payloads."""

    if not isinstance(value, dict):
        raise serializers.ValidationError("choices_map must be an object.")
    if not value:
        return value
    labels = [str(label).strip().casefold() for label in value]
    if len(labels) < 2:
        raise serializers.ValidationError("At least two distinct choices are required.")
    if any(not label for label in labels):
        raise serializers.ValidationError("Choices must not be blank.")
    if len(labels) != len(set(labels)):
        raise serializers.ValidationError(
            "Choices must be unique ignoring case and surrounding whitespace."
        )
    return value


class EvalTemplateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=50)
    owner = serializers.ChoiceField(
        choices=OwnerChoices.get_choices(),
        default=OwnerChoices.USER.value,
    )
    config = serializers.JSONField()  # JSONField is used for dictionary-like objects
    eval_tags = serializers.ListField(
        child=serializers.CharField(
            max_length=100
        ),  # Each tag is a string with max length of 100
        allow_empty=True,  # Allows empty lists
        required=False,  # Makes eval_tags optional
    )


class EvalUserTemplateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=50)
    template_id = serializers.CharField(max_length=500)
    dataset_id = serializers.CharField(max_length=500)
    config = serializers.JSONField()
    model = serializers.CharField(max_length=100, required=False)


class EvalListSerializer(serializers.Serializer):
    search_text = serializers.CharField(
        max_length=100, required=False, allow_null=True, allow_blank=True
    )
    eval_categories = serializers.CharField(
        max_length=50, required=False, allow_null=True, allow_blank=True
    )
    eval_type = serializers.CharField(
        max_length=50, required=False, allow_null=True, allow_blank=True
    )
    eval_tags = serializers.ListField(
        child=serializers.CharField(max_length=50), required=False, default=list
    )
    use_cases = serializers.ListField(
        child=serializers.CharField(max_length=100), required=False, default=list
    )


# core-backend/model_hub/serializers/eval_template.py


class CustomEvalTemplateCreateSerializer(serializers.Serializer):
    template_type = serializers.ChoiceField(
        choices=EvalTemplateType.get_choices(), default=EvalTemplateType.FUTUREAGI.value
    )
    name = serializers.CharField(max_length=255)
    description = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    tags = serializers.ListField(
        child=serializers.CharField(), required=False, default=list, allow_null=True
    )
    criteria = serializers.CharField(
        required=False, default="", allow_null=True, allow_blank=True, max_length=100000
    )
    output_type = serializers.ChoiceField(
        choices=["Pass/Fail", "score", "choices"], default="Pass/Fail"
    )
    required_keys = serializers.ListField(child=serializers.CharField(), required=True)
    config = serializers.DictField(default=dict)
    check_internet = serializers.BooleanField(default=False)
    choices = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        default=dict,
        validators=[_validate_legacy_choice_labels],
    )
    multi_choice = serializers.BooleanField(default=False)
    template_id = serializers.CharField(
        max_length=500, required=False, allow_null=True, allow_blank=True
    )

    def validate(self, data):
        name = data.get("name")
        if name:
            from model_hub.utils.eval_validators import validate_eval_name

            try:
                cleaned_name = validate_eval_name(name)
            except ValueError as e:
                raise serializers.ValidationError(str(e)) from e
            if name != cleaned_name:
                data["name"] = cleaned_name

        # Validate that criteria contains at least one template variable
        # (skip if data injection is enabled — eval runs on injected data without mapping)
        criteria = data.get("criteria", "")
        config = data.get("config", {})
        data_injection = config.get("data_injection", {})
        has_data_injection = (
            (
                data_injection.get("full_row")
                or data_injection.get("fullRow")
                or not data_injection.get("variables_only", True)
                or not data_injection.get("variablesOnly", True)
            )
            if data_injection
            else False
        )

        if criteria:
            variable_pattern = r"\{\{[a-zA-Z0-9_]+\}\}"
            if not re.search(variable_pattern, criteria) and not has_data_injection:
                raise serializers.ValidationError(
                    "Criteria must contain at least one template variable "
                    "using double curly braces (e.g. {{variable_name}}), or "
                    "enable data injection to evaluate without mapping."
                )
        elif not has_data_injection:
            raise serializers.ValidationError(
                "Criteria is required and must contain at least one template variable "
                "using double curly braces (e.g. {{variable_name}})."
            )

        output_type = data.get("output_type")
        choices = data.get("choices")
        if output_type == "choices":
            if not choices or not isinstance(choices, dict):
                raise serializers.ValidationError(
                    "Choices must be provided as a dict when output_type is 'choices'."
                )
        config = data.get("config")
        if config:
            VALID_KEYS = [
                "model",
                "proxy_agi",
                "visible_ui",
                "reverse_output",
                "config",
            ]
            if not isinstance(config, dict):
                raise serializers.ValidationError("Config must be provided as a dict.")
            if any(key not in VALID_KEYS for key in config.keys()):
                raise serializers.ValidationError(
                    f"Invalid keys in config. Allowed keys are: {VALID_KEYS}"
                )

        # Validate LengthBetween minLength <= maxLength
        from model_hub.utils.eval_validators import validate_length_between_config

        try:
            validate_length_between_config(config)
        except ValueError as e:
            raise serializers.ValidationError(str(e)) from e

        return data

        # Save to model


class UserEvalSerializer(serializers.Serializer):
    # Keep the name validator's message and field together in the API error.
    structured_error_field = "name"

    name = serializers.CharField(max_length=50)
    template_id = serializers.CharField(max_length=500)
    config = serializers.JSONField()
    kb_id = serializers.UUIDField(required=False)
    # A dataset binding may run a specific immutable template version.  Keep
    # this as a string because the API also accepts the ``latest`` selector;
    # the view resolves and validates the UUID against the selected template.
    pinned_version_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    error_localizer = serializers.BooleanField(default=False)
    # Blank is valid: code evals have no judge model, and the eval picker sends
    # "" when no model applies (as UserEvalMutationRequestSerializer allows).
    model = serializers.CharField(max_length=100, required=False, allow_blank=True)
    # Per-binding weight overrides for composite evals. Ignored for
    # single-template metrics. Shape: `{"<child_template_id>": <weight>}`.
    composite_weight_overrides = serializers.JSONField(
        required=False, allow_null=True, default=None
    )

    def validate_name(self, value):
        from model_hub.utils.eval_validators import validate_eval_name

        try:
            return validate_eval_name(value)
        except ValueError as e:
            raise serializers.ValidationError(str(e)) from e

    def validate_composite_weight_overrides(self, value):
        if value is None:
            return None
        if not isinstance(value, dict):
            raise serializers.ValidationError(
                "composite_weight_overrides must be an object mapping "
                "child_template_id -> weight."
            )
        from model_hub.utils.composite_weight_checks import weight_number

        try:
            cleaned = {str(k): weight_number(k, v) for k, v in value.items()}
        except ValueError as e:
            raise serializers.ValidationError(str(e)) from e
        return cleaned or None


class UpdateColumnConfigSerializer(serializers.Serializer):
    eval_id = serializers.UUIDField()
    column_config = serializers.ListField(child=serializers.DictField(), required=False)
    source = serializers.CharField(max_length=50, required=False)

    def validate_column_config(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError(
                "Column config must be a list of objects."
            )
        KEYS = [
            "id",
            "name",
            "status",
            "is_visible",
            "is_frozen",
            "source_type",
            "data_type",
            "origin_type",
            "output_type",
        ]
        for val in value:
            if any(key not in KEYS for key in val.keys()):
                raise serializers.ValidationError(
                    f"Invalid keys in column config. Allowed keys are: {KEYS}"
                )
        return value


class ExperimentPreviewSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_version_id = serializers.UUIDField()
    version_item_id = serializers.UUIDField()
    evaluator = EvalMetricEntrySerializer()
    output = serializers.JSONField(allow_null=True)
    output_name = serializers.CharField(max_length=255, default="Output")
    output_type = serializers.ChoiceField(
        choices=DataTypeChoices.get_choices(), default=DataTypeChoices.TEXT.value
    )
    # A message's content can be a string or a list of content parts.
    messages = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
        allow_null=True,
        default=None,
    )

    def validate_evaluator(self, value):
        if not isinstance(value["config"], dict):
            raise serializers.ValidationError("Evaluator config must be an object.")
        return value

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = set(data) - set(self.fields)
            entry = data.get("evaluator")
            if isinstance(entry, dict):
                unknown |= set(entry) - set(
                    getattr(self.fields["evaluator"], "fields", ())
                )
            if unknown:
                raise serializers.ValidationError("Unknown experiment preview fields.")
        return super().to_internal_value(data)


class EvalPlayGroundSerializer(serializers.Serializer):
    experiment_preview = ExperimentPreviewSerializer(required=False)
    template_id = serializers.UUIDField(required=False)  # required for legacy Test
    model = serializers.CharField(
        max_length=100,
        allow_null=True,
        allow_blank=True,
        required=False,
        default="turing_large",
    )  # need this
    kb_id = serializers.UUIDField(required=False, allow_null=True)  # need this
    error_localizer = serializers.BooleanField(default=False)  # need this
    config = serializers.JSONField(allow_null=True, required=False, default=dict)
    params = serializers.JSONField(allow_null=True, required=False, default=dict)
    mapping = serializers.JSONField(allow_null=True, required=False)
    mapping_paths = serializers.JSONField(allow_null=True, required=False)
    input_data_types = serializers.JSONField(allow_null=True, required=False)
    # Auto-context payloads — caller may send any combination. The evaluator
    # detects `{{row.X}}` / `{{span.X}}` / `{{trace.X}}` / `{{session.X}}`
    # (and their bare forms) in the template and binds these dicts into the
    # Jinja render context. All optional — absent kwargs render as
    # "(... data not provided)" placeholders.
    row_context = serializers.JSONField(allow_null=True, required=False)
    span_context = serializers.JSONField(allow_null=True, required=False)
    trace_context = serializers.JSONField(allow_null=True, required=False)
    session_context = serializers.JSONField(allow_null=True, required=False)
    call_context = serializers.JSONField(allow_null=True, required=False)
    # Alternative: caller may pass IDs and the view will fetch the data.
    span_id = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    trace_id = serializers.UUIDField(required=False, allow_null=True)
    session_id = serializers.UUIDField(required=False, allow_null=True)
    call_id = serializers.UUIDField(required=False, allow_null=True)
    run_test_id = serializers.UUIDField(required=False, allow_null=True)
    project_id = serializers.UUIDField(required=False, allow_null=True)
    use_working_copy = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "experiment_preview" in attrs:
            if set(self.initial_data) != {"experiment_preview"}:
                raise serializers.ValidationError(
                    "experiment_preview cannot be combined with playground inputs."
                )
            return {"experiment_preview": attrs["experiment_preview"]}
        if "template_id" not in attrs:
            raise serializers.ValidationError(
                {"template_id": "This field is required."}
            )
        if attrs.get("call_id") is not None and attrs.get("run_test_id") is None:
            raise serializers.ValidationError(
                {"run_test_id": ("run_test_id is required when call_id is provided.")}
            )
        return attrs


class UpdateEvalTemplateSerializer(serializers.Serializer):
    eval_template_id = serializers.UUIDField()
    description = serializers.CharField(
        max_length=255,
        required=False,
        default="",
        trim_whitespace=False,
    )
    criteria = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        trim_whitespace=False,
    )
    eval_tags = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    multi_choice = serializers.BooleanField(default=False)
    function_eval = serializers.BooleanField(default=False)
    choices_map = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        default=dict,
        validators=[_validate_legacy_choice_labels],
    )
    config = serializers.JSONField(default=dict)
    model = serializers.CharField(max_length=100, required=False)
    check_internet = serializers.BooleanField(required=False, allow_null=True)
    name = serializers.CharField(
        max_length=255, required=False, allow_null=False, allow_blank=False
    )
    required_keys = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    eval_type_id = serializers.CharField(
        max_length=100, required=False, allow_blank=True, allow_null=True
    )
    template_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    error_localizer_enabled = serializers.BooleanField(required=False, allow_null=True)


class DuplicateEvalTemplateSerializer(serializers.Serializer):
    eval_template_id = serializers.UUIDField()
    name = serializers.CharField(
        max_length=255, required=True, allow_null=False, allow_blank=False
    )


class DeleteEvalTemplateSerializer(serializers.Serializer):
    eval_template_id = serializers.UUIDField()


class TestEvalTemplateSerializer(serializers.Serializer):
    """Criteria that are not saved yet, or a saved template by its ID.

    Criteria need ``template_type`` (one of ``EvalTemplateType``), ``config``, ``name`` and
    ``output_type``. A saved template needs ``template_id`` and ``mapping`` alone.
    """

    _CRITERIA_NEED = ("config", "name", "output_type")

    config = serializers.JSONField(required=False)
    model = serializers.CharField(
        max_length=100,
        allow_null=True,
        allow_blank=True,
        required=False,
        help_text=(
            "The judge. Left out: the model saved on the template, or turing_large for "
            "criteria that are not saved."
        ),
    )
    eval_tags = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True, default=list
    )
    criteria = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        trim_whitespace=False,
    )
    multi_choice = serializers.BooleanField(default=False)
    choices = serializers.DictField(
        child=serializers.CharField(), required=False, allow_null=True, default=dict
    )
    input_data_types = serializers.JSONField(required=False, default=dict)
    name = serializers.CharField(max_length=255, required=False)
    description = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        allow_null=True,
        default="",
        trim_whitespace=False,
    )
    output_type = serializers.CharField(max_length=50, required=False)
    check_internet = serializers.BooleanField(default=False)
    required_keys = serializers.ListField(default=list)
    template_type = serializers.CharField(default="")
    eval_type_id = serializers.CharField(
        max_length=100, required=False, allow_blank=True, allow_null=True
    )
    template_id = serializers.UUIDField(required=False, allow_null=True)
    eval_type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    error_localizer = serializers.BooleanField(required=False, default=False)
    reason_column = serializers.BooleanField(required=False, default=False)
    optional_keys = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    variable_keys = JsonValueField(required=False, default=list)
    run_prompt_column = serializers.BooleanField(required=False, default=False)
    template_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    mapping = serializers.JSONField(required=False, default=dict)
    output = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    config_params_desc = serializers.JSONField(required=False, default=dict)
    config_params_option = serializers.JSONField(required=False, default=dict)

    @staticmethod
    def names_a_saved_template(data) -> bool:
        """With one of the types, ``template_id`` only says what the sent criteria are
        from. Any other type was always refused."""
        from model_hub.models.choices import EvalTemplateType

        known = {kind.value for kind in EvalTemplateType}
        return bool(data.get("template_id")) and data.get("template_type") not in known

    def validate(self, attrs):
        if not self.names_a_saved_template(attrs):
            missing = [name for name in self._CRITERIA_NEED if name not in attrs]
            if missing:
                required = self.fields["config"].error_messages["required"]
                raise serializers.ValidationError(dict.fromkeys(missing, [required]))
        config = attrs.get("config", {})
        # Distinguish an explicit empty mapping from the omitted field's default.
        if (
            "mapping" in self.initial_data
            and isinstance(config, dict)
            and "mapping" in config
            and attrs["mapping"] != config["mapping"]
        ):
            raise serializers.ValidationError(
                {
                    "mapping": "mapping conflicts with config.mapping. "
                    "Provide matching values or only one."
                }
            )
        return attrs
