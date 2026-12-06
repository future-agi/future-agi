from rest_framework import serializers

from model_hub.models.tts_voices import TTSVoice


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
        # The organization authentication resolved for the request (always set
        # outside /accounts/), not the legacy User.organization FK, which can
        # name an organization the user does not work in.
        organization = getattr(self.context["request"], "organization", None)
        if organization is None:
            raise serializers.ValidationError("No organization for this request.")
        validated_data["organization"] = organization
        # Ensure voice_type is custom
        validated_data["voice_type"] = "custom"
        return super().create(validated_data)
