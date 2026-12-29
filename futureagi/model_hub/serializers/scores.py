import json
import math

from rest_framework import serializers

from model_hub.models.choices import ScoreSource
from model_hub.models.score import SCORE_SOURCE_FK_MAP, Score
from tracer.serializers.filters import StrictInputSerializer


class ScoreSerializer(serializers.ModelSerializer):
    """Read serializer for Score — used in list/detail responses."""

    label_id = serializers.UUIDField(source="label.id", read_only=True)
    label_name = serializers.CharField(source="label.name", read_only=True)
    label_type = serializers.CharField(source="label.type", read_only=True)
    label_settings = serializers.JSONField(source="label.settings", read_only=True)
    label_allow_notes = serializers.BooleanField(
        source="label.allow_notes", read_only=True
    )
    annotator_name = serializers.CharField(
        source="annotator.name", read_only=True, default=None
    )
    annotator_email = serializers.CharField(
        source="annotator.email", read_only=True, default=None
    )
    source_id = serializers.SerializerMethodField()
    queue_id = serializers.SerializerMethodField()
    # Declared explicitly so the default surfaces in the OpenAPI schema (the
    # frontend reads it off the contract); keep in sync with Score.score_source.
    score_source = serializers.ChoiceField(
        choices=ScoreSource.get_choices(), default=ScoreSource.HUMAN.value
    )

    class Meta:
        model = Score
        fields = [
            "id",
            "source_type",
            "source_id",
            "label_id",
            "label_name",
            "label_type",
            "label_settings",
            "label_allow_notes",
            "value",
            "value_history",
            "score_source",
            "notes",
            "annotator",
            "annotator_name",
            "annotator_email",
            "queue_item",
            "queue_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["annotator", "queue_item"]

    def get_source_id(self, obj):
        return str(obj.get_source_id()) if obj.get_source_id() else None

    def get_queue_id(self, obj):
        return str(obj.queue_item.queue_id) if obj.queue_item_id else None


class CreateScoreSerializer(StrictInputSerializer):
    """Write serializer for creating/updating scores."""

    source_type = serializers.ChoiceField(
        choices=list(SCORE_SOURCE_FK_MAP.keys()),
    )
    # CharField because some sources (e.g. ObservationSpan) use non-UUID IDs
    source_id = serializers.CharField()
    label_id = serializers.UUIDField()
    value = serializers.JSONField()
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    score_source = serializers.ChoiceField(
        choices=ScoreSource.get_choices(),
        required=False,
        default=ScoreSource.HUMAN.value,
    )
    # Optional explicit queue context. When omitted, the view falls back to
    # the source's default queue (auto-created if missing) so every Score
    # row has a non-null queue_item — required by the new (source, label,
    # annotator, queue_item) uniqueness.
    queue_item_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    project_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Tracer project the trace / span was opened from. The same id can "
            "exist in several projects; when supplied, the score is written to "
            "that project's copy."
        ),
    )


class FeedbackTokenSerializer(StrictInputSerializer):
    source_type = serializers.ChoiceField(choices=["trace", "span"])
    source_id = serializers.CharField(max_length=255)
    key = serializers.CharField(max_length=255)
    expires_in = serializers.IntegerField(default=86400, min_value=1, max_value=604800)

    def validate(self, attrs):
        if attrs["source_type"] == "trace":
            attrs["source_id"] = str(
                serializers.UUIDField().run_validation(attrs["source_id"])
            )
        return attrs


