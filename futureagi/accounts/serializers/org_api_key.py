from django.utils import timezone
from rest_framework import serializers

from accounts.key_scopes import KEY_SCOPE_CHOICES, SCOPE_FULL
from accounts.models import OrgApiKey
from tfc.utils.error_codes import get_error_message


class OrgApiKeySerializer(serializers.ModelSerializer):
    class Meta:
        model = OrgApiKey
        fields = [
            "id",
            "api_key",
            "secret_key",
        ]


class UserSecretKeySerializer(serializers.Serializer):
    key_id = serializers.UUIDField()


class CreateSecretKeySerializer(serializers.Serializer):
    key_name = serializers.CharField(max_length=100, required=True)
    expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="Optional expiry. Omit or send null for a key that never expires.",
    )

    def validate_expires_at(self, value):
        if value is not None and value <= timezone.now():
            raise serializers.ValidationError(
                get_error_message("API_KEY_EXPIRY_IN_PAST")
            )
        return value

    # A ``coding_agent`` key may make only the calls of a coding agent's fix loop,
    # on the one simulation environment it names. An ``rl_trainer`` key may call only
    # the RL front door, which never serves the held-out test split.
    type = serializers.ChoiceField(
        choices=["user", "coding_agent", "rl_trainer"], default="user", required=False
    )
    scope = serializers.ChoiceField(
        choices=[value for value, _ in KEY_SCOPE_CHOICES],
        default=SCOPE_FULL,
        required=False,
    )
    simulation_environment_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        scope = attrs.get("scope", SCOPE_FULL)
        if scope != SCOPE_FULL and attrs.get("type", "user") != "user":
            raise serializers.ValidationError(
                {"scope": "Scoped access is only supported on personal user API keys."}
            )
        # A coding_agent key must name its environment; an rl_trainer key may, which limits it
        # to that environment's RL access; no other key type is bound.
        bound = "simulation_environment_id" in attrs
        if (attrs["type"] == "coding_agent" and not bound) or (
            bound and attrs["type"] not in ("coding_agent", "rl_trainer")
        ):
            raise serializers.ValidationError(
                {
                    "simulation_environment_id": (
                        "Required for a coding_agent key, optional for an rl_trainer key,"
                        " and accepted for no other."
                    )
                }
            )
        return attrs
