"""Request and response shapes of a topic's units (E11), one unit's
transcript (E12) and the topic's root cause (E13).

E11  GET  /tracer/topics/{topic_id}/sessions/
E12  GET  /tracer/topics/transcript/
E13  POST /tracer/topics/{topic_id}/root-cause/
"""

import base64
import binascii
import json
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import serializers

from tracer.serializers.filters import SessionFilterListField

DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=93)
KINDS = ("examples", "all", "ended_badly", "ids")
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
MAX_PAGE = 50
DEFAULT_PAGE = 20
DEFAULT_IDS = 1000
MAX_IDS = 5000


def encode_cursor(started_at, row_id) -> str:
    raw = f"{started_at.isoformat()}|{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(value: str):
    """(started_at, row id) from a cursor; ValueError for a bad one."""
    padded = value + "=" * (-len(value) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("bad cursor") from exc
    stamp, _, row_id = raw.partition("|")
    at = parse_datetime(stamp)
    if at is None or not row_id:
        raise ValueError("bad cursor")
    return at, row_id


def _window(attrs):
    end = attrs.get("end") or timezone.now()
    start = attrs.get("start") or end - DEFAULT_WINDOW
    if start >= end:
        raise serializers.ValidationError("Start must be before end.")
    if end - start > MAX_WINDOW:
        raise serializers.ValidationError("Pick a range of 3 months or less.")
    attrs["start"] = start
    attrs["end"] = end
    return attrs


# ─── E11 ─────────────────────────────────────────────────────────────────────
class TopicSessionsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Defaults: end now, start seven days before end.
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    # The hub's filters as a URL-encoded JSON list in the Observe wire format.
    filters = serializers.CharField(required=False, allow_blank=True)
    # examples: 3 cards, failing first; all: every unit, newest first;
    # ended_badly: the units that ended badly plus 14 days of counts; ids: the
    # unit ids only, newest first.
    kind = serializers.ChoiceField(choices=KINDS, default="all")
    sub_topic_id = serializers.UUIDField(required=False, allow_null=True)
    outcome = serializers.ChoiceField(choices=BUCKETS, required=False, allow_null=True)
    cursor = serializers.CharField(required=False, allow_blank=True, max_length=200)
    # 0 returns counts (and daily) only.
    page_size = serializers.IntegerField(
        default=DEFAULT_PAGE, min_value=0, max_value=MAX_PAGE
    )
    # kind=ids: how many ids at most.
    limit = serializers.IntegerField(
        default=DEFAULT_IDS, min_value=1, max_value=MAX_IDS
    )

    def validate_filters(self, value):
        if value in (None, ""):
            return []
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            raise serializers.ValidationError("filters must be a JSON list") from None
        if not isinstance(parsed, list):
            raise serializers.ValidationError("filters must be a JSON list")
        try:
            return SessionFilterListField().run_validation(parsed)
        except serializers.ValidationError:
            raise serializers.ValidationError("filters must be a JSON list") from None

    def validate_cursor(self, value):
        if not value:
            return None
        try:
            return decode_cursor(value)
        except ValueError:
            raise serializers.ValidationError("This page link has expired.") from None

    def validate(self, attrs):
        attrs.setdefault("filters", [])
        attrs.setdefault("cursor", None)
        return _window(attrs)


class TopicExampleChipSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    value = serializers.CharField()


class TopicExampleCardSerializer(serializers.Serializer):
    unit_id = serializers.CharField()
    started_at = serializers.CharField(allow_null=True)
    outcome = serializers.ChoiceField(choices=BUCKETS)
    user_id = serializers.CharField(allow_blank=True)
    chips = TopicExampleChipSerializer(many=True)
    ask = serializers.CharField(allow_blank=True)
    broke_reply = serializers.CharField(allow_blank=True)
    broke_turn = serializers.IntegerField(allow_null=True)
    summary = serializers.CharField(allow_blank=True)
    # Always false: the page keeps the units a person moved out.
    moved_out = serializers.BooleanField()
    # A tool reply in the conversation says the step did not happen: the
    # card's "Broke here" gives the transcript's reason.
    tool_failed = serializers.BooleanField(required=False)


class TopicSessionsDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    sessions = serializers.IntegerField()
    this_week = serializers.BooleanField()


class TopicSessionsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    rows = TopicExampleCardSerializer(many=True)
    next_cursor = serializers.CharField(allow_null=True)
    # 14 days, for kind=ended_badly only.
    daily = TopicSessionsDaySerializer(many=True, allow_null=True)
    # kind=ids only.
    ids = serializers.ListField(child=serializers.CharField(), required=False)


class TopicSessionsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSessionsSerializer()


# ─── E12 ─────────────────────────────────────────────────────────────────────
class TopicTranscriptQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    unit_id = serializers.CharField(max_length=128)
    lens = serializers.CharField(max_length=64, default="want")


class TopicTranscriptToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=("ok", "error"))


