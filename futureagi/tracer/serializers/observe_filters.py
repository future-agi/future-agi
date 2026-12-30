"""Request and response contracts for the Observe filter panel's live counts.

POST /tracer/observe/filter-count/         how many rows the panel's filters
                                           keep, of the rows in the date range
POST /tracer/observe/filter-value-counts/  how many rows each listed value keeps
                                           when it is the only filter

The views live in ``tracer.views.observe_filters``. These serializers are the
runtime validators and the source of the generated API contract.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from tracer.serializers.filters import FilterListField, SessionFilterListField

UNITS = ("traces", "spans", "sessions", "users")
DEFAULT_RANGE_DAYS = 7
MAX_RANGE_DAYS = 400
MAX_VALUES = 100
MAX_VALUE_CHARS = 4096
PROPERTY_TYPES = (
    "string",
    "number",
    "boolean",
    "array",
    "map",
    "date",
    "categorical",
    "thumbs",
    "text",
    "annotator",
)
PROPERTY_COL_TYPES = ("SYSTEM_METRIC", "SPAN_ATTRIBUTE", "EVAL_METRIC", "ANNOTATION")
VALUE_FILTER_OPS = ("in", "equals", "contains")


def resolve_window(attrs: dict) -> dict:
    """Fill the date range (end defaults to now, start to a week before it)
    and refuse one the lists would refuse."""
    end = attrs.get("end") or timezone.now()
    start = attrs.get("start") or end - timedelta(days=DEFAULT_RANGE_DAYS)
    if start > end:
        raise serializers.ValidationError("The date range ends before it starts.")
    if end - start > timedelta(days=MAX_RANGE_DAYS):
        raise serializers.ValidationError("Pick a range of a year or less.")
    attrs["start"] = start
    attrs["end"] = end
    return attrs


def refuse_users_filters(filters: list[dict]) -> None:
    """The Users list refuses some system fields; a count of users does too,
    with the same sentence the Ask page uses."""
    from tracer.services import instant_eval_users as users_service
    from tracer.services.user_filter_capabilities import (
        validate_users_filter_capabilities,
    )

    validate_users_filter_capabilities(filters)
    if refused := users_service.unsupported_filter_message(filters):
        raise serializers.ValidationError(refused)


class ObserveFilterCountRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    unit = serializers.ChoiceField(choices=UNITS)
    # The panel's filters in the Observe wire format, without the date window
    # (a created_at/start_time "between" item sent here is replaced by
    # start/end).
    filters = SessionFilterListField(required=False, default=list)
    start = serializers.DateTimeField(required=False, allow_null=True)
    end = serializers.DateTimeField(required=False, allow_null=True)

    def get_fields(self):
        fields = super().get_fields()
        initial = getattr(self, "initial_data", None)
        if isinstance(initial, Mapping) and initial.get("unit") == "users":
            fields["filters"] = FilterListField(required=False, default=list)
        return fields

    def validate(self, attrs):
        attrs = resolve_window(super().validate(attrs))
        if attrs["unit"] == "users":
            refuse_users_filters(list(attrs.get("filters") or []))
        return attrs


class ObserveFilterCountResultSerializer(serializers.Serializer):
    # Rows the filters keep, in the date range.
    matched = serializers.IntegerField()
    # Rows in the date range with no filter.
    total = serializers.IntegerField()
    # True when either count is still a lower bound (a Users count that ran
    # out of time): the panel shows "1,204+".
    lower_bound = serializers.BooleanField(required=False)


class ObserveFilterCountResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ObserveFilterCountResultSerializer()


class ObserveFilterPropertySerializer(serializers.Serializer):
    """The property a value picker lists. Exactly one of ``column_id`` (a
    system, eval or annotation column) and ``attribute_key`` (a span
    attribute). The optional wire hints are what the panel itself would send
    for that property; the server fills them when they are missing."""

    column_id = serializers.CharField(
        max_length=512, required=False, allow_null=True, allow_blank=True
    )
    attribute_key = serializers.CharField(
        max_length=512, required=False, allow_null=True, allow_blank=True
    )
    type = serializers.ChoiceField(
        choices=PROPERTY_TYPES, required=False, default="string"
    )
    col_type = serializers.ChoiceField(
        choices=PROPERTY_COL_TYPES, required=False, allow_null=True
    )
    property_id = serializers.CharField(
        max_length=512, required=False, allow_null=True, allow_blank=True
    )
    filter_type = serializers.CharField(
        max_length=32, required=False, allow_null=True, allow_blank=True
    )
    filter_op = serializers.ChoiceField(
        choices=VALUE_FILTER_OPS, required=False, allow_null=True
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        column = (attrs.get("column_id") or "").strip()
        key = (attrs.get("attribute_key") or "").strip()
        if bool(column) == bool(key):
            raise serializers.ValidationError(
                "Send exactly one of column_id and attribute_key."
            )
        attrs["column_id"] = column or None
        attrs["attribute_key"] = key or None
        return attrs


class ObserveFilterValueCountsRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    unit = serializers.ChoiceField(choices=UNITS)
    property = ObserveFilterPropertySerializer()
    values = serializers.ListField(
        child=serializers.CharField(max_length=MAX_VALUE_CHARS, trim_whitespace=False),
        min_length=1,
        max_length=MAX_VALUES,
    )
    start = serializers.DateTimeField(required=False, allow_null=True)
    end = serializers.DateTimeField(required=False, allow_null=True)

    def validate(self, attrs):
        return resolve_window(super().validate(attrs))


class ObserveFilterValueCountsResultSerializer(serializers.Serializer):
    # Rows each value keeps when it is the only filter. A value missing here
    # was not counted in time; the panel shows no number for it.
    counts = serializers.DictField(child=serializers.IntegerField())


class ObserveFilterValueCountsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ObserveFilterValueCountsResultSerializer()