def _contains_nul(value) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(_contains_nul(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_nul(k) or _contains_nul(v) for k, v in value.items())
    return False


class SubmitFeedbackSerializer(StrictInputSerializer):
    token = serializers.CharField(max_length=8192, trim_whitespace=False)
    score = serializers.FloatField(required=False)
    value = serializers.JSONField(required=False)
    comment = serializers.CharField(required=False, allow_blank=True, max_length=10000)

    def validate_score(self, value):
        if not math.isfinite(value):
            raise serializers.ValidationError("Score must be finite.")
        return value

    def validate_value(self, value):
        try:
            json.dumps(value, allow_nan=False)
        except (ValueError, TypeError):
            raise serializers.ValidationError("Value must be valid JSON.") from None
        if _contains_nul(value):
            raise serializers.ValidationError("Value must not contain NUL characters.")
        return value

    def validate_comment(self, value):
        if "\x00" in value:
            raise serializers.ValidationError(
                "Comment must not contain NUL characters."
            )
        return value

    def validate(self, attrs):
        if "score" not in attrs and "value" not in attrs:
            raise serializers.ValidationError("A score or value is required.")
        return attrs


class FeedbackTokenResultSerializer(serializers.Serializer):
    token = serializers.CharField()
    url_path = serializers.CharField()
    expires_at = serializers.DateTimeField()


class FeedbackTokenResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = FeedbackTokenResultSerializer()


class FeedbackAcceptedResultSerializer(serializers.Serializer):
    accepted = serializers.BooleanField()


class FeedbackAcceptedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = FeedbackAcceptedResultSerializer()


class UpdateScoreSerializer(StrictInputSerializer):
    """Strict write serializer for generated score PUT/PATCH routes."""

    value = serializers.JSONField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    score_source = serializers.ChoiceField(
        choices=ScoreSource.get_choices(),
        required=False,
    )

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "At least one of value, notes, or score_source is required."
            )
        return attrs


class ScoreListQuerySerializer(StrictInputSerializer):
    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=1000)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=1000)
    source_type = serializers.ChoiceField(
        choices=list(SCORE_SOURCE_FK_MAP.keys()),
        required=False,
    )
    source_id = serializers.CharField(required=False, allow_blank=True)
    label_id = serializers.UUIDField(required=False)
    annotator_id = serializers.UUIDField(required=False)


class ScoreForSourceQuerySerializer(StrictInputSerializer):
    source_type = serializers.ChoiceField(choices=list(SCORE_SOURCE_FK_MAP.keys()))
    source_id = serializers.CharField()
    project_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Tracer project the trace / span was opened from. The same id can "
            "exist in several projects; when supplied, only that project's "
            "scores are listed."
        ),
    )


class ScoreResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ScoreSerializer()


class BulkCreateScoresResultSerializer(serializers.Serializer):
    scores = ScoreSerializer(many=True)
    errors = serializers.ListField(child=serializers.CharField())
    failed_labels = serializers.ListField(child=serializers.CharField())
    failed_reasons = serializers.DictField(child=serializers.CharField())
    success_labels = serializers.ListField(child=serializers.CharField())


class BulkCreateScoresResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = BulkCreateScoresResultSerializer()


class ScoreForSourceResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ScoreSerializer(many=True)
    span_notes = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
    )


class ScoreDeleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = serializers.DictField(child=serializers.BooleanField())


class BulkCreateScoreItemSerializer(StrictInputSerializer):
    label_id = serializers.UUIDField()
    value = serializers.JSONField()
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    score_source = serializers.ChoiceField(
        choices=ScoreSource.get_choices(),
        required=False,
        default=ScoreSource.HUMAN.value,
    )


class BulkCreateScoresSerializer(StrictInputSerializer):
    """Write serializer for creating multiple scores at once (e.g. inline annotator)."""

    source_type = serializers.ChoiceField(
        choices=list(SCORE_SOURCE_FK_MAP.keys()),
    )
    # CharField because some sources (e.g. ObservationSpan) use non-UUID IDs
    source_id = serializers.CharField()
    scores = BulkCreateScoreItemSerializer(many=True)
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    span_notes = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    span_notes_source_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )
    # Optional explicit queue context — same rationale as in CreateScoreSerializer.
    queue_item_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    project_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Tracer project the trace / span was opened from. The same id can "
            "exist in several projects; when supplied, the score is written to "
            "that project's copy."
        ),
    )

    def validate_scores(self, value):
        if not value:
            raise serializers.ValidationError("At least one score is required.")
        return value