class TopicTranscriptTurnSerializer(serializers.Serializer):
    index = serializers.IntegerField()
    role = serializers.ChoiceField(choices=("user", "agent", "tool"))
    text = serializers.CharField(allow_blank=True)
    tool = TopicTranscriptToolSerializer(allow_null=True)
    broke = serializers.BooleanField()
    # The [Turn N] exchange the message belongs to.
    turn = serializers.IntegerField(required=False)
    # Turns left out of a long conversation just before this message.
    omitted_before = serializers.IntegerField(required=False)
    # Tool calls the message's turn may have made are not all listed.
    steps_unlisted = serializers.BooleanField(required=False)


class TopicTranscriptTimelineSerializer(serializers.Serializer):
    turn = serializers.IntegerField()
    role = serializers.ChoiceField(choices=("user", "agent", "tool"))
    status = serializers.ChoiceField(choices=("ok", "error", "broke"))


class TopicTranscriptTopicSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    lens = serializers.CharField()


class TopicTranscriptLinksSerializer(serializers.Serializer):
    session_url = serializers.CharField(allow_null=True)
    trace_url = serializers.CharField(allow_null=True)


class TopicUnitLabelSerializer(serializers.Serializer):
    class Meta:
        ref_name = "SessionsTopicUnitLabel"

    one = serializers.CharField()
    many = serializers.CharField()  # type: ignore[assignment]  # the API field is named many, as BaseSerializer's own


class TopicTranscriptReadingSerializer(serializers.Serializer):
    # What the user asked for and what the agent did, one line each.
    asked = serializers.CharField(allow_blank=True)
    did = serializers.CharField(allow_blank=True)
    quotes = serializers.ListField(child=serializers.CharField())


class TopicTranscriptSerializer(serializers.Serializer):
    unit_id = serializers.CharField()
    unit = serializers.ChoiceField(choices=("sessions", "traces"))
    unit_label = TopicUnitLabelSerializer()
    started_at = serializers.CharField(allow_null=True)
    outcome = serializers.ChoiceField(choices=BUCKETS)
    topic = TopicTranscriptTopicSerializer(allow_null=True)
    summary = serializers.CharField(allow_blank=True)
    chips = TopicExampleChipSerializer(many=True)
    timeline = TopicTranscriptTimelineSerializer(many=True)
    turns = TopicTranscriptTurnSerializer(many=True)
    links = TopicTranscriptLinksSerializer()
    # Additive: the conversation's text can't be read (no longer stored),
    # and what its reading recorded instead.
    text_missing = serializers.BooleanField(required=False)
    # Additive: the text is stored but its full content can't be read (lost
    # or corrupt deduplicated items, the kill switch), so it can't be shown;
    # text_missing is set too, and no preview is ever sent in its place.
    content_unavailable = serializers.BooleanField(required=False)
    reading = TopicTranscriptReadingSerializer(required=False, allow_null=True)


class TopicTranscriptResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicTranscriptSerializer()


# ─── E13 ─────────────────────────────────────────────────────────────────────
class TopicRootCauseRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Read again even when a cause under 24 hours old is kept.
    refresh = serializers.BooleanField(default=False)


class TopicRootCauseEvidenceSerializer(serializers.Serializer):
    quote = serializers.CharField()
    unit_id = serializers.CharField()


class TopicWhyRefSerializer(serializers.Serializer):
    class Meta:
        ref_name = "SessionsTopicWhyRef"

    explanation_id = serializers.CharField(allow_null=True)
    cause = serializers.CharField(allow_null=True)
    confidence = serializers.CharField(allow_null=True)
    clickable = serializers.BooleanField()
    create = serializers.JSONField(allow_null=True, required=False)  # type: ignore[assignment]  # the API field is named create, as Serializer's own method


class TopicRootCauseSerializer(serializers.Serializer):
    # Empty when too few units ended badly to read a cause.
    text = serializers.CharField(allow_blank=True)
    evidence = TopicRootCauseEvidenceSerializer(many=True)
    fix = serializers.CharField(allow_null=True)
    as_of = serializers.CharField()
    why = TopicWhyRefSerializer(allow_null=True)


class TopicRootCauseResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicRootCauseSerializer()
