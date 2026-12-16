from rest_framework import serializers

from tracer.models.observe_comment import (
    OBSERVE_COMMENT_BODY_MAX_LENGTH,
    ObserveCommentTargetType,
)

MAX_MENTIONS_PER_COMMENT = 50
MAX_COUNT_TARGET_IDS = 500


class ObserveCommentUserSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    email = serializers.CharField(allow_blank=True, allow_null=True)


class ObserveCommentSerializer(serializers.Serializer):
    """Read shape of a comment: the shared API contract's ``Comment``."""

    id = serializers.UUIDField()
    target_type = serializers.ChoiceField(choices=ObserveCommentTargetType.choices)
    target_id = serializers.CharField()
    body = serializers.CharField()
    author = serializers.SerializerMethodField()
    mentioned_users = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    can_delete = serializers.SerializerMethodField()

    @staticmethod
    def _user(user) -> dict[str, str] | None:
        if user is None:
            return None
        return {"id": str(user.id), "name": user.name, "email": user.email}

    def get_author(self, obj) -> dict | None:
        return self._user(obj.author)

    def get_mentioned_users(self, obj) -> list:
        users = sorted(obj.mentioned_users.all(), key=lambda u: (u.name or "", u.email))
        return [self._user(user) for user in users]

    def get_can_delete(self, obj) -> bool:
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return bool(user is not None and obj.author_id == getattr(user, "id", None))


class ObserveCommentListQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    target_type = serializers.ChoiceField(choices=ObserveCommentTargetType.choices)
    target_id = serializers.CharField(max_length=255, trim_whitespace=True)


class ObserveCommentCreateSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    target_type = serializers.ChoiceField(choices=ObserveCommentTargetType.choices)
    target_id = serializers.CharField(max_length=255, trim_whitespace=True)
    # Markdown: leading indentation is meaningful, so the body is stored as
    # sent and only checked for content after stripping.
    body = serializers.CharField(
        max_length=OBSERVE_COMMENT_BODY_MAX_LENGTH, trim_whitespace=False
    )
    mentioned_user_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_MENTIONS_PER_COMMENT,
    )

    def validate_body(self, value):
        if not value.strip():
            raise serializers.ValidationError("Comment body cannot be blank.")
        return value


class ObserveCommentCountsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    target_type = serializers.ChoiceField(choices=ObserveCommentTargetType.choices)
    target_ids = serializers.CharField(
        help_text="Comma-separated target ids.", trim_whitespace=True
    )

    def validate_target_ids(self, value):
        ids = list(
            dict.fromkeys(part.strip() for part in value.split(",") if part.strip())
        )
        if not ids:
            raise serializers.ValidationError("At least one target id is required.")
        if len(ids) > MAX_COUNT_TARGET_IDS:
            raise serializers.ValidationError(
                f"At most {MAX_COUNT_TARGET_IDS} target ids are allowed."
            )
        if any(len(target_id) > 255 for target_id in ids):
            raise serializers.ValidationError("Target ids are at most 255 characters.")
        return ids


class ObserveCommentListResultSerializer(serializers.Serializer):
    comments = ObserveCommentSerializer(many=True)
    count = serializers.IntegerField()
    has_more = serializers.BooleanField(
        help_text="True when older comments exist beyond the newest 200 returned."
    )


class ObserveCommentListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ObserveCommentListResultSerializer()


class ObserveCommentResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ObserveCommentSerializer()


class ObserveCommentDeleteResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    deleted = serializers.BooleanField()


class ObserveCommentDeleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ObserveCommentDeleteResultSerializer()


class ObserveCommentCountsResultSerializer(serializers.Serializer):
    counts = serializers.DictField(child=serializers.IntegerField())


class ObserveCommentCountsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ObserveCommentCountsResultSerializer()
