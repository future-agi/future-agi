"""Request and response shapes of a topic's two-attribute grid:
POST /tracer/topics/grid/ (E20).

Beyond the contract's keys (x, y, cells, margins, answer) the result carries
what the topic page's grid card reads: the mode (a measure, or how often a
falls-short topic happens), the measure, each axis's buckets, the frequency
counts and the answer's two values."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.serializers.filters import SessionFilterListField

AXIS_TYPES = ("system", "attribute", "eval", "annotation")
VALUE_TYPES = ("string", "number", "bool")
GRID_MODES = ("measure", "frequency")
ANSWER_KINDS = ("two_causes", "one_cause", "no_gap")
START_BEFORE_END = "Start must be before end."


# ── Requests ────────────────────────────────────────────────────────────────
class TopicGridAxisSerializer(StrictInputSerializer):
    # A property as Split by names it: a System field, a span attribute, an
    # eval config id or an annotation name.
    key = serializers.CharField(max_length=255, trim_whitespace=False)
    type = serializers.ChoiceField(choices=AXIS_TYPES)
    value_type = serializers.ChoiceField(
        choices=VALUE_TYPES, required=False, default="string"
    )
    label = serializers.CharField(  # type: ignore[assignment]  # the API field is named label, as Field's own
        max_length=512, required=False, allow_blank=True, default=""
    )


class TopicGridRequestSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    # The topic's own lens is used; a different one here is ignored.
    lens = serializers.CharField(
        max_length=64, required=False, allow_blank=True, default=""
    )
    topic_id = serializers.UUIDField()
    measure = serializers.CharField(
        max_length=128, required=False, default="resolution_rate"
    )
    start = serializers.DateTimeField(required=False, allow_null=True)
    end = serializers.DateTimeField(required=False, allow_null=True)
    filters = SessionFilterListField(required=False, default=list)
    x = TopicGridAxisSerializer()
    y = TopicGridAxisSerializer()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        start, end = attrs.get("start"), attrs.get("end")
        if start and end and start >= end:
            raise serializers.ValidationError({"start": START_BEFORE_END})
        return attrs


# ── Responses ───────────────────────────────────────────────────────────────
class TopicGridCutSerializer(serializers.Serializer):
    lo = serializers.FloatField(allow_null=True)
    hi = serializers.FloatField(allow_null=True)


class TopicGridBucketSerializer(serializers.Serializer):
    v = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    is_other = serializers.BooleanField()
    is_unset = serializers.BooleanField()
    cut = TopicGridCutSerializer(allow_null=True)
    sessions = serializers.IntegerField()


class TopicGridAxisResultSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # the API field is named label, as Field's own
    values = serializers.ListField(child=serializers.CharField())
    buckets = TopicGridBucketSerializer(many=True)


class TopicGridCellSerializer(serializers.Serializer):
    x = serializers.CharField()
    y = serializers.CharField()
    sessions = serializers.IntegerField()
    # Measure mode only: how many of the units have a reading of the measure,
    # which is what ``value`` is over and ``too_few`` counts.
    measured = serializers.IntegerField(required=False)
    value = serializers.FloatField(allow_null=True)
    worse = serializers.BooleanField()
    too_few = serializers.BooleanField()
    # Frequency mode only: how many more often than the rest of the topic,
    # and how many units of the whole population sit in the cell.
    ratio = serializers.FloatField(required=False, allow_null=True)
    total = serializers.IntegerField(required=False, allow_null=True)


class TopicGridMarginSerializer(serializers.Serializer):
    v = serializers.CharField()
    sessions = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)
    total = serializers.IntegerField(required=False, allow_null=True)


class TopicGridMarginAllSerializer(serializers.Serializer):
    sessions = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)
    total = serializers.IntegerField(required=False, allow_null=True)


class TopicGridMarginsSerializer(serializers.Serializer):
    x = TopicGridMarginSerializer(many=True)
    y = TopicGridMarginSerializer(many=True)
    all = TopicGridMarginAllSerializer()


class TopicGridAnswerSerializer(serializers.Serializer):
    text = serializers.CharField(allow_blank=True)
    kind = serializers.ChoiceField(choices=ANSWER_KINDS)
    x = serializers.CharField(allow_null=True)
    y = serializers.CharField(allow_null=True)


class TopicGridMeasureSerializer(serializers.Serializer):
    id = serializers.CharField()
    unit = serializers.CharField()
    higher_is_better = serializers.BooleanField()


class TopicGridResultSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=GRID_MODES)
    measure = TopicGridMeasureSerializer()
    x = TopicGridAxisResultSerializer()
    y = TopicGridAxisResultSerializer()
    cells = TopicGridCellSerializer(many=True)
    margins = TopicGridMarginsSerializer()
    answer = TopicGridAnswerSerializer()
    sessions_total = serializers.IntegerField()
    truncated = serializers.BooleanField()


class TopicGridResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicGridResultSerializer()
