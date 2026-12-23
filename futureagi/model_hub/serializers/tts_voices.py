from rest_framework import serializers

from model_hub.models.tts_voices import TTSVoice
from model_hub.utils.workspace_scope import request_organization


class TTSVoiceSerializer(serializers.ModelSerializer):
    class Meta:
        model = TTSVoice
        fields = [
            "id",
            "name",
            "description",
            "voice_id",
            "provider",
            "model",
            "voice_type",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "voice_type"]

    def create(self, validated_data):
        request = self.context["request"]
        organization = request_organization(request)
        if organization is None:
            raise serializers.ValidationError("User organization not found")
        validated_data["organization"] = organization
        # Ensure voice_type is custom
        validated_data["voice_type"] = "custom"
        return super().create(validated_data)
