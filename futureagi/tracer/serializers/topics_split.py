"""Request and response shapes of Split by: POST /tracer/topics/split/ (E14)
and POST /tracer/topics/split/suggest/ (E15)."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.serializers.filters import SessionFilterListField
from tracer.services.clickhouse.attribute_reads import validate_attribute_key
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key

SOURCES = ("live", "insights_report")
PROPERTY_TYPES = ("system", "attribute", "eval", "annotation")
# Property types whose keys name no span attribute: an eval is read from the
# fact's evals and an annotation from its own ``annotation.`` keys. Any other
# type is read from the span attributes under its key.
OWN_KEY_TYPES = ("eval", "annotation")
VALUE_TYPES = ("string", "number", "bool")
SPLIT_KINDS = ("enum", "topN", "buckets")
SPLIT_RULES = ("last_root_span", "most_called", "session")
BLOCKED_REASONS = ("below_floor", "single_value_filter", "no_values", "ineligible")
MAX_TOPIC_IDS = 200
LENS_ID = r"^[a-z0-9][a-z0-9_-]{0,63}$"
CHOOSE_PROPERTY = "Choose a property to split by."
CHOOSE_RUN = "Choose a report run."
START_BEFORE_END = "Start must be before end."


# ── Requests ────────────────────────────────────────────────────────────────
class SplitPropertySerializer(StrictInputSerializer):
    # The property's key as the catalog names it: a System field, a span
    # attribute, an eval config id or an annotation label id.
    key = serializers.CharField(max_length=1024, trim_whitespace=False)
    type = serializers.ChoiceField(choices=PROPERTY_TYPES)
    value_type = serializers.ChoiceField(
        choices=VALUE_TYPES, required=False, default="string"
    )
    label = serializers.CharField(  # type: ignore[assignment]  # the API field is named label, as Field's own
        max_length=512, required=False, allow_blank=True, default=""
    )

    def validate_key(self, value):
        try:
            return validate_attribute_key(value)
        except ValueError as exc:
            raise serializers.ValidationError(CHOOSE_PROPERTY) from exc

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # A System field or span attribute is read under its key: names of
        # skill file-read evidence and the fi and fi.skill containers that
        # hold it are refused. Eval and annotation keys are not span keys.
        kind, key = attrs.get("type"), attrs.get("key")
        if kind not in OWN_KEY_TYPES and reserved_value_key(key):
            raise serializers.ValidationError({"key": RESERVED_KEY_MESSAGE})
        return attrs


class _SplitScopeSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    # A lens id as Topics names them (the rate's own check), so the key a
    # live split's copy is kept under holds only these characters.
    lens = serializers.RegexField(LENS_ID, required=False, default="want")
    measure = serializers.CharField(
        max_length=128, required=False, allow_blank=True, default=""
    )
    start = serializers.DateTimeField(required=False, allow_null=True)
    end = serializers.DateTimeField(required=False, allow_null=True)
    filters = SessionFilterListField(required=False, default=list)
    source = serializers.ChoiceField(choices=SOURCES, required=False, default="live")  # type: ignore[assignment]  # the API field is named source, as Field's own
    run_id = serializers.UUIDField(required=False, allow_null=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("source") == "insights_report" and not attrs.get("run_id"):
            raise serializers.ValidationError({"run_id": CHOOSE_RUN})
        start, end = attrs.get("start"), attrs.get("end")
        if start and end and start >= end:
            raise serializers.ValidationError({"start": START_BEFORE_END})
        return attrs


class TopicSplitRequestSerializer(_SplitScopeSerializer):
    topic_ids = serializers.ListField(
        child=serializers.CharField(max_length=128),
        max_length=MAX_TOPIC_IDS,
        required=False,
        allow_null=True,
    )
    property = SplitPropertySerializer()


class TopicSplitSuggestRequestSerializer(_SplitScopeSerializer):
    class Meta:
        ref_name = "SplitTopicSplitSuggestRequest"

    topic_id = serializers.CharField(max_length=128, required=False, allow_null=True)


# ── Responses ───────────────────────────────────────────────────────────────
class SplitCutSerializer(serializers.Serializer):
    lo = serializers.FloatField(allow_null=True)
    hi = serializers.FloatField(allow_null=True)


class SplitValueSerializer(serializers.Serializer):
    v = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    sessions = serializers.IntegerField()
    is_other = serializers.BooleanField()
    is_unset = serializers.BooleanField()
    cut = SplitCutSerializer(allow_null=True)


class SplitCellSerializer(serializers.Serializer):
    v = serializers.CharField()
    sessions = serializers.IntegerField()
    # How many of them have a reading of the measure (a vote, an eval's
    # result): what ``value`` is over, and what ``too_few`` counts.
    measured = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)
    worse = serializers.BooleanField()
    better = serializers.BooleanField()
    too_few = serializers.BooleanField()


class SplitRowSerializer(serializers.Serializer):
    topic_id = serializers.CharField()
    sessions = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)
    gap = serializers.FloatField(allow_null=True)
    gap_label = serializers.CharField(allow_blank=True)
    quiet = serializers.BooleanField()
    cells = SplitCellSerializer(many=True)


class SplitPropertyOutSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # the API field is named label, as Field's own
    type = serializers.ChoiceField(choices=PROPERTY_TYPES)
    value_type = serializers.CharField()
    kind = serializers.ChoiceField(choices=SPLIT_KINDS)
    distinct = serializers.IntegerField()


class SplitSuggestionRefSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own


class SplitBlockedSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(choices=BLOCKED_REASONS)
    message = serializers.CharField()
    suggestions = SplitSuggestionRefSerializer(many=True)


class TopicSplitResultSerializer(serializers.Serializer):
    property = SplitPropertyOutSerializer()
    rule = serializers.ChoiceField(choices=SPLIT_RULES)
    note = serializers.CharField(allow_null=True)
    values = SplitValueSerializer(many=True)
    rows = SplitRowSerializer(many=True)
    # The sessions in none of the rows' topics, split the same way and never
    # called out; the values' counts hold them. Null when there are none, for
    # one topic's split, and on a report.
    other = SplitRowSerializer(allow_null=True)
    quiet_count = serializers.IntegerField()
    sessions_total = serializers.IntegerField()
    floor = serializers.IntegerField()
    blocked = SplitBlockedSerializer(allow_null=True)


class TopicSplitResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSplitResultSerializer()


class TopicSplitSuggestionSerializer(serializers.Serializer):
    class Meta:
        ref_name = "SplitTopicSplitSuggestion"

    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    type = serializers.ChoiceField(choices=("system", "attribute"))
    value_type = serializers.CharField()
    gap = serializers.FloatField(allow_null=True)
    gap_label = serializers.CharField(allow_blank=True)
    topic_id = serializers.CharField(allow_null=True)
    why = serializers.CharField(allow_blank=True)
    top = serializers.BooleanField()
    # How many values the property holds among the scope's newest units.
    distinct = serializers.IntegerField(required=False, allow_null=True)
    # The worst group's own value on the measure, and the rest of its
    # topic's (the gap is the one against the other).
    group_value = serializers.FloatField(required=False, allow_null=True)
    rest_value = serializers.FloatField(required=False, allow_null=True)


class TopicGroupingPickSerializer(serializers.Serializer):
    """A way to group the project's units for a new grouping, found in its
    own data, with how many groups it makes."""

    # "language" for the languages users wrote in; blank for a previewed one.
    key = serializers.CharField(allow_blank=True)
    # A previewed grouping's question (lower case, no "?"); blank otherwise.
    question = serializers.CharField(allow_blank=True)
    groups = serializers.IntegerField()
    # "readings": the units' own readings; "preview": a grouping preview.
    # The API field is named source, as Field's own.
    source = serializers.ChoiceField(choices=("readings", "preview"))  # type: ignore[assignment]


class TopicAttributeKeySerializer(serializers.Serializer):
    key = serializers.CharField()
    value_type = serializers.ChoiceField(choices=("string", "number", "bool"))
    # Distinct stored values and units holding one, among the newest units.
    distinct = serializers.IntegerField()
    units = serializers.IntegerField()


class TopicSplitSuggestResultSerializer(serializers.Serializer):
    class Meta:
        ref_name = "SplitTopicSplitSuggestResult"

    suggested = TopicSplitSuggestionSerializer(many=True)
    # New grouping's picks found in live Topics' own data.
    groupings = TopicGroupingPickSerializer(many=True, required=False)
    # The attribute keys the scope's units hold, most held first, for the
    # picker's Attributes.
    attributes = TopicAttributeKeySerializer(many=True, required=False)
    # Whether `attributes` are every key the scope's units hold: read from
    # all of them and not cut short. Only then does a key they don't list
    # hold no value in the scope.
    attributes_whole = serializers.BooleanField(required=False)


class TopicSplitSuggestResponseSerializer(serializers.Serializer):
    class Meta:
        ref_name = "SplitTopicSplitSuggestResponse"

    status = serializers.BooleanField(default=True)
    result = TopicSplitSuggestResultSerializer()
