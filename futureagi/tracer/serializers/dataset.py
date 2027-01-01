from rest_framework import serializers

from model_hub.models.develop_dataset import Dataset
from tracer.serializers.topics_assignments import TOPIC_PARAM_CHARS
from tracer.serializers.topics_loop import TopicSourceSerializer

# Sessions one add_to_new_dataset request may name.
MAX_DATASET_SESSION_IDS = 500


def _check_list_topic(attrs: dict) -> None:
    """``list_topic`` only narrows a filtered select-all of traces: without
    ``filters`` the legacy whole-project select-all would ignore it."""
    if "list_topic" not in attrs:
        return
    if (
        not attrs.get("select_all")
        or "filters" not in attrs
        or "trace_ids" not in attrs
        or "span_ids" in attrs
        or "session_ids" in attrs
    ):
        raise serializers.ValidationError(
            {
                "list_topic": (
                    "Send the list's topic only with select all, its filters "
                    "and trace ids."
                )
            }
        )


class ObserveDatasetSerializer(serializers.ModelSerializer):
    organization = serializers.PrimaryKeyRelatedField(read_only=True)
    user = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Dataset
        fields = ["id", "name", "organization", "model_type", "source", "user"]
        read_only_fields = ["model_type", "source"]


def _require_project_for_select_all(attrs: dict) -> None:
    # The select-all resolver is per project; without one it finds no rows.
    if attrs.get("select_all") and not attrs.get("project"):
        raise serializers.ValidationError(
            {"project": "Send the project with select all."}
        )


class AddToNewDatasetObserveSerializer(serializers.Serializer):
    span_ids = serializers.ListField(child=serializers.CharField(), required=False)
    trace_ids = serializers.ListField(child=serializers.UUIDField(), required=False)
    session_ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=MAX_DATASET_SESSION_IDS,
    )
    mapping_config = serializers.ListField(child=serializers.DictField(), required=True)
    new_dataset_name = serializers.CharField(required=True)
    select_all = serializers.BooleanField(required=False)
    bulk_sync = serializers.BooleanField(required=False, default=False)
    source_kind = serializers.ChoiceField(
        choices=["trace", "span", "session"], required=False
    )
    # With select_all: the grid's list filters (time window included). The
    # server resolves exactly the rows the grid counted, minus the ids sent
    # as exclusions. Omitted means the legacy whole-project select-all.
    filters = serializers.ListField(child=serializers.DictField(), required=False)
    # A trace/span/session belongs to a project, so the view derives `project`
    # when the client doesn't send one. Required for `select_all` (it's the
    # scope bound), enforced in validate().
    project = serializers.UUIDField(required=False)
    # The Insights topic the sessions or traces were picked from: the dataset
    # keeps it, so the topic's page finds it again. A topic has one dataset: a
    # second request for it is handed the first.
    topic = TopicSourceSerializer(required=False)
    # With select_all on the Trace list: the list's own ``topic`` parameter,
    # which narrowed the rows the grid counted.
    list_topic = serializers.CharField(required=False, max_length=TOPIC_PARAM_CHARS)

    def validate_mapping_config(self, value):
        if not value or len(value) == 0:
            raise serializers.ValidationError("Mapping config cannot be empty or null")
        return value

    def validate(self, attrs):
        _check_list_topic(attrs)
        # Presence, not content: an empty list still names the session mode.
        if "session_ids" in attrs and attrs.get("select_all"):
            raise serializers.ValidationError(
                {"session_ids": "Session ids cannot be sent with select all."}
            )
        if attrs.get("session_ids") and attrs.get("trace_ids"):
            raise serializers.ValidationError(
                {"session_ids": "Send session ids without trace ids."}
            )
        _require_project_for_select_all(attrs)
        picked = attrs.get("session_ids") or attrs.get("trace_ids")
        if attrs.get("topic") and (
            not picked or attrs.get("select_all") or attrs.get("bulk_sync")
        ):
            raise serializers.ValidationError(
                {"topic": "Send the topic's session ids or trace ids with it."}
            )
        return attrs


class AddToExistingDatasetObserveSerializer(serializers.Serializer):
    span_ids = serializers.ListField(child=serializers.CharField(), required=False)
    trace_ids = serializers.ListField(child=serializers.UUIDField(), required=False)
    session_ids = serializers.ListField(
        child=serializers.CharField(max_length=255), required=False
    )
    select_all = serializers.BooleanField(required=False)
    bulk_sync = serializers.BooleanField(required=False, default=False)
    source_kind = serializers.ChoiceField(
        choices=["trace", "span", "session"], required=False
    )
    # See AddToNewDatasetObserveSerializer.filters.
    filters = serializers.ListField(child=serializers.DictField(), required=False)
    project = serializers.UUIDField(required=False)
    mapping_config = serializers.ListField(
        child=serializers.DictField(), required=False
    )
    new_mapping_config = serializers.ListField(
        child=serializers.DictField(), required=False
    )
    dataset_id = serializers.UUIDField(required=True)
    # See AddToNewDatasetObserveSerializer.list_topic.
    list_topic = serializers.CharField(required=False, max_length=TOPIC_PARAM_CHARS)

    def validate(self, attrs):
        _check_list_topic(attrs)
        _require_project_for_select_all(attrs)
        return attrs


class AddToExistingDatasetObserveResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField(required=False)
    status = serializers.CharField()
    message = serializers.CharField()
    schema_enforced = serializers.BooleanField(required=False)
    added = serializers.IntegerField(required=False)
    skipped = serializers.IntegerField(required=False)
    rows_created = serializers.IntegerField(required=False)


class AddToExistingDatasetObserveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AddToExistingDatasetObserveResultSerializer()
