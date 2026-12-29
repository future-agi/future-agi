"""A live topic's page: E10 GET /tracer/topics/<topic_id>/, and two reads
beyond the contract for the same page: E10b GET .../concentration/ (one
"Which groups" card for a picked attribute) and E10u GET .../units/ (the
topic's unit ids, newest first, for Ask and New report)."""

import re
from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from tracer.serializers.filters import (
    JsonObjectQueryParamField,
    SessionFilterListQueryParamField,
)

DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=93)
COMPARE_RE = re.compile(r"^(none|prev7|prev30|release:[0-9a-f-]{36})$", re.IGNORECASE)
PROPERTY_TYPES = ("system", "attribute", "eval", "annotation")
VALUE_TYPES = ("string", "number", "bool")
CARD_KINDS = ("measure", "incidence")
UNITS_LIMIT = 5000
PICK_AN_ATTRIBUTE = "Pick an attribute."
STORIES = ("silent", "concentrated", "falls_short", "default")
# The page's reads: the whole page, or its header and number strip first.
DETAIL_PARTS = ("all", "head")


# ─── Requests ────────────────────────────────────────────────────────────────
class _TopicWindowQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Defaults: end now, start seven days before end.
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    # The hub filters, in the Observe wire format (URL-encoded JSON).
    filters = SessionFilterListQueryParamField(required=False)

    def validate(self, attrs):
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError("Start must be before end.")
        if end - start > MAX_WINDOW:
            raise serializers.ValidationError("Pick a range of 3 months or less.")
        attrs["start"] = start
        attrs["end"] = end
        attrs["filters"] = list(attrs.get("filters") or [])
        return attrs


class TopicDetailQuerySerializer(_TopicWindowQuerySerializer):
    compare = serializers.RegexField(
        COMPARE_RE,
        required=False,
        default="prev7",
        error_messages={
            "invalid": "Pick a comparison: none, prev7, prev30 or a release."
        },
    )
    # A measure id (§2.2.3); empty means the lens's default.
    measure = serializers.CharField(required=False, max_length=128, allow_blank=True)
    # The lens the page's address names: a topic of another lens is not
    # found, before anything is read.
    lens = serializers.CharField(required=False, max_length=64, allow_blank=True)
    # The page only: "head" reads the header and the number strip, marked
    # partial, so the page shows them while the whole read ("all") runs.
    part = serializers.ChoiceField(
        choices=DETAIL_PARTS, required=False, default=DETAIL_PARTS[0]
    )

    def validate_compare(self, value):
        return str(value).lower()


class TopicConcentrationQuerySerializer(TopicDetailQuerySerializer):
    # {key, type: system|attribute|eval|annotation, value_type, label}
    property = JsonObjectQueryParamField()
    kind = serializers.ChoiceField(
        choices=CARD_KINDS, required=False, default="measure"
    )

    def validate_property(self, value):
        key = value.get("key") if isinstance(value, dict) else None
        kind = value.get("type") if isinstance(value, dict) else None
        value_type = (
            value.get("value_type", "string") if isinstance(value, dict) else None
        )
        label = value.get("label", "") if isinstance(value, dict) else None
        if (
            not isinstance(key, str)
            or not key.strip()
            or len(key) > 255
            or kind not in PROPERTY_TYPES
            or value_type not in VALUE_TYPES
            or not isinstance(label, str)
        ):
            raise serializers.ValidationError(PICK_AN_ATTRIBUTE)
        return {
            "key": key.strip(),
            "type": kind,
            "value_type": value_type,
            "label": label.strip() or key.strip(),
        }


class TopicUnitsQuerySerializer(_TopicWindowQuerySerializer):
    limit = serializers.IntegerField(
        required=False, default=UNITS_LIMIT, min_value=1, max_value=UNITS_LIMIT
    )


# ─── Shared shapes ───────────────────────────────────────────────────────────
class TopicOutcomesSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicTopicOutcomes"

    resolved = serializers.IntegerField()
    partial = serializers.IntegerField()  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    escalated = serializers.IntegerField()
    unresolved = serializers.IntegerField()
    unclear = serializers.IntegerField()


class TopicMeasureValueSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    previous = serializers.FloatField(allow_null=True, required=False)
    delta = serializers.FloatField(allow_null=True)
    q = serializers.FloatField(allow_null=True, required=False)
    significant = serializers.BooleanField(required=False)


class TopicCostSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicTopicCost"

    total_usd = serializers.FloatField(allow_null=True)
    per_session_usd = serializers.FloatField(allow_null=True)


class TopicSortingSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicTopicSorting"

    done = serializers.IntegerField()
    total = serializers.IntegerField()
    pct = serializers.FloatField()


class TopicRefSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicTopicRef"

    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class TopicDetailTopicSerializer(serializers.Serializer):
    """A TopicRow plus the page's own fields."""

    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    lens = serializers.CharField()
    parent_id = serializers.CharField(allow_null=True)
    status = serializers.CharField()
    origin = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    share = serializers.FloatField(allow_null=True)
    users = serializers.IntegerField(allow_null=True)
    outcomes = TopicOutcomesSerializer()
    feelings = serializers.DictField(child=serializers.IntegerField(), allow_null=True)
    measure = TopicMeasureValueSerializer(allow_null=True)
    cost = TopicCostSerializer(allow_null=True)
    sparkline = serializers.ListField(child=serializers.DictField())
    chips = serializers.ListField(child=serializers.CharField())
    has_children = serializers.BooleanField()
    position = serializers.IntegerField(allow_null=True)
    sorting = TopicSortingSerializer(allow_null=True)
    # WhyRef: {explanation_id, cause, confidence, clickable, create}
    why = serializers.JSONField(allow_null=True)
    description = serializers.CharField(allow_blank=True)
    first_seen_at = serializers.CharField(allow_null=True)
    origin_ref = serializers.JSONField()
    merged_into = TopicRefSerializer(allow_null=True)
    hidden = serializers.BooleanField()
    human_locked = serializers.BooleanField()
    expected_handoff = serializers.BooleanField()
    # {text, evidence: [{quote, unit_id}], fix, as_of}
    root_cause = serializers.JSONField(allow_null=True)
    # Few or no errors, yet users show it in how they act (SPEC.md:92).
    silent_failure = serializers.BooleanField()


class TopicLensSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicTopicLens"

    id = serializers.CharField()
    name = serializers.CharField()


class TopicUnitLabelSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicTopicUnitLabel"

    one = serializers.CharField()
    many = serializers.CharField()  # type: ignore[assignment]  # the API field is named many, as BaseSerializer's own


class TopicMetricSerializer(serializers.Serializer):
    id = serializers.ChoiceField(
        choices=(
            "sessions",
            "ended_badly",
            "measure",
            "users",
            "escalated",
            "cost_per_session",
        )
    )
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    value = serializers.FloatField(allow_null=True)
    previous = serializers.FloatField(allow_null=True)
    # pct: fraction points; count, usd, ms, score: relative change.
    delta = serializers.FloatField(allow_null=True)
    significant = serializers.BooleanField()
    unit = serializers.CharField()
    why = serializers.JSONField(allow_null=True)
    higher_is_better = serializers.BooleanField()
    # The unit of the delta when it differs from the value's (escalated: pct).
    delta_unit = serializers.CharField(allow_null=True)
    hint = serializers.CharField(allow_null=True)
    # The measure a Why lookup asks about, or null.
    why_metric = serializers.CharField(allow_null=True)


class TopicSeriesPointSerializer(serializers.Serializer):
    date = serializers.CharField()
    sessions = serializers.IntegerField()
    measure = serializers.FloatField(allow_null=True)
    # How many of the sessions the measure was read from: the scored ones for
    # an eval.
    readings = serializers.IntegerField(allow_null=True, required=False)
    # The units that ended badly that day; null on a day with none read.
    ended_badly = serializers.IntegerField(allow_null=True, required=False)


class TopicMarkerSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicTopicMarker"

    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    at = serializers.CharField(allow_null=True)
    kind = serializers.CharField()
    attributed = serializers.BooleanField()
    rule = serializers.CharField(allow_null=True)


class TopicAlertRefSerializer(serializers.Serializer):
    id = serializers.CharField()
    threshold = serializers.FloatField(allow_null=True)
    measure = serializers.CharField(allow_null=True)
    kind = serializers.CharField(allow_null=True)
    # on; muted (by a person, or by the sweep while the topic was hidden or
    # merged); disabled while the topic is hidden, merged or gone.
    status = serializers.ChoiceField(choices=("on", "muted", "disabled"))


class TopicSubtopicMeasureSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)


class TopicSubtopicSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    outcomes = TopicOutcomesSerializer()
    measure = TopicSubtopicMeasureSerializer()
    worse = serializers.BooleanField()


class TopicCrossLensSerializer(serializers.Serializer):
    lens = serializers.CharField()
    topic_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    share = serializers.FloatField()
    usual_share = serializers.FloatField()
    high = serializers.BooleanField()


class TopicSignalSerializer(serializers.Serializer):
    rate = serializers.FloatField()
    project_rate = serializers.FloatField()


class ConcentrationPropertySerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    type = serializers.CharField()
    value_type = serializers.CharField()


