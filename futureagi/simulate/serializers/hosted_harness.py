from __future__ import annotations

import math

from rest_framework import serializers

from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    HARNESS_SUB_GOAL_REASON_MAX_LENGTH,
    blocked_hosts_from,
)
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkTrialArtifactsSerializer,
    HarnessBenchmarkVerdictSerializer,
)
from simulate.types import WORKER_SUBJECT_PREFIX

_SHA256 = r"^sha256:[0-9a-f]{64}$"


class HarnessIngressRequestSerializer(serializers.Serializer):
    port = serializers.IntegerField(min_value=1, max_value=65535)
    expires_in_seconds = serializers.IntegerField(
        min_value=60, max_value=86400, required=False, default=7200
    )


class HarnessIngressResponseSerializer(serializers.Serializer):
    url = serializers.URLField()
    expires_in_seconds = serializers.IntegerField(min_value=60, max_value=86400)


class HarnessGitHubPushRepositorySerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    full_name = serializers.CharField(max_length=256)
    default_branch = serializers.CharField(
        max_length=256, required=False, allow_blank=True, allow_null=True
    )


class HarnessGitHubPushSerializer(serializers.Serializer):
    """The fields of a GitHub push event the webhook reads; the rest is ignored."""

    ref = serializers.CharField(max_length=512)
    deleted = serializers.BooleanField(required=False, default=False)
    repository = HarnessGitHubPushRepositorySerializer()


class HarnessGitHubInstallationRefSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)


class HarnessGitHubRequesterSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)


class HarnessGitHubInstallationSerializer(serializers.Serializer):
    action = serializers.CharField(max_length=64)
    installation = HarnessGitHubInstallationRefSerializer()
    requester = HarnessGitHubRequesterSerializer(required=False, allow_null=True)


def _reject_non_finite(value: float) -> None:
    # FloatField min/max never reject NaN/inf: every comparison with NaN is
    # False, so a `score: NaN` slips past bounds and canonicalizes into
    # non-RFC-8259 bytes. Fail it explicitly.
    if not math.isfinite(value):
        raise serializers.ValidationError("must be a finite number")


class HarnessEventSerializer(serializers.Serializer):
    event_id = serializers.RegexField(r"^[A-Za-z0-9_-]{1,64}$")
    job_id = serializers.UUIDField()
    attempt_id = serializers.UUIDField()
    attempt_number = serializers.IntegerField(min_value=1)
    sequence = serializers.IntegerField(min_value=1)
    emitted_at = serializers.DateTimeField()
    stage = serializers.CharField(max_length=64)
    type = serializers.CharField(max_length=64)
    payload = serializers.JSONField()
    digest = serializers.RegexField(_SHA256)


class HarnessEventBatchSerializer(serializers.Serializer):
    schema_version = serializers.ChoiceField(choices=("futureagi.harness-event.v1",))
    events = HarnessEventSerializer(many=True, allow_empty=False, max_length=100)


class HarnessSubGoalSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    held = serializers.BooleanField(allow_null=True)
    reason = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    judged = serializers.BooleanField()
    verdict = serializers.ChoiceField(
        choices=("pass", "fail", "not_applicable", "inconclusive", "unmeasured"),
        required=False,
    )
    # What the sub-goal was decided from: world_state, transcript, recording, tool_calls.
    evidence = serializers.ListField(
        child=serializers.CharField(max_length=64), max_length=16, required=False
    )
    cited_turn = serializers.IntegerField(required=False, allow_null=True)
    # Whose result this is: the task, or one of the agent's workers; reported beside the task verdict.
    subject = serializers.RegexField(
        rf"^(task|{WORKER_SUBJECT_PREFIX}.*\S.*)$", required=False, max_length=255
    )

    def validate_reason(self, value: str | None) -> str | None:
        if value is None or len(value) <= HARNESS_SUB_GOAL_REASON_MAX_LENGTH:
            return value
        return value[:HARNESS_SUB_GOAL_REASON_MAX_LENGTH].rstrip()


class HarnessMetricEvaluationSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    kind = serializers.ChoiceField(choices=("metric",))
    score = serializers.FloatField(
        min_value=0.0, max_value=1.0, validators=[_reject_non_finite]
    )
    reason = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    grading_error = serializers.BooleanField(required=False)
    gating = serializers.BooleanField(required=False)


class HarnessCheckpointEvaluationSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    kind = serializers.ChoiceField(choices=("checkpoint",))
    passed = serializers.BooleanField()
    reason = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    grading_error = serializers.BooleanField(required=False)
    gating = serializers.BooleanField(required=False)


class HarnessTargetUsageSerializer(serializers.Serializer):
    prompt_tokens = serializers.IntegerField(min_value=0, required=False)
    completion_tokens = serializers.IntegerField(min_value=0, required=False)
    total_tokens = serializers.IntegerField(min_value=0, required=False)


class HarnessTargetLatencySerializer(serializers.Serializer):
    turn = serializers.IntegerField(min_value=0, required=False)
    model = serializers.IntegerField(min_value=0, required=False)
    voice = serializers.IntegerField(min_value=0, required=False)
    transcriber = serializers.IntegerField(min_value=0, required=False)
    endpointing = serializers.IntegerField(min_value=0, required=False)
    turns = serializers.ListField(
        child=serializers.IntegerField(min_value=0),
        max_length=1000,
        required=False,
    )


class HarnessTargetMetricsSerializer(serializers.Serializer):
    """The agent under test's own provider-reported figures, never the simulator's."""

    provider = serializers.ChoiceField(choices=("vapi", "retell", "livekit"))
    usage = HarnessTargetUsageSerializer(required=False)
    cost_cents = serializers.IntegerField(min_value=0, required=False)
    latency = HarnessTargetLatencySerializer(required=False)
    provider_call_id = serializers.CharField(
        max_length=255, required=False, allow_blank=False
    )
    provider_end_reason = serializers.CharField(
        max_length=255, required=False, allow_blank=False
    )


class HarnessCliHarnessSerializer(serializers.Serializer):
    """Typed Path B CLI harness summary attached to a call receipt."""

    harness = serializers.CharField(max_length=64)
    version = serializers.CharField(
        max_length=128, required=False, allow_blank=True, allow_null=True
    )
    stop_reason = serializers.ChoiceField(
        choices=("completed", "call_limit", "timeout", "exited_nonzero"),
        required=False,
        allow_null=True,
    )
    exit_code = serializers.IntegerField(required=False, allow_null=True)
    tool_calls = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    dropped_tools = serializers.ListField(
        child=serializers.CharField(max_length=128), required=False, default=list
    )
    transcript_artifact = serializers.RegexField(
        _SHA256, required=False, allow_null=True
    )


class HarnessCallSerializer(serializers.Serializer):
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField()
    duration_ms = serializers.IntegerField(min_value=0)
    turns = serializers.IntegerField(min_value=0)
    transcript_artifact = serializers.RegexField(
        _SHA256, required=False, allow_null=True
    )
    recording_artifacts = serializers.ListField(
        child=serializers.RegexField(_SHA256), default=list
    )
    stop_reason = serializers.CharField(
        required=False, allow_null=True, allow_blank=False, max_length=128
    )
    script_completed = serializers.BooleanField(required=False)
    target_metrics = HarnessTargetMetricsSerializer(required=False, allow_null=True)
    # Writes the world applied twice after the agent's answer was lost: the agent's failure, whatever the checks say.
    duplicate_commits = serializers.IntegerField(min_value=0, required=False)
    # RL path B: the agent's model calls the trainer's relay forwarded in this episode.
    policy_calls = serializers.IntegerField(min_value=0, required=False)
    # RL path B: total model calls the relay attempted to forward (including failed attempts).
    policy_attempted_calls = serializers.IntegerField(
        required=False, min_value=0, allow_null=True
    )
    # RL path B: canonical attempt identifier minted by the platform/relay for trainer join.
    attempt_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    # The reward definition ALK scored the episode under, e.g. "futureagi.reward.v2".
    reward_definition = serializers.CharField(max_length=128, required=False)
    # Multi-harness Path B CLI summary (additive, omitted for non-harness runs).
    cli_harness = HarnessCliHarnessSerializer(required=False, allow_null=True)


HARNESS_FAILURE_DOMAINS = (
    "agent",
    "simulator",
    "environment",
    "connectivity",
    "infrastructure",
    "grading",
    "platform_sync",
    "artifact",
    "policy",
    "trainer",
)


