"""Wire contracts for saved dataset grid views and row layouts."""

from rest_framework import serializers

from model_hub.services.dataset_list_views import LIST_SURFACE, check_list_state
from model_hub.services.dataset_view_surfaces import SURFACES, check_state_size
from tfc.utils.api_serializers import StrictInputSerializer


class DatasetViewScopeSerializer(StrictInputSerializer):
    surface = serializers.ChoiceField(choices=[*SURFACES, LIST_SURFACE])
    scope = serializers.UUIDField(
        required=False,
        help_text="The dataset. Left out for datasetList, whose views are the "
        "workspace's.",
    )

    def validate(self, attrs):
        if attrs["surface"] != LIST_SURFACE and "scope" not in attrs:
            raise serializers.ValidationError({"scope": "This field is required."})
        return attrs


class DatasetViewQuerySerializer(DatasetViewScopeSerializer):
    page_size = serializers.IntegerField(min_value=1, max_value=100, default=100)
    after = serializers.UUIDField(required=False)


class DatasetViewWriteSerializer(DatasetViewScopeSerializer):
    restore_id = serializers.UUIDField(required=False)
    name = serializers.CharField(max_length=120, required=False)
    state = serializers.JSONField(required=False)
    shared = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "restore_id" in attrs:
            if any(key in self.initial_data for key in ("name", "state", "shared")):
                raise serializers.ValidationError("Restore cannot change a view.")
        elif "name" not in attrs or "state" not in attrs:
            raise serializers.ValidationError("Name and state are required.")
        elif attrs["surface"] == LIST_SURFACE:
            check_list_state(attrs["state"])
        else:
            check_state_size(attrs["surface"], attrs["state"])
        return attrs


class DatasetViewChangeSerializer(StrictInputSerializer):
    """Every field, so a change never drops the name or the sharing choice."""

    surface = serializers.ChoiceField(choices=list(SURFACES))
    name = serializers.CharField(max_length=120)
    state = serializers.JSONField()
    shared = serializers.BooleanField()

    def validate(self, attrs):
        check_state_size(attrs["surface"], attrs["state"])
        return attrs


class DatasetViewSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    surface = serializers.CharField()
    scope = serializers.UUIDField()
    name = serializers.CharField()
    state = serializers.JSONField()
    shared = serializers.BooleanField()
    mine = serializers.BooleanField()
    can_delete = serializers.BooleanField()
    created_by = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class DatasetViewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetViewSerializer()


class DatasetViewListResultSerializer(serializers.Serializer):
    results = DatasetViewSerializer(many=True)
    next = serializers.UUIDField(
        allow_null=True, help_text="Continuation view ID, or null on the final page."
    )


class DatasetViewListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetViewListResultSerializer()


class DatasetViewDeletedResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()


class DatasetViewDeletedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetViewDeletedResultSerializer()
