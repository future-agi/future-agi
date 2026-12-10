from rest_framework import serializers

from ee.falcon_ai.models import FalconMemory
from tracer.serializers.filters import StrictInputSerializer


class FalconMemorySerializer(serializers.ModelSerializer):
    # Token of the text as returned here; approving needs the same token, so
    # an approval covers only the text the approver saw.
    version = serializers.SerializerMethodField()

    class Meta:
        model = FalconMemory
        fields = [
            "id",
            "key",
            "value",
            "source",
            "created_at",
            "needs_review",
            "version",
        ]
        read_only_fields = ["needs_review", "version"]

    def get_version(self, obj) -> str:
        from ee.falcon_ai.memory_access import memory_version

        return memory_version(obj.value)


class FalconMemoryCreateSerializer(StrictInputSerializer):
    key = serializers.CharField(max_length=200)
    value = serializers.CharField()


class FalconMemoryApproveSerializer(StrictInputSerializer):
    # The ``version`` of the memory as the approver saw it.
    version = serializers.CharField(max_length=64)


class FalconMemoryReviewedSerializer(StrictInputSerializer):
    id = serializers.UUIDField()
    # The ``version`` of the memory as the approver saw it.
    version = serializers.CharField(max_length=64)


class FalconMemoryApproveAllSerializer(StrictInputSerializer):
    # The memories the approver reviewed, each with the version they saw.
    memories = FalconMemoryReviewedSerializer(many=True, allow_empty=False)

    def validate_memories(self, value):
        if len(value) > 500:
            raise serializers.ValidationError("At most 500 memories per request.")
        return value


class FalconMemoryApproveAllResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    approved = serializers.IntegerField()
    approved_ids = serializers.ListField(child=serializers.CharField())
    skipped = serializers.IntegerField()
    skipped_ids = serializers.ListField(child=serializers.CharField())


class FalconMemoryReviewSerializer(FalconMemorySerializer):
    """A memory waiting for an Admin or Owner, as the review list shows it.

    ``version`` is the hash an approval must carry. ``written_by`` is the
    email of the account that saved its text last, or None when unknown.
    """

    written_by = serializers.SerializerMethodField()

    class Meta(FalconMemorySerializer.Meta):
        fields = [*FalconMemorySerializer.Meta.fields, "updated_at", "written_by"]
        read_only_fields = fields

    def get_written_by(self, obj) -> str | None:
        writer = getattr(obj, "created_by", None)
        return getattr(writer, "email", None) if writer is not None else None


class FalconMemoryReviewListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    results = FalconMemoryReviewSerializer(many=True)