class HarnessFailureSerializer(serializers.Serializer):
    domain = serializers.ChoiceField(choices=HARNESS_FAILURE_DOMAINS)
    stage = serializers.CharField(max_length=64)
    code = serializers.CharField(max_length=128)
    message = serializers.CharField(max_length=2000)
    cause = serializers.CharField(
        max_length=128, required=False, allow_null=True, allow_blank=False
    )

    def to_internal_value(self, data):
        failure = super().to_internal_value(data)
        if "cause" in failure and failure["cause"] is None:
            failure.pop("cause")
        if failure["code"] == EGRESS_BLOCKED:
            hosts = blocked_hosts_from(data)
            if hosts:
                failure["details"] = {"blocked_hosts": hosts}
        return failure


class HarnessResultReceiptSerializer(serializers.Serializer):
    schema_version = serializers.ChoiceField(choices=("futureagi.harness-result.v1",))
    job_id = serializers.UUIDField()
    attempt_id = serializers.UUIDField()
    attempt_number = serializers.IntegerField(min_value=1)
    scenario_key = serializers.CharField(max_length=255)
    scenario_id = serializers.UUIDField()
    scenario_attempt = serializers.IntegerField(min_value=1, max_value=2)
    world_index = serializers.IntegerField(min_value=0, max_value=7, allow_null=True)
    status = serializers.ChoiceField(
        choices=(
            "passed",
            "failed",
            "errored",
            "skipped",
            "completed",
            "pending_grade",
            "pending_grading",
        )
    )
    sub_goals = HarnessSubGoalSerializer(many=True)
    evaluations = serializers.JSONField()
    call = HarnessCallSerializer(allow_null=True)
    failure = HarnessFailureSerializer(allow_null=True)
    # Why a scenario was skipped, when the harness gave a reason.
    reason = serializers.CharField(required=False, max_length=500)
    benchmark_artifacts = HarnessBenchmarkTrialArtifactsSerializer(
        required=False, allow_null=True
    )
    benchmark_verdict = HarnessBenchmarkVerdictSerializer(
        required=False, allow_null=True
    )
    digest = serializers.RegexField(_SHA256)

    def validate_evaluations(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("evaluations must be a list")
        validated = []
        for item in value:
            serializer_class = (
                HarnessMetricEvaluationSerializer
                if isinstance(item, dict) and item.get("kind") == "metric"
                else HarnessCheckpointEvaluationSerializer
            )
            serializer = serializer_class(data=item)
            serializer.is_valid(raise_exception=True)
            validated.append(serializer.validated_data)
        return validated

    def validate(self, attrs):
        status = attrs["status"]
        if status == "skipped":
            expected = {
                "scenario_attempt": 1,
                "world_index": None,
                "sub_goals": [],
                "evaluations": [],
                "call": None,
                "failure": None,
            }
            mismatched = [key for key, value in expected.items() if attrs[key] != value]
            if mismatched:
                raise serializers.ValidationError(
                    f"invalid skipped receipt fields: {', '.join(mismatched)}"
                )
        elif status == "errored" and attrs["failure"] is None:
            raise serializers.ValidationError("errored receipt requires failure")
        elif (
            status
            in {"passed", "failed", "completed", "pending_grade", "pending_grading"}
            and attrs["failure"] is not None
        ):
            raise serializers.ValidationError(
                "passed/failed/completed receipt must not include failure"
            )
        if status != "skipped" and attrs["world_index"] is None:
            raise serializers.ValidationError(
                "world_index is required when scenario ran"
            )
        return attrs


class HarnessManifestEntrySerializer(serializers.Serializer):
    artifact_id = serializers.RegexField(_SHA256)
    kind = serializers.CharField(max_length=32)
    size = serializers.IntegerField(min_value=0)
    scenario_key = serializers.CharField(
        max_length=255, required=False, allow_null=True
    )


class HarnessManifestSerializer(serializers.Serializer):
    schema_version = serializers.ChoiceField(choices=("futureagi.harness-manifest.v1",))
    job_id = serializers.UUIDField()
    attempt_id = serializers.UUIDField()
    attempt_number = serializers.IntegerField(min_value=1)
    entries = HarnessManifestEntrySerializer(many=True)
    complete = serializers.BooleanField()
    digest = serializers.RegexField(_SHA256)


class HarnessProvisionPersonaSerializer(serializers.Serializer):
    scenario_key = serializers.CharField(max_length=255)
    name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    role = serializers.CharField(required=False, allow_blank=True, max_length=255)
    situation = serializers.CharField(required=False, allow_blank=True)
    outcome = serializers.CharField(required=False, allow_blank=True)
    split = serializers.CharField(required=False, allow_blank=True, max_length=64)
    persona = serializers.JSONField(required=False)


class HarnessScenarioProvisionSerializer(serializers.Serializer):
    operation = serializers.ChoiceField(choices=("provision",))
    name = serializers.CharField(max_length=255)
    modality = serializers.ChoiceField(choices=("text", "voice"), default="text")
    description = serializers.CharField(required=False, allow_blank=True)
    personas = HarnessProvisionPersonaSerializer(many=True, allow_empty=False)
    agent_definition_id = serializers.UUIDField(required=False, allow_null=True)
    agent_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    # Without this, any eval binding agent_prompt scores against an empty string.
    agent_prompt = serializers.CharField(required=False, allow_blank=True)
    # Names only; the platform owns the mapping.
    chosen_evals = serializers.ListField(
        child=serializers.CharField(max_length=2000), required=False
    )
    agent = serializers.DictField(required=False)

    def validate_personas(self, personas):
        keys = [persona["scenario_key"] for persona in personas]
        if len(keys) != len(set(keys)):
            raise serializers.ValidationError("scenario_key values must be unique")
        return personas


class HarnessScenarioBeginSerializer(serializers.Serializer):
    operation = serializers.ChoiceField(choices=("begin",))
    run_test_id = serializers.UUIDField()
    scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=255), allow_empty=False
    )


