"""Requests and responses of the Why entry points: the lookup that says
whether a number that moved has an explanation to open (E46, POST
/tracer/why/lookup/) and the week's change summary (E47, GET
/tracer/why/changes-summary/)."""

import re
import uuid
from datetime import UTC, datetime, timedelta

from rest_framework import serializers

from tracer.services.clickhouse.v2.query_builders.why_series import SYSTEM_METRICS
from tracer.services.why.collectors.model import SPEECH_PART
from tracer.services.why.lanes import LANES
from tracer.services.why.lookup import (
    CONFIDENCES,
    DIRECTIONS,
    EVAL_METRIC,
    MAX_QUERIES,
    MAX_WINDOW,
    METRIC_TYPES,
    SYSTEM_METRIC,
)

# A Topics measure id: a built-in one ("latency_p95"), an eval's pass rate,
# or an attribute, with the characters Topics' own measure ids allow.
TOPIC_MEASURE_ID = re.compile(
    r"^(eval:[0-9A-Fa-f-]{36}|attr:[A-Za-z0-9_.:/ \-]{1,123}|[a-z][a-z0-9_]{1,39})$"
)
# The change summary reads at most as long a window as the events API.
MAX_SUMMARY_WINDOW = timedelta(days=31)
EARLIEST_START = datetime(2000, 1, 1, tzinfo=UTC)
LATEST_END_AHEAD = timedelta(days=1)


def _check_ends(data):
    if data["end"] <= data["start"]:
        raise serializers.ValidationError({"end": "Must be after start."})
    if data["start"] < EARLIEST_START:
        raise serializers.ValidationError({"start": "Must be in 2000 or later."})
    if data["end"] > datetime.now(UTC) + LATEST_END_AHEAD:
        raise serializers.ValidationError({"end": "Must be at most a day ahead."})


class WhyEntryMetricSerializer(serializers.Serializer):
    """What moved: a Topics measure, a system metric or an eval."""

    type = serializers.ChoiceField(choices=list(METRIC_TYPES))
    # A measure id, a system metric name, or an eval config id.
    id = serializers.CharField(max_length=128)

    def validate(self, data):
        kind, value = data["type"], data["id"]
        if kind == SYSTEM_METRIC:
            if value not in SYSTEM_METRICS:
                raise serializers.ValidationError({"id": "Unknown system metric."})
        elif kind == EVAL_METRIC:
            try:
                value = str(uuid.UUID(value))
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"id": "Must be an eval config id."}
                ) from exc
        elif not TOPIC_MEASURE_ID.match(value):
            raise serializers.ValidationError({"id": "Unknown measure."})
        return {"type": kind, "id": value}


class WhyLookupQuerySerializer(serializers.Serializer):
    # The caller's name for the answer; unique within a request.
    key = serializers.CharField(max_length=64)
    metric = WhyEntryMetricSerializer()
    # A topic of the project; none for the whole project. Any other id (a
    # report's category id on the bridge) is answered not clickable rather
    # than refused, so one such row never fails the batch.
    topic_id = serializers.CharField(
        max_length=128, required=False, allow_null=True, allow_blank=True
    )
    lens = serializers.CharField(
        max_length=64, required=False, allow_null=True, allow_blank=True
    )
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    # A topic new this window: without its own explanation, the overall one
    # of new kinds of requests names it.
    new_topic = serializers.BooleanField(default=False)

    def validate(self, data):
        _check_ends(data)
        # A longer window (the hub's past 3 months) is read as its last six
        # weeks rather than refused.
        if data["end"] - data["start"] > MAX_WINDOW:
            data["start"] = data["end"] - MAX_WINDOW
        data["topic_id"] = data.get("topic_id") or None
        data["lens"] = data.get("lens") or None
        return data


class WhyLookupRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    queries = WhyLookupQuerySerializer(  # type: ignore[call-arg]  # forwarded to ListSerializer; stubs omit it
        many=True, min_length=1, max_length=MAX_QUERIES
    )

    def validate_queries(self, value):
        keys = [query["key"] for query in value]
        if len(set(keys)) != len(keys):
            raise serializers.ValidationError("Use each key once.")
        return value


class UncheckedPartsField(serializers.ListField):
    """The parts of a lane an events read left unchecked, as the events API
    names them."""

    child = serializers.ChoiceField(choices=[SPEECH_PART])


class WhyRefSerializer(serializers.Serializer):
    # A saved explanation that covers the move, or null.
    explanation_id = serializers.UUIDField(allow_null=True)
    # The cause in a few words ("Prompt v2.4"), or null.
    cause = serializers.CharField(allow_null=True)
    confidence = serializers.ChoiceField(choices=list(CONFIDENCES), allow_null=True)
    direction = serializers.ChoiceField(choices=list(DIRECTIONS), allow_null=True)
    # A saved explanation covers it, or a change fits it by timing.
    clickable = serializers.BooleanField()
    # The body that starts an explanation of it (E51), when none is saved.
    create = serializers.JSONField(allow_null=True)  # type: ignore[assignment]  # the API field is named create, as Serializer's own method
    # How many changes fit the move by timing (0 with a saved explanation).
    fits = serializers.IntegerField(min_value=0)
    # The parts of a lane that count leaves out, as the events read names
    # them ("speech"): their read ran out of budget.
    unchecked = UncheckedPartsField()
    # The lanes that count leaves out, as they could not be read just now:
    # every lane an events read covers when the whole read failed.
    unread = serializers.ListField(child=serializers.ChoiceField(choices=list(LANES)))


class WhyLookupResultSerializer(serializers.Serializer):
    results = serializers.DictField(child=WhyRefSerializer())


class WhyLookupResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyLookupResultSerializer()


class WhyChangesSummaryQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    # When this person last opened the change list; changes after it are new.
    seen_at = serializers.DateTimeField(required=False, allow_null=True)
    # Also read which of the changes listed moved a number.
    include_events = serializers.BooleanField(required=False, default=False)

    def validate(self, data):
        _check_ends(data)
        if data["end"] - data["start"] > MAX_SUMMARY_WINDOW:
            raise serializers.ValidationError({"start": "The window is too long."})
        return data


class WhyChangeEventSerializer(serializers.Serializer):
    id = serializers.CharField()
    kind = serializers.ChoiceField(choices=list(LANES))
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # the API field is named label, as Field's own
    at = serializers.DateTimeField()
    origin = serializers.CharField(allow_blank=True)
    # The model a new one took the place of, or "". Additive.
    replaces = serializers.CharField(allow_blank=True, required=False)
    # With include_events only: named as a cause or a part by a saved
    # explanation, or fitting the move of Topics' overall resolution.
    moved = serializers.BooleanField(required=False)
    explanation_id = serializers.UUIDField(allow_null=True, required=False)


class WhyChangesSummarySerializer(serializers.Serializer):
    # The changes a saved explanation names as what moved a number.
    changes = serializers.IntegerField(min_value=0)
    # The numbers that moved.
    moved = serializers.IntegerField(min_value=0)
    # Of ``changes``, the ones a visit at ``seen_at`` could not show: landed
    # since, or first named by an explanation that finished since.
    new_since_last_visit = serializers.IntegerField(min_value=0)
    # "2 changes"
    text = serializers.CharField()
    # "2 changes moved a number · 7 detected", and "· speech changes not
    # checked" when the count leaves them out.
    tooltip = serializers.CharField()
    unchecked = UncheckedPartsField()
    # Every change detected, the ones that moved nothing too.
    events = WhyChangeEventSerializer(many=True, required=False)


class WhyChangesSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyChangesSummarySerializer()
