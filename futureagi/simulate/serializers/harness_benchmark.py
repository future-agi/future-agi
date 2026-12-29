"""Unified request and response serializers for public benchmarks as locked releases."""

from __future__ import annotations

from collections.abc import Mapping

from rest_framework import serializers

from simulate.models import HostedHarnessJob
from tfc.utils.api_serializers import ViewerReadOnlyErrorSerializer


class HarnessBenchmarkImportForbiddenSerializer(ViewerReadOnlyErrorSerializer):
    """A Viewer's refusal (``code``, ``detail``, ``action``), or a private-benchmark
    access refusal (``error``, ``message``, ``retryable``)."""

    detail = serializers.CharField(required=False, allow_blank=True)
    error = serializers.CharField(required=False)
    retryable = serializers.BooleanField(required=False)


class HarnessCorpusEpisodeMediaPageSerializer(serializers.Serializer):
    """Strictly typed single rendered document page descriptor on corpus receipts."""

    page_number = serializers.IntegerField(min_value=1, max_value=20)
    media_artifact_id = serializers.RegexField(
        regex=r"^(?:[sS][hH][aA]256:[0-9a-fA-F]{64})$",
        max_length=255,
        error_messages={"invalid": "Must be a valid sha256:<64-hex> artifact ID."},
    )
    media_mime = serializers.RegexField(
        regex=r"^image/(?:png|jpeg|webp)$",
        max_length=64,
        error_messages={
            "invalid": "Must be an allowed image MIME type (image/png, image/jpeg, or image/webp)."
        },
    )
    media_kind = serializers.ChoiceField(choices=("image",))

    def to_internal_value(self, data):
        if not isinstance(data, Mapping):
            raise serializers.ValidationError("Expected a media page object.")
        unknown = sorted(set(data.keys()) - set(self.fields.keys()))
        if unknown:
            raise serializers.ValidationError(
                {
                    key: ["Unexpected or forbidden corpus media page field."]
                    for key in unknown
                }
            )
        return super().to_internal_value(data)


class HarnessCorpusEpisodeArtifactSerializer(serializers.Serializer):
    """Strictly typed INV-2-safe corpus/materialized episode metadata on trial receipts.

    Accepts ONLY non-GT media & verdict summary fields emitted by ALK's
    ``build_materialized_corpus_episode``; rejects any unknown/ground-truth key.
    """

    split = serializers.ChoiceField(
        choices=("train", "validation", "test", "val", "blind", "held_out", ""),
        required=False,
        allow_blank=True,
    )
    media_kind = serializers.ChoiceField(
        choices=("", "image", "audio", "text"),
        required=False,
        allow_blank=True,
    )
    _CORPUS_ARTIFACT_ID_REGEX = r"^(?:[sS][hH][aA]256:[0-9a-fA-F]{64})?$"
    _CORPUS_MIME_REGEX = (
        r"^(?:[a-zA-Z0-9][a-zA-Z0-9.+-]{0,63}/[a-zA-Z0-9][a-zA-Z0-9.+-]{0,63})?$"
    )

    media_artifact_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )
    media_mime = serializers.CharField(
        max_length=128, required=False, allow_blank=True, allow_null=True
    )
    media_pages = serializers.ListField(
        child=HarnessCorpusEpisodeMediaPageSerializer(),
        max_length=20,
        required=False,
        allow_null=True,
    )
    pdf_artifact_id = serializers.RegexField(
        regex=_CORPUS_ARTIFACT_ID_REGEX,
        max_length=255,
        required=False,
        allow_blank=True,
        allow_null=True,
        error_messages={"invalid": "Must be a valid sha256:<64-hex> artifact ID."},
    )
    played_media_artifact_id = serializers.RegexField(
        regex=_CORPUS_ARTIFACT_ID_REGEX,
        max_length=255,
        required=False,
        allow_blank=True,
        allow_null=True,
        error_messages={"invalid": "Must be a valid sha256:<64-hex> artifact ID."},
    )
    played_media_mime = serializers.RegexField(
        regex=_CORPUS_MIME_REGEX,
        max_length=128,
        required=False,
        allow_blank=True,
        allow_null=True,
        error_messages={"invalid": "Must be a valid MIME type (e.g. image/png)."},
    )
    media_path = serializers.CharField(
        max_length=512, required=False, allow_blank=True, allow_null=True
    )
    verifier_id = serializers.CharField(
        max_length=128, required=False, allow_blank=True, allow_null=True
    )
    score = serializers.FloatField(required=False, allow_null=True)
    passed = serializers.BooleanField(required=False, allow_null=True)
    reference_redacted = serializers.BooleanField(required=False)
    error_rate = serializers.FloatField(required=False, allow_null=True)
    cer = serializers.FloatField(required=False, allow_null=True)
    wer = serializers.FloatField(required=False, allow_null=True)
    error_unit = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    prediction = serializers.CharField(
        max_length=4096, required=False, allow_blank=True, allow_null=True
    )

    def to_internal_value(self, data):
        import math

        if isinstance(data, Mapping):
            unknown = sorted(set(data.keys()) - set(self.fields.keys()))
            if unknown:
                raise serializers.ValidationError(
                    {
                        key: ["Unexpected or forbidden corpus episode field."]
                        for key in unknown
                    }
                )
            if (
                "prediction" in data
                and data["prediction"] is not None
                and not isinstance(data["prediction"], str)
            ):
                raise serializers.ValidationError(
                    {"prediction": ["Must be a string."]}
                )
        result = super().to_internal_value(data)
        if result.get("media_pages") is None:
            result.pop("media_pages", None)
        for num_field in ("score", "error_rate", "cer", "wer"):
            val = result.get(num_field)
            if isinstance(val, float) and not math.isfinite(val):
                raise serializers.ValidationError(
                    {num_field: ["must be a finite number"]}
                )
        return result


