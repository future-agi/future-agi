"""Contracts of the public dataset items route (``/tracer/public/v1/``)."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer

MAX_ITEMS = 1000
MAX_TRACE_ID_CHARS = 128
MAX_SPAN_ID_CHARS = 255
MAX_MAPPING_ENTRIES = 200


class PublicDatasetItemMappingSerializer(StrictInputSerializer):
    col_name = serializers.CharField(
        max_length=255, help_text="Name of an existing column of the dataset."
    )
    span_field = serializers.CharField(
        max_length=255,
        required=False,
        help_text=(
            "Span field copied into the column, such as `input` or `output`. "
            "Omitted, the column name is the field."
        ),
    )


class PublicDatasetItemsRequestSerializer(StrictInputSerializer):
    trace_ids = serializers.ListField(
        child=serializers.CharField(max_length=MAX_TRACE_ID_CHARS),
        min_length=1,
        max_length=MAX_ITEMS,
        required=False,
        help_text=(
            f"Ids of the project's traces (1 to {MAX_ITEMS}); each adds a row "
            "from its root span. Send this or `span_ids`, not both."
        ),
    )
    span_ids = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SPAN_ID_CHARS),
        min_length=1,
        max_length=MAX_ITEMS,
        required=False,
        help_text=(
            f"Ids of the project's spans (1 to {MAX_ITEMS}); each adds a row. "
            "Send this or `trace_ids`, not both."
        ),
    )
    mapping = serializers.ListField(
        child=PublicDatasetItemMappingSerializer(),
        min_length=1,
        max_length=MAX_MAPPING_ENTRIES,
        required=False,
        help_text=(
            "Which span field fills which existing column. Omitted, every "
            "column named after a span field (such as `input`) takes that "
            "field and the other columns are left blank."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if ("trace_ids" in attrs) == ("span_ids" in attrs):
            raise serializers.ValidationError(
                "Send exactly one of trace_ids and span_ids."
            )
        return attrs


class PublicDatasetItemsResponseSerializer(serializers.Serializer):
    added = serializers.ListField(
        child=serializers.CharField(),
        help_text="Requested ids that this call added to the dataset.",
    )
    unchanged = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Requested ids that already have an import receipt in this dataset "
            "(from this route or a bounded import); no second row is made."
        ),
    )
    not_found = serializers.ListField(
        child=serializers.CharField(),
        help_text="Requested ids that are not traces or spans of the project.",
    )
    failed = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Only on a 207: requested ids not added because a later part of "
            "the request could not be written; retry with just these ids. Ids "
            "in `added` are done."
        ),
    )
