"""The flat audit contract shared by the drawer and CSV export."""

from rest_framework import serializers

SCOPE_ERROR = "Give a scope: dataset:<id>, experiment:<id> or workspace:<id>."


class DatasetAuditQuerySerializer(serializers.Serializer):
    scope = serializers.CharField(
        max_length=100, error_messages={"required": SCOPE_ERROR, "blank": SCOPE_ERROR}
    )
    action = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    actor = serializers.CharField(required=False, allow_blank=True, max_length=64)
    since = serializers.DateTimeField(
        required=False, error_messages={"invalid": "Use an ISO 8601 timestamp."}
    )
    until = serializers.DateTimeField(
        required=False, error_messages={"invalid": "Use an ISO 8601 timestamp."}
    )
    cursor = serializers.CharField(required=False, max_length=8192)
    page_size = serializers.IntegerField(default=50, min_value=1, max_value=200)

    def validate_scope(self, value):
        kind, separator, identifier = value.partition(":")
        if kind not in ("dataset", "experiment", "workspace", "organization") or not (
            separator and identifier
        ):
            raise serializers.ValidationError(SCOPE_ERROR)
        return value

    def validate(self, attrs):
        if attrs.get("since") and attrs.get("until"):
            if attrs["since"] > attrs["until"]:
                raise serializers.ValidationError(
                    {"until": "Must be at or after since."}
                )
        return attrs


class DatasetAuditScopeSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=["dataset", "experiment", "workspace", "organization"]
    )
    id = serializers.CharField()
    name = serializers.CharField(allow_null=True, allow_blank=True)


class DatasetAuditActorSerializer(serializers.Serializer):
    id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_null=True, allow_blank=True)


class DatasetAuditEntryActorSerializer(DatasetAuditActorSerializer):
    kind = serializers.CharField()


class DatasetAuditTargetSerializer(serializers.Serializer):
    kind = serializers.CharField()
    id = serializers.CharField()
    label = serializers.CharField(allow_null=True, allow_blank=True)  # type: ignore[assignment]  # shadows Field.label


class DatasetAuditDiffSerializer(serializers.Serializer):
    field = serializers.CharField()
    before = serializers.CharField(allow_blank=True)
    after = serializers.CharField(allow_blank=True)


class DatasetAuditEntrySerializer(serializers.Serializer):
    id = serializers.CharField()
    at = serializers.DateTimeField()
    action = serializers.CharField()
    action_label = serializers.CharField()
    actor = DatasetAuditEntryActorSerializer(allow_null=True)
    scope = DatasetAuditScopeSerializer()
    target = DatasetAuditTargetSerializer()
    summary = serializers.CharField(allow_blank=True)
    changes = serializers.JSONField()
    diff = DatasetAuditDiffSerializer(many=True)
    note = serializers.CharField(allow_null=True, allow_blank=True)
    source = serializers.ChoiceField(choices=["record", "log"])  # type: ignore[assignment]  # shadows Field.source


class DatasetAuditGroupSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # shadows Field.label
    actions = serializers.ListField(child=serializers.CharField())
    count = serializers.IntegerField(min_value=0)


class DatasetAuditCoverageSerializer(serializers.Serializer):
    complete = serializers.BooleanField()
    unrecorded_actions = serializers.ListField(child=serializers.CharField())
    notice = serializers.CharField()


class DatasetAuditResponseSerializer(serializers.Serializer):
    coverage = DatasetAuditCoverageSerializer()
    entries = DatasetAuditEntrySerializer(many=True)
    next_cursor = serializers.CharField(allow_null=True)
    total = serializers.IntegerField(min_value=0)
    page_size = serializers.IntegerField(min_value=1, max_value=200)
    scope = DatasetAuditScopeSerializer()
    groups = DatasetAuditGroupSerializer(many=True)
    actors = DatasetAuditActorSerializer(many=True)
