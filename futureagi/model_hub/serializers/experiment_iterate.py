"""Strict wire contracts for prompt iterations and durable editor drafts."""

import math
import re

from rest_framework import serializers

from tracer.serializers.filters import StrictInputSerializer


class IterateModelSerializer(StrictInputSerializer):
    id = serializers.CharField(required=False, max_length=2000)
    temperature = serializers.FloatField(required=False, min_value=0, max_value=2)
    maxTokens = serializers.IntegerField(required=False, min_value=1)

    def validate_temperature(self, value):
        if not math.isfinite(value):
            raise serializers.ValidationError("Temperature must be finite.")
        return value


class IterateDraftSerializer(StrictInputSerializer):
    scope = serializers.ChoiceField(choices=["all", "rows", "failed"], required=False)
    rows = serializers.ListField(child=serializers.UUIDField(), required=False)
    messages = serializers.ListField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False),
        required=False,
    )
    model = IterateModelSerializer(required=False)
    trials = serializers.IntegerField(min_value=1, max_value=3, required=False)
    carryOver = serializers.BooleanField(required=False)
    quickTest = serializers.BooleanField(required=False)
    tab = serializers.ChoiceField(
        choices=["prompt", "model", "agent", "code"], required=False
    )


class IterateSessionRequestSerializer(StrictInputSerializer):
    draft = IterateDraftSerializer()


class IterateScopeSerializer(StrictInputSerializer):
    type = serializers.ChoiceField(choices=["all", "rows", "failed"])
    row_ids = serializers.ListField(child=serializers.UUIDField(), required=False)

    def validate(self, data):
        if data["type"] == "all" and "row_ids" in data:
            raise serializers.ValidationError("All rows cannot include row_ids.")
        if data["type"] != "all" and not data.get("row_ids"):
            raise serializers.ValidationError("Select at least one row.")
        return data


class IterateChangeSerializer(StrictInputSerializer):
    axis = serializers.ChoiceField(choices=["prompt", "model", "params"])
    field = serializers.CharField()
    value = serializers.JSONField()

    def validate(self, data):
        axis, field, value = data["axis"], data["field"], data["value"]
        valid = False
        if axis == "prompt":
            valid = bool(re.fullmatch(r"messages\.[0-9]+", field)) and isinstance(
                value, str
            )
        elif axis == "model":
            valid = (
                field == "id"
                and isinstance(value, str)
                and bool(value.strip())
                and len(value) <= 2000
            )
        elif field == "temperature":
            valid = (
                type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 2
            )
        elif field == "max_tokens":
            valid = type(value) is int and value >= 1
        if not valid:
            raise serializers.ValidationError(
                "Unsupported or invalid iteration change."
            )
        return data


class IterateRequestSerializer(StrictInputSerializer):
    parent_run_id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=["iteration"])
    scope = IterateScopeSerializer()
    trials = serializers.IntegerField(min_value=1, max_value=3)
    carry_over = serializers.BooleanField()
    changes = IterateChangeSerializer(many=True)

    def validate(self, data):
        if data["trials"] != 1:
            raise serializers.ValidationError(
                "The native runner currently supports one trial."
            )
        if data["carry_over"] and data["scope"]["type"] != "all":
            raise serializers.ValidationError(
                "Carrying unselected results into a new run is not supported."
            )
        return data


class IterateResultSerializer(serializers.Serializer):
    experiment_id = serializers.UUIDField()
    run_id = serializers.UUIDField()


class IterateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = IterateResultSerializer()


class IterateSessionResultSerializer(IterateResultSerializer):
    draft = IterateDraftSerializer()


class IterateSessionResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = IterateSessionResultSerializer()