class HarnessBenchmarkTrialArtifactsSerializer(serializers.Serializer):
    """Strictly typed caller-observed trial artifacts for run-time benchmark grading.

    Accepts ONLY execution observations produced by the sandbox/runner.
    NEVER accepts ground-truth fields (``expected_db``, ``expected_db_hash``,
    ``expected_user_db_hash``, ``expected_outputs``, ``required_actions``,
    ``required_assertions``, ``env_assertions``) or executable commands
    (``terminal_task``, ``grader_cmd``, ``grader_files``).
    """

    final_db = serializers.DictField(required=False)
    final_db_hash = serializers.CharField(required=False, allow_blank=True)
    final_user_db = serializers.DictField(required=False, allow_null=True)
    user_db_hash = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    db_hash_algorithm = serializers.CharField(required=False, allow_blank=True)
    executed_actions = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    actions_taken = serializers.ListField(child=serializers.JSONField(), required=False)
    user_actions_taken = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    tool_calls = serializers.ListField(child=serializers.JSONField(), required=False)
    outputs = serializers.ListField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False),
        required=False,
    )
    assertion_results = serializers.DictField(
        child=serializers.BooleanField(), required=False
    )
    env_assertion_results = serializers.DictField(
        child=serializers.BooleanField(), required=False
    )
    nl_assertions_ungraded = serializers.BooleanField(required=False)
    grading_status = serializers.CharField(required=False, allow_blank=True)
    turns_used = serializers.IntegerField(required=False)
    turns = serializers.IntegerField(required=False)
    max_turns = serializers.IntegerField(required=False, allow_null=True)
    terminated = serializers.BooleanField(required=False)
    task_id = serializers.CharField(required=False, allow_blank=True)
    domain = serializers.CharField(required=False, allow_blank=True)
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    upstream_revision = serializers.CharField(required=False, allow_blank=True)
    pytest_exit_code = serializers.IntegerField(required=False, allow_null=True)
    failed_tests = serializers.ListField(child=serializers.CharField(), required=False)
    duration_seconds = serializers.FloatField(required=False, allow_null=True)
    errored = serializers.BooleanField(required=False)
    error_reason = serializers.CharField(required=False, allow_blank=True)
    corpus_episode = HarnessCorpusEpisodeArtifactSerializer(
        required=False, allow_null=True
    )

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = sorted(set(data.keys()) - set(self.fields.keys()))
            if unknown:
                raise serializers.ValidationError(
                    {
                        key: ["Unexpected or forbidden benchmark artifact field."]
                        for key in unknown
                    }
                )
        return super().to_internal_value(data)


