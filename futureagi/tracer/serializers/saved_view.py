from rest_framework import serializers

from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tracer.models.saved_view import SavedView
from tracer.serializers.filters import (
    StrictInputSerializer,
    validate_persisted_filter_list,
)


class SavedViewCreatorSerializer(serializers.Serializer):
    """Lightweight user serializer for saved view responses."""

    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    email = serializers.EmailField(read_only=True)


class SavedViewListSerializer(serializers.ModelSerializer):
    created_by = SavedViewCreatorSerializer(read_only=True)
    revision = serializers.IntegerField(read_only=True)
    is_owner = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()

    def _policy(self, instance) -> dict[str, bool]:
        policy_fn = self.context.get("policy")
        if policy_fn is not None:
            resolved = policy_fn(instance)
            return {
                "is_owner": bool(resolved["is_owner"]),
                "can_edit": bool(resolved["can_edit"]),
                "can_delete": bool(resolved["can_delete"]),
            }
        return {"is_owner": False, "can_edit": False, "can_delete": False}

    def get_is_owner(self, instance) -> bool:
        return self._policy(instance)["is_owner"]

    def get_can_edit(self, instance) -> bool:
        return self._policy(instance)["can_edit"]

    def get_can_delete(self, instance) -> bool:
        return self._policy(instance)["can_delete"]

    class Meta:
        model = SavedView
        fields = [
            "id",
            "name",
            "tab_type",
            "visibility",
            "position",
            "icon",
            "config",
            "created_by",
            "created_at",
            "updated_at",
            "revision",
            "is_owner",
            "can_edit",
            "can_delete",
        ]
        read_only_fields = fields


class SavedViewDetailSerializer(SavedViewListSerializer):
    updated_by = SavedViewCreatorSerializer(read_only=True)

    class Meta(SavedViewListSerializer.Meta):
        fields = SavedViewListSerializer.Meta.fields + ["project", "updated_by"]
        read_only_fields = fields


class SavedViewTabOrderSerializer(serializers.Serializer):
    revision = serializers.IntegerField(min_value=0)
    order = serializers.ListField(child=serializers.UUIDField())


class SavedViewDefaultTabSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    tab_type = serializers.CharField()


class SavedViewListResultSerializer(serializers.Serializer):
    default_tabs = SavedViewDefaultTabSerializer(many=True)
    custom_views = SavedViewListSerializer(many=True)
    tab_order = SavedViewTabOrderSerializer()


class SavedViewListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = SavedViewListResultSerializer()


class SavedViewDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = SavedViewDetailSerializer()


class SavedViewMessageResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class SavedViewMessageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = SavedViewMessageResultSerializer()


FILTER_CONFIG_KEYS = (
    "filters",
    "compare_filters",
    "extra_filters",
    "compare_extra_filters",
)
SAVED_VIEW_CONFIG_KEYS = {
    "filters",
    "columns",
    "sort",
    "display",
    "display_template",
    "widgets",
    "conversation_id",
    "sub_tab",
    "compare_filters",
    "compare_date_filter",
    "extra_filters",
    "compare_extra_filters",
}

DISPLAY_TEMPLATE_KEYS = {
    "enabled",
    "mode",
    "template",
    "fields",
    "match_field",
    "match_value",
    "fallback_mode",
}
DISPLAY_TEMPLATE_MODES = ("template", "structured", "raw")
DISPLAY_TEMPLATE_FALLBACK_MODES = ("raw",)
MAX_DISPLAY_TEMPLATE_LENGTH = 4000
MAX_DISPLAY_TEMPLATE_FIELDS = 20
MAX_DISPLAY_TEMPLATE_FIELD_LENGTH = 120
MAX_DISPLAY_TEMPLATE_MATCH_LENGTH = 200


def _validate_balanced_placeholders(template: str) -> None:
    idx = 0
    length = len(template)
    while idx < length:
        open_pos = template.find("{{", idx)
        close_pos = template.find("}}", idx)
        if close_pos != -1 and (open_pos == -1 or close_pos < open_pos):
            raise serializers.ValidationError(
                "display_template.template has an unmatched closing '}}'."
            )
        if open_pos == -1:
            break
        end_pos = template.find("}}", open_pos + 2)
        if end_pos == -1:
            raise serializers.ValidationError(
                "display_template.template has an unclosed '{{' placeholder."
            )
        inner = template[open_pos + 2 : end_pos]
        if "{{" in inner or not inner.strip():
            raise serializers.ValidationError(
                "display_template.template contains an invalid placeholder."
            )
        idx = end_pos + 2


