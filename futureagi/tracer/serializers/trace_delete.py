from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.serializers.public_query import MAX_DELETE_ID_CHARS, MAX_DELETE_IDS


class TraceUiDeleteRequestSerializer(StrictInputSerializer):
    # No max_length here: more than MAX_DELETE_IDS distinct ids is answered
    # with 413 by the view, before anything is deleted.
    trace_ids = serializers.ListField(
        child=serializers.CharField(max_length=MAX_DELETE_ID_CHARS),
        min_length=1,
        help_text=(
            f"Ids of the project's traces to delete (1 to {MAX_DELETE_IDS} "
            "distinct ids; a repeated id counts once)."
        ),
    )
    confirm_count = serializers.IntegerField(
        min_value=1,
        help_text=(
            "The number of distinct trace ids the person confirmed. The request "
            "is refused unless it equals the number of distinct ids sent."
        ),
    )


class TraceUiDeleteResponseSerializer(serializers.Serializer):
    deleted_count = serializers.IntegerField(help_text="Traces deleted by this call.")
    deleted = serializers.ListField(
        child=serializers.CharField(), help_text="Trace ids deleted by this call."
    )
    not_found = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Requested ids that are not live traces of the project (absent, "
            "already deleted or in another project)."
        ),
    )
    failed = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Only on a 207: ids whose ClickHouse tombstones could not be "
            "written; retry with just these ids. Ids in `deleted` are done."
        ),
    )