class HarnessBenchmarkJobFailureSerializer(serializers.Serializer):
    """Structured failure details from an E2B benchmark parity or seal worker job."""

    code = serializers.CharField(max_length=128)
    message = serializers.CharField(max_length=2000)
    stage = serializers.CharField(
        max_length=128, required=False, allow_blank=True, allow_null=True
    )


class HarnessBenchmarkVerdictSerializer(serializers.Serializer):
    """Strictly typed benchmark grader verdict emitted by the authenticated E2B controller."""

    schema_version = serializers.ChoiceField(
        choices=("futureagi.benchmark-verdict.v1",),
        required=False,
        allow_null=True,
    )
    grader_kind = serializers.CharField()
    benchmark_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    release_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    upstream_revision = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    task_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    passed = serializers.BooleanField()
    reward = serializers.FloatField(required=False, allow_null=True)
    timed_out = serializers.BooleanField(required=False)
    errored = serializers.BooleanField(required=False)
    reason = serializers.CharField(required=False, allow_blank=True)
    grading_status = serializers.ChoiceField(
        choices=("graded", "partial", "ungraded"),
        required=False,
        allow_null=True,
    )
    nl_assertions_ungraded = serializers.BooleanField(required=False)
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    verification_mode = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    db_hash_match = serializers.BooleanField(required=False, allow_null=True)
    db_hash_algorithm = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    final_db_hash = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    expected_db_hash = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    user_db_hash = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    expected_user_db_hash = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    actions_matched = serializers.BooleanField(required=False, allow_null=True)
    outputs_matched = serializers.BooleanField(required=False, allow_null=True)
    env_assertions_matched = serializers.BooleanField(required=False, allow_null=True)
    nl_assertions_matched = serializers.BooleanField(required=False, allow_null=True)
    fail_to_pass_matched = serializers.BooleanField(required=False, allow_null=True)
    pass_to_pass_matched = serializers.BooleanField(required=False, allow_null=True)
    reward_basis = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    turns_used = serializers.IntegerField(required=False, allow_null=True)
    max_turns = serializers.IntegerField(required=False, allow_null=True)
    judge_model_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    judge_prompt_digest = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    graded_at = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    details = serializers.DictField(required=False, allow_null=True)

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = sorted(set(data.keys()) - set(self.fields.keys()))
            if unknown:
                raise serializers.ValidationError(
                    {
                        key: ["Unexpected or forbidden benchmark verdict field."]
                        for key in unknown
                    }
                )
        return super().to_internal_value(data)


class HarnessBenchmarkRuntimeConfigSerializer(serializers.Serializer):
    """Typed runtime configuration overrides for benchmark parity and execution."""

    max_turns = serializers.IntegerField(min_value=1, max_value=500, required=False)
    timeout_seconds = serializers.IntegerField(
        min_value=1, max_value=3600, required=False
    )
    sandbox = serializers.ChoiceField(choices=("subprocess", "docker"), required=False)


class HarnessBenchmarkNonDeterministicPinningSerializer(serializers.Serializer):
    component = serializers.CharField(required=False)
    judge_model_id = serializers.CharField()
    judge_model_pin = serializers.CharField(required=False)
    temperature = serializers.FloatField()
    seed = serializers.IntegerField()
    judge_prompt_digest = serializers.CharField()
    repeats = serializers.IntegerField()


class HarnessBenchmarkRevisionSerializer(serializers.Serializer):
    revision = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    release_prefix = serializers.CharField()
    released_at = serializers.CharField(allow_blank=True)


