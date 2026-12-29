from rest_framework import serializers

from model_hub.models.kb import KnowledgeBase
from model_hub.utils.workspace_scope import request_organization


class KnowledgeBaseDownloadQuerySerializer(serializers.Serializer):
    file_id = serializers.UUIDField()


class KnowledgeBaseSerializer(serializers.ModelSerializer):
    class Meta:
        model = KnowledgeBase
        fields = [
            "id",
            "name",
            "embedding_model",
            "chunk_size",
            "organization",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "organization", "created_at", "updated_at"]


class KnowledgeBaseCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = KnowledgeBase
        fields = [
            "id",
            "name",
            "embedding_model",
            "chunk_size",
            "organization",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "organization", "created_at", "updated_at"]

    def create(self, validated_data):
        request = self.context["request"]
        organization = request_organization(request)
        if organization is None:
            raise serializers.ValidationError("User organization not found")
        validated_data["organization"] = organization
        return super().create(validated_data)