class HarnessScenarioOperationSerializer(serializers.Serializer):
    operation = serializers.ChoiceField(choices=("provision", "begin"))
    name = serializers.CharField(required=False, max_length=255)
    modality = serializers.ChoiceField(choices=("text", "voice"), required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    personas = HarnessProvisionPersonaSerializer(many=True, required=False)
    agent_definition_id = serializers.UUIDField(required=False, allow_null=True)
    agent_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    # Also needed here: reject_unknown_fields checks this serializer's names first.
    agent_prompt = serializers.CharField(required=False, allow_blank=True)
    chosen_evals = serializers.ListField(
        child=serializers.CharField(max_length=2000), required=False
    )
    agent = serializers.DictField(required=False)
    run_test_id = serializers.UUIDField(required=False)
    scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=255), required=False
    )

    def to_internal_value(self, data):
        serializer_class = (
            HarnessScenarioProvisionSerializer
            if isinstance(data, dict) and data.get("operation") == "provision"
            else HarnessScenarioBeginSerializer
        )
        serializer = serializer_class(data=data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data


class HarnessEventRejectionSerializer(serializers.Serializer):
    event_id = serializers.CharField()
    sequence = serializers.IntegerField()
    code = serializers.CharField()
    message = serializers.CharField()


class HarnessEventBatchResponseSerializer(serializers.Serializer):
    acked_through_sequence = serializers.IntegerField()
    rejected = HarnessEventRejectionSerializer(many=True)


class HarnessAcceptedResponseSerializer(serializers.Serializer):
    accepted = serializers.BooleanField()
    duplicate = serializers.BooleanField()


class HarnessArtifactUploadResponseSerializer(serializers.Serializer):
    artifact_id = serializers.CharField()
    duplicate = serializers.BooleanField()


class HarnessScenarioRegistrationResponseSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    scenario_id = serializers.UUIDField()
    call_execution_id = serializers.UUIDField(required=False)


class HarnessScenarioOperationResultSerializer(serializers.Serializer):
    run_test_id = serializers.UUIDField(required=False)
    test_execution_id = serializers.UUIDField(required=False)
    scenarios = HarnessScenarioRegistrationResponseSerializer(many=True)


class HarnessScenarioOperationResponseSerializer(serializers.Serializer):
    result = HarnessScenarioOperationResultSerializer()