class HarnessBenchmarkSplitsSerializer(serializers.Serializer):
    """Typed train/validation/test split counts for public benchmarks."""

    train = serializers.IntegerField(required=False)
    test = serializers.IntegerField(required=False)
    validation = serializers.IntegerField(required=False)


class HarnessBenchmarkSubsetPresetSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    size = serializers.IntegerField()
    count = serializers.IntegerField()
    splits = HarnessBenchmarkSplitsSerializer()


class HarnessBenchmarkCatalogEntrySerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    family = serializers.CharField()
    domain = serializers.CharField()
    category = serializers.CharField(required=False, allow_blank=True)
    runner_kind = serializers.CharField(required=False, allow_blank=True)
    modality = serializers.CharField()
    agent_type = serializers.CharField()
    description = serializers.CharField()
    summary = serializers.CharField()
    upstream = serializers.CharField()
    upstream_url = serializers.CharField()
    license = serializers.CharField()
    default_revision = serializers.CharField()
    latest_revision = serializers.CharField()
    available_revisions = HarnessBenchmarkRevisionSerializer(many=True)
    grader_kind = serializers.CharField()
    grader_label = serializers.CharField()
    metric_name = serializers.CharField()
    default_repeats = serializers.IntegerField()
    upstream_total_tasks = serializers.IntegerField()
    default_splits = HarnessBenchmarkSplitsSerializer()
    test_only = serializers.BooleanField()
    rl_allowed = serializers.BooleanField()
    rl_message = serializers.CharField(allow_null=True)
    access_status = serializers.ChoiceField(
        choices=("available", "needs_access", "coming_soon")
    )
    access_label = serializers.CharField()
    access_note = serializers.CharField(allow_null=True)
    license_spdx = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    license_label = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    commercial_use = serializers.BooleanField(required=False, allow_null=True)
    backed_task_count = serializers.IntegerField(required=False, allow_null=True)
    evaluation_only = serializers.BooleanField(required=False, allow_null=True)
    module = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    attribution = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    default_runtime_config = serializers.DictField()
    upstream_runtime_config = serializers.DictField()
    known_failure_task = serializers.CharField()
    sample_tasks = serializers.ListField(child=serializers.CharField())
    subset_presets = HarnessBenchmarkSubsetPresetSerializer(many=True)
    determinism = serializers.ChoiceField(
        choices=("deterministic", "pinned_nondeterministic")
    )
    deterministic_checks = serializers.ListField(child=serializers.CharField())
    llm_judged_checks = serializers.ListField(child=serializers.CharField())
    determinism_note = serializers.CharField(allow_blank=True)
    non_deterministic_pinning = HarnessBenchmarkNonDeterministicPinningSerializer(
        allow_null=True
    )
    source_mode = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


HarnessBenchmarkCatalogItemSerializer = HarnessBenchmarkCatalogEntrySerializer


class HarnessBenchmarkCatalogListSerializer(serializers.Serializer):
    results = HarnessBenchmarkCatalogEntrySerializer(many=True)


class HarnessBenchmarkImportCreateSerializer(serializers.Serializer):
    benchmark_id = serializers.CharField(max_length=128)
    upstream_revision = serializers.CharField(
        max_length=128, required=False, allow_blank=True, allow_null=True
    )
    task_selection_mode = serializers.ChoiceField(
        choices=("all", "subset"), default="all", required=False
    )
    subset_size = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    selected_task_ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        allow_empty=False,
        max_length=5000,
    )
    repeats = serializers.IntegerField(
        min_value=1, max_value=16, required=False, allow_null=True
    )
    runtime_config = HarnessBenchmarkRuntimeConfigSerializer(required=False)
    name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )
    supersedes_environment_id = serializers.UUIDField(required=False, allow_null=True)


class HarnessBenchmarkParityCheckRequestSerializer(serializers.Serializer):
    runtime_config = HarnessBenchmarkRuntimeConfigSerializer(required=False)


class HarnessBenchmarkParityFixRequestSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=("raise_limit_to_match", "match_upstream_config")
    )


class HarnessBenchmarkLockRequestSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )


class HarnessBenchmarkParityRowSerializer(serializers.Serializer):
    task = serializers.CharField()
    upstream = serializers.ChoiceField(choices=("pass", "fail"))
    hosted = serializers.ChoiceField(choices=("pass", "fail"))
    match = serializers.BooleanField()
    known_failure = serializers.BooleanField()


class HarnessBenchmarkParityMismatchSerializer(serializers.Serializer):
    task = serializers.CharField()
    why = serializers.CharField()
    fix_action = serializers.CharField()
    fix_label = serializers.CharField()
    config_key = serializers.CharField(allow_blank=True)
    current_value = serializers.JSONField(allow_null=True)
    upstream_value = serializers.JSONField(allow_null=True)


class HarnessBenchmarkUnadaptedTaskSerializer(serializers.Serializer):
    task = serializers.CharField()
    reason = serializers.CharField()


class HarnessBenchmarkGraderSubstitutionSerializer(serializers.Serializer):
    original = serializers.CharField()
    used = serializers.CharField()
    reason = serializers.CharField()


class HarnessBenchmarkParityReportSerializer(serializers.Serializer):
    benchmark_id = serializers.CharField()
    upstream_revision = serializers.CharField()
    matched = serializers.IntegerField()
    total = serializers.IntegerField()
    is_matched = serializers.BooleanField()
    known_failures = serializers.IntegerField()
    known_failure_task = serializers.CharField()
    known_failure_matched = serializers.BooleanField()
    reference_agent = serializers.CharField()
    verification_mode = serializers.CharField()
    source_mode = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    source_digest = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    fixture_digest = serializers.CharField()
    rows = HarnessBenchmarkParityRowSerializer(many=True)
    mismatch = HarnessBenchmarkParityMismatchSerializer(allow_null=True)
    determinism = serializers.ChoiceField(
        choices=("deterministic", "pinned_nondeterministic")
    )
    deterministic_checks = serializers.ListField(child=serializers.CharField())
    llm_judged_checks = serializers.ListField(child=serializers.CharField())
    determinism_note = serializers.CharField(allow_blank=True)
    non_deterministic_pinning = HarnessBenchmarkNonDeterministicPinningSerializer(
        allow_null=True
    )
    unadapted_tasks = serializers.ListField(
        child=serializers.JSONField(), required=False, default=list
    )
    grader_substitutions = serializers.ListField(
        child=serializers.JSONField(), required=False, default=list
    )

    def validate(self, attrs):
        from simulate.benchmark_adaptation_notices import (
            extract_benchmark_adaptation_notices,
        )

        unadapted, substitutions = extract_benchmark_adaptation_notices(
            expected_grader_kind="",
            parity={
                "unadapted_tasks": attrs.get("unadapted_tasks") or [],
                "grader_substitutions": attrs.get("grader_substitutions") or [],
            },
        )
        attrs["unadapted_tasks"] = unadapted
        attrs["grader_substitutions"] = substitutions
        return attrs


class HarnessBenchmarkLockedReleaseRefSerializer(serializers.Serializer):
    release_id = serializers.CharField()
    environment_release_id = serializers.UUIDField()
    environment_release_digest = serializers.CharField(allow_null=True)
    suite_release_id = serializers.UUIDField()
    suite_release_digest = serializers.CharField(allow_null=True)
    environment_id = serializers.UUIDField(allow_null=True)
    locked_at = serializers.CharField(allow_null=True)


class HarnessBenchmarkImportSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    benchmark_id = serializers.CharField()
    benchmark_name = serializers.CharField()
    upstream = serializers.CharField()
    upstream_url = serializers.CharField()
    license = serializers.CharField()
    upstream_revision = serializers.CharField()
    latest_revision = serializers.CharField()
    release_id = serializers.CharField()
    name = serializers.CharField()
    status = serializers.ChoiceField(
        choices=(
            "configured",
            "checking_parity",
            "parity_failed",
            "parity_passed",
            "locking",
            "locked",
        )
    )
    grader_kind = serializers.CharField()
    grader_label = serializers.CharField()
    metric_name = serializers.CharField()
    agent_type = serializers.CharField()
    category = serializers.CharField(required=False, allow_blank=True)
    runner_kind = serializers.CharField(required=False, allow_blank=True)
    determinism = serializers.ChoiceField(
        choices=("deterministic", "pinned_nondeterministic")
    )
    deterministic_checks = serializers.ListField(child=serializers.CharField())
    llm_judged_checks = serializers.ListField(child=serializers.CharField())
    determinism_note = serializers.CharField(allow_blank=True)
    non_deterministic_pinning = HarnessBenchmarkNonDeterministicPinningSerializer(
        allow_null=True
    )
    task_selection_mode = serializers.ChoiceField(choices=("all", "subset"))
    is_subset = serializers.BooleanField()
    subset_label = serializers.CharField(allow_null=True)
    selected_task_ids = serializers.ListField(child=serializers.CharField())
    selected_task_count = serializers.IntegerField()
    upstream_total_tasks = serializers.IntegerField()
    repeats = serializers.IntegerField()
    splits = HarnessBenchmarkSplitsSerializer()
    test_only = serializers.BooleanField()
    rl_allowed = serializers.BooleanField()
    rl_message = serializers.CharField(allow_null=True)
    runtime_config = serializers.DictField()
    parity = HarnessBenchmarkParityReportSerializer(allow_null=True)
    parity_matched = serializers.BooleanField()
    parity_job_id = serializers.UUIDField(allow_null=True, required=False)
    parity_job_status = serializers.ChoiceField(
        choices=HostedHarnessJob.State.choices, allow_null=True, required=False
    )
    lock_job_id = serializers.UUIDField(allow_null=True, required=False)
    lock_job_status = serializers.ChoiceField(
        choices=HostedHarnessJob.State.choices, allow_null=True, required=False
    )
    job_failure = HarnessBenchmarkJobFailureSerializer(allow_null=True, required=False)
    locked_release = HarnessBenchmarkLockedReleaseRefSerializer(allow_null=True)
    locked_environment_release_id = serializers.UUIDField(allow_null=True)
    locked_suite_release_id = serializers.UUIDField(allow_null=True)
    environment_id = serializers.UUIDField(allow_null=True)
    supersedes_environment_id = serializers.UUIDField(allow_null=True)
    locked_at = serializers.CharField(allow_null=True)
    created_at = serializers.CharField(allow_null=True)
    source_mode = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    unadapted_tasks = HarnessBenchmarkUnadaptedTaskSerializer(
        many=True, required=False, default=list
    )
    grader_substitutions = HarnessBenchmarkGraderSubstitutionSerializer(
        many=True, required=False, default=list
    )


class HarnessBenchmarkParitySummarySerializer(serializers.Serializer):
    is_matched = serializers.BooleanField()
    matched = serializers.IntegerField()
    total = serializers.IntegerField()
    known_failures = serializers.IntegerField()
    known_failure_task = serializers.CharField()
    known_failure_matched = serializers.BooleanField()
    verification_mode = serializers.CharField()
    source_mode = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    source_digest = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    fixture_digest = serializers.CharField(required=False, allow_blank=True)


class HarnessBenchmarkReleaseSummarySerializer(serializers.Serializer):
    """Typed public benchmark summary returned on Release Gallery entries."""

    source = serializers.CharField()  # type: ignore[assignment]  # the API field is named source, as Field's own
    is_locked = serializers.BooleanField()
    benchmark_id = serializers.CharField()
    benchmark_name = serializers.CharField()
    release_id = serializers.CharField()
    upstream = serializers.CharField()
    upstream_url = serializers.CharField()
    upstream_revision = serializers.CharField()
    upstream_total_tasks = serializers.IntegerField(required=False, allow_null=True)
    license = serializers.CharField()
    grader_kind = serializers.CharField()
    grader_label = serializers.CharField()
    metric_name = serializers.CharField()
    repeats = serializers.IntegerField()
    is_subset = serializers.BooleanField()
    subset_label = serializers.CharField(allow_null=True)
    splits = HarnessBenchmarkSplitsSerializer()
    test_only = serializers.BooleanField()
    rl_allowed = serializers.BooleanField()
    rl_message = serializers.CharField(allow_null=True)
    determinism = serializers.ChoiceField(
        choices=("deterministic", "pinned_nondeterministic")
    )
    determinism_note = serializers.CharField(allow_blank=True)
    non_deterministic_pinning = HarnessBenchmarkNonDeterministicPinningSerializer(
        allow_null=True
    )
    parity = HarnessBenchmarkParitySummarySerializer(allow_null=True)
    source_mode = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    category = serializers.CharField(required=False, allow_blank=True)
    runner_kind = serializers.CharField(required=False, allow_blank=True)


