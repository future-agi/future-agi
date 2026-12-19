"""Request and response shapes of the topic edit tools: the changes a person
makes to a lens's topics (E26), a suggested split of one topic (E27) and the
live preview of a topic of their own (E28).

``tracer.serializers.topics`` stays as it is; the edit request and result
here extend its classes."""

from rest_framework import serializers

from tracer.serializers.topics import (
    TopicEditRequestSerializer,
    TopicEditResultSerializer,
)

EDIT_OPS_V2 = (
    "rename",
    "hide",
    "unhide",
    "merge",
    "split",
    "add",
    "move_session",
    "unmerge",
    "reorder",
    "mark_handoff",
    "undo",
)
# Changes that name the topics they act on.
TOPIC_OPS = ("hide", "unhide", "merge", "unmerge", "mark_handoff")
MAX_EXAMPLES = 3
EXAMPLE_CHARS = 200
MIN_SPLIT_PARTS = 2
MAX_SPLIT_PARTS = 6
MAX_UNIT_IDS = 500
MAX_ORDER = 200
SPLIT_FROM = ("subtopic", "cluster")


def _casefold(value) -> str:
    return " ".join(str(value or "").split()).casefold()


class TopicSplitPartSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    # The sessions that seed the new topic; null when a subtopic seeds it.
    unit_ids = serializers.ListField(
        child=serializers.CharField(max_length=128),
        allow_null=True,
        required=False,
        max_length=MAX_UNIT_IDS,
    )
    sub_topic_id = serializers.UUIDField(allow_null=True, required=False)


