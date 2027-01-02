from rest_framework import serializers

from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.services.config_push import SecretInConfig, push_only_secret_paths
from agentcc.services.routing_key_rules import (
    UnsupportedRoutingKey,
    check_routing_policy_keys,
)
from agentcc.services.routing_policy_merge import RoutingPolicyRejected, policy_fields


class AgentccRoutingPolicySerializer(serializers.ModelSerializer):
    # The refusal of a key the gateway never runs, set by validation: the view
    # adds the key's path to the answer.
    unsupported_key: UnsupportedRoutingKey | None = None

    class Meta:
        model = AgentccRoutingPolicy
        fields = [
            "id",
            "organization",
            "name",
            "description",
            "version",
            "config",
            "is_active",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "version",
            "created_by",
            "created_at",
            "updated_at",
        ]

    def validate_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("config must be a JSON object")
        try:
            policy_fields(value)
        except RoutingPolicyRejected as e:
            raise serializers.ValidationError(str(e)) from e
        if paths := push_only_secret_paths(routing=value):
            raise serializers.ValidationError(
                str(SecretInConfig(paths)), code=SecretInConfig.code
            )
        # Input is validated only for a new version. Activating or syncing a
        # stored one does not pass here, so one that holds such a key still works.
        try:
            check_routing_policy_keys(value)
        except UnsupportedRoutingKey as e:
            self.unsupported_key = e
            raise serializers.ValidationError(str(e), code=e.code) from e
        return value