class ConcentrationCutSerializer(serializers.Serializer):
    lo = serializers.FloatField(allow_null=True)
    hi = serializers.FloatField(allow_null=True)


class ConcentrationValueSerializer(serializers.Serializer):
    v = serializers.CharField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # the API field is named label, as Field's own
    sessions = serializers.IntegerField()
    # A rate or the measure (measure cards); the share of the value's units
    # that are in this topic (incidence cards).
    value = serializers.FloatField(allow_null=True)
    worse = serializers.BooleanField()
    rest = serializers.FloatField(allow_null=True)
    # Incidence only: every unit in scope with this value.
    all = serializers.IntegerField(allow_null=True)
    is_other = serializers.BooleanField()
    is_unset = serializers.BooleanField()
    cut = ConcentrationCutSerializer(allow_null=True)


class ConcentrationWorstSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    value = serializers.FloatField(allow_null=True)
    rest = serializers.FloatField(allow_null=True)
    sessions = serializers.IntegerField()


class TopicConcentrationCardSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CARD_KINDS)
    property = ConcentrationPropertySerializer()
    answer = serializers.CharField(allow_blank=True)
    values = ConcentrationValueSerializer(many=True)
    worst = ConcentrationWorstSerializer(allow_null=True)
    # An attribute with a value per user, never drawn here: use Split by.
    folded = serializers.BooleanField()
    note = serializers.CharField(allow_null=True)


class TopicCountGoalSerializer(serializers.Serializer):
    now = serializers.FloatField()
    previous = serializers.FloatField(allow_null=True)
    goal = serializers.IntegerField()
    why = serializers.CharField()


class TopicRouteSerializer(serializers.Serializer):
    model = serializers.CharField()
    # Cost a unit now and on the cheaper model, in USD.
    cost = serializers.FloatField()
    routed_cost = serializers.FloatField()
    saving = serializers.FloatField()
    resolution = serializers.FloatField()
    # The units the cheaper model already served, and how many it resolved.
    model_units = serializers.IntegerField()
    model_resolution = serializers.FloatField()
    # Resolution must stay at or above this after routing.
    guard = serializers.FloatField()


# ─── Responses ───────────────────────────────────────────────────────────────
class TopicDetailResultSerializer(serializers.Serializer):
    topic = TopicDetailTopicSerializer()
    lens = TopicLensSerializer()
    unit = serializers.ChoiceField(choices=("sessions", "traces"))
    unit_label = TopicUnitLabelSerializer()
    source = serializers.CharField()  # type: ignore[assignment]  # the API field is named source, as Field's own
    metrics = TopicMetricSerializer(many=True)
    series = TopicSeriesPointSerializer(many=True)
    markers = TopicMarkerSerializer(many=True)
    alert = TopicAlertRefSerializer(allow_null=True)
    subtopics = TopicSubtopicSerializer(many=True)
    cross_lens = TopicCrossLensSerializer(many=True)
    signals = serializers.DictField(child=TopicSignalSerializer())
    concentration = TopicConcentrationCardSerializer(many=True)
    story = serializers.ChoiceField(choices=STORIES)
    # The suggested goal for a rate and why it is there ("the average
    # across all sessions: 84%"); on the falls-short lens the goal is on the
    # units a day instead: {now, previous, goal, why}.
    goal = serializers.FloatField(allow_null=True, required=False)
    goal_why = serializers.CharField(allow_null=True, required=False)
    # Whether the topic is behind where it was, or the project; a healthy one
    # is under its goal too, as a goal is always better than today.
    goal_behind = serializers.BooleanField(allow_null=True, required=False)
    count_goal = TopicCountGoalSerializer(allow_null=True, required=False)
    # How many of the topic's units logged an error. The API field is named
    # errors, as Serializer's own.
    errors = serializers.IntegerField(allow_null=True, required=False)  # type: ignore[assignment]
    # A cheaper model already serving the topic as well, or null.
    route = TopicRouteSerializer(allow_null=True, required=False)
    # True on a head read (part=head): the sections below the number strip
    # are empty until the whole page is read.
    partial = serializers.BooleanField(required=False)  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    # Additive: as the overview's: the last build, a newer one on its way.
    refreshing = serializers.BooleanField(required=False)


class TopicDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicDetailResultSerializer()


class TopicConcentrationResultSerializer(serializers.Serializer):
    card = TopicConcentrationCardSerializer()


class TopicConcentrationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicConcentrationResultSerializer()


class TopicUnitsResultSerializer(serializers.Serializer):
    unit = serializers.ChoiceField(choices=("sessions", "traces"))
    # Newest first, at most `limit`.
    unit_ids = serializers.ListField(child=serializers.CharField())
    truncated = serializers.BooleanField()


class TopicUnitsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicUnitsResultSerializer()
