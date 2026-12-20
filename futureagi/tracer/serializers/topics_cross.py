"""Request and response shapes of "Which requests hit which failures":
POST /tracer/topics/cross/ (E17) and POST /tracer/topics/cross/cell/ (E18).

Every class is named TopicCross…, so the generated API components never
clash with another Topics module's example cards."""

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.serializers.filters import SessionFilterListField

DEFAULT_WINDOW = timedelta(days=7)
# The hub's "Past 3M" can span 92 whole days plus the hour it was read in.
MAX_WINDOW = timedelta(days=93)
OUTCOME_BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
START_BEFORE_END = "Start must be before end."
WINDOW_TOO_LONG = "Pick a range of 3 months or less."
SAME_LENS = "Pick two different groupings."


# ── Requests ────────────────────────────────────────────────────────────────
class _TopicCrossScopeSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    # Defaults: end now, start seven days before end.
    start = serializers.DateTimeField(required=False, allow_null=True)
    end = serializers.DateTimeField(required=False, allow_null=True)
    filters = SessionFilterListField(required=False, default=list)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError({"start": START_BEFORE_END})
        if end - start > MAX_WINDOW:
            raise serializers.ValidationError({"start": WINDOW_TOO_LONG})
        attrs["start"] = start
        attrs["end"] = end
        return attrs


class TopicCrossRequestSerializer(_TopicCrossScopeSerializer):
    rows_lens = serializers.CharField(max_length=64, required=False, default="want")
    cols_lens = serializers.CharField(max_length=64, required=False, default="short")

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("rows_lens") == attrs.get("cols_lens"):
            raise serializers.ValidationError({"cols_lens": SAME_LENS})
        return attrs


class TopicCrossCellRequestSerializer(_TopicCrossScopeSerializer):
    row_topic_id = serializers.UUIDField()
    col_topic_id = serializers.UUIDField()


# ── E17 response ────────────────────────────────────────────────────────────
class TopicCrossTopicSerializer(serializers.Serializer):
    # Null for the Other row.
    topic_id = serializers.UUIDField(allow_null=True)
    name = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()


class TopicCrossCellCountSerializer(serializers.Serializer):
    row = serializers.UUIDField(allow_null=True)
    col = serializers.UUIDField()
    sessions = serializers.IntegerField()
    share_of_row = serializers.FloatField()


class TopicCrossResultSerializer(serializers.Serializer):
    rows = TopicCrossTopicSerializer(many=True)
    cols = TopicCrossTopicSerializer(many=True)
    cells = TopicCrossCellCountSerializer(many=True)
    top_pairs = TopicCrossCellCountSerializer(many=True)
    no_standout_rows = serializers.IntegerField()
    min_share = serializers.FloatField()


class TopicCrossResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicCrossResultSerializer()


# ── E18 response ────────────────────────────────────────────────────────────
class TopicCrossRefSerializer(serializers.Serializer):
    topic_id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)


class TopicCrossOutcomesSerializer(serializers.Serializer):
    resolved = serializers.IntegerField()
    partial = serializers.IntegerField()  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    escalated = serializers.IntegerField()
    unresolved = serializers.IntegerField()
    unclear = serializers.IntegerField()


class TopicCrossExampleChipSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    value = serializers.CharField(allow_blank=True)


class TopicCrossExampleCardSerializer(serializers.Serializer):
    unit_id = serializers.CharField()
    started_at = serializers.DateTimeField(allow_null=True)
    outcome = serializers.ChoiceField(choices=OUTCOME_BUCKETS)
    user_id = serializers.CharField(allow_blank=True)
    chips = TopicCrossExampleChipSerializer(many=True)
    # The user's first message; '' when it couldn't be read.
    ask = serializers.CharField(allow_blank=True)
    # The agent's reply at the turn where it broke; '' without one.
    broke_reply = serializers.CharField(allow_blank=True)
    broke_turn = serializers.IntegerField(allow_null=True)
    summary = serializers.CharField(allow_blank=True)
    moved_out = serializers.BooleanField()


class TopicCrossCellResultSerializer(serializers.Serializer):
    row = TopicCrossRefSerializer()
    col = TopicCrossRefSerializer()
    sessions = serializers.IntegerField()
    outcomes = TopicCrossOutcomesSerializer()
    examples = TopicCrossExampleCardSerializer(many=True)


class TopicCrossCellResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicCrossCellResultSerializer()
