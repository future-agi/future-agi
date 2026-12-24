from rest_framework import serializers

from tfc.licensing.types import (
    DenialReason,
    DeploymentFlavor,
    DisplayMode,
    LicenseState,
    LicenseType,
)

#: The kind the capabilities view gives a features entry it reports as a
#: service state (a switch an operator sets or an installed dependency), not
#: something a license grants. Only the entries the view marks carry `kind`,
#: and the License page lists every entry without it.
FEATURE_KIND_SERVICE = "service"


class CapabilityFeatureSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=[FEATURE_KIND_SERVICE], required=False)
    display_name = serializers.CharField()
    allowed = serializers.BooleanField()
    reason_code = serializers.ChoiceField(
        choices=[reason.value for reason in DenialReason],
        allow_null=True,
    )
    requires_network = serializers.BooleanField(allow_null=True)
    oss_baseline = serializers.BooleanField()
    # The sentence a person reads when the feature is off, for an entry that
    # has one; other entries omit it.
    reason = serializers.CharField(required=False)


class LicenseDetailsSerializer(serializers.Serializer):
    issued_to = serializers.CharField(allow_blank=True, allow_null=True)
    band = serializers.CharField(allow_blank=True, allow_null=True)
    license_type = serializers.ChoiceField(
        choices=[license_type.value for license_type in LicenseType],
        allow_null=True,
    )
    expires_at = serializers.DateTimeField(allow_null=True)
    grace_ends_at = serializers.DateTimeField(allow_null=True)
    features_count = serializers.IntegerField(min_value=0)
    state = serializers.ChoiceField(
        choices=[state.value for state in LicenseState],
    )


class ExperimentRunSourceCapabilitySerializer(serializers.Serializer):
    available = serializers.BooleanField()
    reason = serializers.CharField(allow_null=True)

    def validate(self, attrs):
        if attrs["available"] != (attrs["reason"] is None):
            raise serializers.ValidationError(
                "Unavailable sources must include a reason; available sources must not."
            )
        return attrs


class ExperimentRunSourceKindsSerializer(serializers.Serializer):
    prompt = ExperimentRunSourceCapabilitySerializer()
    agent = ExperimentRunSourceCapabilitySerializer(
        help_text="Agent Playground graph versions, not Console-agent targets."
    )
    http = ExperimentRunSourceCapabilitySerializer()
    a2a = ExperimentRunSourceCapabilitySerializer()
    mcp_tool = ExperimentRunSourceCapabilitySerializer()
    traces = ExperimentRunSourceCapabilitySerializer(
        help_text="Score traces already sent to an Observe project."
    )
    voice = ExperimentRunSourceCapabilitySerializer()


class ExperimentRunSourcesSerializer(serializers.Serializer):
    """Which experiment run sources the request's workspace can create and run."""

    workspace_id = serializers.UUIDField(allow_null=True)
    sources = ExperimentRunSourceKindsSerializer()


class HostedRunLimitsSerializer(serializers.Serializer):
    max_executions_per_run = serializers.IntegerField()


class CapabilitiesResponseSerializer(serializers.Serializer):
    run_limits = HostedRunLimitsSerializer(required=False)
    deployment_flavor = serializers.ChoiceField(
        choices=[flavor.value for flavor in DeploymentFlavor],
    )
    display_mode = serializers.ChoiceField(
        choices=[mode.value for mode in DisplayMode],
    )
    license_state = serializers.ChoiceField(
        choices=[state.value for state in LicenseState],
    )
    features = serializers.DictField(child=CapabilityFeatureSerializer())
    # Rollout availability, not a paid-plan entitlement.
    metrics_enabled = serializers.BooleanField(default=False)
    # A person's own coding agent can submit an Epoch attempt (rollout, not plan).
    coding_agent_attempts_enabled = serializers.BooleanField(default=False)
    # Managed voice provider call-log import into Observe (deployment switch, not plan).
    voice_provider_import_enabled = serializers.BooleanField(default=False)
    # Experiment run sources this server can create and run for the workspace.
    experiment_run_sources = ExperimentRunSourcesSerializer()
    license = LicenseDetailsSerializer(required=False, allow_null=True)
    instance_id = serializers.UUIDField(required=False, allow_null=True)