class HarnessBenchmarkReleaseMetadataSerializer(serializers.Serializer):
    """Frozen public benchmark metadata attached to a locked environment."""

    source = serializers.CharField(required=False, allow_null=True)  # type: ignore[assignment]  # the API field is named source, as Field's own
    benchmark_id = serializers.CharField()
    benchmark_name = serializers.CharField()
    release_id = serializers.CharField()
    upstream = serializers.CharField()
    upstream_url = serializers.CharField()
    upstream_revision = serializers.CharField()
    license = serializers.CharField()
    grader_kind = serializers.CharField()
    grader_label = serializers.CharField()
    metric_name = serializers.CharField()
    repeats = serializers.IntegerField()
    upstream_total_tasks = serializers.IntegerField()
    is_subset = serializers.BooleanField()
    subset_label = serializers.CharField(allow_null=True)
    splits = serializers.DictField()
    test_only = serializers.BooleanField()
    rl_allowed = serializers.BooleanField()
    rl_message = serializers.CharField(allow_null=True)
    is_locked = serializers.BooleanField()
    determinism = serializers.ChoiceField(
        choices=("deterministic", "pinned_nondeterministic")
    )
    deterministic_checks = serializers.ListField(child=serializers.CharField())
    llm_judged_checks = serializers.ListField(child=serializers.CharField())
    determinism_note = serializers.CharField(allow_blank=True)
    non_deterministic_pinning = serializers.DictField(allow_null=True)
    parity = serializers.DictField(allow_null=True)
    frozen_summary = serializers.CharField()
    category = serializers.CharField(required=False, allow_blank=True)
    runner_kind = serializers.CharField(required=False, allow_blank=True)
    source_mode = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    world_runtime = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class HarnessBenchmarkUpstreamUpdateSerializer(serializers.Serializer):
    """Single upstream benchmark revision update notice."""

    available = serializers.BooleanField()
    benchmark_id = serializers.CharField()
    current_revision = serializers.CharField()
    upstream_revision = serializers.CharField()
    release_id = serializers.CharField()
    not_comparable = serializers.BooleanField()
    not_comparable_label = serializers.CharField()
    action_label = serializers.CharField()
    summary = serializers.CharField()


class HarnessOfficialBenchmarkScoreSerializer(serializers.Serializer):
    """Official benchmark grader score kept strictly separate from Future AGI evals."""

    benchmark_id = serializers.CharField()
    benchmark_name = serializers.CharField()
    release_id = serializers.CharField()
    upstream_revision = serializers.CharField()
    grader_kind = serializers.CharField()
    grader_label = serializers.CharField()
    metric_name = serializers.CharField()
    repeats = serializers.IntegerField()
    score = serializers.FloatField(allow_null=True)
    passed = serializers.IntegerField()
    total = serializers.IntegerField()
    graded_tasks = serializers.IntegerField()
    excluded_tasks = serializers.IntegerField(required=False)
    ungraded_trials = serializers.IntegerField()
    errored_trials = serializers.IntegerField()
    grading_status = serializers.ChoiceField(choices=("graded", "partial", "ungraded"))
    is_subset = serializers.BooleanField()
    subset_label = serializers.CharField(allow_null=True)
    note = serializers.CharField()
