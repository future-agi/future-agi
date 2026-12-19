"""Strict inputs and the comment UI's complete response contracts."""

from rest_framework import serializers as s

REACTIONS = ["\U0001f44d", "✅", "\U0001f440"]
LIMITS = {"body_max": 2000, "warn_from": 1800, "reactions": REACTIONS, "excerpt": 140}


class CommentQuerySerializer(s.Serializer):
    run_id = s.CharField(required=False, allow_blank=True, max_length=80)
    version = s.IntegerField(required=False, min_value=1)


class CommentSummaryQuerySerializer(s.Serializer):
    run_id = s.CharField(required=False, allow_blank=True, max_length=80)
    status = s.CharField(default="open", max_length=20)
    mentions = s.CharField(required=False, max_length=80)


class CommentBodyField(s.CharField):
    def to_internal_value(self, value):
        if not isinstance(value, str) or not value.strip():
            raise s.ValidationError("Write something first.")
        # JavaScript counts UTF-16 units in the composer and prototype.
        if len(value.encode("utf-16-le", errors="surrogatepass")) // 2 > 2000:
            raise s.ValidationError("Comments can be up to 2,000 characters.")
        return super().to_internal_value(value)


class CommentCreateSerializer(s.Serializer):
    body = CommentBodyField(
        trim_whitespace=False,
        max_length=2000,
        error_messages={
            "required": "Write something first.",
            "blank": "Write something first.",
            "null": "Write something first.",
        },
    )
    anchor = s.JSONField(required=False, allow_null=True)
    run_id = s.UUIDField(
        required=False,
        allow_null=True,
        error_messages={"invalid": "That run doesn't exist."},
    )
    parent_id = s.UUIDField(
        required=False,
        allow_null=True,
        error_messages={"invalid": "That thread doesn't exist on this row."},
    )


class CommentPatchSerializer(s.Serializer):
    body = CommentBodyField(
        required=False,
        trim_whitespace=False,
        max_length=2000,
        error_messages={"blank": "Write something first."},
    )
    resolved = s.BooleanField(required=False)
    react = s.CharField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise s.ValidationError("Nothing to change.")
        if len(attrs) != 1:
            raise s.ValidationError("Change one comment action at a time.")
        if "resolved" in attrs and type(self.initial_data["resolved"]) is not bool:
            raise s.ValidationError("Nothing to change.")
        if "react" in attrs and attrs["react"] not in REACTIONS:
            raise s.ValidationError("Unknown reaction.")
        return attrs


class CommentPersonSerializer(s.Serializer):
    id = s.UUIDField()
    name = s.CharField(allow_blank=True)


class CommentMentionSerializer(CommentPersonSerializer):
    can_view = s.BooleanField()


class CommentSerializer(s.Serializer):
    id = s.UUIDField()
    dataset_id = s.UUIDField()
    row_id = s.UUIDField()
    run_id = s.UUIDField(allow_null=True)
    parent_id = s.UUIDField(allow_null=True)
    author = CommentPersonSerializer()
    anchor = s.JSONField()
    body = s.CharField(allow_blank=True)
    mentions = CommentMentionSerializer(many=True)
    reactions = s.DictField(child=s.ListField(child=s.UUIDField()))
    resolved = s.BooleanField()
    resolved_by = CommentPersonSerializer(allow_null=True)
    resolved_at = s.DateTimeField(allow_null=True)
    created_at = s.DateTimeField()
    edited_at = s.DateTimeField(allow_null=True)
    deleted = s.BooleanField()


class CommentThreadSerializer(s.Serializer):
    root = CommentSerializer()
    replies = CommentSerializer(many=True)
    can_resolve = s.BooleanField()
    mention_ids = s.ListField(child=s.UUIDField())
    run_label = s.CharField(allow_null=True)


class CommentPermissionsSerializer(s.Serializer):
    view = s.BooleanField()
    edit = s.BooleanField()


class CommentMeSerializer(CommentPersonSerializer):
    is_admin = s.BooleanField()
    perms = CommentPermissionsSerializer()


class CommentLimitsSerializer(s.Serializer):
    body_max = s.IntegerField()
    warn_from = s.IntegerField()
    reactions = s.ListField(child=s.CharField())
    excerpt = s.IntegerField()


class RowCommentsResultSerializer(s.Serializer):
    threads = CommentThreadSerializer(many=True)
    open = s.IntegerField()
    limits = CommentLimitsSerializer()
    access = s.DictField(child=s.BooleanField())
    me = CommentMeSerializer()
    run_id = s.CharField(allow_null=True, allow_blank=True)
    run_label = s.CharField(allow_null=True)
    read_only = s.CharField(required=False)  # type: ignore[assignment]


class CommentSummaryRowSerializer(s.Serializer):
    row_id = s.UUIDField()
    n = s.IntegerField()
    open = s.IntegerField()
    resolved = s.IntegerField()
    total = s.IntegerField()
    latest_at = s.DateTimeField(allow_null=True)


class CommentSummaryResultSerializer(s.Serializer):
    rows = CommentSummaryRowSerializer(many=True)
    row_ids = s.ListField(child=s.UUIDField())
    total_open = s.IntegerField()
    open_rows = s.IntegerField()
    mentions_of_me = s.IntegerField()
    mention_row_ids = s.ListField(child=s.UUIDField())


class CommentResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = CommentSerializer()


class RowCommentsResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = RowCommentsResultSerializer()


class CommentSummaryResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = CommentSummaryResultSerializer()


class CommentDeletedResultSerializer(s.Serializer):
    deleted = s.BooleanField()


class CommentDeletedResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = CommentDeletedResultSerializer()


class CommentErrorResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = s.CharField()
    details = s.DictField(child=s.ListField(child=s.CharField()), required=False)