class TopicEditV2RequestSerializer(TopicEditRequestSerializer):
    op = serializers.ChoiceField(choices=EDIT_OPS_V2)
    examples = serializers.ListField(
        child=serializers.CharField(max_length=EXAMPLE_CHARS, allow_blank=True),
        required=False,
        max_length=20,
        default=list,
    )
    unit_ids = serializers.ListField(
        child=serializers.CharField(max_length=128),
        required=False,
        max_length=MAX_UNIT_IDS,
        default=list,
    )
    parts = serializers.ListField(
        child=TopicSplitPartSerializer(),
        required=False,
        max_length=MAX_SPLIT_PARTS,
        default=list,
    )
    order = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=MAX_ORDER,
        default=list,
    )
    edit_id = serializers.UUIDField(required=False, allow_null=True)
    # move_session of dots picked on the map: the end of the map's window.
    # Each dot then moves every unit it stands for (the units of its group
    # and week nearest it on that map), not only its own.
    map_end = serializers.DateTimeField(required=False, allow_null=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        op = attrs["op"]
        ids = attrs.get("topic_ids") or []
        attrs["examples"] = [
            " ".join(text.split()) for text in attrs.get("examples") or [] if text
        ]
        attrs["examples"] = [text for text in attrs["examples"] if text]
        if op in ("unmerge", "mark_handoff") and not ids:
            raise serializers.ValidationError({"topic_ids": "Choose the topics."})
        if op == "add":
            if not (attrs.get("name") or "").strip():
                raise serializers.ValidationError({"name": "Name the topic."})
            if len(attrs["examples"]) > MAX_EXAMPLES:
                raise serializers.ValidationError(
                    {"examples": "Up to 3 example phrases."}
                )
        elif op == "split":
            if len(ids) != 1:
                raise serializers.ValidationError(
                    {"topic_ids": "Split one topic at a time."}
                )
            parts = attrs.get("parts") or []
            if not MIN_SPLIT_PARTS <= len(parts) <= MAX_SPLIT_PARTS:
                raise serializers.ValidationError(
                    {"parts": "Split it into 2 to 6 topics."}
                )
            names = [_casefold(part.get("name")) for part in parts]
            if not all(names) or len(set(names)) != len(names):
                raise serializers.ValidationError(
                    {"parts": "Each new topic needs its own name."}
                )
        elif op == "move_session":
            if not (attrs.get("session_id") or "").strip() and not attrs.get(
                "unit_ids"
            ):
                raise serializers.ValidationError(
                    {"unit_ids": "Choose the sessions to move."}
                )
        elif op == "reorder":
            order = attrs.get("order") or []
            if not order or len(set(order)) != len(order):
                raise serializers.ValidationError({"order": "Give the new order."})
            if len(ids) > 1:
                raise serializers.ValidationError(
                    {"topic_ids": "Move one topic at a time."}
                )
        elif op == "undo" and not attrs.get("edit_id"):
            raise serializers.ValidationError({"edit_id": "Choose the change to undo."})
        return attrs


class TopicEditUndoRefSerializer(serializers.Serializer):
    # Post this back to /tracer/topics/edits/ to undo the change.
    op = serializers.ChoiceField(choices=["undo"])
    edit_id = serializers.UUIDField()


class TopicEditV2ResultSerializer(TopicEditResultSerializer):
    # The topics the change made or acted on.
    topic_ids = serializers.ListField(child=serializers.UUIDField())
    # Null for an undo: an undo can't be undone.
    undo = TopicEditUndoRefSerializer(allow_null=True)
    # How many units a move_session placed; null for any other change.
    moved = serializers.IntegerField(required=False, allow_null=True)


class TopicEditV2ResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicEditV2ResultSerializer()


# ─── Split suggestion (E27) ──────────────────────────────────────────────────
class TopicSplitSuggestRequestSerializer(serializers.Serializer):
    class Meta:
        ref_name = "ToolsTopicSplitSuggestRequest"

    project_id = serializers.UUIDField()
    topic_id = serializers.UUIDField()


class TopicOutcomeCountsSerializer(serializers.Serializer):
    resolved = serializers.IntegerField()
    partial = serializers.IntegerField()  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    escalated = serializers.IntegerField()
    unresolved = serializers.IntegerField()
    unclear = serializers.IntegerField()


class TopicSplitSuggestionSerializer(serializers.Serializer):
    class Meta:
        ref_name = "ToolsTopicSplitSuggestion"

    name = serializers.CharField()
    sessions = serializers.IntegerField()
    # Of the topic's sessions over the last 30 days, from 0 to 1.
    share = serializers.FloatField()
    outcomes = TopicOutcomeCountsSerializer()
    # Up to 200 of its sessions, nearest the group's middle first.
    unit_ids_sample = serializers.ListField(child=serializers.CharField())

    def get_fields(self):
        # "from" is a Python keyword, so it can't be declared on the class.
        fields = super().get_fields()
        fields["from"] = serializers.ChoiceField(choices=SPLIT_FROM)
        return fields


class TopicSplitSuggestResultSerializer(serializers.Serializer):
    class Meta:
        ref_name = "ToolsTopicSplitSuggestResult"

    suggestions = TopicSplitSuggestionSerializer(many=True)
    # The topic's sessions over the last 30 days: what each share is of.
    # Absent from a suggestion kept from before it was added.
    total = serializers.IntegerField(required=False)


class TopicSplitSuggestResponseSerializer(serializers.Serializer):
    class Meta:
        ref_name = "ToolsTopicSplitSuggestResponse"

    status = serializers.BooleanField(default=True)
    result = TopicSplitSuggestResultSerializer()


# ─── Add-a-topic preview (E28) ───────────────────────────────────────────────
class TopicAddPreviewRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64)
    name = serializers.CharField(max_length=255, allow_blank=True, default="")
    description = serializers.CharField(max_length=2000, allow_blank=True, default="")
    examples = serializers.ListField(
        child=serializers.CharField(max_length=EXAMPLE_CHARS, allow_blank=True),
        max_length=MAX_EXAMPLES,
        default=list,
    )

    def validate(self, attrs):
        texts = [attrs.get("name") or "", *(attrs.get("examples") or [])]
        if not any(len(text.strip()) >= 2 for text in texts):
            raise serializers.ValidationError({"name": "Type a name or an example."})
        return attrs


class TopicAddPreviewDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    sessions = serializers.IntegerField()


class TopicAddPreviewTopicSerializer(serializers.Serializer):
    # Null for Other: sessions no topic holds.
    topic_id = serializers.UUIDField(allow_null=True)
    name = serializers.CharField()
    sessions = serializers.IntegerField()


class TopicRefSerializer(serializers.Serializer):
    class Meta:
        ref_name = "ToolsTopicRef"

    id = serializers.UUIDField()
    name = serializers.CharField()


class TopicAddPreviewExampleSerializer(serializers.Serializer):
    unit_id = serializers.CharField()
    excerpt = serializers.CharField(allow_blank=True)
    # The topic the session is in now; null for Other.
    from_topic = TopicRefSerializer(allow_null=True)


class TopicAddPreviewResultSerializer(serializers.Serializer):
    weekly_matches = serializers.IntegerField()
    # The last 14 days, oldest first.
    daily = TopicAddPreviewDaySerializer(many=True)
    sorted_today = TopicAddPreviewTopicSerializer(many=True)
    examples = TopicAddPreviewExampleSerializer(many=True)


class TopicAddPreviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicAddPreviewResultSerializer()
