"""Request and response shapes of the Topics overview reads:

- E07 GET /tracer/topics/overview/   the lens's topics (TopicRows)
- E08 GET /tracer/topics/measures/   the measure catalog
- E09 GET /tracer/topics/changes/    the "Worth your attention" cards

``TopicRowSerializer`` is the one TopicRow shape (CONTRACT §2.7.0); E10's
owner may import it.
"""

import re
from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from tracer.serializers.filters import (
    JsonObjectField,
    SessionFilterListQueryParamField,
)
from tracer.services.topics import measures as topic_measures

DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=92)
SOURCES = ("live", "insights_report")
SORTS = ("sessions", "unresolved", "measure", "change", "name", "position")
_COMPARE = re.compile(r"^(none|prev7|prev30|release:[0-9a-fA-F-]{36})$")
# A public Topics read's relative window: whole days back, "7d".
_RANGE = re.compile(r"^([0-9]{1,2})d$")
UNITS = ("pct", "usd", "ms", "score", "count")
CARD_KINDS = (
    "regression",
    "new",
    "unmet",
    "cost",
    "concentration",
    "silent",
    "grew",
    "fewer",
    "mix_changed",
    "peaks",
    "volume",
    "most_unresolved",
)
CARD_CHIPS = (
    "got_worse",
    "new",
    "no_tool",
    "costs_most",
    "no_errors",
    "concentrated",
    "grew",
    "fewer",
    "worth_a_look",
    # The cheaper-route card on a topic that is not the biggest spend.
    "cheaper",
)
CARD_ACTIONS = ("open_topic", "simulate_fix", "fix_plan", "copy_request", "ask")


# ── Requests ────────────────────────────────────────────────────────────────
class TopicScopeQueryMixin(serializers.Serializer):
    """What every overview read is scoped by: the project, the lens, the
    window (the last 7 days when left out; at most 92), the compare, the
    measure and the hub filters (Observe wire format, URL-encoded JSON)."""

    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64, required=False, default="want")
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    compare = serializers.CharField(max_length=48, required=False, default="prev7")
    measure = serializers.CharField(max_length=220, required=False)
    filters = SessionFilterListQueryParamField(required=False)

    def validate_compare(self, value):
        if not _COMPARE.match(value):
            raise serializers.ValidationError(
                "Compare with none, prev7, prev30 or a release."
            )
        return value.lower()

    def validate_measure(self, value):
        try:
            return topic_measures.parse_id(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate(self, attrs):
        attrs = super().validate(attrs)
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError({"start": "Start must be before end."})
        if end - start > MAX_WINDOW:
            raise serializers.ValidationError(
                {"start": "Choose a window of 92 days or less."}
            )
        attrs["start"], attrs["end"] = start, end
        attrs["filters"] = list(attrs.get("filters") or [])
        attrs.setdefault("measure", topic_measures.default_for(attrs["lens"]))
        return attrs


class TopicOverviewQuerySerializer(TopicScopeQueryMixin):
    sort = serializers.ChoiceField(choices=SORTS, required=False)
    source = serializers.ChoiceField(choices=SOURCES, required=False, default="live")  # type: ignore[assignment]  # the API field is named source, as Field's own
    run_id = serializers.UUIDField(required=False)
    with_why = serializers.BooleanField(required=False, default=False)
    # Each topic's measure a day too (its measure_daily, the Over time
    # view's line); without it the trend counts sessions a day alone.
    daily_measure = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("source") == "insights_report" and not attrs.get("run_id"):
            raise serializers.ValidationError({"run_id": "Choose the report run."})
        return attrs


class TopicsApiQuerySerializer(TopicScopeQueryMixin):
    """GET /tracer/v1/projects/<project_id>/topics/: the Topics list as
    JSON for your own code, signed with an API key pair. The project is in
    the path. ``range`` (``7d``, ``30d``, up to ``92d``) reads that many days
    back from the next whole hour, as the Topics page does, so the same
    command reads the latest list whenever it runs; without one, ``start``
    and ``end`` read a fixed window (the last 7 days when left out)."""

    project_id = None  # type: ignore[assignment]  # the project is in the path
    range = serializers.CharField(max_length=4, required=False)
    sort = serializers.ChoiceField(choices=SORTS, required=False)

    def validate_range(self, value):
        found = _RANGE.match(value.strip().lower())
        days = int(found.group(1)) if found else 0
        if not 1 <= days <= MAX_WINDOW.days:
            raise serializers.ValidationError(
                f"Use a range of 1d to {MAX_WINDOW.days}d, such as 7d."
            )
        return timedelta(days=days)

    def validate(self, attrs):
        span = attrs.pop("range", None)
        if span is not None:
            now = timezone.now()
            end = now.replace(minute=0, second=0, microsecond=0)
            if end < now:
                end += timedelta(hours=1)
            attrs["start"], attrs["end"] = end - span, end
        return super().validate(attrs)


class TopicMeasuresQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64, required=False, default="want")


class TopicChangesQuerySerializer(TopicScopeQueryMixin):
    pass


# ── Shared response pieces ──────────────────────────────────────────────────
class TopicUnitLabelSerializer(serializers.Serializer):
    class Meta:
        ref_name = "OverviewTopicUnitLabel"

    one = serializers.CharField()
    many = serializers.CharField()  # type: ignore[assignment]  # the API field is named many, as BaseSerializer's own


class TopicMeasureHeaderSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    unit = serializers.ChoiceField(choices=UNITS)
    higher_is_better = serializers.BooleanField()


class TopicMarkerSerializer(serializers.Serializer):
    class Meta:
        ref_name = "OverviewTopicMarker"

    id = serializers.CharField()
    name = serializers.CharField()
    at = serializers.DateTimeField()


class TopicCompareSerializer(serializers.Serializer):
    mode = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    start = serializers.DateTimeField(allow_null=True)
    end = serializers.DateTimeField(allow_null=True)
    marker = TopicMarkerSerializer(allow_null=True)
    # Previous 30 days set against a shorter window, when its 30 days hold
    # data on fewer of them: how many (counts are scaled by those days).
    days_with_data = serializers.IntegerField(required=False)


class TopicWhyRefSerializer(serializers.Serializer):
    class Meta:
        ref_name = "OverviewTopicWhyRef"

    explanation_id = serializers.CharField(allow_null=True)
    cause = serializers.CharField(allow_null=True, allow_blank=True)
    confidence = serializers.CharField(allow_null=True)
    clickable = serializers.BooleanField()
    create = JsonObjectField(allow_null=True, required=False)  # type: ignore[assignment]  # the API field is named create, as BaseSerializer's own method
    # Additive: the parts of a change lane left unchecked, as the why lookup
    # names them ("speech").
    unchecked = serializers.ListField(child=serializers.CharField(), required=False)
    # Additive: the change lanes that could not be read ("prompt").
    unread = serializers.ListField(child=serializers.CharField(), required=False)


class TopicOutcomesSerializer(serializers.Serializer):
    class Meta:
        ref_name = "OverviewTopicOutcomes"

    resolved = serializers.IntegerField()
    partial = serializers.IntegerField()  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    escalated = serializers.IntegerField()
    unresolved = serializers.IntegerField()
    unclear = serializers.IntegerField(required=False)


class TopicFeelingsSerializer(serializers.Serializer):
    satisfied = serializers.IntegerField()
    neutral = serializers.IntegerField()
    confused = serializers.IntegerField()
    frustrated = serializers.IntegerField()


class TopicRowMeasureSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    previous = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)
    q = serializers.FloatField(allow_null=True)
    significant = serializers.BooleanField()


class TopicCostSerializer(serializers.Serializer):
    class Meta:
        ref_name = "OverviewTopicCost"

    total_usd = serializers.FloatField()
    per_session_usd = serializers.FloatField()


class TopicSparkPointSerializer(serializers.Serializer):
    date = serializers.CharField()
    value = serializers.FloatField(allow_null=True)


class TopicMeasurePointSerializer(TopicSparkPointSerializer):
    # How many of the day's sessions the value was read from: the scored ones
    # for an eval.
    readings = serializers.IntegerField(allow_null=True, required=False)


class TopicSortingSerializer(serializers.Serializer):
    class Meta:
        ref_name = "OverviewTopicSorting"

    done = serializers.IntegerField()
    total = serializers.IntegerField()
    pct = serializers.FloatField()


class TopicSilentSerializer(serializers.Serializer):
    """The signal that makes a topic a silent failure, with its rate and the
    lens's, for the Few errors chip's words."""

    class Meta:
        ref_name = "OverviewTopicSilent"

    signal = serializers.CharField()
    rate = serializers.FloatField()
    project_rate = serializers.FloatField()


class TopicRowSerializer(serializers.Serializer):
    """One topic in any list of topics (CONTRACT §2.7.0)."""

    id = serializers.CharField()
    name = serializers.CharField()
    lens = serializers.CharField()
    parent_id = serializers.CharField(allow_null=True)
    status = serializers.CharField()
    origin = serializers.CharField()
    sessions = serializers.IntegerField()
    share = serializers.FloatField()
    users = serializers.IntegerField(allow_null=True)
    outcomes = TopicOutcomesSerializer(allow_null=True)
    feelings = TopicFeelingsSerializer(allow_null=True)
    measure = TopicRowMeasureSerializer()
    cost = TopicCostSerializer(allow_null=True)
    sparkline = TopicSparkPointSerializer(many=True)
    chips = serializers.ListField(child=serializers.CharField(), max_length=2)
    # Why the Few errors chip shows; null where it doesn't.
    silent = TopicSilentSerializer(required=False, allow_null=True)
    has_children = serializers.BooleanField()
    position = serializers.IntegerField(allow_null=True)
    sorting = TopicSortingSerializer(allow_null=True)
    why = TopicWhyRefSerializer(allow_null=True)
    description = serializers.CharField(required=False, allow_blank=True)
    first_seen_at = serializers.CharField(required=False, allow_null=True)
    # The measure a day over the sparkline's 14 days (null on a day with no
    # reading).
    measure_daily = TopicMeasurePointSerializer(many=True, required=False)
    # The release the topic is clearly worse on over those 14 days, by the
    # release attribution rule, which its Over time card draws; only a read
    # that draws the measure a day has it.
    release = TopicMarkerSerializer(allow_null=True, required=False)


# ── E07 ─────────────────────────────────────────────────────────────────────
class TopicSampleSerializer(serializers.Serializer):
    n = serializers.IntegerField()
    as_of = serializers.DateTimeField(allow_null=True)
    report_id = serializers.CharField()
    run_id = serializers.CharField()


class TopicOtherSerializer(serializers.Serializer):
    """The sessions in no listed topic, as a row beside the topics: with no
    problem, on Where AI falls short, they are ``no_problem`` instead, and with
    no feeling shown, on How users feel, ``no_feeling``. How they ended, felt
    and measured is null where it isn't known (those two, a report's
    sample)."""

    sessions = serializers.IntegerField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    share = serializers.FloatField()
    users = serializers.IntegerField(allow_null=True)
    outcomes = TopicOutcomesSerializer(allow_null=True)
    feelings = TopicFeelingsSerializer(allow_null=True)
    measure = TopicRowMeasureSerializer(allow_null=True)
    cost = TopicCostSerializer(allow_null=True)


class TopicNoProblemSerializer(serializers.Serializer):
    sessions = serializers.IntegerField()
    share = serializers.FloatField()


class TopicNoFeelingSerializer(serializers.Serializer):
    sessions = serializers.IntegerField()
    share = serializers.FloatField()


class TopicTotalsMeasureSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    previous = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)


class TopicTotalsSerializer(serializers.Serializer):
    sessions = serializers.IntegerField()
    matched_sessions = serializers.IntegerField()
    measure = TopicTotalsMeasureSerializer()


class TopicOverviewSerializer(serializers.Serializer):
    lens = serializers.CharField()
    taxonomy_version = serializers.IntegerField(allow_null=True)
    source = serializers.ChoiceField(choices=SOURCES)  # type: ignore[assignment]  # the API field is named source, as Field's own
    sample = TopicSampleSerializer(allow_null=True)
    unit = serializers.CharField()
    unit_label = TopicUnitLabelSerializer()
    measure = TopicMeasureHeaderSerializer()
    compare = TopicCompareSerializer()
    topics = TopicRowSerializer(many=True)
    other = TopicOtherSerializer()
    no_problem = TopicNoProblemSerializer(allow_null=True)
    # How users feel: the sessions in no topic whose user showed no feeling.
    # Left out of a copy kept from before the field was there.
    no_feeling = TopicNoFeelingSerializer(allow_null=True, required=False)
    feelings = TopicFeelingsSerializer(allow_null=True)
    totals = TopicTotalsSerializer()
    filters_note = serializers.CharField(allow_null=True, allow_blank=True)
    sorting = TopicSortingSerializer(allow_null=True)
    updated_at = serializers.DateTimeField(allow_null=True)
    # Additive: this is the last build, answered while a newer one is being
    # built: read again in a few seconds, the newer one answers. Left out of
    # any other answer.
    refreshing = serializers.BooleanField(required=False)


class TopicOverviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicOverviewSerializer()


# ── E08 ─────────────────────────────────────────────────────────────────────
class TopicMeasureItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    unit = serializers.ChoiceField(choices=UNITS)
    higher_is_better = serializers.BooleanField()
    hint = serializers.CharField(allow_null=True, allow_blank=True)
    default = serializers.BooleanField()


class TopicMeasureGroupSerializer(serializers.Serializer):
    id = serializers.ChoiceField(
        choices=[group["id"] for group in topic_measures.MEASURE_GROUPS]
    )
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    items = TopicMeasureItemSerializer(many=True)


class TopicMeasuresSerializer(serializers.Serializer):
    default = serializers.CharField()
    caption = serializers.CharField()
    groups = TopicMeasureGroupSerializer(many=True)


class TopicMeasuresResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicMeasuresSerializer()


# ── E09 ─────────────────────────────────────────────────────────────────────
class TopicCardValueSerializer(serializers.Serializer):
    now = serializers.FloatField(allow_null=True)
    before = serializers.FloatField(allow_null=True)
    unit = serializers.ChoiceField(choices=UNITS)
    delta = serializers.FloatField(allow_null=True)


class TopicCardPointSerializer(serializers.Serializer):
    date = serializers.CharField()
    value = serializers.FloatField(allow_null=True)
    sessions = serializers.IntegerField(allow_null=True)


class TopicCardActionSerializer(serializers.Serializer):
    id = serializers.ChoiceField(choices=CARD_ACTIONS)
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own


class TopicChangeCardSerializer(serializers.Serializer):
    id = serializers.CharField()
    kind = serializers.ChoiceField(choices=CARD_KINDS)
    topic_id = serializers.CharField()
    title = serializers.CharField()
    tooltip = serializers.CharField(allow_blank=True)
    value = TopicCardValueSerializer()
    goal = serializers.FloatField(allow_null=True)
    # Why the goal is where it is ("the average across all sessions: 84%"),
    # or null with no goal.
    goal_why = serializers.CharField(allow_null=True, required=False)
    chip = serializers.ChoiceField(choices=CARD_CHIPS)
    series = TopicCardPointSerializer(many=True)
    marker = TopicMarkerSerializer(allow_null=True)
    action = TopicCardActionSerializer()
    why = TopicWhyRefSerializer(allow_null=True)
    filtered_note = serializers.CharField(allow_null=True, allow_blank=True)


class TopicChangesSerializer(serializers.Serializer):
    hero_id = serializers.CharField(allow_null=True)
    cards = TopicChangeCardSerializer(many=True)
    # Additive: as the overview's: the last build, a newer one on its way.
    refreshing = serializers.BooleanField(required=False)


class TopicChangesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicChangesSerializer()
