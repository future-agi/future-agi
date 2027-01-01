from rest_framework import serializers

from simulate.models.test_execution import CallTranscript
from simulate.semantics import CallExecutionStatus, SupportedProviders
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkTrialArtifactsSerializer,
)

ALLOWED_INGESTION_STATUSES = (
    CallExecutionStatus.COMPLETED.value,
    CallExecutionStatus.FAILED.value,
    CallExecutionStatus.CANCELLED.value,
)

# The longest call a simulator agent can be set to run: its
# ``max_call_duration_in_minutes`` allows at most 180 minutes.
MAX_RESULT_DURATION_SECONDS = 180 * 60
MAX_TRANSCRIPT_MS = 2**63 - 1


class ALKSimulateTranscriptSegmentSerializer(serializers.Serializer):
    speaker_role = serializers.ChoiceField(choices=CallTranscript.SpeakerRole.values)
    speaker_name = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    content = serializers.CharField(allow_blank=True)
    # An omitted delivery is unknown; an explicit zero is at call start. The
    # upper bound is the BigIntegerField limit, so a larger value is a 400.
    start_time_ms = serializers.IntegerField(
        required=False, min_value=0, max_value=MAX_TRANSCRIPT_MS
    )
    end_time_ms = serializers.IntegerField(
        required=False, default=0, min_value=0, max_value=MAX_TRANSCRIPT_MS
    )
    confidence_score = serializers.FloatField(
        required=False, allow_null=True, min_value=0.0, max_value=1.0
    )
    # Per-turn agent latency (chat runs) — without this field DRF drops it and
    # avg_latency_ms stays null forever.
    latency_ms = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    # Structured tool calls carried on a ``tool_calls`` segment so the agent's
    # real tool activity survives ingestion (list of {id, name, arguments}).
    tool_calls = serializers.JSONField(required=False)
    tool_call_id = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )


class ALKSimulateCostBreakdownSerializer(serializers.Serializer):
    stt_cost_cents = serializers.IntegerField(required=False, allow_null=True)
    llm_cost_cents = serializers.IntegerField(required=False, allow_null=True)
    tts_cost_cents = serializers.IntegerField(required=False, allow_null=True)
    storage_cost_cents = serializers.FloatField(required=False, allow_null=True)
    cost_cents = serializers.IntegerField(required=False, allow_null=True)


class ALKSimulateResultSerializer(serializers.Serializer):
    """Payload SDK sends after a call finishes.

    Backend owns metric derivation (conversation metrics, CSAT, evaluations)
    — SDK only reports what it directly observed: transcript, recording URL,
    provider call ids/costs, timing, terminal status.
    """

    status = serializers.ChoiceField(choices=ALLOWED_INGESTION_STATUSES)
    started_at = serializers.DateTimeField(required=False, allow_null=True)
    ended_at = serializers.DateTimeField(required=False, allow_null=True)
    # For an SDK caller the ingestion service holds the call's final duration,
    # whatever supplied it, to MAX_RESULT_DURATION_SECONDS, after a retry of a
    # result the call already holds has been answered.
    duration_seconds = serializers.IntegerField(
        required=False, allow_null=True, min_value=0
    )
    ended_reason = serializers.CharField(
        required=False, allow_blank=True, max_length=10000
    )
    error_message = serializers.CharField(required=False, allow_blank=True)
    call_summary = serializers.CharField(required=False, allow_blank=True)
    result_digest = serializers.RegexField(r"^sha256:[0-9a-f]{64}$", required=False)
    artifact_manifest_digest = serializers.RegexField(
        r"^sha256:[0-9a-f]{64}$", required=False
    )

    transcript = ALKSimulateTranscriptSegmentSerializer(many=True, required=False)

    recording_url = serializers.URLField(
        required=False, allow_blank=True, max_length=500
    )
    stereo_recording_url = serializers.URLField(
        required=False, allow_blank=True, max_length=500
    )

    costs = ALKSimulateCostBreakdownSerializer(required=False)

    provider_call_data = serializers.JSONField(required=False)
    call_metadata = serializers.JSONField(required=False)
    persona = serializers.JSONField(required=False, allow_null=True)
    scenario = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=2000
    )
    ideal_outcome = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=10000
    )
    allow_positional_mapping = serializers.BooleanField(required=False, default=False)
    benchmark_artifacts = HarnessBenchmarkTrialArtifactsSerializer(
        required=False, allow_null=True
    )

    def validate_provider_call_data(self, value):
        if value is None:
            return value
        if not isinstance(value, dict):
            raise serializers.ValidationError("provider_call_data must be a dict")
        if value and set(value.keys()).issubset(SupportedProviders):
            return value
        return value

    def validate_call_metadata(self, value):
        if value is None:
            return value
        if not isinstance(value, dict):
            raise serializers.ValidationError("call_metadata must be a JSON object")
        return value


class ALKSimulateResultOutcomeSerializer(serializers.Serializer):
    call_execution_id = serializers.UUIDField()
    status = serializers.CharField()
    eval_dispatched = serializers.BooleanField()


class ALKSimulateResultResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ALKSimulateResultOutcomeSerializer()


class ALKSimulateStatusUpdateSerializer(serializers.Serializer):
    """Lightweight non-terminal status ping — e.g. a case going ONGOING the
    moment its call starts. Deliberately carries no transcript/metrics; the
    terminal result still arrives separately via ``result``."""

    status = serializers.ChoiceField(choices=(CallExecutionStatus.ONGOING.value,))


class ALKSimulateStatusUpdateOutcomeSerializer(serializers.Serializer):
    updated = serializers.BooleanField()


class ALKSimulateStatusUpdateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ALKSimulateStatusUpdateOutcomeSerializer()


class ALKSimulateBatchCreateResultSerializer(serializers.Serializer):
    call_execution_ids = serializers.ListField(child=serializers.UUIDField())
    has_more = serializers.BooleanField()
    batched_scenarios = serializers.ListField(child=serializers.UUIDField())


class ALKSimulateBatchCreateRequestSerializer(serializers.Serializer):
    count = serializers.IntegerField(required=False, min_value=1)


class ALKSimulateBatchCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ALKSimulateBatchCreateResultSerializer()


class ALKSimulateStartTestExecutionRequestSerializer(serializers.Serializer):
    """Optional scenario subset when starting an ALK test execution.

    Empty body / omitted `scenario_ids` selects every non-deleted scenario
    attached to the run test.
    """

    scenario_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=True
    )
    scenario_selectors = serializers.ListField(
        child=serializers.DictField(
            child=serializers.CharField(max_length=255, allow_blank=True)
        ),
        required=False,
        allow_empty=True,
        max_length=100,
    )
    simulator_agent_id = serializers.UUIDField(required=False, allow_null=True)
    harness_job_id = serializers.UUIDField(required=False, allow_null=True)


class ALKSimulateStartTestExecutionResultSerializer(serializers.Serializer):
    test_execution_id = serializers.UUIDField()
    run_test_id = serializers.UUIDField()
    scenario_ids = serializers.ListField(child=serializers.UUIDField())
    total_scenarios = serializers.IntegerField()
    status = serializers.CharField()


class ALKSimulateStartTestExecutionResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ALKSimulateStartTestExecutionResultSerializer()


class ALKSimulateRecordingUploadRequestSerializer(serializers.Serializer):
    """Multipart upload for an ALK-produced recording.

    Sent as ``multipart/form-data`` with the audio bytes attached under
    ``file``; ``filename`` is used only to derive the storage key extension.
    """

    file = serializers.FileField()
    filename = serializers.CharField(required=False, allow_blank=True, max_length=200)
    sha256 = serializers.RegexField(r"^(?:sha256:)?[0-9a-fA-F]{64}$", required=False)
    kind = serializers.ChoiceField(
        choices=("combined", "stereo", "customer", "assistant"),
        default="combined",
    )


class ALKSimulateRecordingUploadResultSerializer(serializers.Serializer):
    recording_url = serializers.URLField(max_length=1024)
    object_key = serializers.CharField()


class ALKSimulateRecordingUploadResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ALKSimulateRecordingUploadResultSerializer()


class ALKSimulateProvisionPersonaSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    scenario_key = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    scenario_name = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    role = serializers.CharField(required=False, allow_blank=True, max_length=255)
    situation = serializers.CharField(required=False, allow_blank=True)
    outcome = serializers.CharField(required=False, allow_blank=True)
    # Full persona identity dict (name/role/personality/…); when supplied it is
    # stored verbatim in the scenario dataset's ``persona`` cell so the simulator
    # prompt's {{persona}} placeholder resolves against the real persona.
    persona = serializers.JSONField(required=False)


class ALKSimulateProvisionRunTestRequestSerializer(serializers.Serializer):
    """Provision a chat RunTest for an SDK-first run, two mutually exclusive ways:

    * ``scenario_ids`` — attach existing (natively generated) scenarios to a new
      RunTest. Nothing is fabricated or mutated; the scenarios render with their
      real datasets. Preferred.
    * ``personas`` — a hand-built fallback: one COMPLETED scenario dataset with
      one row per persona (see ``_build_persona_scenario_dataset``). Kept for the
      offline self-contained path; the resulting dataset lacks the generated
      ``column_config`` the UI reads, so prefer ``scenario_ids``.

    Exactly one of the two must be supplied.
    """

    name = serializers.CharField(max_length=255)
    modality = serializers.ChoiceField(
        choices=("text", "chat", "voice"), required=False, default="text"
    )
    description = serializers.CharField(required=False, allow_blank=True)
    personas = ALKSimulateProvisionPersonaSerializer(many=True, required=False)
    scenario_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=False
    )
    agent_definition_id = serializers.UUIDField(required=False, allow_null=True)
    agent_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    # Off by default; the caller opts in explicitly.
    enable_tool_evaluation = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        # ALK contracts call conversational text agents "chat" while the
        # platform's persisted AgentDefinition vocabulary calls them "text".
        # Accept both at this boundary and keep one canonical stored value.
        if attrs.get("modality") == "chat":
            attrs["modality"] = "text"
        has_personas = bool(attrs.get("personas"))
        has_scenarios = bool(attrs.get("scenario_ids"))
        if has_personas == has_scenarios:
            raise serializers.ValidationError(
                "provide exactly one of 'scenario_ids' (reuse existing scenarios) "
                "or 'personas' (fabricate one scenario dataset with a row per persona)"
            )
        return attrs


class ALKSimulateProvisionResultSerializer(serializers.Serializer):
    run_test_id = serializers.UUIDField()
    scenario_ids = serializers.ListField(child=serializers.UUIDField())
    agent_definition_id = serializers.UUIDField()


class ALKSimulateProvisionResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ALKSimulateProvisionResultSerializer()
