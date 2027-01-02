"""Request and response shapes of the Topics Explore read (E19):
GET /tracer/topics/explore/<view>/."""

import json
import re
from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from tracer.serializers.filters import (
    JsonObjectField,
    JsonObjectQueryParamField,
    SessionFilterListQueryParamField,
)
from tracer.services.topics.explore import STATES, TONES, VIEWS

SOURCES = ("live", "insights_report")
SIGNALS = ("reasked", "corrected", "left_mid", "asked_human")
PROPERTY_TYPES = ("system", "attribute", "eval", "annotation")
VALUE_TYPES = ("string", "number", "bool")
MAX_ATTRIBUTES = 12
MAX_KEY_LENGTH = 200
DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=92)
_COMPARE = re.compile(r"^(none|prev7|prev30|release:[0-9a-fA-F-]{36})$")
_MEASURE = re.compile(r"^([a-z][a-z0-9_]{1,63}|eval:[0-9a-fA-F-]{36}|attr:\S{1,200})$")
ATTRIBUTES_REFUSED = "Send attributes as a JSON list of up to 12 keys."
SPLIT_REFUSED = "Send split as a property with its key, type and value type."


class TopicExploreQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64, required=False, default="want")
    # The window; the last 7 days when left out.
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    compare = serializers.CharField(max_length=48, required=False, default="prev7")
    measure = serializers.CharField(max_length=220, required=False)
    # The hub filters, in the Observe wire format (URL-encoded JSON).
    filters = SessionFilterListQueryParamField(required=False)
    topic_id = serializers.UUIDField(required=False)
    source = serializers.ChoiceField(choices=SOURCES, required=False, default="live")  # type: ignore[assignment]  # the API field is named source, as Field's own
    run_id = serializers.UUIDField(required=False)
    # What users did, for "Struggles with few errors".
    signal = serializers.ChoiceField(choices=SIGNALS, required=False)
    eval_id = serializers.UUIDField(required=False)
    # The attributes "Who is hit hardest" compares, as a JSON list of keys.
    attributes = serializers.CharField(max_length=4000, required=False)
    # The Split by property (JSON), for "Who is hit hardest".
    split = JsonObjectQueryParamField(required=False)
    grid = serializers.BooleanField(required=False, default=False)

    def validate_compare(self, value):
        if not _COMPARE.match(value):
            raise serializers.ValidationError(
                "Compare with none, prev7, prev30 or a release."
            )
        return value

    def validate_measure(self, value):
        if not _MEASURE.match(value):
            raise serializers.ValidationError("Choose a measure of this project.")
        return value

    def validate_attributes(self, value):
        try:
            keys = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise serializers.ValidationError(ATTRIBUTES_REFUSED) from exc
        if (
            not isinstance(keys, list)
            or len(keys) > MAX_ATTRIBUTES
            or not all(
                isinstance(key, str) and key.strip() and len(key) <= MAX_KEY_LENGTH
                for key in keys
            )
            or len(set(keys)) != len(keys)
        ):
            raise serializers.ValidationError(ATTRIBUTES_REFUSED)
        return keys

    def validate_split(self, value):
        if not value:
            return None
        key = value.get("key")
        label = value.get("label")
        if (
            not isinstance(key, str)
            or not key.strip()
            or len(key) > MAX_KEY_LENGTH
            or value.get("type") not in PROPERTY_TYPES
            or value.get("value_type") not in VALUE_TYPES
            or (label is not None and not isinstance(label, str))
        ):
            raise serializers.ValidationError(SPLIT_REFUSED)
        split = {"key": key, "type": value["type"], "value_type": value["value_type"]}
        if label:
            split["label"] = label[:MAX_KEY_LENGTH]
        return split

    def validate(self, attrs):
        if attrs.get("source") == "insights_report" and not attrs.get("run_id"):
            raise serializers.ValidationError({"run_id": "Choose the report run."})
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError({"start": "Start must be before end."})
        if end - start > MAX_WINDOW:
            raise serializers.ValidationError(
                {"start": "Choose a window of 92 days or less."}
            )
        attrs["start"], attrs["end"] = start, end
        return attrs


class TopicExploreAnswerSerializer(serializers.Serializer):
    text = serializers.CharField(allow_blank=True)
    value = serializers.FloatField(allow_null=True)
    tone = serializers.ChoiceField(choices=TONES)


class TopicExploreResultSerializer(serializers.Serializer):
    view = serializers.ChoiceField(choices=VIEWS)
    lens = serializers.CharField()
    title = serializers.CharField()
    scope_tag = serializers.CharField(allow_blank=True)
    # The numbers-first answer line, or null when there is nothing to say.
    answer = TopicExploreAnswerSerializer(allow_null=True)
    state = serializers.ChoiceField(choices=STATES)
    note = serializers.CharField(allow_null=True, allow_blank=True)
    sorting_note = serializers.CharField(allow_null=True, allow_blank=True)
    # Per-view rows and extras; their shapes are listed per view in E19.
    items = serializers.ListField(child=JsonObjectField())
    extra = JsonObjectField()


class TopicExploreResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicExploreResultSerializer()
