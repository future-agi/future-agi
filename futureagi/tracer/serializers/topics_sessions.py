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
from tracer.serializers.topics_verdicts import TopicVerdictSerializer

DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=93)
KINDS = ("examples", "all", "ended_badly", "ids")
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
# Whose a message is; "other": a third person on a recorded call.
SPEAKERS = ("user", "agent", "tool", "other")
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
    # kind=ids and kind=all: only the units that ended badly.
    ended_badly = serializers.BooleanField(default=False)
    # kind=ids: how many ended each way, of the whole list whatever `outcome`
    # and `ended_badly` keep of it.
    outcomes = serializers.BooleanField(default=False)
    # kind=all: the page that starts at this place, in the order of kind=ids.
    offset = serializers.IntegerField(required=False, min_value=0, max_value=MAX_IDS)
    # kind=all: read the text of the page's units, so each row says which of
    # its quotes stand in the reply that broke.
    words = serializers.BooleanField(default=False)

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


class TopicDiagnosisQuoteSerializer(serializers.Serializer):
    text = serializers.CharField()
    # The exchange the reading noted it under; the words may stand in another.
    turn = serializers.IntegerField(allow_null=True)
    # Whether its words are in the reply that broke; null or left out where
    # the text was not searched for them.
    broke = serializers.BooleanField(required=False, allow_null=True)


class TopicDiagnosisMetricsSerializer(serializers.Serializer):
    turns = serializers.IntegerField(allow_null=True)
    duration_ms = serializers.FloatField(allow_null=True)
    tokens = serializers.IntegerField(allow_null=True)
    cost_usd = serializers.FloatField(allow_null=True)
    error_count = serializers.IntegerField(allow_null=True)


class TopicDiagnosisEvalSerializer(serializers.Serializer):
    name = serializers.CharField()
    passed = serializers.BooleanField(allow_null=True)
    score = serializers.FloatField(allow_null=True)
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # the API field is named label, as Field's own


class TopicDiagnosisSerializer(serializers.Serializer):
    """What a unit's reading found, as it is stored."""

    # False for a unit read without a model: only its numbers are known.
    by_model = serializers.BooleanField()
    failure_present = serializers.BooleanField()
    # What went wrong, in a few words, in a sentence and as the stored reason.
    title = serializers.CharField(allow_blank=True)
    sentence = serializers.CharField(allow_blank=True)
    mode = serializers.CharField(allow_blank=True)
    wanted = serializers.CharField(allow_blank=True)
    wanted_label = serializers.CharField(allow_blank=True)
    did = serializers.CharField(allow_blank=True)
    feeling = serializers.CharField(allow_blank=True)
    feeling_words = serializers.CharField(allow_blank=True)
    signals = serializers.ListField(
        child=serializers.ChoiceField(
            choices=("reasked", "corrected", "asked_human", "left_mid")
        )
    )
    quotes = TopicDiagnosisQuoteSerializer(many=True)
    broke_turn = serializers.IntegerField(allow_null=True)
    read_at = serializers.CharField(allow_null=True)
    metrics = TopicDiagnosisMetricsSerializer()
    evals = TopicDiagnosisEvalSerializer(many=True)
    # Additive, on the rows of a list: the newest word of a person on this
    # reading; null when nobody checked it.
    verdict = TopicVerdictSerializer(required=False, allow_null=True)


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
    # Additive: what its reading found, in the transcript's own words.
    diagnosis = TopicDiagnosisSerializer(required=False, allow_null=True)


class TopicSessionsDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    sessions = serializers.IntegerField()
    this_week = serializers.BooleanField()


class TopicSessionsCheckedSerializer(serializers.Serializer):
    """How many of the units somebody checked, and of how many the newest word
    is that the reading is right."""

    total = serializers.IntegerField()
    right = serializers.IntegerField()


class TopicSessionsOutcomesSerializer(serializers.Serializer):
    """How many units ended each way."""

    resolved = serializers.IntegerField()
    partial = serializers.IntegerField()  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    escalated = serializers.IntegerField()
    unresolved = serializers.IntegerField()
    unclear = serializers.IntegerField()


class TopicSessionsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    rows = TopicExampleCardSerializer(many=True)
    next_cursor = serializers.CharField(allow_null=True)
    # 14 days, for kind=ended_badly only.
    daily = TopicSessionsDaySerializer(many=True, allow_null=True)
    # kind=ids only.
    ids = serializers.ListField(child=serializers.CharField(), required=False)
    checked = TopicSessionsCheckedSerializer(required=False, allow_null=True)
    # kind=ids with `outcomes` only.
    outcomes = TopicSessionsOutcomesSerializer(required=False, allow_null=True)


class TopicSessionsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSessionsSerializer()


# ─── E12 ─────────────────────────────────────────────────────────────────────
class TopicTranscriptQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    unit_id = serializers.CharField(max_length=128)
    lens = serializers.CharField(max_length=64, default="want")
    # False: only what its reading found. No text is read or sent (`turns` and
    # `timeline` are empty), and `exchanges` holds the turns that the reading
    # and what people say of it name. `text_missing` then says only that no
    # trace of the conversation is left.
    words = serializers.BooleanField(default=True)
    # With words=false: every turn's trace, not only the named ones'.
    all_traces = serializers.BooleanField(default=False)


class TopicTranscriptToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=("ok", "error"))
    # Additive: a tool the agent called, or a step of the agent itself with
    # its kind ("turn"), and what went in, what came back and a failure's
    # message.
    kind = serializers.ChoiceField(choices=("tool", "step"), required=False)
    step_kind = serializers.CharField(required=False, allow_blank=True)
    input = serializers.CharField(required=False, allow_blank=True)
    result = serializers.CharField(required=False, allow_blank=True)
    error = serializers.CharField(required=False, allow_blank=True)


class TopicTranscriptTurnSerializer(serializers.Serializer):
    index = serializers.IntegerField()
    role = serializers.ChoiceField(choices=SPEAKERS)
    text = serializers.CharField(allow_blank=True)
    tool = TopicTranscriptToolSerializer(allow_null=True)
    broke = serializers.BooleanField()
    # The [Turn N] exchange the message belongs to.
    turn = serializers.IntegerField(required=False)
    # Turns left out of a long conversation just before this message.
    omitted_before = serializers.IntegerField(required=False)
    # Tool calls the message's turn may have made are not all listed.
    steps_unlisted = serializers.BooleanField(required=False)
    # Additive: how much of the message the reading was given.
    read = serializers.ChoiceField(choices=("whole", "part", "none"), required=False)
    # Additive: the characters shown of a message longer than is sent here.
    cut = serializers.IntegerField(required=False, allow_null=True)


class TopicTranscriptExchangeSerializer(serializers.Serializer):
    turn = serializers.IntegerField()
    started_at = serializers.CharField(allow_null=True)
    latency_ms = serializers.IntegerField(allow_null=True)
    trace_id = serializers.CharField(allow_blank=True)
    trace_url = serializers.CharField(allow_null=True)


class TopicTranscriptTimelineSerializer(serializers.Serializer):
    turn = serializers.IntegerField()
    role = serializers.ChoiceField(choices=SPEAKERS)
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
    # Additive: what its reading found; null for a unit no reading is kept of.
    diagnosis = TopicDiagnosisSerializer(required=False, allow_null=True)
    # Additive: what people say of that reading, the newest word first.
    verdicts = TopicVerdictSerializer(many=True, required=False)
    # Additive: when each exchange began, how long it took and its trace.
    exchanges = TopicTranscriptExchangeSerializer(many=True, required=False)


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