def validate_display_template(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise serializers.ValidationError(
            "display_template must be a JSON object or null."
        )
    invalid_keys = set(value.keys()) - DISPLAY_TEMPLATE_KEYS
    if invalid_keys:
        raise serializers.ValidationError(
            f"Invalid display_template keys: {', '.join(sorted(invalid_keys))}. "
            f"Allowed: {', '.join(sorted(DISPLAY_TEMPLATE_KEYS))}"
        )

    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise serializers.ValidationError("display_template.enabled must be a boolean.")

    mode = value.get("mode", "template")
    if not isinstance(mode, str) or mode not in DISPLAY_TEMPLATE_MODES:
        raise serializers.ValidationError(
            f"display_template.mode must be one of: {', '.join(DISPLAY_TEMPLATE_MODES)}."
        )

    fallback_mode = value.get("fallback_mode", "raw")
    if (
        not isinstance(fallback_mode, str)
        or fallback_mode not in DISPLAY_TEMPLATE_FALLBACK_MODES
    ):
        raise serializers.ValidationError(
            "display_template.fallback_mode must be 'raw'."
        )

    template = value.get("template", "")
    if template is None:
        template = ""
    if not isinstance(template, str):
        raise serializers.ValidationError("display_template.template must be a string.")
    if "\x00" in template:
        raise serializers.ValidationError(
            "display_template.template must not contain NUL bytes."
        )
    if len(template) > MAX_DISPLAY_TEMPLATE_LENGTH:
        raise serializers.ValidationError(
            f"display_template.template cannot exceed {MAX_DISPLAY_TEMPLATE_LENGTH} characters."
        )
    if enabled and mode == "template" and template.strip():
        _validate_balanced_placeholders(template)

    raw_fields = value.get("fields")
    fields = []
    if raw_fields is not None:
        if not isinstance(raw_fields, list):
            raise serializers.ValidationError(
                "display_template.fields must be a list of field paths."
            )
        if len(raw_fields) > MAX_DISPLAY_TEMPLATE_FIELDS:
            raise serializers.ValidationError(
                f"display_template.fields cannot exceed {MAX_DISPLAY_TEMPLATE_FIELDS} entries."
            )
        for item in raw_fields:
            if not isinstance(item, str) or not item.strip() or "\x00" in item:
                raise serializers.ValidationError(
                    "display_template.fields entries must be non-empty strings."
                )
            trimmed = item.strip()
            if len(trimmed) > MAX_DISPLAY_TEMPLATE_FIELD_LENGTH:
                raise serializers.ValidationError(
                    f"display_template.fields entries cannot exceed {MAX_DISPLAY_TEMPLATE_FIELD_LENGTH} characters."
                )
            fields.append(trimmed)

    match_field = value.get("match_field", "")
    if match_field is None:
        match_field = ""
    if not isinstance(match_field, str) or "\x00" in match_field:
        raise serializers.ValidationError(
            "display_template.match_field must be a string."
        )
    match_field = match_field.strip()
    if len(match_field) > MAX_DISPLAY_TEMPLATE_MATCH_LENGTH:
        raise serializers.ValidationError(
            f"display_template.match_field cannot exceed {MAX_DISPLAY_TEMPLATE_MATCH_LENGTH} characters."
        )

    match_value = value.get("match_value", "")
    if match_value is None:
        match_value = ""
    if not isinstance(match_value, str) or "\x00" in match_value:
        raise serializers.ValidationError(
            "display_template.match_value must be a string."
        )
    match_value = match_value.strip()
    if len(match_value) > MAX_DISPLAY_TEMPLATE_MATCH_LENGTH:
        raise serializers.ValidationError(
            f"display_template.match_value cannot exceed {MAX_DISPLAY_TEMPLATE_MATCH_LENGTH} characters."
        )

    return {
        "enabled": enabled,
        "mode": mode,
        "template": template,
        "fields": fields,
        "match_field": match_field,
        "match_value": match_value,
        "fallback_mode": fallback_mode,
    }


def validate_saved_view_config(value):
    if not isinstance(value, dict):
        raise serializers.ValidationError("config must be a JSON object.")
    invalid_keys = set(value.keys()) - SAVED_VIEW_CONFIG_KEYS
    if invalid_keys:
        raise serializers.ValidationError(
            f"Invalid config keys: {', '.join(invalid_keys)}. "
            f"Allowed: {', '.join(SAVED_VIEW_CONFIG_KEYS)}"
        )

    validated = dict(value)
    for key in FILTER_CONFIG_KEYS:
        if key in validated and validated[key] is not None:
            # Storage validates shape only. Native list reads must revalidate
            # the active metric definition and authorized scope before use.
            validated[key] = validate_persisted_filter_list(validated[key])
    if "display_template" in validated:
        validated["display_template"] = validate_display_template(
            validated["display_template"]
        )
    return validated


class SavedViewCreateSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(max_length=255)
    tab_type = serializers.ChoiceField(
        choices=[
            "traces",
            "spans",
            "voice",
            "imagine",
            "users",
            "user_detail",
            "sessions",
            # The trace drawer's display, kept apart from the trace list's views.
            "trace_drawer",
        ]
    )
    visibility = serializers.ChoiceField(
        choices=["personal", "project"], default="personal"
    )
    icon = serializers.CharField(max_length=50, required=False, allow_blank=True)
    config = serializers.JSONField(default=dict, required=False)

    def validate_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("View name cannot be empty.")
        return value.strip()

    def validate_config(self, value):
        return validate_saved_view_config(value)


class SavedViewUpdateSerializer(StrictInputSerializer):
    expected_revision = serializers.IntegerField(min_value=1, required=False)
    name = serializers.CharField(max_length=255, required=False)
    visibility = serializers.ChoiceField(
        choices=["personal", "project"], required=False
    )
    icon = serializers.CharField(
        max_length=50, required=False, allow_blank=True, allow_null=True
    )
    config = serializers.JSONField(required=False)

    def validate_name(self, value):
        if value is not None and not value.strip():
            raise serializers.ValidationError("View name cannot be empty.")
        return value.strip() if value else value

    def validate_config(self, value):
        return validate_saved_view_config(value)


class ReorderItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    position = serializers.IntegerField(min_value=0)


class SavedViewReorderSerializer(StrictInputSerializer):
    expected_revision = serializers.IntegerField(min_value=0, required=False)
    project_id = serializers.UUIDField(required=False, allow_null=True)
    tab_type = serializers.ChoiceField(
        choices=[
            "traces",
            "spans",
            "voice",
            "imagine",
            "users",
            "user_detail",
            "sessions",
            "trace_drawer",
        ],
        required=False,
    )
    order = ReorderItemSerializer(many=True)

    def validate(self, attrs):
        if attrs.get("project_id") and attrs.get("tab_type"):
            raise serializers.ValidationError("Project orders cannot specify tab_type.")
        if not attrs.get("project_id") and not attrs.get("tab_type"):
            raise serializers.ValidationError("Workspace orders require tab_type.")
        ids = [item["id"] for item in attrs["order"]]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError("Order cannot contain duplicate entries.")
        return attrs


class SavedViewDeleteQuerySerializer(StrictInputSerializer):
    expected_revision = serializers.IntegerField(min_value=1, required=False)
    project_id = serializers.UUIDField(required=False, allow_null=True)


class SavedViewReorderResultSerializer(SavedViewMessageResultSerializer):
    tab_order = SavedViewTabOrderSerializer()


class SavedViewReorderResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = SavedViewReorderResultSerializer()


class SavedViewConflictResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    current = SavedViewDetailSerializer()


class SavedViewConflictResponseSerializer(ApiTextErrorResponseSerializer):
    result = SavedViewConflictResultSerializer()  # type: ignore[assignment]  # DRF nested serializer narrows base result field


class SavedViewOrderConflictResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    current = SavedViewTabOrderSerializer()


class SavedViewOrderConflictResponseSerializer(ApiTextErrorResponseSerializer):
    result = SavedViewOrderConflictResultSerializer()  # type: ignore[assignment]  # DRF nested serializer narrows base result field


class SavedViewPreconditionResponseSerializer(ApiTextErrorResponseSerializer):
    pass


class SavedViewForbiddenResponseSerializer(ApiTextErrorResponseSerializer):
    pass


class SavedViewNotFoundResponseSerializer(ApiTextErrorResponseSerializer):
    pass


class SavedViewListQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField(required=False)
    tab_type = serializers.ChoiceField(
        choices=SavedView.TAB_TYPE_CHOICES, required=False
    )
    consistency = serializers.ChoiceField(choices=["primary"], required=False)


class SavedViewDuplicateSerializer(StrictInputSerializer):
    name = serializers.CharField(max_length=255, required=False, allow_blank=False)
