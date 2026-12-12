from django.utils import timezone
from rest_framework import serializers

from accounts.key_scopes import KEY_SCOPE_CHOICES, SCOPE_FULL, SCOPE_HELP_TEXT
from accounts.models import OrgApiKey
from tfc.utils.error_codes import get_error_message


class UserSecretKeySerializer(serializers.Serializer):
    key_id = serializers.UUIDField()


class CreateSecretKeySerializer(serializers.Serializer):
    key_name = serializers.CharField(max_length=100, required=True)
    workspace_id = serializers.UUIDField(required=False, allow_null=True)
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
    simulation_environment_id = serializers.UUIDField(required=False)
    scope = serializers.ChoiceField(
        choices=KEY_SCOPE_CHOICES,
        default=SCOPE_FULL,
        required=False,
        help_text=SCOPE_HELP_TEXT,
    )

    def validate(self, attrs):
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
        if attrs["type"] == "coding_agent" and attrs["scope"] != SCOPE_FULL:
            raise serializers.ValidationError(
                {"scope": "A coding agent key keeps its own route list; omit scope."}
            )
        if attrs["type"] == "coding_agent" and "workspace_id" in attrs:
            raise serializers.ValidationError(
                {
                    "workspace_id": "A coding agent key uses its environment's workspace; omit workspace_id."
                }
            )
        return attrs


class SetKeyScopeSerializer(serializers.Serializer):
    key_id = serializers.UUIDField()
    scope = serializers.ChoiceField(
        choices=KEY_SCOPE_CHOICES, help_text=SCOPE_HELP_TEXT
    )


# Backward-compatible symbols preserved from release/2026-12-11.
class OrgApiKeySerializer(serializers.ModelSerializer):
    class Meta:
        model = OrgApiKey
        fields = [
            "id",
            "api_key",
            "secret_key",
        ]
