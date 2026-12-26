from rest_framework import serializers

from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset

# Sessions one add_to_new_dataset request may name.
MAX_DATASET_SESSION_IDS = 500


class ObserveDatasetSerializer(serializers.ModelSerializer):
    organization = serializers.PrimaryKeyRelatedField(read_only=True)
    user = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Dataset
        fields = ["id", "name", "organization", "model_type", "source", "user"]

    def create(self, validated_data):
        request = self.context.get("request")
        if request is not None:
            validated_data["organization"] = (
                getattr(request, "organization", None) or request.user.organization
            )
            validated_data["workspace"] = getattr(request, "workspace", None)
            validated_data["user"] = request.user
        validated_data.setdefault("source", DatasetSourceChoices.OBSERVE.value)
        return Dataset.no_workspace_objects.create(**validated_data)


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

    def validate_mapping_config(self, value):
        if not value or len(value) == 0:
            raise serializers.ValidationError("Mapping config cannot be empty or null")
        return value

    def validate(self, attrs):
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

    def validate(self, attrs):
        _require_project_for_select_all(attrs)
        return attrs
