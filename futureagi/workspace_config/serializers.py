"""Request and response serializers for workspace settings as code."""

from __future__ import annotations

from rest_framework import serializers

from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    EmptyRequestSerializer,
    StrictInputSerializer,
)
from workspace_config.types import PlanOrigin, PlanStatus, SettingKind


class WorkspaceRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class ActorRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class PromptSettingMessageSerializer(serializers.Serializer):
    role = serializers.CharField()
    content = serializers.JSONField()
    name = serializers.CharField(required=False, allow_blank=True)
    tool_calls = serializers.ListField(child=serializers.JSONField(), required=False)
    tool_call_id = serializers.CharField(required=False, allow_blank=True)


class PromptSettingSpecSerializer(serializers.Serializer):
    description = serializers.CharField(required=False, allow_blank=True, default="")
    model = serializers.CharField(required=False, allow_blank=True)
    configuration = serializers.JSONField(required=False)
    messages = PromptSettingMessageSerializer(many=True)
    placeholders = serializers.ListField(child=serializers.JSONField(), required=False)


class WorkspaceSettingsDocumentSerializer(serializers.Serializer):
    """Canonical settings-as-code document schema (v1: prompts)."""

    version = serializers.IntegerField()
    prompts = serializers.DictField(
        child=PromptSettingSpecSerializer(),
        required=False,
    )


class CreatePlanRequestSerializer(StrictInputSerializer):
    origin = serializers.ChoiceField(
        choices=[PlanOrigin.FILE, PlanOrigin.PROMOTE],
        default=PlanOrigin.FILE,
    )
    # JSONField (not DictField) so numbers/lists inside the settings file are valid JSON,
    # while normalize_document() collects all SpecErrors and kind_not_supported refusals.
    document = serializers.JSONField(required=False)
    source_label = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    source_workspace_id = serializers.UUIDField(required=False, allow_null=True)

    def validate(self, attrs):
        origin = attrs.get("origin", PlanOrigin.FILE)
        if origin == PlanOrigin.FILE:
            if "document" not in attrs or attrs.get("document") is None:
                raise serializers.ValidationError(
                    {"document": ["This field is required when origin is 'file'."]}
                )
        elif origin == PlanOrigin.PROMOTE:
            if not attrs.get("source_workspace_id"):
                raise serializers.ValidationError(
                    {
                        "source_workspace_id": [
                            "This field is required when origin is 'promote'."
                        ]
                    }
                )
        return attrs


class ApplyPlanRequestSerializer(StrictInputSerializer):
    acknowledge_irreversible = serializers.BooleanField(required=False, default=False)


class RollbackPlanRequestSerializer(EmptyRequestSerializer):
    """Empty body contract for POST /workspace-config/plans/{ref}/rollback/."""


class PlanListQuerySerializer(StrictInputSerializer):
    applied = serializers.BooleanField(required=False)
    status = serializers.ChoiceField(
        choices=PlanStatus.choices,
        required=False,
    )
    limit = serializers.IntegerField(
        required=False, min_value=1, max_value=100, default=20
    )
    offset = serializers.IntegerField(
        required=False, min_value=0, max_value=1_000_000, default=0
    )


class PlanSummaryCountsSerializer(serializers.Serializer):
    add = serializers.IntegerField()
    change = serializers.IntegerField()
    remove = serializers.IntegerField()
    adopt = serializers.IntegerField()


class PlanChangeSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=SettingKind.choices)
    key = serializers.CharField()
    op = serializers.ChoiceField(
        choices=["add", "change", "remove", "adopt", "revert", "restore", "release"]
    )
    summary = serializers.CharField()
    object_id = serializers.UUIDField(allow_null=True)
    base_hash = serializers.CharField()
    target_hash = serializers.CharField()
    before_spec = serializers.JSONField(allow_null=True)
    before_version_id = serializers.UUIDField(allow_null=True)
    removed_at = serializers.CharField(allow_null=True)
    reversible = serializers.BooleanField()
    undo_note = serializers.CharField()
    drift = serializers.BooleanField()


class ChangeResultSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=SettingKind.choices)
    key = serializers.CharField()
    status = serializers.ChoiceField(choices=["applied", "failed", "not_started"])
    error_code = serializers.CharField(allow_null=True)
    message = serializers.CharField(allow_null=True)
    object_id = serializers.UUIDField(allow_null=True)
    after_hash = serializers.CharField(allow_null=True)
    new_version_id = serializers.UUIDField(allow_null=True)
    removed_at = serializers.CharField(allow_null=True)


class StaleItemSerializer(serializers.Serializer):
    kind = serializers.CharField()
    key = serializers.CharField()
    reason = serializers.CharField()


class ConfigPlanResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    ref = serializers.CharField()
    workspace = WorkspaceRefSerializer()
    origin = serializers.ChoiceField(choices=PlanOrigin.choices)
    source_label = serializers.CharField(allow_blank=True)
    source_workspace = WorkspaceRefSerializer(allow_null=True)
    source_plan_ref = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=PlanStatus.choices)
    summary = PlanSummaryCountsSerializer()
    has_irreversible = serializers.BooleanField()
    can_rollback = serializers.BooleanField()
    changes = PlanChangeSerializer(many=True)
    results = ChangeResultSerializer(many=True)
    is_stale = serializers.BooleanField()
    stale_items = StaleItemSerializer(many=True)
    created_by = ActorRefSerializer(allow_null=True)
    created_at = serializers.DateTimeField()
    applied_by = ActorRefSerializer(allow_null=True)
    applied_at = serializers.DateTimeField(allow_null=True)


class ConfigPlanListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    results = ConfigPlanResponseSerializer(many=True)


class ManagedSettingItemSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=SettingKind.choices)
    key = serializers.CharField()
    object_id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=["in_sync", "drift", "missing"])
    last_plan = serializers.CharField(allow_null=True)


class WorkspaceConfigStateResponseSerializer(serializers.Serializer):
    workspace = WorkspaceRefSerializer()
    items = ManagedSettingItemSerializer(many=True)
    document = WorkspaceSettingsDocumentSerializer()


WORKSPACE_CONFIG_ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    401: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    409: ApiErrorResponseSerializer,
}
