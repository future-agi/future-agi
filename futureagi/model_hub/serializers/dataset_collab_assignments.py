"""Contracts shared by the assignment dialog, pills and summary filters."""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rest_framework import serializers

MAX_ROWS = 500
ROW_ERROR = "Some of those rows aren't in this dataset."
MEMBER_ERROR = "Pick a member of this workspace."


class AssignmentDueField(serializers.DateTimeField):
    default_error_messages = {"invalid": "That due date isn't a date."}

    def to_internal_value(self, data):
        return None if data == "" else super().to_internal_value(data)


class AssignmentQuerySerializer(serializers.Serializer):
    assignee = serializers.CharField(required=False, default="anyone")
    status = serializers.CharField(required=False, default="open", allow_blank=True)
    run_id = serializers.CharField(required=False, allow_blank=True)
    timezone = serializers.CharField(required=False, default="UTC", max_length=100)

    def validate_timezone(self, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as err:
            raise serializers.ValidationError("Unknown time zone.") from err
        return value


class AssignmentCreateSerializer(serializers.Serializer):
    row_ids = serializers.ListField(
        child=serializers.UUIDField(error_messages={"invalid": ROW_ERROR}),
        allow_empty=False,
        error_messages=dict.fromkeys(
            ("required", "null", "empty", "not_a_list"),
            "Pick at least one row.",
        ),
    )
    assignee_id = serializers.UUIDField(
        error_messages=dict.fromkeys(("required", "null", "invalid"), MEMBER_ERROR)
    )
    run_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        error_messages={"invalid": "That run doesn't exist."},
    )
    note = serializers.CharField(required=False, default="", allow_blank=True)
    due_at = AssignmentDueField(required=False, allow_null=True, default=None)

    def validate_row_ids(self, value):
        value = list(dict.fromkeys(value))
        if len(value) > MAX_ROWS:
            raise serializers.ValidationError("Assign up to 500 rows at a time.")
        return value


class AssignmentPatchSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["open", "done"],
        required=False,
        error_messages={"invalid_choice": "Unknown status.", "null": "Unknown status."},
    )
    assignee_id = serializers.UUIDField(
        required=False,
        error_messages={
            "null": MEMBER_ERROR,
            "invalid": MEMBER_ERROR,
        },
    )
    due_at = AssignmentDueField(required=False, allow_null=True)
    unassign = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if not attrs or attrs == {"unassign": False}:
            raise serializers.ValidationError("Nothing to change.")
        return attrs


class AssignmentPersonSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)


class AssignmentMemberSerializer(AssignmentPersonSerializer):
    email = serializers.EmailField()
    can_view = serializers.BooleanField()


class AssignmentPersonCountSerializer(AssignmentPersonSerializer):
    open = serializers.IntegerField()
    rows = serializers.IntegerField()


class AssignmentPermissionsSerializer(serializers.Serializer):
    view = serializers.BooleanField()
    edit = serializers.BooleanField()


class AssignmentMeSerializer(AssignmentPersonSerializer):
    perms = AssignmentPermissionsSerializer()


class AssignmentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    dataset_id = serializers.UUIDField()
    row_id = serializers.UUIDField(allow_null=True)
    example_id = serializers.UUIDField(allow_null=True)
    run_id = serializers.UUIDField(allow_null=True)
    assignee = AssignmentPersonSerializer()
    assigned_by = AssignmentPersonSerializer()
    note = serializers.CharField(allow_blank=True)
    due_at = serializers.DateTimeField(allow_null=True)
    status = serializers.ChoiceField(choices=["open", "done"])
    batch_id = serializers.CharField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()
    done_at = serializers.DateTimeField(allow_null=True)
    done_by = AssignmentPersonSerializer(allow_null=True)


class AssignmentCountsSerializer(serializers.Serializer):
    open = serializers.IntegerField()
    overdue = serializers.IntegerField()
    done = serializers.IntegerField()
    unassigned = serializers.IntegerField()


class AssignmentLimitsSerializer(serializers.Serializer):
    max_rows = serializers.IntegerField()


class AssignmentListResultSerializer(serializers.Serializer):
    assignments = AssignmentSerializer(many=True)
    row_ids = serializers.ListField(child=serializers.UUIDField())
    counts = AssignmentCountsSerializer()
    open_rows = serializers.IntegerField()
    people = AssignmentPersonCountSerializer(many=True)
    limits = AssignmentLimitsSerializer()
    members = AssignmentMemberSerializer(many=True)
    me = AssignmentMeSerializer()


class AssignmentMovedSerializer(serializers.Serializer):
    row_id = serializers.UUIDField()
    previous = AssignmentPersonSerializer()

    def get_fields(self):
        fields = super().get_fields()
        fields["from"] = fields.pop("previous")
        return fields


class AssignmentCreateResultSerializer(serializers.Serializer):
    created = serializers.IntegerField()
    moved = AssignmentMovedSerializer(many=True)
    assignments = AssignmentSerializer(many=True)
    batch_id = serializers.CharField()


class AssignmentPatchResultSerializer(serializers.Serializer):
    assignment = AssignmentSerializer(allow_null=True)
    reassigned = AssignmentMemberSerializer(required=False)
    unassigned = serializers.BooleanField(required=False)
    removed = AssignmentSerializer(required=False)


class AssignmentListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AssignmentListResultSerializer()


class AssignmentCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AssignmentCreateResultSerializer()


class AssignmentPatchResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AssignmentPatchResultSerializer()
