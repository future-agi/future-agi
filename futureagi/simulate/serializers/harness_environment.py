from __future__ import annotations

from collections.abc import Mapping
from typing import Any, get_args

from drf_yasg import openapi
from drf_yasg.inspectors import FieldInspector, NotHandled
from rest_framework import serializers

from model_hub.serializers.contracts import JsonObjectRequestField
from simulate.constants.harness_environment import (
    ACTORS_TABS,
    ADAPTATION_STATES,
    AGENT_TYPE_BROWSER,
    AGENT_TYPE_CHAT,
    AGENT_TYPE_COMPUTER,
    AGENT_TYPE_VOICE,
    ARCHIVE_KEYS_MAX,
    HAND_EDIT_KINDS,
    HAND_EDIT_OPS,
    RUN_KIND_ENVIRONMENT,
    RUN_KIND_SIMULATE,
    STATUS_APPLYING_SOURCES,
    STATUS_AWAITING_APPROVAL,
    STATUS_BUILDING,
    STATUS_COMPLETED,
    STATUS_DESIGNING,
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    STATUS_NEEDS_REVIEW,
    STATUS_READING,
    STATUS_READING_SOURCES,
    STATUS_RUNNING,
    STATUS_SOURCE_FAILED,
    WORKER_REASON_CODES,
    BulkArchiveSkipCode,
    HistoryKindChoice,
    ScenarioRunOutcomeChoice,
)
from simulate.constants.live_view import ReadinessLineStatus
from simulate.constants.remote_browser import (
    BrowserEgressPolicy,
    RemoteBrowserProvider,
)
from simulate.constants.run_outcome import OUTCOME_STATUSES
from simulate.constants.run_plan import RunPlanEditableField
from simulate.constants.run_unfinished import RUN_STATUS_REASON_CHOICES
from simulate.constants.scenario_faults import FAULT_MODES
from simulate.models import HarnessNudge, HarnessSourceReview, HostedHarnessJob
from simulate.models.harness_named_suites import MAX_SCENARIO_KEY_LENGTH
from simulate.models.harness_quality_review import QualityReviewStatus
from simulate.models.harness_scenario_batches import ScenarioSource
from simulate.models.harness_versioning import TaskSplit
from simulate.models.readiness_fix import LINE_STATES, ReadinessFixRun
from simulate.serializers.graded_pass import GradedPassFieldsSerializer
from simulate.serializers.harness_image_world import (
    HarnessReleaseContainerImageSerializer,
)
from simulate.serializers.harness_job import (
    TARGET_SYSTEM_PROMPT_MAX_CHARS,
    HarnessAgentConfigChangeSerializer,
    HarnessBuildSecretFileRefSerializer,
    HarnessCapabilityScopeSerializer,
    HarnessCredentialProbeResultSerializer,
    HarnessRunHeldBackSerializer,
    HarnessRunPinnedVersionsSerializer,
    HarnessRunWarningSerializer,
    RunLockedVersionLabelSerializer,
    RunStopSerializer,
)
from simulate.serializers.harness_named_suites import (
    HarnessScenarioNamedSuiteRefSerializer,
)
from simulate.serializers.harness_quality_review import (
    HarnessQualityReviewCountsSerializer,
    HarnessScenarioActorRefSerializer,
    HarnessScenarioQualityReviewSerializer,
)
from simulate.serializers.harness_source_selection import (
    HarnessSourceSelectionSerializer,
)
from simulate.serializers.hosted_harness_conversation import (
    HarnessLifecycleCountsSerializer,
)
from simulate.serializers.requests.run_test_evals import (
    EvalConfigUpdateRequestSerializer,
)
from simulate.serializers.response.run_test import RunVersionLabelSerializer
from simulate.serializers.trial_pass import (
    ScenarioSummaryFieldsSerializer,
    TrialPassFieldsSerializer,
)
from simulate.types import (
    LifecycleState,
    UnprovedNext,
    WorkerBinding,
    WorkerEnforcement,
)
from tfc.utils.api_serializers import (
    StrictInputSerializer,
    ViewerReadOnlyErrorSerializer,
)
from tfc.utils.serializer_fields import JsonValueField, StringOrArrayField


class _Labelled(serializers.Serializer):
    """A serializer with a `label` field. `label` is also an attribute every Field has, so the field is added in
    `get_fields` rather than declared on the class."""

    def get_fields(self) -> dict[str, serializers.Field]:
        return {**super().get_fields(), "label": serializers.CharField()}


class HarnessEnvironmentListQuerySerializer(serializers.Serializer):
    """Paging for the environments list.

    ``limit`` is named to match ``ExtendedPageNumberPagination``'s own query
    parameter so the two cannot disagree about what a page is.
    """

    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=100)
    agent_definition_id = serializers.UUIDField(required=False)
    project_id = serializers.UUIDField(
        required=False,
        help_text="Only environments of agents whose production traffic is this "
        "Observe project: linked to it, or its observability project.",
    )
    search = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=True, max_length=255
    )
    status = serializers.ChoiceField(
        required=False,
        choices=(
            STATUS_READING,
            STATUS_READING_SOURCES,
            STATUS_APPLYING_SOURCES,
            STATUS_SOURCE_FAILED,
            STATUS_NEEDS_REVIEW,
            STATUS_AWAITING_APPROVAL,
            STATUS_NEEDS_INPUT,
            STATUS_BUILDING,
            STATUS_RUNNING,
            STATUS_COMPLETED,
            STATUS_FAILED,
        ),
    )
    agent_type = serializers.ChoiceField(
        required=False,
        choices=(
            AGENT_TYPE_VOICE,
            AGENT_TYPE_CHAT,
            AGENT_TYPE_BROWSER,
            AGENT_TYPE_COMPUTER,
        ),
    )


class HarnessEnvironmentDetailQuerySerializer(serializers.Serializer):
    contract_version = serializers.ChoiceField(
        choices=(1, 2),
        default=1,
        help_text="Version 1 preserves legacy field shapes. Version 2 returns rich contract fields, described by the response's x-contract-version-2 schema.",
    )

    def to_internal_value(self, data):
        # QueryDict otherwise treats an explicitly blank optional selector as absent.
        return super().to_internal_value(dict(data.items()))


class HarnessEnvironmentSurfaceSitesSerializer(serializers.Serializer):
    """Editable Browser/CUA surface settings (stored separately from immutable build provenance)."""

    browser_allowed_sites = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True
    )
    browser_host_overrides = serializers.DictField(
        child=serializers.CharField(), required=False
    )
    browser_first_page = serializers.CharField(required=False, allow_blank=True)
    browser_viewport = serializers.DictField(required=False)
    browser_local_world = serializers.BooleanField(required=False)
    browser_read_only_writes = serializers.BooleanField(required=False)
    surface_works_by = serializers.ChoiceField(
        choices=["page", "screen"], required=False
    )
    simulated_sites = serializers.ListField(
        child=serializers.DictField(), required=False, allow_empty=True
    )
    action_limit = serializers.IntegerField(required=False, min_value=1, max_value=500)
    max_parallel_browsers = serializers.IntegerField(
        required=False, min_value=1, max_value=100
    )


class RemoteBrowserSummarySerializer(serializers.Serializer):
    """Secret-free summary of remote cloud browser settings."""

    provider = serializers.ChoiceField(
        choices=RemoteBrowserProvider.choices,
        required=False,
        allow_null=True,
    )
    egress_policy = serializers.ChoiceField(
        choices=BrowserEgressPolicy.choices,
        required=False,
        allow_null=True,
    )
    solve_captcha = serializers.BooleanField(required=False, allow_null=True)
    record_session = serializers.BooleanField(required=False, allow_null=True)
    block_heavy_media = serializers.BooleanField(required=False, allow_null=True)
    stealth = serializers.CharField(required=False, allow_null=True)
    verified = serializers.BooleanField(required=False, allow_null=True)
    session_timeout_s = serializers.IntegerField(required=False, allow_null=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if isinstance(instance, Mapping):
            return {k: v for k, v in data.items() if k in instance}
        return data


class UrlGymSummarySerializer(serializers.Serializer):
    """Summary of URL-to-Gym capture and replay provenance."""

    track = serializers.CharField(required=False, allow_null=True)
    mode = serializers.CharField(required=False, allow_null=True)
    target_url = serializers.CharField(required=False, allow_null=True)
    capture_epoch_ms = serializers.IntegerField(required=False, allow_null=True)
    archive_digest = serializers.CharField(required=False, allow_null=True)
    origins_count = serializers.IntegerField(required=False, allow_null=True)


class HarnessEnvironmentSurfaceSummarySerializer(serializers.Serializer):
    """Typed Browser/CUA surface summary with additive passthrough for legacy keys."""

    kind = serializers.CharField(required=False, allow_null=True)
    works_by = serializers.CharField(required=False, allow_null=True)
    live_sites = serializers.BooleanField(required=False, allow_null=True)
    rl_blocked_reason = serializers.CharField(required=False, allow_null=True)
    remote_browser = RemoteBrowserSummarySerializer(required=False, allow_null=True)
    url_gym = UrlGymSummarySerializer(required=False, allow_null=True)
    max_parallel_browsers = serializers.IntegerField(required=False, allow_null=True)
    simulated_sites = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
        allow_null=True,
    )
    allowed_sites = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
    )
    site_host_aliases = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
    )
    read_only_writes = serializers.BooleanField(required=False, allow_null=True)
    local_world = serializers.BooleanField(required=False, allow_null=True)
    viewport = serializers.DictField(
        child=JsonValueField(allow_null=True),
        required=False,
        allow_null=True,
    )
    first_page = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
    )
    desktop = JsonValueField(required=False, allow_null=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if isinstance(instance, Mapping):
            for key, value in instance.items():
                if key not in data:
                    data[key] = value
        return data


class HarnessEnvironmentSurfaceSitesResponseSerializer(serializers.Serializer):
    surface = HarnessEnvironmentSurfaceSummarySerializer(
        required=False,
        allow_null=True,
    )


class HarnessEnvironmentRenameSerializer(StrictInputSerializer):
    """Editable environment display name and single-field blocker settings for PATCH.

    Provide at least one of ``name``, ``start_command``, or ``session_id``.
    Blank values are rejected rather than treated as a reset, and omitted
    agent/environment settings remain untouched.
    """

    name = serializers.CharField(
        required=False,
        max_length=255,
        allow_blank=False,
        trim_whitespace=True,
        help_text="Updated display name for the environment.",
    )
    start_command = serializers.CharField(
        required=False,
        max_length=1000,
        allow_blank=False,
        trim_whitespace=True,
        help_text="Command that starts the agent server (fixes runtime_native_command_missing).",
    )
    session_id = serializers.CharField(
        required=False,
        max_length=255,
        allow_blank=False,
        trim_whitespace=True,
        help_text="Session ID field name used to keep conversation context across turns.",
    )
    allowed_egress_domains = serializers.ListField(
        child=serializers.RegexField(r"^(?:[A-Za-z0-9-]+\.)*[A-Za-z0-9-]+$"),
        required=False,
        help_text=(
            "Public hostnames allowed for outbound network access during agent runs."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        editable_fields = (
            "name",
            RunPlanEditableField.START_COMMAND.value,
            RunPlanEditableField.SESSION_ID.value,
            "allowed_egress_domains",
        )
        if not any(field_name in attrs for field_name in editable_fields):
            raise serializers.ValidationError(
                "Provide at least one of name, start_command, session_id, "
                "or allowed_egress_domains."
            )
        return attrs


class AgentVersionRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    version_number = serializers.IntegerField()
    ref = serializers.CharField(required=False, allow_null=True)
    commit_sha = serializers.CharField(required=False, allow_null=True)


class EnvironmentVersionRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    version_number = serializers.IntegerField()


class HarnessEnvironmentFieldsSerializer(serializers.Serializer):
    """One row of the environments list.

    ``description``, ``tools_count`` and ``sub_goals_count`` are null until
    authoring has produced the snapshot each comes from; they are reported as
    absent rather than as an empty string or a zero, which would read as "this
    environment has no tools".
    """

    id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(allow_null=True)
    domain = serializers.CharField(allow_null=True)
    source_kind = serializers.CharField()
    agent_type = serializers.ChoiceField(
        choices=(
            AGENT_TYPE_VOICE,
            AGENT_TYPE_CHAT,
            AGENT_TYPE_BROWSER,
            AGENT_TYPE_COMPUTER,
        ),
        allow_null=True,
    )
    status = serializers.ChoiceField(
        choices=(
            STATUS_READING,
            STATUS_READING_SOURCES,
            STATUS_APPLYING_SOURCES,
            STATUS_SOURCE_FAILED,
            STATUS_NEEDS_REVIEW,
            STATUS_BUILDING,
            STATUS_DESIGNING,
            STATUS_AWAITING_APPROVAL,
            STATUS_NEEDS_INPUT,
            STATUS_RUNNING,
            STATUS_COMPLETED,
            STATUS_FAILED,
        )
    )
    # The fine-grained pipeline stage behind ``status``, so a caller that draws a
    # progress bar does not have to infer it from the four-state pill.
    stage = serializers.CharField()
    scenario_count = serializers.IntegerField()
    sub_goals_count = serializers.IntegerField(allow_null=True)
    tools_count = serializers.IntegerField(allow_null=True)
    # 0 or 1 today: a job carries at most one test execution, so this counts
    # "has it been run" until run history becomes a table of its own.
    runs_count = serializers.IntegerField()
    # The agent version this environment tests by default; null before
    # versioning recorded one.
    agent_version = AgentVersionRefSerializer(allow_null=True)
    environment_version = EnvironmentVersionRefSerializer(allow_null=True)
    # Whether the environment follows its agent's production version or stays
    # pinned to the one above.
    agent_policy = serializers.ChoiceField(choices=("follow", "pinned"))
    benchmark_release = serializers.DictField(allow_null=True, required=False)
    upstream_update = serializers.DictField(allow_null=True, required=False)
    last_updated = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()


class RunEnvironmentRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class HarnessRunSummarySerializer(
    GradedPassFieldsSerializer,
    TrialPassFieldsSerializer,
    ScenarioSummaryFieldsSerializer,
):
    kind = serializers.ChoiceField(choices=(RUN_KIND_ENVIRONMENT, RUN_KIND_SIMULATE))
    test_execution_id = serializers.UUIDField()
    run_test_id = serializers.UUIDField()
    run_test_name = serializers.CharField(allow_blank=True)
    run_number = serializers.IntegerField(allow_null=True)
    status = serializers.CharField()
    stop = RunStopSerializer(
        allow_null=True,
        required=False,
        help_text="The run's Stop and how far it got confirmed; null for a run never stopped.",
    )
    status_reason = serializers.ChoiceField(
        choices=RUN_STATUS_REASON_CHOICES,
        allow_null=True,
        required=False,
        help_text="Why a failed or cancelled run ended; null for live, completed, or unclassified runs.",
    )
    environment = RunEnvironmentRefSerializer(allow_null=True)
    agent_version = AgentVersionRefSerializer(allow_null=True)
    environment_version = EnvironmentVersionRefSerializer(allow_null=True)
    # True when the run covered only some of the environment's scenarios;
    # null for a Simulate run, which has no environment to compare with.
    partial = serializers.BooleanField(allow_null=True)  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    outcome_passed = serializers.IntegerField(
        allow_null=True, help_text="Passed receipts; null for a run without receipts."
    )
    outcome_failed = serializers.IntegerField(
        allow_null=True,
        help_text="Failed verdicts, including errors attributed to the agent.",
    )
    outcome_errored = serializers.IntegerField(
        allow_null=True,
        help_text="Non-agent errors, excluded from failed verdicts and scoring.",
    )
    outcome_skipped = serializers.IntegerField(allow_null=True)
    outcome_cancelled = serializers.IntegerField(
        allow_null=True, help_text="Calls the user stopped; neither errored nor failed."
    )
    outcome_no_score = serializers.IntegerField(
        allow_null=True, help_text="Calls that ran with no pass or fail."
    )
    outcome_status = serializers.ChoiceField(
        choices=OUTCOME_STATUSES,
        allow_null=True,
        help_text="The run's verdict from its receipts; null for a run without receipts.",
    )
    pass_rate = serializers.IntegerField(
        allow_null=True,
        min_value=0,
        max_value=100,
        help_text="Passed as a whole percent of passed, failed, and skipped receipts; null if none are scored.",
    )
    scored = serializers.IntegerField(
        allow_null=True,
        help_text="Passed, failed, and skipped receipts; null for a run without receipts.",
    )
    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)


class HarnessEnvironmentAgentRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True)


class HarnessEnvironmentSerializer(HarnessEnvironmentFieldsSerializer):
    agent = HarnessEnvironmentAgentRefSerializer(allow_null=True)
    last_run = HarnessRunSummarySerializer(allow_null=True)
    last_completed_run = HarnessRunSummarySerializer(
        allow_null=True,
        required=False,
        help_text="Newest completed run of this environment, preserving completed pass rate while a newer run is live, stopping, cancelled, or failed.",
    )
    epoch_pickable = serializers.BooleanField(
        help_text="Whether Run Epoch can be picked for it: an uploaded or GitHub agent,"
        " with or without its agent version yet. Once picked, the plan says what is"
        " still missing."
    )


class HarnessEnvironmentStatusCountsSerializer(serializers.Serializer):
    reading = serializers.IntegerField()
    reading_sources = serializers.IntegerField()
    applying_sources = serializers.IntegerField()
    source_failed = serializers.IntegerField()
    needs_review = serializers.IntegerField()
    awaiting_approval = serializers.IntegerField()
    needs_input = serializers.IntegerField()
    building = serializers.IntegerField()
    running = serializers.IntegerField()
    completed = serializers.IntegerField()
    failed = serializers.IntegerField()


class HarnessEnvironmentListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = HarnessEnvironmentSerializer(many=True)
    status_counts = HarnessEnvironmentStatusCountsSerializer()
    listed_total = serializers.IntegerField(
        help_text="Every environment the list shows, before search and filters."
    )


class HarnessEnvironmentRunLinkSerializer(serializers.Serializer):
    run_test_id = serializers.UUIDField(allow_null=True)
    test_execution_id = serializers.UUIDField(allow_null=True)
    simulation_url = serializers.CharField(allow_null=True)


class HarnessEnvironmentAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True)
    provider = serializers.CharField(allow_null=True)
    versions_count = serializers.IntegerField()
    active_version = serializers.CharField(allow_null=True)


class HarnessEnvironmentConnectAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True)
    version_id = serializers.UUIDField()
    version = serializers.CharField()


class HarnessEnvironmentConnectSerializer(serializers.Serializer):
    """The newest connect of an agent onto the environment, ended or not."""

    job_id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=ADAPTATION_STATES)
    agent = HarnessEnvironmentConnectAgentSerializer(allow_null=True)
    failure = serializers.JSONField(allow_null=True)


class HarnessEnvironmentOverviewSerializer(HarnessEnvironmentFieldsSerializer):
    """The list row plus the counts the overview draws; each null until authored."""

    flows_count = serializers.IntegerField(allow_null=True)
    guardrails_count = serializers.IntegerField(allow_null=True)
    personas_count = serializers.IntegerField(allow_null=True)
    evaluations_count = serializers.IntegerField()
    run = HarnessEnvironmentRunLinkSerializer()
    agent = HarnessEnvironmentAgentSerializer(allow_null=True)
    container_image = HarnessReleaseContainerImageSerializer(
        allow_null=True, required=False
    )
    connect = HarnessEnvironmentConnectSerializer(allow_null=True)


class HarnessEnvironmentAddEvaluationSerializer(serializers.Serializer):
    """Which eval to add, by its exact name, and optionally whether it is required
    and the score from 0 to 1 it must reach."""

    name = serializers.CharField(
        max_length=255, allow_blank=False, trim_whitespace=True
    )
    required = serializers.BooleanField(required=False)  # type: ignore[assignment]  # the API field is named required, as Field's own
    pass_threshold = serializers.FloatField(min_value=0, max_value=1, required=False)


class HarnessEnvironmentRunEvaluationQueuedSerializer(serializers.Serializer):
    """What adding an eval from inside a run reports back.

    Not the environment detail -- the client refetches that itself.
    ``completed_calls`` is the finished calls the endpoint looked at, and the
    four others always partition it exactly.
    """

    queued = serializers.IntegerField(
        help_text=(
            "Stamped and scheduled for dispatch -- not yet dispatched. A "
            "call whose stamp committed but whose grading job then failed "
            "to queue is still counted here, not subtracted."
        )
    )
    skipped_existing = serializers.IntegerField()
    skipped_in_flight = serializers.IntegerField()
    skipped_pending = serializers.IntegerField()
    completed_calls = serializers.IntegerField()


class HarnessEnvironmentRunEvaluationsSerializer(serializers.Serializer):
    """Which of the environment's evals to grade a finished run's calls with again."""

    eval_config_ids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=True
    )
    # allow_null makes a form body without the key read as None (left
    # alone) rather than DRF's html default of False.
    enable_tool_evaluation = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Saved on the environment before grading starts; left as it is when absent.",
    )

    def validate_eval_config_ids(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Each evaluation can be sent only once.")
        return value

    def validate(self, attrs):
        if (
            not attrs.get("eval_config_ids")
            and attrs.get("enable_tool_evaluation") is not True
        ):
            raise serializers.ValidationError(
                {"eval_config_ids": ["This list may not be empty."]}
            )
        return attrs


class HarnessEnvironmentRunEvaluationsQueuedSerializer(serializers.Serializer):
    """What grading a run again reports back."""

    call_execution_count = serializers.IntegerField(
        help_text="How many of the run's calls were queued for grading."
    )


class HarnessEnvironmentEvalEditSerializer(EvalConfigUpdateRequestSerializer):
    """What may change on one of an environment's evals.

    The run-test page's edit fields without the two that also grade (grading
    a run again is its own request here) and without ``template_id``: an
    environment eval's id is derived from its template, so switching the
    template in place would leave a row whose id names a template it no
    longer has, and a later remove and re-add of that template would revive
    it with the wrong template. A switch is a remove and an add, which also
    runs the add route's offer and mapping checks. Every key is optional; the
    view refuses an empty body with its own sentence.
    """

    run = None
    test_execution_id = None
    template_id = None


class HarnessEnvironmentToolCallEvaluationSerializer(serializers.Serializer):
    """The tool-call judge's switch, sent as a whole state rather than a patch.

    Required, not defaulted: a body that forgets the key is a client bug, and
    silently reading it as ``false`` would turn "I meant to switch this on"
    into "I switched it off".
    """

    enable_tool_evaluation = serializers.BooleanField()


class HarnessEnvironmentEvalInputSerializer(serializers.Serializer):
    """Which stored piece of a call fills one of an eval's inputs: one of the harness's own sources, or any field or scenario column a person mapped.

    ``label`` is the only text a picker shows for a source: the frontend never
    computes which source fills a key.
    """

    key = serializers.CharField()
    source = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]


class HarnessEnvironmentOfferedEvalSerializer(serializers.Serializer):
    """One eval in the one list format the harness, the picker and the detail share.

    ``required_keys`` is the template's stored order and ``inputs`` is sorted
    by key; they are not aligned — pair them by ``key``. Every entry offered
    here already resolves all of its keys, so ``inputs`` is a description
    rather than a condition the caller has to check.
    """

    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    source = serializers.ChoiceField(choices=("system", "custom"))
    tags = serializers.ListField(child=serializers.CharField())
    required_keys = serializers.ListField(child=serializers.CharField())
    agent_type = serializers.ChoiceField(choices=(AGENT_TYPE_VOICE, AGENT_TYPE_CHAT))
    modality = serializers.ChoiceField(choices=("voice", "text", "any"))
    credits_per_run = serializers.FloatField()
    charges_judge_tokens = serializers.BooleanField()
    inputs = HarnessEnvironmentEvalInputSerializer(many=True)


class HarnessEnvironmentAvailableEvalsSerializer(serializers.Serializer):
    evaluations = HarnessEnvironmentOfferedEvalSerializer(many=True)


class HarnessEnvironmentProvenanceSerializer(serializers.Serializer):
    source = serializers.DictField()
    built_by = serializers.ChoiceField(choices=("alk", "repository"), allow_null=True)
    attempt = serializers.IntegerField(allow_null=True)
    snapshot = serializers.CharField(allow_null=True)
    digests = serializers.DictField(child=serializers.CharField(allow_null=True))
    authored_at = serializers.DictField(child=serializers.CharField(allow_null=True))


class HarnessEnvironmentAmendmentSerializer(serializers.Serializer):
    """One thing the builder changed after reading the source, and why.

    ``subject`` is blank where ALK's line carried no reason to split on, so the
    whole sentence travels as the note rather than being lost.
    """

    subject = serializers.CharField(allow_blank=True)
    note = serializers.CharField()


class HarnessEnvironmentCallActorSerializer(serializers.Serializer):
    """Someone on the person's side who is not the person, on the environment's list."""

    id = serializers.CharField()
    name = serializers.CharField()
    role = serializers.CharField(allow_blank=True)
    channel = serializers.CharField()
    # The caller persona's fields the voice is chosen from (name, gender, age_group, languages, accent and the rest),
    # kept as the runtime wrote them, any field it adds included.
    persona = JsonObjectRequestField()
    loudness_ratio = serializers.FloatField(required=False, allow_null=True)
    scenarios_count = serializers.IntegerField()


class HarnessEnvironmentCallActorTriggerSerializer(serializers.Serializer):
    """When an actor enters a call, or a scheduled action fires; only the keys its kind uses are present."""

    kind = serializers.ChoiceField(
        choices=(
            "always",
            "after_seconds",
            "on_tool",
            "contacted",
            "probability",
            "mid_journey",
            "on_keyword",
            "conditional",
        ),
        required=False,
    )
    seconds = serializers.FloatField(required=False)
    turn = serializers.IntegerField(required=False)
    tool = serializers.CharField(required=False, allow_blank=True)
    on_call = serializers.IntegerField(required=False)
    words = serializers.ListField(child=serializers.CharField(), required=False)
    p = serializers.FloatField(required=False)
    # `conditional`: the record collection watched and the field values that bring the actor in.
    collection = serializers.CharField(required=False, allow_blank=True)
    where = serializers.JSONField(required=False)


class HarnessEnvironmentScenarioActorActionSerializer(serializers.Serializer):
    """A world action the actor takes in the scenario, with its arguments as the world receives them."""

    action = serializers.CharField()
    arguments = serializers.JSONField(required=False)
    trigger = HarnessEnvironmentCallActorTriggerSerializer(required=False)


class HarnessEnvironmentScenarioCallActorSerializer(serializers.Serializer):
    """An actor a scenario includes: what they say in it and when, what they read, and the world actions they take."""

    id = serializers.CharField()
    instruction = serializers.CharField(
        allow_blank=True, required=False, trim_whitespace=False
    )
    # Kept as the runtime wrote it; any object is valid, with or without a `kind`.
    knowledge = serializers.ListField(child=JsonObjectRequestField(), required=False)
    # Absent or null: the actor comes in the way its own activation says.
    trigger = HarnessEnvironmentCallActorTriggerSerializer(
        required=False, allow_null=True
    )
    actions = HarnessEnvironmentScenarioActorActionSerializer(many=True, required=False)


class HarnessEnvironmentResolvedScenarioActorActionSerializer(
    HarnessEnvironmentScenarioActorActionSerializer
):
    """A scenario actor's world action as a scenario row shows it, with when the world takes it. Response only."""

    when_label = serializers.CharField(
        help_text="When the world takes the action, as a sentence."
    )

    class Meta:
        ref_name = "HarnessEnvironmentScenarioActorAction"


class HarnessEnvironmentResolvedScenarioActorSerializer(
    HarnessEnvironmentScenarioCallActorSerializer
):
    """A scenario's actor as a scenario row shows it: as the scenario holds it, plus who the actor is and when it
    comes in in this scenario, resolved against the cast. Response only."""

    class Meta:
        # Published under the scenario rows' existing definition name, which the resolved fields extend.
        ref_name = "HarnessEnvironmentScenarioCallActor"

    name = serializers.CharField(
        help_text="The actor's name; its id when the cast has no such actor."
    )
    role = serializers.CharField(allow_blank=True)
    channel = serializers.CharField(
        allow_null=True,
        help_text="How it speaks in the conversation; null: it acts through the world only.",
    )
    side = serializers.ChoiceField(choices=("caller", "world"))
    effective_trigger = HarnessEnvironmentCallActorTriggerSerializer(
        help_text="The trigger that runs: the scenario's own, else the actor's."
    )
    when_label = serializers.CharField(help_text="When it comes in, as a sentence.")
    timeout_label = serializers.CharField(
        allow_null=True,
        help_text="How long it waits and what then happens; null when it never waits.",
    )
    actions = HarnessEnvironmentResolvedScenarioActorActionSerializer(
        many=True, required=False
    )


class HarnessEnvironmentDoorProblemSerializer(serializers.Serializer):
    """Why a scenario cannot work on this agent as set."""

    code = serializers.ChoiceField(choices=("fault_unreachable", "actor_no_door"))
    message = serializers.CharField()


class HarnessToolArgumentSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.CharField(allow_null=True)
    unit = serializers.CharField(
        allow_null=True,
        help_text="The unit or format it is written in, where the name does not say.",
    )
    values = serializers.ListField(
        child=serializers.JSONField(),
        allow_null=True,
        help_text="The values it is allowed to take, where the agent limits them.",
    )
    required = serializers.BooleanField(  # type: ignore[assignment]  # the API field is named required, as Field's own
        allow_null=True,
        help_text="Whether a call needs it; null when the reading did not record it.",
    )
    min = serializers.FloatField(
        allow_null=True, help_text="The lowest value it accepts, where one is stated."
    )
    max = serializers.FloatField(
        allow_null=True, help_text="The highest value it accepts, where one is stated."
    )


class HarnessToolReturnSerializer(serializers.Serializer):
    name = serializers.CharField()
    kind = serializers.CharField(
        allow_blank=True,
        help_text="Its type and, where the name does not say, unit or format.",
    )


class HarnessToolTablesSerializer(serializers.Serializer):
    """The tables a tool reads and changes, where the contract records them."""

    recorded = serializers.BooleanField()
    read = serializers.ListField(child=serializers.CharField())
    changed = serializers.ListField(child=serializers.CharField())

    def get_fields(self) -> dict[str, serializers.Field]:
        return {
            **super().get_fields(),
            "label": serializers.CharField(help_text="What the Changes line says."),
        }


class HarnessEnvironmentToolStatusSerializer(serializers.Serializer):
    """One contract tool as the Tools card shows it, from the contract's own reading of it."""

    tool = serializers.CharField()
    status = serializers.ChoiceField(
        choices=("simulated", "in_process", "surface", "unsupported", "unknown"),
        help_text="simulated: the world's door stands in front of it; in_process: it runs inside the agent; "
        "surface: it drives the simulated browser or desktop surface; "
        "unsupported: it reaches a system the test world has no copy of; unknown: the build read nothing about it.",
    )
    status_label = serializers.CharField(
        help_text="What a test does with it, in words."
    )
    status_reason = serializers.CharField(
        allow_null=True,
        help_text="Why a test cannot run an unsupported tool, as the run's own refusal says it; null otherwise.",
    )
    reset_between_trials = serializers.BooleanField(
        allow_null=True,
        help_text="Restored to the seeded records before each trial; null when not known.",
    )
    runs_at = serializers.CharField(
        allow_null=True,
        help_text="The agent's callable or the tools service's method and route.",
    )
    writes = serializers.BooleanField(
        help_text="It changes records, as the world's door decides: its declared effect, else its HTTP method."
    )
    description = serializers.CharField(allow_blank=True)
    arguments = HarnessToolArgumentSerializer(many=True)
    returns = HarnessToolReturnSerializer(
        many=True, help_text="Empty when the contract did not record what it returns."
    )
    requires = serializers.ListField(
        child=serializers.CharField(),
        help_text="Tools that must have run before it stops refusing.",
    )
    refuses = serializers.CharField(
        allow_blank=True, help_text="When it refuses, in the contract's words."
    )
    effect = serializers.ChoiceField(
        choices=("read", "write", "unknown"),
        help_text="What its entrypoint declares; unknown when it declares neither.",
    )
    effects = serializers.CharField(
        allow_blank=True,
        help_text="What a call changes or clears, in the contract's words.",
    )
    tables = HarnessToolTablesSerializer()


class HarnessApprovalOptionSerializer(_Labelled):
    value = serializers.CharField()


class HarnessFaultModeSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=FAULT_MODES)
    hint = serializers.CharField(help_text="The line shown under the choice.")
    approval_options = HarnessApprovalOptionSerializer(
        many=True,
        required=False,
        help_text="On approval_required only: the world actions the cast's actors hold that the approval could be "
        "recorded by, each with who holds it.",
    )

    def get_fields(self) -> dict[str, serializers.Field]:
        # `label` and `fields` are names Serializer attributes have, so these fields are added here.
        fields = super().get_fields()
        fields["label"] = serializers.CharField()
        fields["fields"] = serializers.ListField(
            child=serializers.ChoiceField(
                choices=(
                    "on_call",
                    "delay_seconds",
                    "status",
                    "message",
                    "approval",
                    "approved_when",
                )
            ),
            help_text="The fault values this mode reads; the editor asks for these and no others.",
        )
        return fields


class HarnessFaultDefaultsSerializer(serializers.Serializer):
    """What a fault that leaves a value out gets."""

    on_call = serializers.IntegerField()
    delay_seconds = serializers.FloatField()
    status = serializers.IntegerField()


class HarnessFaultRangeSerializer(serializers.Serializer):
    min = serializers.FloatField()
    max = serializers.FloatField()


class HarnessFaultFloorSerializer(serializers.Serializer):
    min = serializers.IntegerField()


class HarnessFaultLengthSerializer(serializers.Serializer):
    max_length = serializers.IntegerField()


class HarnessFaultBoundsSerializer(serializers.Serializer):
    on_call = HarnessFaultFloorSerializer()
    delay_seconds = HarnessFaultRangeSerializer()
    status = HarnessFaultRangeSerializer()
    message = HarnessFaultLengthSerializer()


class HarnessEnvironmentFaultTargetSerializer(serializers.Serializer):
    """A contract tool a scenario's fault can name."""

    tool = serializers.CharField()
    action = serializers.CharField(
        help_text="The world action a fault on this tool names."
    )
    reachable = serializers.BooleanField(
        help_text="The world's door stands in front of it, so a fault applies."
    )
    writes = serializers.BooleanField(
        help_text="It changes records, so a timeout after the change commits means something."
    )
    modes = HarnessFaultModeSerializer(
        many=True,
        help_text="The modes the world can apply to it: none when it cannot hold its calls; an answer lost after the "
        "change only when it writes.",
    )
    defaults = HarnessFaultDefaultsSerializer()
    bounds = HarnessFaultBoundsSerializer()


class HarnessEnvironmentCatalogueSubGoalSerializer(serializers.Serializer):
    """One catalogue entry, carrying the code that settles it where there is any.

    ``check`` is the Python ALK wrote against what the run left behind. A judged
    sub-goal has none and carries ``claim`` instead, so exactly one of the two is
    populated.
    """

    name = serializers.CharField()
    what = serializers.CharField(allow_blank=True)
    kind = serializers.ChoiceField(choices=("checkpoint", "judge"))
    claim = serializers.CharField(allow_blank=True)
    check = serializers.CharField(allow_blank=True)
    output = serializers.CharField(allow_blank=True)
    overlay = serializers.CharField(allow_blank=True)


class HarnessEnvironmentOriginSerializer(serializers.Serializer):
    kind = serializers.CharField()
    path = serializers.CharField(required=False, allow_blank=True)
    field = serializers.CharField(required=False, allow_blank=True)
    line = serializers.IntegerField(required=False, allow_null=True)
    sha256 = serializers.CharField(required=False, allow_null=True)


class HarnessEnvironmentContractItemSerializer(serializers.Serializer):
    text = serializers.CharField()
    short = serializers.CharField(required=False, allow_null=True)
    origin = HarnessEnvironmentOriginSerializer(required=False, allow_null=True)
    enforced_by = serializers.ListField(child=serializers.CharField(), required=False)
    sub_goal = serializers.CharField(required=False, allow_blank=True)


class HarnessEnvironmentAmendmentDetailSerializer(serializers.Serializer):
    subject = serializers.CharField()
    kind = serializers.ChoiceField(choices=("unreachable_tool", "contract_change"))
    reason = serializers.CharField()


class HarnessEnvironmentActorSerializer(serializers.Serializer):
    name = serializers.CharField()
    role = serializers.CharField()
    origin = HarnessEnvironmentOriginSerializer()


class HarnessEnvironmentSchemaColumnSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.CharField(allow_blank=True)
    enum = serializers.ListField(
        child=serializers.CharField(allow_blank=True), required=False, allow_null=True
    )
    pk = serializers.BooleanField(required=False, allow_null=True)
    nullable = serializers.BooleanField(required=False, allow_null=True)
    references = serializers.CharField(required=False, allow_null=True)


class HarnessEnvironmentSchemaTableSerializer(serializers.Serializer):
    name = serializers.CharField()
    columns = HarnessEnvironmentSchemaColumnSerializer(many=True)
    primary_key = serializers.ListField(child=serializers.CharField())
    foreign_keys = serializers.ListField(child=serializers.JSONField())


class HarnessEnvironmentToolCertificationSerializer(serializers.Serializer):
    tool = serializers.CharField()
    availability = serializers.ChoiceField(
        choices=("certified", "runtime_only", "rejected")
    )
    probe_mode = serializers.ChoiceField(
        choices=("read_only", "disposable_world", "provider_sandbox", "runtime_only")
    )
    reason = serializers.CharField(allow_blank=True)


class HarnessEnvironmentSeedSerializer(serializers.Serializer):
    value = serializers.CharField(
        help_text="Decimal string preserving the full integer seed without JavaScript precision loss. The internal harness seed remains an integer."
    )
    controls = serializers.ListField(
        child=serializers.CharField(),
        help_text="Platform-derived scope for the supported hosted ALK runtime, not an ALK-reported capability. scenario_world_rng controls world initialization randomness, not model responses or conversation replay.",
    )


class HarnessEnvironmentEndConditionsSerializer(serializers.Serializer):
    """What stops a run, and the vocabulary its calls end with.

    Both limits are null before authoring: a turn budget lives on the scenarios,
    and neither is invented from a default the run would not actually use.
    """

    max_turns = serializers.IntegerField(allow_null=True)
    max_duration_seconds = serializers.IntegerField(allow_null=True)
    clock = serializers.ChoiceField(choices=("real-time", "stepped"))
    ended_reasons = serializers.ListField(child=serializers.CharField())
    terminate_reasons = serializers.ListField(child=serializers.CharField())
    truncate_reasons = serializers.ListField(child=serializers.CharField())
    seed = HarnessEnvironmentSeedSerializer(required=False)


class HarnessEnvironmentWorkerSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(required=False, allow_blank=True)
    display_name = serializers.CharField(
        help_text="What the cards call it: its name, else its id."
    )
    tools = serializers.ListField(child=serializers.CharField())
    # The tools it may use when narrower than what its code holds; empty means all of `tools`.
    allowed_tools = serializers.ListField(child=serializers.CharField())
    # The tools the cards list: its allowed tools when narrower, else every tool its code holds.
    tools_shown = serializers.ListField(child=serializers.CharField())
    # `not_declared` when its contract entry does not say how it reaches the world.
    binding = serializers.ChoiceField(choices=get_args(WorkerBinding))
    # How the world holds it to its limits, and the words the cards show: with no trial, a separate worker's is not
    # known and a shared one's is not enforced.
    enforcement = serializers.ChoiceField(choices=get_args(WorkerEnforcement))
    enforcement_label = serializers.CharField()
    address_env = serializers.CharField(required=False, allow_blank=True)
    # The process that runs it alone, when the app serves it as its own service.
    process = serializers.CharField(required=False, allow_blank=True)


class DesignUntestableRuleSerializer(serializers.Serializer):
    id = serializers.CharField(allow_blank=True, required=False, default="")
    text = serializers.CharField()
    reason = serializers.CharField(allow_blank=True)
    removed = serializers.BooleanField(required=False, default=False)


class HarnessEnvironmentContractSerializer(serializers.Serializer):
    """The agent contract as ALK wrote it, passed through, plus how it was built.

    Every field is optional because older jobs predate some of them; absent means
    the reader did not record it, not that it is empty.
    """

    agent = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    one_liner = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    modality = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    call_direction = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    domain = serializers.JSONField(required=False, allow_null=True)
    system_prompt = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    system_prompt_origin = HarnessEnvironmentOriginSerializer(
        required=False, allow_null=True
    )
    system_prompt_excerpt = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    tools: serializers.Field = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
        allow_null=True,
        help_text="ALK tool specifications, including origin, legacy effect text, optional effect_kind (read, write, external, control), and effect_evidence {origin, excerpt}.",
    )
    real_use_cases: serializers.Field = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    real_use_case_details = HarnessEnvironmentContractItemSerializer(
        many=True, required=False, allow_null=True
    )
    hard_constraints: serializers.Field = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    hard_constraint_details = HarnessEnvironmentContractItemSerializer(
        many=True, required=False, allow_null=True
    )
    untestable_rules = DesignUntestableRuleSerializer(
        many=True, required=False, allow_null=True
    )
    runtime = serializers.JSONField(required=False, allow_null=True)
    dependencies = serializers.ListField(
        child=serializers.JSONField(), required=False, allow_null=True
    )
    runtime_dependencies = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
        allow_null=True,
        help_text="Runtime dependencies with used_by containing only consumers identified by ALK.",
    )
    implementation = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    tool_entrypoints: serializers.Field = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
        allow_null=True,
        help_text="Implementation seams with source code where available, implementation_origin, and provider_function {url, parameters} for provider functions. Parameters retain the provider JSON Schema after secret redaction.",
    )
    data_store: serializers.Field = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text="ALK datastore facts. configured_by remains a string; optional location and configuration {source, ref, section} carry observed configuration evidence.",
    )
    data_schema: serializers.Field = serializers.JSONField(
        required=False, allow_null=True
    )
    base_environment = serializers.JSONField(required=False, allow_null=True)
    refusal_signature = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    data_schema_columns = serializers.DictField(
        child=serializers.ListField(child=HarnessEnvironmentSchemaColumnSerializer()),
        required=False,
        allow_null=True,
    )
    data_schema_tables = HarnessEnvironmentSchemaTableSerializer(
        many=True, required=False
    )
    tool_certification = HarnessEnvironmentToolCertificationSerializer(
        many=True, required=False
    )
    workers = HarnessEnvironmentWorkerSerializer(
        many=True,
        required=False,
        allow_null=True,
        help_text="The workers the app's source declares; a run shows which of them took part.",
    )
    open_questions = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    amendments: serializers.Field = HarnessEnvironmentAmendmentSerializer(many=True)
    amendment_details = HarnessEnvironmentAmendmentDetailSerializer(
        many=True, required=False, allow_null=True
    )
    actors = HarnessEnvironmentActorSerializer(
        many=True, required=False, allow_null=True
    )
    sub_goals = HarnessEnvironmentCatalogueSubGoalSerializer(many=True)
    call_actors = HarnessEnvironmentCallActorSerializer(many=True)
    door_reach = serializers.DictField(
        child=serializers.BooleanField(),
        required=False,
        help_text="Per tool: whether the world's door stands in front of it, so actors can take it and faults apply.",
    )
    production_only = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Tools that reach a system the environment has no copy of: Unsupported for this controlled test.",
    )
    tool_status = HarnessEnvironmentToolStatusSerializer(many=True)
    from_draft = serializers.BooleanField(
        required=False,
        help_text="Whether this is an open draft's contract, which no run uses until the draft is saved.",
    )
    fault_targets = HarnessEnvironmentFaultTargetSerializer(many=True)
    end_conditions = HarnessEnvironmentEndConditionsSerializer()
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    chosen_evals = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    provenance = HarnessEnvironmentProvenanceSerializer()


class HarnessEnvironmentPersonaSerializer(serializers.Serializer):
    """One distinct caller; ALK's persona fields plus the scenarios it appears in."""

    name = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    scenario_keys = serializers.ListField(child=serializers.CharField())

    def to_representation(self, instance):
        return dict(instance)


class HarnessEnvironmentStoreTableSerializer(serializers.Serializer):
    name = serializers.CharField()
    rows = serializers.IntegerField()
    internal = serializers.BooleanField(required=False)
    columns = HarnessEnvironmentSchemaColumnSerializer(
        many=True, required=False, allow_null=True
    )


class HarnessEnvironmentStoreSerializer(serializers.Serializer):
    """One built store and the tables it was seeded with.

    Counts come from the sealed build output, so a store appears only once the
    world has been built. ``tables`` is populated for postgres stores; another
    engine records no per-table counts and is left out rather than reported as
    empty.
    """

    capability = serializers.CharField(allow_blank=True)
    engine = serializers.CharField(allow_blank=True)
    strategy = serializers.CharField(allow_blank=True)
    tables = HarnessEnvironmentStoreTableSerializer(many=True)
    total_rows = serializers.IntegerField()


class HarnessEnvironmentTableFieldSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.CharField()


class HarnessEnvironmentWorldTableSerializer(serializers.Serializer):
    """One of the world's own tables: the harness's tables are never listed."""

    name = serializers.CharField()
    rows = serializers.IntegerField()
    note = serializers.CharField(
        allow_null=True, help_text="The store it lives in: capability and engine."
    )

    def get_fields(self) -> dict[str, serializers.Field]:
        # `fields` is the name of the Serializer attribute holding them, so this field is added here.
        return {
            **super().get_fields(),
            "fields": HarnessEnvironmentTableFieldSerializer(
                many=True,
                help_text="Its fields as the contract's data schema gives them; empty when it gives none.",
            ),
        }


class HarnessEnvironmentWorldSerializer(serializers.Serializer):
    runtime = serializers.DictField(child=JsonValueField(allow_null=True))
    personas = HarnessEnvironmentPersonaSerializer(many=True)
    stores = HarnessEnvironmentStoreSerializer(many=True)
    tables = HarnessEnvironmentWorldTableSerializer(many=True)
    total_rows = serializers.IntegerField(help_text="The seeded rows across `tables`.")
    surface = HarnessEnvironmentSurfaceSummarySerializer(
        required=False,
        allow_null=True,
        help_text="Browser/desktop surface configuration when present.",
    )


class HarnessEnvironmentSubGoalSerializer(serializers.Serializer):
    name = serializers.CharField()
    what = serializers.CharField(required=False, allow_blank=True)
    kind = serializers.ChoiceField(choices=("checkpoint", "judge"), required=False)
    claim = serializers.CharField(required=False, allow_blank=True)
    output = serializers.CharField(required=False, allow_blank=True)
    overlay = serializers.CharField(required=False, allow_blank=True)


class HarnessEnvironmentScenarioSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    scenario_id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)
    instruction = serializers.CharField(allow_blank=True)
    use_case = serializers.CharField(allow_null=True)
    branch = serializers.CharField(allow_null=True)
    tests = serializers.CharField(allow_null=True)
    fixture = serializers.DictField(
        child=JsonValueField(allow_null=True), allow_null=True
    )
    steps = serializers.IntegerField(allow_null=True)
    sub_goals = HarnessEnvironmentSubGoalSerializer(many=True)
    actors = HarnessEnvironmentResolvedScenarioActorSerializer(many=True)
    door_problem = HarnessEnvironmentDoorProblemSerializer(allow_null=True)
    persona = serializers.DictField(
        child=JsonValueField(allow_null=True), allow_null=True
    )
    situation = serializers.CharField(allow_null=True)
    outcome = serializers.CharField(allow_null=True)
    status = serializers.CharField()
    call_execution_id = serializers.UUIDField(allow_null=True)
    surface_task = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, allow_null=True
    )


class HarnessEnvironmentSelectedEvalSerializer(HarnessEnvironmentOfferedEvalSerializer):
    """One eval this environment is graded by: the same entry plus its id.

    Only the configs that carry a mapping are listed; the rows ingestion
    creates for the harness's own result columns are bound to the run but were
    never selected. ``editable`` is therefore always true here. ``runnable`` is
    false for a saved eval that reads the call recording on an environment whose
    artifact level keeps none: the row stays listed so it can be removed, and
    the frontend warns that it cannot run. Both are kept so the frontend reads
    one rule for every eval list.
    """

    id = serializers.UUIDField()
    runnable = serializers.BooleanField()
    editable = serializers.BooleanField()
    required = serializers.BooleanField()  # type: ignore[assignment]  # the API field is named required, as Field's own
    optional = serializers.BooleanField(
        help_text="A failing score never fails the call: another evaluation is required and this one is not."
    )
    pass_threshold = serializers.FloatField(min_value=0, max_value=1)


class HarnessEnvironmentSuggestedEvalSerializer(
    HarnessEnvironmentOfferedEvalSerializer
):
    """An eval the build suggests but nobody has added yet; it scores nothing until added."""

    required = serializers.BooleanField()  # type: ignore[assignment]  # the API field is named required, as Field's own
    pass_threshold = serializers.FloatField(min_value=0, max_value=1)


class HarnessEnvironmentBuildRetryRequestSerializer(serializers.Serializer):
    """Optional options when retrying a stopped environment build."""

    start_over = serializers.BooleanField(required=False, default=False)


class HarnessEnvironmentBuildRetrySerializer(serializers.Serializer):
    """A stopped build queued again, and where it starts."""

    environment_id = serializers.UUIDField()
    state = serializers.CharField()
    resume_from = serializers.ChoiceField(
        choices=("start", "world", "scenarios", "validation", "checks")
    )


class HarnessEnvironmentBuildResumeRequestSerializer(serializers.Serializer):
    """User-supplied inputs to validate and resume a paused or stopped build."""

    secret_values = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        default=dict,
    )
    env_values = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        default=dict,
    )
    secret_files = serializers.DictField(
        child=HarnessBuildSecretFileRefSerializer(),
        required=False,
        default=dict,
    )
    agent_config = serializers.DictField(
        child=JsonValueField(),
        required=False,
        default=dict,
    )
    answers = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        default=dict,
    )
    start_over = serializers.BooleanField(required=False, default=False)


class HarnessEnvironmentBuildResumeResponseSerializer(serializers.Serializer):
    """Result of validating inputs and resuming an environment build."""

    environment_id = serializers.UUIDField()
    state = serializers.CharField()
    resume_from = serializers.ChoiceField(
        choices=("start", "world", "scenarios", "validation", "checks")
    )
    new_agent_version_id = serializers.UUIDField(allow_null=True, required=False)
    new_agent_version_number = serializers.IntegerField(allow_null=True, required=False)
    probes = HarnessCredentialProbeResultSerializer(
        many=True,
        required=False,
        default=list,
    )


class HarnessEnvironmentEvalRequirementSerializer(serializers.Serializer):
    """Whether an added eval must pass, and the score from 0 to 1 it must reach.

    Either may be left out; a body with neither is refused."""

    required = serializers.BooleanField(required=False)  # type: ignore[assignment]  # the API field is named required, as Field's own
    pass_threshold = serializers.FloatField(min_value=0, max_value=1, required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Nothing to change")
        return attrs


class HarnessEnvironmentResultSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    status = serializers.CharField()
    attempt_number = serializers.IntegerField()
    evaluations = serializers.ListField(child=serializers.JSONField())
    coverage = serializers.DictField()


class HarnessEnvironmentEvaluationsSerializer(serializers.Serializer):
    """What will judge the runs, and what each run was judged as."""

    selected = HarnessEnvironmentSelectedEvalSerializer(many=True)
    suggested = HarnessEnvironmentSuggestedEvalSerializer(many=True, required=False)
    results = HarnessEnvironmentResultSerializer(many=True)


class HarnessEnvironmentCredentialFileSerializer(serializers.Serializer):
    """One uploaded credential file, named by where it is mounted.

    The filename is not carried: on a managed sandbox the file crosses as an
    encrypted JSON secret rather than a stored file, so the environment variable
    it mounts under is the only name that survives.
    """

    environment_name = serializers.CharField()


class HarnessEnvironmentAgentSettingsSerializer(serializers.Serializer):
    """How the agent was reached, with every credential reduced to its name.

    ``secrets`` and ``credential_files`` partition ``secret_refs`` into typed
    values and uploaded files, which are replaced differently: a file cannot be
    shown or re-entered as text. ``secret_refs`` keeps every alias for callers
    written before the split.
    """

    connector = serializers.CharField(allow_null=True)
    mode = serializers.CharField(allow_null=True)
    call_direction = serializers.CharField(allow_null=True)
    config = serializers.DictField()
    secret_refs = serializers.ListField(child=serializers.CharField())
    secrets = serializers.ListField(child=serializers.CharField())
    credential_files = HarnessEnvironmentCredentialFileSerializer(many=True)


class HarnessEnvironmentSettingsSerializer(serializers.Serializer):
    """How this environment runs: the request it was built from, plus one switch.

    Everything but ``enable_tool_evaluation`` is a record of how the
    environment was built and cannot be edited; secrets are names only.
    ``enable_tool_evaluation`` is the tool-call judge's switch, written by
    ``PUT evaluations/tool-call/``. Never null: an environment with no run
    test reads ``false``.
    """

    schema_version = serializers.CharField(allow_null=True)
    source = serializers.DictField(child=JsonValueField(allow_null=True))
    agent = HarnessEnvironmentAgentSettingsSerializer()
    runtime = serializers.DictField(
        child=JsonValueField(allow_null=True), allow_null=True
    )
    security = serializers.DictField(
        child=JsonValueField(allow_null=True), allow_null=True
    )
    artifacts = serializers.DictField(
        child=JsonValueField(allow_null=True), allow_null=True
    )
    scenario_count = serializers.IntegerField(allow_null=True)
    seed = serializers.CharField(
        allow_null=True,
        help_text="Decimal string preserving the full internal integer seed without JavaScript precision loss.",
    )
    enable_tool_evaluation = serializers.BooleanField()
    allow_production_scenarios = serializers.BooleanField(required=False, default=True)
    workspace_id = serializers.UUIDField(allow_null=True, required=False)


class HarnessCompositionReleaseSerializer(serializers.Serializer):
    digest = serializers.CharField()
    name = serializers.CharField()


class HarnessCompositionScenarioSerializer(serializers.Serializer):
    key = serializers.CharField()
    origin = serializers.ChoiceField(choices=("base", "specialized", "custom"))
    derived_from = serializers.CharField(allow_null=True)


class HarnessCompositionRuleSerializer(serializers.Serializer):
    id = serializers.CharField()
    text = serializers.CharField(allow_blank=True)


class HarnessCompositionSuiteSerializer(serializers.Serializer):
    digest = serializers.CharField()
    name = serializers.CharField()
    parent_digest = serializers.CharField(allow_null=True)
    policy_profile = serializers.JSONField()
    unscored_agent_rules = HarnessCompositionRuleSerializer(
        many=True,
        help_text="The environment's agent_policy rules no scenario in this suite grades.",
    )
    scenarios = HarnessCompositionScenarioSerializer(many=True)


class HarnessCompositionBindingSerializer(serializers.Serializer):
    digest = serializers.CharField()
    mode = serializers.ChoiceField(choices=("canonical", "tool_routed"))
    agent_tools = serializers.ListField(child=serializers.JSONField())
    tools = serializers.ListField(child=serializers.JSONField())


class HarnessCompositionAgentSerializer(serializers.Serializer):
    agent_definition_id = serializers.UUIDField()
    agent_version_id = serializers.UUIDField()
    connector = serializers.CharField()
    name = serializers.CharField(allow_null=True)
    version_name = serializers.CharField(allow_null=True)


class HarnessCompositionProofSerializer(serializers.Serializer):
    passed = serializers.BooleanField()
    scenarios = serializers.JSONField()


class HarnessCompositionSerializer(serializers.Serializer):
    """What a composition is made of: releases, suite, binding and its proof.

    ``alignment`` is the adaptation's alignment (admission, mapped and unsupported tools,
    extension candidates, unscorable scenarios, policy conflicts); null for a canonical
    composition.
    """

    environment = HarnessCompositionReleaseSerializer(many=True)
    suite = HarnessCompositionSuiteSerializer()
    binding = HarnessCompositionBindingSerializer()
    agent = HarnessCompositionAgentSerializer()
    alignment = serializers.JSONField(allow_null=True)
    binding_proof = HarnessCompositionProofSerializer(allow_null=True)


class HarnessEnvironmentDetailSerializer(serializers.Serializer):
    """One environment. ``contract`` and ``world`` are null until authoring finishes;
    ``composition`` is null unless the environment is a release composition."""

    id = serializers.UUIDField()
    overview = HarnessEnvironmentOverviewSerializer()
    contract = HarnessEnvironmentContractSerializer(allow_null=True)
    world = HarnessEnvironmentWorldSerializer(allow_null=True)
    scenarios = HarnessEnvironmentScenarioSerializer(many=True)
    evaluations = HarnessEnvironmentEvaluationsSerializer()
    settings = HarnessEnvironmentSettingsSerializer()
    composition = HarnessCompositionSerializer(allow_null=True)
    actors_tab = serializers.ChoiceField(
        choices=ACTORS_TABS,
        allow_null=True,
        help_text="edit: the cast is edited on the Actors tab; list: its actors are listed read-only; null: no tab.",
    )


class HarnessScenarioFaultSerializer(serializers.Serializer):
    """One test condition as the harness applies it: what the world does to one of the agent's calls in the scenario.
    A value its mode never reads is null; a test condition stored in a shape the harness cannot load shows its
    action and mode as stored, with null values."""

    action = serializers.CharField(allow_blank=True)
    tool = serializers.CharField(
        allow_null=True,
        help_text="The contract tool it names; null when it names none.",
    )
    mode = serializers.CharField(
        allow_blank=True, help_text="One of the fault modes, as stored."
    )
    mode_label = serializers.CharField(allow_blank=True)
    on_call = serializers.IntegerField(allow_null=True)
    delay_seconds = serializers.FloatField(allow_null=True, help_text="For a timeout.")
    status = serializers.IntegerField(allow_null=True, help_text="For an error.")
    message = serializers.CharField(allow_blank=True, help_text="For an error.")
    approval = serializers.CharField(
        allow_null=True,
        help_text="For approval_required: the world action that records the decision.",
    )
    approved_when = serializers.DictField(
        child=serializers.JSONField(),
        help_text="For approval_required: the arguments that action must carry to approve; empty otherwise.",
    )
    line = serializers.CharField(
        help_text="The test condition as one line: its tool (else its action), what happens, on which call, and the "
        "value its mode reads."
    )


class HarnessScenarioPersonaSerializer(serializers.Serializer):
    """The caller as the scenario keeps it; every field is optional because older suites carry fewer."""

    name = serializers.CharField(required=False, allow_blank=True)
    gender = serializers.CharField(required=False, allow_blank=True)
    age_group = serializers.CharField(required=False, allow_blank=True)
    occupation = serializers.CharField(required=False, allow_blank=True)
    location = serializers.CharField(required=False, allow_blank=True)
    personality = serializers.CharField(required=False, allow_blank=True)
    communication_style = serializers.CharField(required=False, allow_blank=True)
    initial_message = serializers.CharField(required=False, allow_blank=True)
    languages = serializers.ListField(child=serializers.CharField(), required=False)
    accent = serializers.CharField(required=False, allow_blank=True)
    multilingual = serializers.BooleanField(required=False)
    keywords = serializers.ListField(child=serializers.CharField(), required=False)
    # Free-form by the scenario schema: the builder may put any keys here.
    metadata = JsonObjectRequestField(required=False)
    scripted_caller = JsonObjectRequestField(required=False, allow_null=True)


class HarnessScenarioCoverageSerializer(serializers.Serializer):
    """The level the scenario holds on each coverage axis; an axis the suite does not use is absent."""

    task = serializers.CharField(required=False, allow_null=True)
    counterparty = serializers.CharField(required=False, allow_null=True)
    disposition = serializers.CharField(required=False, allow_null=True)
    interface = serializers.CharField(required=False, allow_null=True)
    interaction = serializers.CharField(required=False, allow_null=True)
    overlay = serializers.CharField(required=False, allow_null=True)
    overlay_vector = serializers.CharField(required=False, allow_null=True)
    overlay_intensity = serializers.CharField(required=False, allow_null=True)


_LIFECYCLE_STATES = get_args(LifecycleState)


class HarnessProofControlSerializer(serializers.Serializer):
    """One negative control as the proof ran it."""

    name = serializers.CharField(allow_null=True)
    why = serializers.CharField(allow_null=True, allow_blank=True)
    ran = serializers.BooleanField(
        help_text="The control ran; false when a step of it could not run here."
    )
    failed = serializers.BooleanField(
        allow_null=True,
        help_text="The checks failed the wrong behaviour, as they should; null when the control never ran.",
    )
    assumed = serializers.ListField(child=serializers.CharField())


class HarnessProofLeakSerializer(serializers.Serializer):
    """Grading material someone in the run could see."""

    who = serializers.CharField(required=False)
    field = serializers.CharField(required=False)
    grader_field = serializers.CharField(required=False)
    excerpt = serializers.CharField(required=False, allow_blank=True)


class HarnessControlStepSerializer(serializers.Serializer):
    tool = serializers.CharField(required=False)
    arguments = serializers.DictField(required=False)


class HarnessNegativeControlSerializer(serializers.Serializer):
    """A wrong behaviour as the case writes it."""

    name = serializers.CharField(required=False)
    why = serializers.CharField(required=False, allow_blank=True)
    steps = HarnessControlStepSerializer(many=True, required=False)
    must_fail = serializers.ListField(child=serializers.CharField(), required=False)


class HarnessSourceViewSerializer(serializers.Serializer):
    """Where one requirement of a case comes from, and whether it was found."""

    kind = serializers.CharField()
    ref = serializers.CharField(allow_blank=True)
    quote = serializers.CharField(allow_blank=True)
    supports = serializers.CharField(allow_blank=True)
    resolved = serializers.BooleanField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    link = serializers.CharField(allow_null=True)
    problem = serializers.CharField(allow_blank=True)


class HarnessScenarioProofSerializer(serializers.Serializer):
    """The case's proof on the pair in view, and the versions it was made with."""

    proved = serializers.BooleanField(
        help_text="Its checks ran and held on these versions."
    )
    outcome = serializers.CharField(allow_null=True)
    assumed = serializers.ListField(
        child=serializers.CharField(),
        help_text="Tools whose steps never ran because they have no endpoint here.",
    )
    controls = HarnessProofControlSerializer(many=True)
    leaks = HarnessProofLeakSerializer(many=True)
    judged_only = serializers.BooleanField()
    proved_at = serializers.CharField(allow_null=True)
    agent_version_id = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="The agent version the proof was made with; null for a proof made before it was recorded.",
    )
    environment_version_id = serializers.CharField(required=False)
    suite_version_id = serializers.CharField(required=False)


class HarnessScenarioLifecycleSerializer(serializers.Serializer):
    """Where the case stands on the pair in view: its state, why, and its proof."""

    state = serializers.ChoiceField(
        choices=_LIFECYCLE_STATES,
        help_text="active and kept_as_written run; kept_as_written runs labelled as not proved.",
    )
    reason = serializers.CharField(
        allow_null=True,
        help_text="Why it is in this state, as a code; null when nothing holds it.",
    )
    held_by = serializers.ChoiceField(
        choices=("ours", "unproved", "proof_failed"),
        allow_null=True,
        help_text=(
            "Who holds it back, by its reason: ours (something on our side could not be read, or validation could not"
            " finish or run; try again), unproved (not checked on these versions yet), proof_failed (its proof found"
            " something wrong with the case). Null when nothing holds it, or it is archived."
        ),
    )
    reason_text = serializers.CharField(allow_null=True)
    warning = serializers.CharField(allow_null=True)
    warning_text = serializers.CharField(allow_null=True)
    legacy = serializers.BooleanField(
        help_text="Proved before proofs were checked per case."
    )
    proof = HarnessScenarioProofSerializer(allow_null=True)
    sources = HarnessSourceViewSerializer(
        many=True,
        help_text="Where each requirement of the case comes from, with its label.",
    )
    source_changed = serializers.ListField(
        child=serializers.CharField(allow_blank=True)
    )
    source_changed_version = serializers.IntegerField(allow_null=True)
    source_changed_version_id = serializers.CharField(allow_null=True)
    must_pass = serializers.BooleanField()
    negative_controls = HarnessNegativeControlSerializer(many=True)


class HarnessScenarioSourceCitationSerializer(serializers.Serializer):
    filename = serializers.CharField()
    page = serializers.IntegerField(required=False)
    row = serializers.IntegerField(required=False)


class HarnessScenarioEvidenceOriginSerializer(serializers.Serializer):
    source_kind = serializers.CharField()
    import_id = serializers.UUIDField()
    issue_cluster_id = serializers.CharField(allow_null=True, required=False)
    issue_project_id = serializers.UUIDField(allow_null=True, required=False)
    issue_title = serializers.CharField(allow_null=True, required=False)
    run_id = serializers.UUIDField(allow_null=True, required=False)
    run_number = serializers.IntegerField(allow_null=True, required=False)
    parent_scenario_key = serializers.CharField(allow_null=True, required=False)
    source_ids = serializers.ListField(child=serializers.CharField())


class HarnessScenarioRecentRunSerializer(serializers.Serializer):
    test_execution_id = serializers.UUIDField()
    run_number = serializers.IntegerField(allow_null=True)
    outcome = serializers.ChoiceField(
        choices=tuple(choice.value for choice in ScenarioRunOutcomeChoice)
    )
    passed_trials = serializers.IntegerField(min_value=0)
    failed_trials = serializers.IntegerField(min_value=0)
    inconclusive_trials = serializers.IntegerField(min_value=0)
    total_trials = serializers.IntegerField(min_value=0)
    suite_version_id = serializers.UUIDField(allow_null=True)
    suite_version_label = serializers.CharField(allow_null=True)
    agent_version_label = serializers.CharField(allow_null=True)
    stale = serializers.BooleanField()
    completed_at = serializers.DateTimeField(allow_null=True)


class HarnessMustPassSummarySerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0)
    not_protected = serializers.IntegerField(min_value=0)
    failing_now = serializers.IntegerField(min_value=0)
    not_proved = serializers.IntegerField(min_value=0)
    unrun = serializers.IntegerField(min_value=0)


class HarnessScenarioBatchSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    source = serializers.ChoiceField(choices=ScenarioSource.choices)  # type: ignore[assignment]
    version_label = serializers.CharField(allow_null=True)
    added_by = HarnessScenarioActorRefSerializer(allow_null=True)
    added_at = serializers.DateTimeField(allow_null=True)


class HarnessScenarioRowSerializer(serializers.Serializer):
    """One authored scenario on the Scenarios list."""

    source_citations = HarnessScenarioSourceCitationSerializer(
        many=True, required=False
    )
    evidence_origin = HarnessScenarioEvidenceOriginSerializer(
        allow_null=True, required=False
    )

    id = serializers.UUIDField()
    tags = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="The free-text tags people put on the scenario; never versioned.",
    )
    scenario_id = serializers.UUIDField(allow_null=True)
    scenario_key = serializers.CharField()
    number = serializers.IntegerField(allow_null=True)
    name = serializers.CharField(allow_blank=True)
    use_case = serializers.CharField(allow_blank=True, allow_null=True)
    instruction = serializers.CharField(allow_blank=True, allow_null=True)
    branch = serializers.CharField(allow_blank=True, allow_null=True)
    tests = serializers.CharField(allow_blank=True, allow_null=True)
    persona = HarnessScenarioPersonaSerializer()
    coverage = HarnessScenarioCoverageSerializer()
    sub_goals = serializers.ListField(
        child=serializers.CharField(), help_text="The names of the sub-goals it checks."
    )
    actors = HarnessEnvironmentResolvedScenarioActorSerializer(many=True)
    faults = HarnessScenarioFaultSerializer(many=True)
    door_problem = HarnessEnvironmentDoorProblemSerializer(allow_null=True)
    keywords = serializers.ListField(child=serializers.CharField())
    background_noise = serializers.CharField(allow_blank=True, allow_null=True)
    max_turns = serializers.IntegerField(allow_null=True)
    surface_kind = serializers.CharField(
        allow_blank=True, required=False, read_only=True
    )
    surface_task = serializers.JSONField(
        allow_null=True, required=False, read_only=True
    )
    status = serializers.CharField(
        help_text="Where it got to: `authored` before any call ran, else its call's status."
    )
    call_execution_id = serializers.UUIDField(allow_null=True)
    suite = serializers.CharField(
        allow_blank=True,
        help_text="The named suite a person put it in when adding it; blank for none.",
    )
    tags = serializers.ListField(child=serializers.CharField())
    group = serializers.CharField(
        required=False, help_text="Its section on this page, when the page is grouped."
    )
    draft_change = serializers.ChoiceField(
        choices=("added", "changed", "unchanged"),
        required=False,
        allow_null=True,
        help_text="Present while the list shows unsaved changes.",
    )
    lifecycle = HarnessScenarioLifecycleSerializer(
        required=False,
        allow_null=True,
        help_text="Its lifecycle on the pair in view; null for an environment that is not versioned.",
    )
    recent_runs = HarnessScenarioRecentRunSerializer(
        many=True,
        required=False,
        help_text="Up to 3 newest completed runs that executed this scenario.",
    )
    provenance_source = serializers.ChoiceField(
        choices=ScenarioSource.choices,
        required=False,
        allow_null=True,
        help_text="How this scenario entered the suite; null when unknown on legacy builds.",
    )
    added_by = HarnessScenarioActorRefSerializer(
        required=False,
        allow_null=True,
        help_text="Who added this scenario; null when unknown on legacy builds.",
    )
    added_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="When this scenario first entered the suite; null when unknown.",
    )
    batch = HarnessScenarioBatchSerializer(
        required=False,
        allow_null=True,
        help_text="Persisted provenance batch that added this scenario; null for unbatched legacy rows.",
    )
    named_suites = HarnessScenarioNamedSuiteRefSerializer(
        many=True,
        required=False,
        help_text="Versioned named suites that include this scenario.",
    )
    quality_review = HarnessScenarioQualityReviewSerializer(
        required=False,
        allow_null=True,
        help_text="Human spot-check quality review for this scenario; null if never reviewed.",
    )


class HarnessScenarioGroupSerializer(serializers.Serializer):
    key = serializers.CharField(
        required=False,
        help_text="Stable group key (batch id or __unbatched__ for group_by=batch).",
    )
    name = serializers.CharField()
    count = serializers.IntegerField(help_text="Its scenarios on this page.")
    total = serializers.IntegerField(
        required=False, help_text="Its scenarios in the whole filtered suite."
    )


class HarnessScenarioFieldSerializer(_Labelled):
    """A field the list filters on; an enum carries its values counted over the whole filtered suite."""

    value = serializers.CharField()
    type = serializers.ChoiceField(choices=("string", "enum"))
    category = serializers.CharField()
    choices = serializers.ListField(child=serializers.CharField(), required=False)
    counts = serializers.DictField(
        child=serializers.IntegerField(),
        required=False,
        help_text="Scenarios per value, keyed by the value.",
    )
    choice_labels = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text="The name to show for each value, keyed by the value (actors only).",
    )


class HarnessScenarioEditingSerializer(serializers.Serializer):
    """What an amend will take, and what needs a re-proof."""

    editable_fields = serializers.ListField(child=serializers.CharField())
    persona_fields = serializers.ListField(child=serializers.CharField())
    persona_choices = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        help_text="The values each persona field may take, keyed by the field.",
    )
    noise_choices = serializers.ListField(child=serializers.CharField())
    rework_fields = serializers.ListField(child=serializers.CharField())


class HarnessScenarioGroupingSerializer(_Labelled):
    value = serializers.CharField(allow_blank=True)


class HarnessScenarioDraftRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    revision = serializers.IntegerField()


class HarnessDroppedCaseSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    missing = serializers.DictField(
        help_text="What the case needed that the agent version no longer has, by kind."
    )
    agent_version = serializers.CharField(
        allow_blank=True, help_text="The agent version it was dropped for."
    )
    reason = serializers.CharField(allow_blank=True)
    restore_failed = serializers.CharField(
        allow_blank=True,
        help_text="Why a rebuild that brought it back could not prove it; empty otherwise.",
    )


class HarnessRestoredCaseSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    proved = serializers.BooleanField(
        help_text="Proved again on the versions in view; only then does it run."
    )


class _PageNumberField(serializers.IntegerField):
    """A page number from 1, or `last`, as the list's paginator reads it."""

    def run_validation(self, data=serializers.empty):
        if data == "last":
            return data
        return super().run_validation(data)


class _PageSizeField(serializers.IntegerField):
    """Scenarios per page; anything but a whole number from 1 takes the default page size, as the paginator does."""

    def run_validation(self, data=serializers.empty):
        try:
            return super().run_validation(data)
        except serializers.ValidationError:
            return None


class HarnessScenarioListQuerySerializer(serializers.Serializer):
    """The scenario list's query. Filters on a scenario field (FIELD=VALUE, FIELD_not=VALUE) are read as given."""

    page = _PageNumberField(
        min_value=1,
        required=False,
        help_text="A page number from 1, or last for the last page.",
    )
    limit = _PageSizeField(
        min_value=1,
        required=False,
        help_text="Scenarios per page; any other value takes the default.",
    )
    search = serializers.CharField(
        required=False, allow_blank=True, help_text="Every word must match."
    )
    ordering = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="number, name or use_case; prefix - to reverse.",
    )
    group_by = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="goal (the default), sub_goal, persona, accent, age, attack, task, suite, tag, batch, source or added_by; empty for a flat list.",
    )
    lifecycle = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Only scenarios in this state: draft, validated, active, archived, source_changed or kept_as_written.",
    )
    must_pass = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Filter to must-pass (true) or non-must-pass (false) scenarios on versioned environments.",
    )
    named_suite_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Only scenarios belonging to this versioned named suite.",
    )
    quality_review = serializers.ListField(
        child=serializers.ChoiceField(choices=QualityReviewStatus.choices),
        required=False,
        help_text="Only scenarios matching one of these quality review statuses.",
    )
    agent_version_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Absent or empty: the environment's default.",
    )
    environment_version_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Absent or empty: the environment's default.",
    )
    suite_version_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Absent or empty: the environment's default.",
    )

    def get_fields(self):
        """Add each scenario field the list filters on, as FIELD and FIELD_not, a text field's
        FIELD__contains, FIELD__not_contains and FIELD__starts_with, and the tag filter;
        repeated values OR."""
        from simulate.services.harness_scenario_tags import FILTER_FIELD as TAGS
        from simulate.services.harness_scenarios import _TEXT_MATCHES, FIELDS

        fields = super().get_fields()
        keys = [(TAGS, "Tag", "is"), (f"{TAGS}_not", "Tag", "is not")]
        for one in FIELDS:
            keys += [
                (one["value"], one["label"], "is"),
                (f"{one['value']}_not", one["label"], "is not"),
            ]
            if one["type"] == "string":
                keys += [
                    (f"{one['value']}__{op}", one["label"], op.replace("_", " "))
                    for op in _TEXT_MATCHES
                ]
        for key, label, verb in keys:
            fields[key] = serializers.ListField(
                child=serializers.CharField(allow_blank=True),
                required=False,
                help_text=f"Only scenarios whose {label} {verb} one of these values.",
            )
        return fields


class HarnessScenarioListResponseSerializer(serializers.Serializer):
    """One page of an environment's authored scenarios, with what the list filters and groups by."""

    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = HarnessScenarioRowSerializer(many=True)
    draft = HarnessScenarioDraftRefSerializer(
        required=False,
        help_text="The unsaved changes the page shows, when it shows them.",
    )
    groups = HarnessScenarioGroupSerializer(many=True)
    group_by = serializers.CharField(allow_blank=True)
    scenario_editing = HarnessScenarioEditingSerializer()
    groupings = HarnessScenarioGroupingSerializer(many=True)
    level_labels = serializers.DictField(
        child=serializers.CharField(),
        help_text="The name to show for each coverage level, sub-goal and noise bed on the page, keyed by it.",
    )
    lifecycle_counts = HarnessLifecycleCountsSerializer(
        required=False, help_text="Present for a versioned environment."
    )
    must_pass_summary = HarnessMustPassSummarySerializer(
        required=False,
        help_text="Rollup of must-pass scenario protection and latest run health on versioned environments.",
    )
    quality_review_counts = HarnessQualityReviewCountsSerializer(
        required=False,
        help_text="Environment-wide quality review spot-check counts across all filtered scenarios.",
    )
    private_fields = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Scenario fields only the grader reads: never shown to the agent or to a simulated person.",
    )
    dropped = HarnessDroppedCaseSerializer(
        many=True,
        required=False,
        help_text="Cases a rebuild dropped from this suite version for a capability the agent lost, with why.",
    )
    restored = HarnessRestoredCaseSerializer(
        many=True,
        required=False,
        help_text="Cases the parent suite version had dropped that are back under their keys.",
    )

    def get_fields(self):
        # `fields` names the serializer's own field map, so the response key is declared here.
        declared = super().get_fields()
        declared["fields"] = HarnessScenarioFieldSerializer(many=True)
        return declared


class HarnessSourceDraftRefSerializer(StrictInputSerializer):
    id = serializers.UUIDField(allow_null=True)
    revision = serializers.IntegerField(min_value=0)


class _SourcePrepareSerializer(StrictInputSerializer):
    import_ref = serializers.UUIDField(required=False)
    expected_revision = serializers.IntegerField(required=False, min_value=1)
    idempotency_key = serializers.CharField(required=False, max_length=128)
    expected_environment_version_id = serializers.UUIDField()
    target_table = serializers.CharField(required=False, max_length=255)

    def validate(self, attrs):
        supplied = set(attrs) & {"import_ref", "expected_revision", "idempotency_key"}
        if supplied and (len(supplied) != 3 or "target_table" not in attrs):
            raise serializers.ValidationError(
                "A repair requires import_ref, expected_revision, idempotency_key and target_table."
            )
        return attrs


class HarnessSourcePrepareSerializer(_SourcePrepareSerializer):
    expected_draft = HarnessSourceDraftRefSerializer()
    selection = HarnessSourceSelectionSerializer(required=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if ("selection" in attrs) == ("import_ref" in attrs):
            raise serializers.ValidationError(
                "Supply a Knowledge Base selection or repair an existing import."
            )
        return attrs


class HarnessSourceFileListInspector(FieldInspector):
    def field_to_swagger_object(
        self, field, swagger_object_type, use_references, **kwargs
    ):
        if (
            swagger_object_type is openapi.Parameter
            and kwargs.get("in_") == openapi.IN_FORM
            and isinstance(field, serializers.ListField)
            and isinstance(field.child, serializers.FileField)
        ):
            # Swagger 2 only supports file as a form parameter, not an array item.
            return openapi.Parameter(
                kwargs["name"],
                openapi.IN_FORM,
                type=openapi.TYPE_FILE,
                description="Repeat this multipart field for each file in the batch.",
                required=field.required,
            )
        return NotHandled


class HarnessSourceUploadPrepareSerializer(_SourcePrepareSerializer):
    expected_draft_id = serializers.UUIDField(required=False, allow_null=True)
    expected_draft_revision = serializers.IntegerField(min_value=0)
    purpose = serializers.ChoiceField(
        choices=("policy", "reference", "seed_records"), required=False
    )
    file = serializers.FileField(required=False)
    files = serializers.ListField(
        child=serializers.FileField(),
        required=False,
        allow_empty=False,
        max_length=100,
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "import_ref" in attrs:
            if set(attrs) & {"file", "files", "purpose"}:
                raise serializers.ValidationError(
                    "Existing imports reuse their retained files and purposes."
                )
            return attrs
        file = attrs.pop("file", None)
        files = attrs.get("files")
        if (file is None) == (files is None):
            raise serializers.ValidationError("Upload one file or a files list.")
        attrs["files"] = files or [file]
        return attrs


class HarnessSourceAcceptSerializer(StrictInputSerializer):
    import_ref = serializers.CharField(max_length=16384)
    expected_environment_version_id = serializers.UUIDField()
    expected_draft = HarnessSourceDraftRefSerializer()
    expected_draft_digest = serializers.CharField(max_length=128)
    expected_revision = serializers.IntegerField(min_value=1, required=False)
    idempotency_key = serializers.CharField(max_length=128, required=False)
    review = serializers.JSONField()


class HarnessSourceCapabilitiesSerializer(serializers.Serializer):
    upload = serializers.JSONField()
    knowledge_base = serializers.JSONField()
    environment_version_id = serializers.UUIDField()
    draft = serializers.JSONField()
    participant_visibility_enabled = serializers.BooleanField()
    participant_visibility_reason = serializers.CharField()


class HarnessSourceChangedUpstreamSerializer(serializers.Serializer):
    upstream_file_id = serializers.UUIDField()
    changed_at = serializers.DateTimeField()
    # Any open draft holds the review until it is saved or discarded.
    review_hold = serializers.ChoiceField(choices=["draft_open"], allow_null=True)


class HarnessSourceRowOriginSerializer(serializers.Serializer):
    kind = serializers.CharField()
    kb_id = serializers.UUIDField(required=False)
    file_id = serializers.UUIDField(required=False)


class HarnessSourceScenarioCitationSerializer(serializers.Serializer):
    source_id = serializers.CharField()
    page = serializers.IntegerField(required=False, allow_null=True)
    row = serializers.IntegerField(required=False, allow_null=True)


class HarnessSourceUsageSerializer(serializers.Serializer):
    scenario_key = serializers.CharField(allow_null=True, allow_blank=True)
    name = serializers.CharField(allow_null=True, allow_blank=True)
    citations = HarnessSourceScenarioCitationSerializer(many=True)


class HarnessSourceRowSerializer(serializers.Serializer):
    source_id = serializers.CharField()
    purpose = serializers.CharField(required=False)
    origin = HarnessSourceRowOriginSerializer(required=False)
    filename = serializers.CharField(required=False, allow_blank=True)
    updated_at = serializers.CharField(required=False)
    visibility = serializers.CharField(required=False)
    rejected_count = serializers.IntegerField(required=False)
    personal_data_mode = serializers.CharField(required=False)
    review_id = serializers.UUIDField(required=False)
    review_owner_id = serializers.UUIDField(required=False)
    unsaved = serializers.BooleanField(required=False)
    used_by = HarnessSourceUsageSerializer(many=True, required=False)
    changed_upstream = HarnessSourceChangedUpstreamSerializer(
        required=False, allow_null=True
    )


class HarnessSourceSummarySerializer(serializers.Serializer):
    scenario_generation = serializers.JSONField(required=False)
    generation_review_id = serializers.UUIDField(required=False)
    draft = serializers.BooleanField()
    snapshot_digest = serializers.CharField(allow_null=True)
    sources = HarnessSourceRowSerializer(many=True)
    validation_status = serializers.CharField(allow_null=True)


class HarnessUpstreamSourceLocationSerializer(serializers.Serializer):
    page = serializers.IntegerField()


class HarnessUpstreamSourceScenarioSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class HarnessUpstreamSourceChangeSerializer(serializers.Serializer):
    id = serializers.CharField()
    kind = serializers.ChoiceField(choices=["changed", "added", "removed"])
    location = HarnessUpstreamSourceLocationSerializer(allow_null=True)
    before = serializers.CharField(allow_null=True, allow_blank=True)
    after = serializers.CharField(allow_null=True, allow_blank=True)
    scenarios = HarnessUpstreamSourceScenarioSerializer(many=True)


class HarnessUpstreamSourceStaleSerializer(serializers.Serializer):
    id = serializers.CharField()
    scenario_key = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    location = HarnessUpstreamSourceLocationSerializer()
    before = serializers.CharField(allow_blank=True)


class HarnessUpstreamSourceNextVersionsSerializer(serializers.Serializer):
    environment = serializers.IntegerField()
    suite = serializers.IntegerField(allow_null=True)


class HarnessUpstreamSourceBasisSerializer(serializers.Serializer):
    expected_environment_version_id = serializers.UUIDField()
    upstream_file_id = serializers.UUIDField(allow_null=True)


class HarnessUpstreamSourceChangesSerializer(serializers.Serializer):
    source_id = serializers.CharField()
    changes = HarnessUpstreamSourceChangeSerializer(many=True)
    stale = HarnessUpstreamSourceStaleSerializer(many=True)
    # False for a PDF: its stored copy is the original file, taken whole.
    partial_allowed = serializers.BooleanField()
    saves_as_versions = serializers.BooleanField()
    next_versions = HarnessUpstreamSourceNextVersionsSerializer()
    review_hold = serializers.ChoiceField(choices=["draft_open"], allow_null=True)
    basis = HarnessUpstreamSourceBasisSerializer()


class HarnessUpstreamSourceAcceptSerializer(StrictInputSerializer):
    accepted = serializers.ListField(
        child=serializers.CharField(max_length=64), max_length=2000
    )
    expected_environment_version_id = serializers.UUIDField()
    upstream_file_id = serializers.UUIDField()


class HarnessUpstreamSourceAcceptPendingSerializer(serializers.Serializer):
    review_id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=HarnessSourceReview.State.choices)


class HarnessSourcePrepareResponseSerializer(serializers.Serializer):
    import_ref = serializers.CharField()
    revision = serializers.IntegerField()
    state = serializers.CharField()
    draft_digest = serializers.CharField(allow_blank=True)
    draft = serializers.JSONField()
    suggested_purposes = serializers.JSONField()
    capabilities = HarnessSourceCapabilitiesSerializer()


class HarnessSourceAcceptResponseSerializer(serializers.Serializer):
    review_id = serializers.UUIDField()
    accepted_revision = serializers.IntegerField()
    draft = serializers.JSONField(allow_null=True)
    snapshot_digest = serializers.CharField()
    sources = serializers.JSONField()
    diagnostics = serializers.JSONField()
    validation = serializers.JSONField()


class HarnessSourceAcceptPendingSerializer(serializers.Serializer):
    review_id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=["accepting"])


class HarnessVersionPersonSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


_RELEASE_RESULTS = ("passed", "failed", "pending")


class HarnessReleaseCheckResultsSerializer(serializers.Serializer):
    starts = serializers.ChoiceField(choices=_RELEASE_RESULTS)
    resets = serializers.ChoiceField(
        choices=(*_RELEASE_RESULTS, "not_applicable"),
        help_text=(
            "not_applicable when the world's reset cannot be checked"
            " (compose and external-provider worlds); counts as passed for status."
        ),
    )
    reference_passes = serializers.ChoiceField(choices=_RELEASE_RESULTS)
    wrong_answer_fails = serializers.ChoiceField(choices=_RELEASE_RESULTS)
    hidden_checks_kept = serializers.ChoiceField(choices=_RELEASE_RESULTS)


class HarnessReleaseChecksSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=("ready", "checks_pending", "failed"),
        help_text=(
            "checks_pending until every release check has passed"
            " (a not-applicable reset counts)."
        ),
    )
    checks = HarnessReleaseCheckResultsSerializer()


class _PublicPreflightReportField(serializers.JSONField):
    """Strip internal underscore-prefixed keys (e.g. ``_diagnostics``) at serialization."""

    def to_representation(self, value):
        from simulate.services.harness_agent_versions import public_preflight_report

        cleaned = public_preflight_report(value)
        if cleaned is None:
            return None
        return super().to_representation(cleaned)


class HarnessVersionSerializer(serializers.Serializer):
    """One agent, environment or suite version, as the version lists show it."""

    id = serializers.UUIDField()
    label = serializers.CharField(allow_null=True)  # type: ignore[assignment]
    name = serializers.CharField(
        allow_null=True, help_text="The name a person gave the version, if any."
    )
    status = serializers.ChoiceField(
        choices=("draft", "candidate", "active", "discarded")
    )
    is_default = serializers.BooleanField()
    created_at = serializers.DateTimeField()
    created_by = HarnessVersionPersonSerializer(allow_null=True)
    origin = serializers.CharField(allow_null=True)
    source_kind = serializers.ChoiceField(
        choices=("bundle", "platform"), required=False, allow_null=True
    )
    bundle_digest = serializers.CharField(required=False, allow_null=True)
    built_at = serializers.DateTimeField(required=False, allow_null=True)

    summary = serializers.CharField(allow_blank=True)
    hash = serializers.CharField(allow_null=True)
    parent_id = serializers.UUIDField(allow_null=True)
    derived_from_agent_version_id = serializers.UUIDField(allow_null=True)
    scenario_count = serializers.IntegerField(allow_null=True)
    source = serializers.JSONField(
        allow_null=True, help_text="An agent version's non-secret source facts."
    )
    prompt = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="The default agent version's prompt; null on every other item.",
    )
    preflight_status = serializers.CharField(allow_null=True)
    preflight_report = _PublicPreflightReportField(
        allow_null=True,
        help_text="An agent version's last check: check statuses and names only.",
    )
    preflighted_at = serializers.DateTimeField(allow_null=True)
    check_started_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When an agent version's latest check was asked for.",
    )
    credential_names = serializers.ListField(
        child=serializers.CharField(),
        allow_null=True,
        help_text="An agent version's credential names, provider keys included.",
    )
    required_variable_names = serializers.ListField(
        child=serializers.CharField(),
        allow_null=True,
        help_text="The variables an agent version's source reads, when known.",
    )
    activation_outcome = serializers.CharField(
        allow_null=True,
        help_text=(
            "Why a passed agent version is or isn't this environment's default, as"
            " last recorded."
        ),
    )
    requested_here = serializers.BooleanField(
        allow_null=True,
        help_text="Whether this environment asked for an agent version.",
    )
    pickable = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether an agent version can be picked for a run of this environment"
            " or made its default."
        ),
    )
    discardable = serializers.BooleanField(
        allow_null=True,
        help_text="Whether this environment can discard an agent version.",
    )
    release_checks = HarnessReleaseChecksSerializer(
        allow_null=True,
        required=False,
        help_text=(
            "An environment version's five release checks; null for other versions."
            " Ready only once all five passed (resets may be not_applicable);"
            " a pairing still needs its own readiness."
        ),
    )
    candidate_state = serializers.ChoiceField(
        choices=(
            "validating",
            "retry",
            "ready",
            "failed",
            "check_unavailable",
            "superseded",
            "expired",
        ),
        allow_null=True,
        help_text=(
            "A version built by Validate: its validation while it waits to be saved, or why it was set aside;"
            " null for every other version."
        ),
    )
    saved_without_check = serializers.BooleanField(
        required=False,
        help_text="Saved while the check was unavailable; its pairings read Untested until checked. Read as false "
        "when absent.",
    )


class HarnessAgentCredentialsResponseSerializer(serializers.Serializer):
    """The agent version a credential change made; its check runs next."""

    agent_version = HarnessVersionSerializer()


class HarnessAgentPayloadChangeSerializer(StrictInputSerializer):
    config = HarnessAgentConfigChangeSerializer()


class HarnessAgentVersionCreateSerializer(serializers.Serializer):
    """One change to an environment's agent: a new upload, or its prompt and settings."""

    archive_artifact_id = serializers.UUIDField(
        required=False, help_text="A folder uploaded through source-upload."
    )
    prompt = serializers.CharField(
        required=False,
        max_length=TARGET_SYSTEM_PROMPT_MAX_CHARS,
        trim_whitespace=True,
        allow_blank=False,
    )
    agent_payload = HarnessAgentPayloadChangeSerializer(required=False)
    make_default = serializers.BooleanField(
        required=False,
        help_text=(
            "False only checks the new version: once it passes, a run can pick it"
            " and a move makes it the default. Omitted, it is true, except for a"
            " coding agent key, whose push is never the default."
        ),
    )

    def validate(self, attrs):
        given = [
            name
            for name in ("archive_artifact_id", "prompt", "agent_payload")
            if name in attrs
        ]
        if not given:
            raise serializers.ValidationError(
                "Give archive_artifact_id, prompt or agent_payload."
            )
        if "archive_artifact_id" in attrs and len(given) > 1:
            raise serializers.ValidationError(
                {"archive_artifact_id": "An upload is a change of its own."}
            )
        if "agent_payload" in attrs and not attrs["agent_payload"]["config"]:
            raise serializers.ValidationError({"agent_payload": "Nothing to change."})
        return attrs


class HarnessAgentPolicySerializer(serializers.Serializer):
    """Whether the environment follows its agent's production version or is pinned
    to one; a pin may name the version to move to."""

    policy = serializers.ChoiceField(choices=("follow", "pinned"))
    version_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if attrs.get("version_id") is not None and attrs["policy"] != "pinned":
            raise serializers.ValidationError(
                {"version_id": ["only a pin names a version"]}
            )
        return attrs


class HarnessAgentPolicyResponseSerializer(serializers.Serializer):
    policy = serializers.ChoiceField(choices=("follow", "pinned"), read_only=True)
    agent_version = HarnessVersionSerializer(read_only=True, allow_null=True)


class HarnessReadyReleaseSerializer(serializers.Serializer):
    """The ready release whose own train and test split a lock of an environment started
    from it takes, by its catalogue name."""

    id = serializers.UUIDField()
    name = serializers.CharField()
    train = serializers.IntegerField(allow_null=True)
    test = serializers.IntegerField(allow_null=True)


class HarnessLockedVersionSerializer(_Labelled):
    """A locked environment and suite version pair, with its split counts."""

    id = serializers.UUIDField()
    environment_version_id = serializers.UUIDField()
    environment_label = serializers.CharField(allow_null=True)
    suite_version_id = serializers.UUIDField()
    suite_label = serializers.CharField(allow_null=True)
    locked_at = serializers.DateTimeField()
    locked_by = HarnessVersionPersonSerializer(allow_null=True)
    unlocked_at = serializers.DateTimeField(allow_null=True)
    unlocked_by = HarnessVersionPersonSerializer(allow_null=True)
    train = serializers.IntegerField()
    test = serializers.IntegerField()
    # For an environment started from a ready one: the ready release whose own split the
    # lock took. Null for any other lock.
    ready_release = HarnessReadyReleaseSerializer(allow_null=True)
    comparable_with_ready = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether this lock's scores are comparable with every other lock of the"
            " ready release: true when the unchanged environment covers its full Test set,"
            " false for a copy or an edit of them (a new comparison line). Null for"
            " any other lock."
        ),
    )


class HarnessRefusalSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()


class HarnessLockPreviewSerializer(serializers.Serializer):
    """Whether the default pair can be locked now, and the splits it would get."""

    environment_version_id = serializers.UUIDField(allow_null=True)
    suite_version_id = serializers.UUIDField(allow_null=True)
    proved = serializers.BooleanField(
        help_text="The suite version passed its proofs against this environment version."
    )
    can_lock = serializers.BooleanField()
    refusal = HarnessRefusalSerializer(allow_null=True)
    train = serializers.IntegerField(allow_null=True)
    test = serializers.IntegerField(allow_null=True)
    test_target = serializers.IntegerField(allow_null=True)
    # The ready release whose own split a lock would take, if any.
    ready_release = HarnessReadyReleaseSerializer(allow_null=True)
    comparable_with_ready = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether a lock's scores would be comparable with the ready release's"
            " other locks; null when no ready release's split applies."
        ),
    )


class HarnessSplitBoardTaskSerializer(serializers.Serializer):
    scenario_id = serializers.UUIDField()
    key = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    category = serializers.CharField(allow_blank=True)
    split = serializers.ChoiceField(choices=["train", "test"])

    def get_fields(self) -> dict[str, serializers.Field]:
        # `source` is also an attribute every Field has, so the field is added here, not declared.
        return {
            **super().get_fields(),
            "source": serializers.ChoiceField(
                choices=["fixed", "chosen", "planned"],
                help_text=(
                    "fixed: an earlier lock fixed it, it can't move; chosen: a user picked it;"
                    " planned: the lock's own pick, still movable."
                ),
            ),
        }


class HarnessSplitBoardSerializer(serializers.Serializer):
    """The default pair's tasks with the split each has or would get at lock."""

    locked_version = serializers.CharField(
        allow_null=True, help_text="The lock label once this pair is locked."
    )
    tasks = HarnessSplitBoardTaskSerializer(many=True)
    preview = HarnessLockPreviewSerializer()


class HarnessChooseSplitSerializer(StrictInputSerializer):
    scenario_id = serializers.UUIDField()
    split = serializers.ChoiceField(
        choices=["train", "test"],
        allow_null=True,
        help_text="null gives the task back to the lock's own pick.",
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class HarnessVersionsSerializer(serializers.Serializer):
    """Every version of an environment's three pieces, newest first."""

    agent = HarnessVersionSerializer(many=True)
    environment = HarnessVersionSerializer(many=True)
    suite = HarnessVersionSerializer(many=True)
    locked_versions = HarnessLockedVersionSerializer(many=True)
    benchmark_release = serializers.DictField(allow_null=True, required=False)
    upstream_update = serializers.DictField(allow_null=True, required=False)


class HarnessLockVersionSerializer(StrictInputSerializer):
    environment_version_id = serializers.UUIDField(
        help_text="The default environment version the caller saw."
    )
    suite_version_id = serializers.UUIDField(
        help_text="The default suite version the caller saw."
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class HarnessUnlockVersionSerializer(StrictInputSerializer):
    locked_version_id = serializers.UUIDField()

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class HarnessLockRefusalSerializer(serializers.Serializer):
    """A refused lock, unlock, or delete of an environment with a locked version."""

    error = serializers.CharField(
        help_text=(
            "lock_not_ready, version_already_locked, lock_too_few_test,"
            " lock_too_few_ready_test, lock_too_few_train, version_locked,"
            " version_conflict or"
            " rebuild_running."
        )
    )
    message = serializers.CharField()
    retryable = serializers.BooleanField()
    piece = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="version_conflict: the piece whose default moved.",
    )
    train = serializers.IntegerField(
        required=False, help_text="lock_too_few_*: the train tasks a lock gives."
    )
    test = serializers.IntegerField(
        required=False, help_text="lock_too_few_*: the test tasks a lock gives."
    )
    locked_version_id = serializers.UUIDField(
        required=False, help_text="version_locked: the locked version to unlock first."
    )
    label = serializers.CharField(  # type: ignore[assignment]  # the API field is named label, as DRF Field's own
        required=False, help_text="version_locked: that locked version's label."
    )
    environment_label = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="version_locked: its environment version's label.",
    )
    suite_label = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="version_locked: its suite version's label.",
    )


class HarnessUnlockForbiddenSerializer(ViewerReadOnlyErrorSerializer):
    """A Viewer's refusal (``code``, ``detail``, ``action``), or a Member's
    unlock_admin_only refusal (``error``, ``message``, ``retryable``)."""

    detail = serializers.CharField(required=False, allow_blank=True)
    error = serializers.CharField(required=False)
    retryable = serializers.BooleanField(required=False)


class HarnessPairValidationSerializer(serializers.Serializer):
    """An agent, environment and suite pairing's validation."""

    state = serializers.ChoiceField(
        choices=[
            "not_run",
            "validating",
            "ready",
            "failed",
            "check_unavailable",
            "retry",
            "unavailable",
        ],
        help_text=(
            "ready: certified together; failed: the agent failed a validation's check,"
            " so runs are refused; check_unavailable: the check failed on our side, so"
            " runs are not held for it; retry: the last validation ended before its"
            " check did, or a run failed the pairing."
        ),
    )
    job_id = serializers.UUIDField(allow_null=True)
    purpose = serializers.ChoiceField(
        choices=["agent_move", "recheck", "save"], allow_null=True
    )
    finished_at = serializers.DateTimeField(allow_null=True)
    error = serializers.DictField(allow_null=True)


class HarnessDefaultMoveValidatingSerializer(serializers.Serializer):
    """A move of the default agent that waits for its pairing to validate."""

    versions = HarnessVersionsSerializer()
    validation = HarnessPairValidationSerializer()


class HandEditSerializer(serializers.Serializer):
    """One hand edit of the environment draft's contract, undoable until Save or Discard."""

    id = serializers.RegexField(
        r"^[0-9a-f]{32}$", help_text="Send it to undo the edit."
    )
    kind = serializers.ChoiceField(choices=HAND_EDIT_KINDS)
    op = serializers.ChoiceField(choices=HAND_EDIT_OPS)
    summary = serializers.CharField(help_text="The edit in words.")
    at = serializers.DateTimeField()
    by = HarnessVersionPersonSerializer(allow_null=True)


class HarnessDraftItemSerializer(HarnessVersionSerializer):
    """An unsaved draft of the environment or the suite, as the Save bar shows it."""

    stale = serializers.BooleanField(
        help_text="Whether the default moved since the draft started; Save refuses it."
    )
    revision = serializers.IntegerField(help_text="Bumped on every edit to the draft.")
    last_edited_by = HarnessVersionPersonSerializer(allow_null=True)
    updated_at = serializers.DateTimeField()
    parent_label = serializers.CharField(
        allow_null=True, help_text="The version the draft started from."
    )
    default_label = serializers.CharField(
        allow_null=True, help_text="The piece's default now."
    )
    changes = serializers.DictField(
        child=serializers.IntegerField(),
        help_text=(
            "Counts against the parent: added, removed and changed for the suite;"
            " actors, tools, rules, sub_goals and world_files for the environment."
        ),
    )
    hand_edits = HandEditSerializer(
        many=True,
        help_text=(
            "The environment draft's hand edits, oldest first; always empty for the suite and a set-aside draft. An"
            " undo answers whether one still applies."
        ),
    )


class HarnessValidationErrorSerializer(serializers.Serializer):
    code = serializers.CharField(allow_blank=True)
    message = serializers.CharField(allow_blank=True)
    failed_actions = serializers.ListField(
        child=serializers.DictField(),
        help_text="Each action whose check failed, with the reason.",
    )


class HarnessKeptAsWrittenScenarioSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="Scenario key kept as written.")
    warning = serializers.CharField(
        help_text="Warning code explaining why validation kept this scenario as written."
    )
    warning_text = serializers.CharField(
        help_text="Human-readable warning shown before saving the validated version."
    )


class HarnessDraftValidationSerializer(serializers.Serializer):
    """Where the validation of the reviewed changes stands."""

    state = serializers.ChoiceField(
        choices=(
            "validating",
            "retry",
            "ready",
            "failed",
            "check_unavailable",
            "superseded",
            "outdated",
            "unavailable",
        ),
        help_text=(
            "ready: certified, Save may go ahead; check_unavailable: the check failed on our side for a cause"
            " that repeats, so Save may go ahead uncertified, as a run may; failed: the agent failed the check;"
            " outdated: the changes or their decisions moved since they were validated, so Validate again."
        ),
    )
    job_id = serializers.CharField(
        required=False, allow_null=True, help_text="The validation job, while one runs."
    )
    error = HarnessValidationErrorSerializer(required=False, allow_null=True)
    affected_scenarios = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Scenarios that need a failed action on every path.",
    )
    dropped_scenarios = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Scenarios certifying left out of the suite.",
    )
    kept_as_written_scenarios = HarnessKeptAsWrittenScenarioSerializer(
        many=True,
        required=False,
        help_text="Scenarios kept as written with a validation warning (such as a judged rule conflict).",
    )


class HarnessCandidatesSerializer(serializers.Serializer):
    environment_version_id = serializers.UUIDField()
    suite_version_id = serializers.UUIDField()


class HarnessDraftsSerializer(serializers.Serializer):
    """The environment's open drafts, drafts an update set aside, and the validation of the reviewed changes."""

    environment = HarnessDraftItemSerializer(allow_null=True)
    suite = HarnessDraftItemSerializer(allow_null=True)
    set_aside = HarnessDraftItemSerializer(many=True)
    validation = HarnessDraftValidationSerializer(allow_null=True)
    candidates = HarnessCandidatesSerializer(
        allow_null=True,
        help_text="The versions Validate built; send them to Save once validation is ready.",
    )
    validation_required = serializers.BooleanField(
        required=False,
        help_text="A Save of these drafts must go through Validate first; a plain Save is refused. Always sent by "
        "this release; read as false when absent (a server from before it, during a rolling deploy).",
    )


class HarnessDraftValidateSerializer(StrictInputSerializer):
    expected_revisions = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Per piece, the draft revision the person reviewed.",
    )
    expected_review_digest = serializers.CharField(
        required=False,
        help_text="The review digest the person saw; required once any change is decided.",
    )


class HarnessDraftValidateResponseSerializer(serializers.Serializer):
    validation = HarnessDraftValidationSerializer()
    candidates = HarnessCandidatesSerializer(allow_null=True)


class HarnessReviewSourceChangeSerializer(serializers.Serializer):
    source_id = serializers.CharField()
    action = serializers.ChoiceField(choices=("added", "removed"))
    filename = serializers.CharField(allow_blank=True)
    role = serializers.CharField(allow_null=True)
    rows = serializers.IntegerField(allow_null=True)
    rules = serializers.ListField(child=serializers.CharField())


class HarnessReviewChangeSerializer(serializers.Serializer):
    """One item the drafts change, as an RFC 6902 patch with the values it read, and the decision taken on it."""

    id = serializers.CharField()
    piece = serializers.ChoiceField(choices=("environment", "suite"))
    kind = serializers.ChoiceField(
        choices=(
            "tool",
            "rule",
            "contract_field",
            "sub_goal",
            "actor",
            "world_state",
            "source",
            "scenario",
            "file",
        )
    )
    key = serializers.CharField()
    document = serializers.CharField()
    action = serializers.ChoiceField(choices=("added", "removed", "changed"))
    fields = serializers.ListField(  # type: ignore[assignment]  # the API field is named fields
        child=serializers.CharField()
    )
    patch = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )
    base_digest = serializers.CharField(allow_null=True)
    draft_digest = serializers.CharField(allow_null=True)
    summary = serializers.CharField()
    decision = serializers.ChoiceField(
        choices=("accepted", "rejected"), allow_null=True
    )
    # The scenario keys this change touches, or `all`.
    affects = StringOrArrayField()
    sources = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        help_text=(
            "Where the change came from, latest first: who, through what, when, and what it used (the person's"
            " message, or a file with its name and row)."
        ),
    )
    depends_on = serializers.ListField(
        child=serializers.CharField(),
        help_text="Changes this one needs; accepting it means accepting them.",
    )
    graded = serializers.BooleanField(
        help_text="The change alters what trials are graded on."
    )
    revalidate = serializers.ListField(
        child=serializers.CharField(),
        help_text="The scenarios to prove again once this change is saved.",
    )
    rows = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        allow_null=True,
        help_text="A world state change: rows added, removed and changed per table; null when it cannot be read.",
    )
    source_changes = serializers.ListField(
        child=HarnessReviewSourceChangeSerializer(),
        required=False,
        help_text="The uploaded-sources manifest change: each source added or removed, as a person reads it.",
    )


class HarnessReviewDraftSerializer(serializers.Serializer):
    id = serializers.CharField()
    revision = serializers.IntegerField()
    parent_id = serializers.CharField(allow_blank=True)


class HarnessReviewCountsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    accepted = serializers.IntegerField()
    rejected = serializers.IntegerField()
    undecided = serializers.IntegerField()


class HarnessDraftReviewSerializer(serializers.Serializer):
    """Every change the open drafts make, for the person to accept or reject before Save."""

    drafts = serializers.DictField(child=HarnessReviewDraftSerializer())
    changes = HarnessReviewChangeSerializer(many=True)
    counts = HarnessReviewCountsSerializer()
    review_digest = serializers.CharField(
        help_text="Send back on Save; a review that moved is refused."
    )
    can_save = serializers.BooleanField()


class HarnessReviewDecisionSerializer(StrictInputSerializer):
    id = serializers.CharField(
        required=False, help_text="One change; omit with `kind` or `remaining`."
    )
    kind = serializers.ChoiceField(
        choices=(
            "tool",
            "rule",
            "contract_field",
            "sub_goal",
            "actor",
            "world_state",
            "source",
            "scenario",
            "file",
        ),
        required=False,
    )
    remaining = serializers.BooleanField(
        required=False, help_text="Every change not yet decided."
    )
    decision = serializers.ChoiceField(choices=("accepted", "rejected"))


class HarnessReviewDecisionsSerializer(StrictInputSerializer):
    expected_revisions = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Per piece, the draft revision the person reviewed.",
    )
    decisions = HarnessReviewDecisionSerializer(many=True)


class HarnessDraftSaveItemSerializer(StrictInputSerializer):
    piece = serializers.ChoiceField(choices=("environment", "suite"))
    expected_parent_id = serializers.UUIDField(
        allow_null=True, help_text="The draft's parent the caller saw."
    )
    expected_revision = serializers.IntegerField(
        required=False, min_value=0, help_text="The draft's revision the caller saw."
    )


class HarnessDraftSaveSerializer(serializers.Serializer):
    drafts = HarnessDraftSaveItemSerializer(
        many=True,
        min_length=1,
        max_length=2,
        required=False,
        help_text="Save the drafts as they are.",
    )
    candidates = HarnessCandidatesSerializer(
        required=False,
        help_text="Save the versions Validate built, once their validation is ready.",
    )
    expected_review_digest = serializers.CharField(
        required=False,
        help_text="The review digest the person saw; Save refuses a review that moved since.",
    )
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=80,
        help_text="A name for the new version; never an identity.",
    )
    idempotency_key = serializers.RegexField(
        r"^[A-Za-z0-9_-]+$",
        max_length=128,
        help_text="Repeating a Save with the same key repeats its answer.",
    )

    def validate_drafts(self, value):
        pieces = [one["piece"] for one in value]
        if len(set(pieces)) != len(pieces):
            raise serializers.ValidationError("Each piece may be saved once.")
        return value

    def validate(self, attrs):
        if ("drafts" in attrs) == ("candidates" in attrs):
            raise serializers.ValidationError("Give drafts or candidates.")
        return attrs


class HarnessDraftSaveResponseSerializer(serializers.Serializer):
    saved = serializers.DictField(
        child=HarnessVersionSerializer(),
        help_text="Each saved piece's new default version, by piece.",
    )
    versions = HarnessVersionsSerializer()
    not_active = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        help_text="Cases of the new suite version not Active on the new defaults: {scenario_key, reason, reason_text}.",
    )


class HarnessDefaultMoveSerializer(serializers.Serializer):
    expected_default_id = serializers.UUIDField(
        allow_null=True,
        help_text="The default the caller saw; a newer default refuses the move.",
    )


class HarnessVersionDiffQuerySerializer(serializers.Serializer):
    against = serializers.UUIDField(required=False)


class HarnessVersionDiffSerializer(serializers.Serializer):
    """What changed, against the version's parent or the one named by ``against``."""

    summary = serializers.CharField(allow_blank=True)
    diff = serializers.JSONField(allow_null=True)
    includes_draft_edits = serializers.BooleanField(
        required=False,
        help_text="A rebuild made someone's unsaved edits live with this version.",
    )
    snapshot_diff = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text="Those unsaved edits, against the default they started from.",
    )


_READINESS_STATUSES = (
    "supported",
    "partial",
    "blocked",
    "unavailable",
    "untested",
    "stale",
)


class HarnessCapabilityQuerySerializer(StrictInputSerializer):
    """The pairing to read; an absent id is the environment's default."""

    agent_version_id = serializers.UUIDField(required=False)
    environment_version_id = serializers.UUIDField(required=False)
    suite_version_id = serializers.UUIDField(required=False)


class HarnessCapabilityRecheckSerializer(HarnessCapabilityQuerySerializer):
    """The pairing to validate again; an absent id is the environment's default."""


class HarnessCapabilityRecheckResponseSerializer(serializers.Serializer):
    validation = HarnessPairValidationSerializer()


class HarnessCapabilityAgentToolsSerializer(serializers.Serializer):
    read = serializers.BooleanField(
        help_text="Whether this agent version's tools have been read."
    )
    count = serializers.IntegerField(help_text="How many tools it has; 0 when unread.")


class HarnessCapabilityPairingSerializer(serializers.Serializer):
    agent_version = RunVersionLabelSerializer(allow_null=True)
    environment_version = RunVersionLabelSerializer(allow_null=True)
    suite_version = RunVersionLabelSerializer(allow_null=True)
    evidence = serializers.ChoiceField(
        choices=("pair_certificate", "build_certificate", "none"),
        help_text=(
            "pair_certificate: this pairing was certified together; build_certificate:"
            " the environment version's build, measured with the agent it was built"
            " with."
        ),
    )
    # Absent from a run's snapshot taken before agent tools were read.
    agent_tools = HarnessCapabilityAgentToolsSerializer(required=False)
    evidence_unreadable = serializers.BooleanField(
        required=False,
        help_text=(
            "The certification archive could not be read just now, so its rows read as"
            " unmeasured; a run of this pairing is refused until it can be read."
        ),
    )


class HarnessCapabilityAnswerSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=("ready", "blocked", "stale", "unchecked", "validating")
    )
    worst = serializers.ChoiceField(
        choices=_READINESS_STATUSES, help_text="The worst measured row."
    )
    reason_code = serializers.CharField(
        allow_null=True,
        help_text="pair_failed: a check failed without naming an action.",
    )


class HarnessCapabilityAreaSerializer(serializers.Serializer):
    id = serializers.CharField()
    status = serializers.ChoiceField(choices=_READINESS_STATUSES)
    rows = serializers.ListField(child=serializers.CharField())


class HarnessCapabilityTargetSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=("tool", "agent_tool", "action", "check"),
        help_text="agent_tool: a tool of the agent version the environment lacks.",
    )
    name = serializers.CharField()
    result = serializers.CharField()


class HarnessCapabilityEvidenceSerializer(serializers.Serializer):
    check = serializers.CharField()
    result = serializers.CharField(help_text="A check status, or a ratio such as 3/4.")


class HarnessCapabilityFixRecheckSerializer(serializers.Serializer):
    scope = serializers.ChoiceField(choices=("agent", "pair"))
    method = serializers.ChoiceField(choices=("POST",))
    path = serializers.CharField()


class HarnessCapabilityFixSerializer(serializers.Serializer):
    type = serializers.CharField()
    category = serializers.ChoiceField(
        choices=(
            "startup",
            "message_mapping",
            "tool_routing",
            "evidence",
            "agent_version",
        ),
        allow_null=True,
        help_text=(
            "The kind of repair: the agent's start and credentials, its message"
            " mapping, a tool's routing, the environment's data and reset, or a new"
            " agent version; null for a re-check."
        ),
    )
    target = serializers.CharField(allow_null=True)
    action = serializers.CharField()
    would = serializers.CharField()
    recheck = HarnessCapabilityFixRecheckSerializer(
        allow_null=True,
        help_text=(
            "How to read the row again once fixed; null when this pairing is"
            " certified already, so only a new agent or environment version"
            " (checked on its own) can change it."
        ),
    )
    # Absent from a run's snapshot taken before fixes were grouped.
    message = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="What a builder fix sends to the builder chat; null for the others.",
    )


# catalogue.FixGroup; importing the readiness package here is circular.
_FIX_GROUPS = ("needs_you", "builder", "recheck")


class HarnessReadinessFixReasonSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField(allow_blank=True)


class HarnessReadinessFixErrorSerializer(HarnessReadinessFixReasonSerializer):
    code_detail = serializers.CharField(
        required=False,
        help_text="The refusal's own code when ``code`` is validation_refused.",
    )


class HarnessCapabilityFixProgressSerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=LINE_STATES)
    reason = HarnessReadinessFixReasonSerializer(allow_null=True)
    waiting_on = serializers.CharField(
        allow_null=True, help_text="The row this one waits on to be fixed first."
    )
    fix_id = serializers.UUIDField()


class HarnessCapabilityFixResultSerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=("fixed", "could_not_fix"))
    environment = RunVersionLabelSerializer(
        allow_null=True, help_text="The environment version the fix saved, if moved."
    )
    suite = RunVersionLabelSerializer(
        allow_null=True, help_text="The suite version the fix saved, if moved."
    )
    checked = serializers.BooleanField(
        help_text="The saved versions were re-checked; else the state is unconfirmed."
    )
    fix_id = serializers.UUIDField()


# What refuses a fix POST now: fix_runs._hold.
_FIX_HELD = (
    "fix_needs_defaults",
    "chat_unavailable",
    "rebuild_running",
    "fix_running",
    "unsaved_changes",
)


class HarnessCapabilityFixActionSerializer(serializers.Serializer):
    available = serializers.BooleanField(
        help_text="The builder chat can fix this row and no fix is on it."
    )
    held = serializers.ChoiceField(
        choices=_FIX_HELD,
        allow_null=True,
        help_text=(
            "Why a fix POST would be refused now; null when it would be taken or the"
            " row is not available. Usage limits are checked on the POST only."
        ),
    )


class HarnessCapabilityRowSerializer(serializers.Serializer):
    id = serializers.CharField()
    # A declared field, not Field.label: the metaclass moves it off the class.
    label = serializers.CharField()  # type: ignore[assignment]
    area = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=_READINESS_STATUSES)
    measured = serializers.BooleanField(
        help_text=(
            "A check of the pairing measures this row, so it decides the answer and can hold cases back. A row "
            "that is false (audio, files, sub-agents, hidden material) is read from the agent's own runs. Either "
            "way a row reads Supported only from a passed finding (a check, or a run that produced the evidence), "
            "never from metadata."
        )
    )
    finding = serializers.ChoiceField(
        choices=("passed", "failed", "limited", "not_applicable", "not_run"),
        allow_null=True,
    )
    reason_code = serializers.CharField(allow_null=True)
    reason = serializers.CharField(allow_null=True)
    targets = HarnessCapabilityTargetSerializer(many=True)
    blocked_by = serializers.CharField(allow_null=True)
    stale_because = serializers.CharField(allow_null=True)
    was = serializers.ChoiceField(choices=_READINESS_STATUSES, allow_null=True)
    evidence = HarnessCapabilityEvidenceSerializer(
        many=True,
        help_text=(
            "What the row read, one line each. The children row lists its seven checklist items (stable_ids, "
            "delegation_and_return, tool_attribution, permissions_exercised, timeout_or_cancel, worker_verdicts, "
            "unmeasured_without_evidence), each seen, not_seen or not_applicable; the row reads its worst item."
        ),
    )
    checked_at = serializers.CharField(allow_null=True)
    fix = HarnessCapabilityFixSerializer(allow_null=True)
    # Absent from a run's snapshot taken before fixes were grouped.
    fix_group = serializers.ChoiceField(
        choices=_FIX_GROUPS,
        allow_null=True,
        required=False,
        help_text=(
            "Who fixes the row: the builder chat, the user, or a re-check alone; null"
            " without a fix."
        ),
    )
    consequence = serializers.CharField(
        help_text="What the status means for the cases, their spend and their independence."
    )
    fix_progress = HarnessCapabilityFixProgressSerializer(
        required=False,
        allow_null=True,
        help_text="Where a fix run stands on this row; on live reads only.",
    )
    fix_result = HarnessCapabilityFixResultSerializer(
        required=False,
        allow_null=True,
        help_text="What a saved fix did for this row, on the versions it saved from.",
    )
    fix_action = HarnessCapabilityFixActionSerializer(
        required=False,
        allow_null=True,
        help_text="Whether Fix can run on this row now; on live reads only.",
    )


class HarnessCapabilityCountsSerializer(serializers.Serializer):
    supported = serializers.IntegerField()
    # A declared field, not BaseSerializer.partial: the metaclass moves it off the class.
    partial = serializers.IntegerField()  # type: ignore[assignment]
    blocked = serializers.IntegerField()
    unavailable = serializers.IntegerField()
    untested = serializers.IntegerField()
    stale = serializers.IntegerField()


class HarnessCapabilityFixGroupSerializer(serializers.Serializer):
    rows = serializers.ListField(child=serializers.CharField())


class HarnessCapabilityFixGroupsSerializer(serializers.Serializer):
    builder = HarnessCapabilityFixGroupSerializer()
    needs_you = HarnessCapabilityFixGroupSerializer()
    recheck = HarnessCapabilityFixGroupSerializer()


class WorkerToolSerializer(serializers.Serializer):
    tool = serializers.CharField()
    action = serializers.CharField(
        allow_null=True,
        help_text="The sealed world action; null when the tool has no route.",
    )
    boundary = serializers.ChoiceField(choices=("allowed", "blocked", "not_enforced"))


class WorkerBypassSerializer(serializers.Serializer):
    run_id = serializers.CharField()
    call_execution_id = serializers.CharField()


class WorkerBoundarySerializer(serializers.Serializer):
    """One declared worker's tool boundary: what the world holds it to. Never supported: the limit is cooperative."""

    worker_id = serializers.CharField()
    name = serializers.CharField()
    binding = serializers.ChoiceField(choices=("separate", "shared"))
    status = serializers.ChoiceField(choices=_READINESS_STATUSES)
    status_label = serializers.CharField(help_text="The status word the row shows.")
    reason_code = serializers.ChoiceField(choices=WORKER_REASON_CODES)
    reason = serializers.CharField()
    tools = WorkerToolSerializer(many=True)
    bypassed = WorkerBypassSerializer(
        many=True,
        help_text="The newest recent calls, at most five, where the worker reached the world without its own channel.",
    )
    bypassed_count = serializers.IntegerField(
        min_value=0, help_text="All such recent calls."
    )
    fix = HarnessCapabilityFixSerializer(allow_null=True)
    checked_at = serializers.CharField(allow_null=True)


class HarnessCapabilityReportSerializer(serializers.Serializer):
    """A pairing's run readiness, computed when read."""

    pairing = HarnessCapabilityPairingSerializer()
    validation = HarnessPairValidationSerializer()
    answer = HarnessCapabilityAnswerSerializer()
    areas = HarnessCapabilityAreaSerializer(many=True)
    rows = HarnessCapabilityRowSerializer(many=True)
    workers = WorkerBoundarySerializer(
        many=True,
        help_text="One row per declared worker; empty when the contract declares none.",
    )
    counts = HarnessCapabilityCountsSerializer()
    blockers = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Blocked rows plus blocked workers. A failed check that names no row is not"
            " counted."
        ),
    )
    catalog_version = serializers.CharField()
    rules_version = serializers.CharField()
    computed_at = serializers.CharField()


class HarnessReadinessFixStartSerializer(HarnessCapabilityQuerySerializer):
    """Fix a group's rows on the current versions; an absent id is the default."""

    group = serializers.ChoiceField(choices=_FIX_GROUPS)
    rows = serializers.ListField(
        child=serializers.CharField(max_length=64),
        required=False,
        allow_empty=False,
        max_length=16,
        help_text="The rows to fix; absent fixes every row of the group.",
    )
    idempotency_key = serializers.CharField(max_length=128)


class HarnessReadinessFixLineSerializer(serializers.Serializer):
    row_id = serializers.CharField()
    area = serializers.CharField(allow_null=True)
    state = serializers.ChoiceField(choices=LINE_STATES)
    reason = HarnessReadinessFixReasonSerializer(allow_null=True)
    waiting_on = serializers.CharField(allow_null=True)


class HarnessReadinessFixQueuedSerializer(serializers.Serializer):
    message = serializers.CharField()


class HarnessReadinessFixSavedSerializer(serializers.Serializer):
    environment = RunVersionLabelSerializer(allow_null=True)
    suite = RunVersionLabelSerializer(allow_null=True)


class HarnessReadinessFixPairingSerializer(serializers.Serializer):
    environment_version = RunVersionLabelSerializer(allow_null=True)
    suite_version = RunVersionLabelSerializer(allow_null=True)


class HarnessReadinessFixOutcomeSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=(
            "fixed",
            "partly_fixed",
            "could_not_fix",
            "saved_unchecked",
            "unsaved",
            "draft_gone",
        ),
        help_text=(
            "fixed / partly_fixed / could_not_fix by the rows' lines; saved_unchecked:"
            " saved but the re-check didn't finish; unsaved: the fix's changes wait in"
            " unsaved changes nobody edited since; draft_gone: they no longer wait"
            " there."
        ),
    )
    fixed = serializers.IntegerField(min_value=0)
    total = serializers.IntegerField(min_value=0, help_text="The rows the run tried.")
    message = serializers.CharField(allow_blank=True)


class HarnessReadinessFixSerializer(serializers.Serializer):
    """A run readiness fix: the builder chat fixing rows, then a save and re-check."""

    id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=ReadinessFixRun.State.values)
    group = serializers.ChoiceField(choices=_FIX_GROUPS)
    updated_at = serializers.CharField(
        help_text="When something the run shows last changed."
    )
    started_at = serializers.CharField()
    finished_at = serializers.CharField(allow_null=True)
    rows = serializers.ListField(
        child=serializers.CharField(), help_text="The rows still being fixed."
    )
    queue = HarnessReadinessFixQueuedSerializer(
        many=True, help_text="Messages waiting for the builder chat, in order."
    )
    lines = HarnessReadinessFixLineSerializer(many=True)
    saved = HarnessReadinessFixSavedSerializer(
        allow_null=True, help_text="The versions the run saved; only moved pieces."
    )
    draft = serializers.BooleanField(
        help_text="Ended without saving; its changes wait in unsaved edits."
    )
    active = serializers.BooleanField(help_text="The run is still working.")
    accepts_rows = serializers.BooleanField(
        help_text=(
            "The run takes more rows in this state; each row's fix_action says"
            " whether a POST would be taken now."
        )
    )
    outcome = HarnessReadinessFixOutcomeSerializer(
        allow_null=True, help_text="How the run came out; null while it is active."
    )
    error = HarnessReadinessFixErrorSerializer(allow_null=True)
    pairing = HarnessReadinessFixPairingSerializer(
        help_text="The environment and suite versions the run started from."
    )


class HarnessReadinessFixResponseSerializer(serializers.Serializer):
    fix = HarnessReadinessFixSerializer(
        allow_null=True, help_text="The environment's latest fix run; null for none."
    )


_BUCKETS = ("eligible", "blocked", "stale", "untested")
_CAPABILITY_ROWS = (
    "start",
    "message",
    "continuity",
    "streaming",
    "tool_discovery",
    "tool_routing",
    "state",
    "audio",
    "files",
    "browser",
    "children",
    "hidden_material",
    "reset",
    "resume",
    "cancel",
    "cost",
)


class HarnessCapabilitySelectionQuerySerializer(HarnessCapabilityQuerySerializer):
    """The pairing and the cases to read it for; no ``keys`` selects the whole suite."""

    keys = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=200,
        help_text="Scenario keys; more than 200 go in the POST body as scenario_ids.",
    )
    exclude_keys = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=200,
        help_text=(
            "Select the whole suite but these scenario keys; more than 200 go in the"
            " POST body as exclude_scenario_ids. Refused with keys."
        ),
    )
    trials = serializers.IntegerField(min_value=1, max_value=20, default=1)


class HarnessCapabilitySelectionSerializer(HarnessCapabilityQuerySerializer):
    """The pairing and a large selection of cases to read it for; neither list selects the whole suite."""

    scenario_ids = serializers.ListField(
        child=serializers.CharField(max_length=255), max_length=1000, required=False
    )
    exclude_scenario_ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        max_length=1000,
        required=False,
        help_text=(
            "Select the whole suite but these; empty excludes none. Refused with"
            " scenario_ids."
        ),
    )
    trials = serializers.IntegerField(min_value=1, max_value=20, default=1)


class HarnessCapabilityCasesQuerySerializer(HarnessCapabilitySelectionQuerySerializer):
    """One page of the selected cases in a bucket, or held back by a row."""

    bucket = serializers.ChoiceField(choices=_BUCKETS, required=False)
    row = serializers.ChoiceField(choices=_CAPABILITY_ROWS, required=False)
    cursor = serializers.IntegerField(
        min_value=0,
        required=False,
        help_text="The previous page's next: the number it ended on.",
    )


class HarnessCapabilityHistoryQuerySerializer(serializers.Serializer):
    cursor = serializers.IntegerField(
        min_value=0,
        required=False,
        help_text="The previous page's next.",
    )


class HarnessCertifiedPairingSerializer(serializers.Serializer):
    bundle_id = serializers.UUIDField()
    agent_version = RunVersionLabelSerializer(allow_null=True)
    environment_version = RunVersionLabelSerializer(allow_null=True)
    suite_version = RunVersionLabelSerializer(allow_null=True)
    certified_at = serializers.DateTimeField()


class HarnessCertifiedPairingPageSerializer(serializers.Serializer):
    items = HarnessCertifiedPairingSerializer(many=True)
    next = serializers.CharField(allow_null=True)


class HarnessCapabilityCaseListSerializer(serializers.Serializer):
    keys = serializers.ListField(child=serializers.CharField())
    truncated = serializers.BooleanField(help_text="More than 200 cases; page them.")


class HarnessCapabilityCaseListsSerializer(serializers.Serializer):
    eligible = HarnessCapabilityCaseListSerializer()
    blocked = HarnessCapabilityCaseListSerializer()
    stale = HarnessCapabilityCaseListSerializer()
    untested = HarnessCapabilityCaseListSerializer()


class HarnessCapabilityDroppedCaseSerializer(serializers.Serializer):
    key = serializers.CharField()
    code = serializers.ChoiceField(
        choices=("scenario_dropped", "scenario_ungradable"),
        help_text="scenario_dropped: certifying the pair dropped it."
        " scenario_ungradable: it grades no sub-goal, so a run refuses it.",
    )
    reason = serializers.CharField()


class HarnessCapabilityNotGradableSerializer(serializers.Serializer):
    key = serializers.CharField()
    reason = serializers.ChoiceField(
        choices=(
            "check_unreadable",
            "no_checks",
            "evidence_not_supported",
            "judge_unavailable",
        )
    )


class HarnessCapabilityGradingSerializer(serializers.Serializer):
    gradable = serializers.IntegerField(min_value=0)
    not_gradable = HarnessCapabilityNotGradableSerializer(many=True)
    truncated = serializers.BooleanField(
        help_text="More than 200 cases cannot be graded; the first 200 are listed."
    )


class HarnessCapabilityHeldBySerializer(serializers.Serializer):
    id = serializers.CharField(
        help_text=(
            "The row id, worker:<id> for a declared worker, or worker_limits when the"
            " sealed hold names no worker."
        )
    )
    name = serializers.CharField()
    area = serializers.CharField(allow_null=True)
    count = serializers.IntegerField(min_value=1)
    reason = serializers.CharField(allow_null=True)
    text = serializers.CharField(help_text="What the run dialog shows for it.")


class HarnessCapabilitySelectionCountsSerializer(HarnessCapabilityScopeSerializer):
    """The selected cases, each in one bucket: requested is their sum. Cases
    certifying dropped, or that grade no sub-goal, are listed under dropped and
    never counted."""

    requested = serializers.IntegerField(min_value=0)
    eligible = serializers.IntegerField(min_value=0)
    blocked = serializers.IntegerField(min_value=0)
    stale = serializers.IntegerField(min_value=0)
    untested = serializers.IntegerField(min_value=0)
    lists = HarnessCapabilityCaseListsSerializer()
    held_by = HarnessCapabilityHeldBySerializer(
        many=True,
        help_text="Each blocked row, then each blocked worker, holding selected cases back, with how many.",
    )
    blocking_area = serializers.CharField(
        allow_null=True,
        help_text="The area of the first row in held_by that holds selected cases back, never a worker: what "
        "the run dialog names as holding them; null when only workers hold them.",
    )
    dropped = HarnessCapabilityDroppedCaseSerializer(many=True)
    grading = HarnessCapabilityGradingSerializer()
    requirements_recorded = serializers.BooleanField(
        help_text="Every selected case's needs were read from its stored documents."
    )
    next = serializers.ChoiceField(
        choices=get_args(UnprovedNext),
        allow_null=True,
        help_text="When every selected case is held back only for not being validated on the pairing: a run"
        " validates the pairing first (validate_first) or runs them unvalidated because the check cannot run here"
        " (run_unvalidated). Null otherwise.",
    )
    running = serializers.IntegerField(
        min_value=0, help_text="Selected cases a run of this selection would send."
    )
    held_back = HarnessRunHeldBackSerializer()
    reasons = serializers.DictField(
        child=serializers.CharField(),
        help_text="Each holding row's reason, in plain words.",
    )


class HarnessCapabilityAffectedSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    of = serializers.IntegerField(min_value=0)
    keys = serializers.ListField(child=serializers.CharField())
    truncated = serializers.BooleanField()


class HarnessCapabilitySelectionRowSerializer(HarnessCapabilityRowSerializer):
    needed_by = serializers.IntegerField(
        min_value=0, help_text="Selected cases that need this row."
    )
    affected = HarnessCapabilityAffectedSerializer(
        help_text=(
            "Selected cases that need this row while it is not Supported. A run holds"
            " back only the cases under a Blocked row (selection.held_back); cases"
            " under a Partial, Unavailable, Stale or Untested row still run."
        )
    )


class HarnessCapabilitySelectionReportSerializer(HarnessCapabilityReportSerializer):
    """A pairing's run readiness and what it means for the selected cases."""

    rows = HarnessCapabilitySelectionRowSerializer(many=True)
    selection = HarnessCapabilitySelectionCountsSerializer()
    fix_groups = HarnessCapabilityFixGroupsSerializer(
        required=False,
        help_text="The rows of each fix group; present only once fixes are switched on.",
    )


class HarnessCapabilityCaseSerializer(serializers.Serializer):
    key = serializers.CharField()
    number = serializers.IntegerField()
    name = serializers.CharField(allow_blank=True)
    persona = serializers.CharField(allow_blank=True)
    by = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "The rows that put the case in its bucket, or pair_validating (the"
            " pairing is being checked, so runs are refused until it ends),"
            " pair_failed (a validation failed the pairing, so runs are refused),"
            " not_proved_here or unknown_need."
        ),
    )


class HarnessCapabilityCasePageSerializer(serializers.Serializer):
    items = HarnessCapabilityCaseSerializer(many=True)
    next = serializers.CharField(
        allow_null=True, help_text="The cursor for the next page; null on the last."
    )


RUN_PLAN_MAX_SCENARIOS = 1000


class HarnessRunPlanQuerySerializer(serializers.Serializer):
    agent_version_id = serializers.UUIDField(required=False)
    environment_version_id = serializers.UUIDField(required=False)
    suite_version_id = serializers.UUIDField(required=False)
    scenario_keys = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The scenarios the run would select, comma-separated; absent or blank selects every scenario.",
    )
    exclude_scenario_keys = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The scenarios the run would leave out of the whole suite, comma-separated; absent or blank "
        "excludes none. Refused with scenario_keys or a split.",
    )
    split = serializers.ChoiceField(
        choices=TaskSplit.choices,
        required=False,
        help_text="The split of the locked version the run would run; absent previews the scenarios "
        "selected.",
    )
    trials = serializers.IntegerField(
        min_value=1,
        max_value=20,
        default=1,
        required=False,
        help_text="Repeat trials per scenario used to calculate total conversations and credit estimate (1..20, default 1).",
    )

    def validate_scenario_keys(self, value: str) -> list[str] | None:
        keys = [key.strip() for key in value.split(",") if key.strip()]
        if not keys:
            return None
        if len(keys) > RUN_PLAN_MAX_SCENARIOS:
            raise serializers.ValidationError(
                f"Select at most {RUN_PLAN_MAX_SCENARIOS} scenarios."
            )
        return keys

    def validate_exclude_scenario_keys(self, value: str) -> list[str] | None:
        return self.validate_scenario_keys(value)


class HarnessBlockedScenarioSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()


class HarnessBlockedToolSerializer(serializers.Serializer):
    """A tool that reaches production, blocked in a controlled test, with the scenarios that cannot pass without it."""

    tool = serializers.CharField()
    scenarios = HarnessBlockedScenarioSerializer(many=True)


class HarnessRunPlanReadinessLineSerializer(serializers.Serializer):
    """One per-check readiness summary line rendered in the run plan."""

    check = serializers.CharField(
        max_length=64,
        help_text="Readiness catalogue check identifier (e.g. start, message, continuity, cancel).",
    )
    status = serializers.ChoiceField(
        choices=ReadinessLineStatus.choices,
        help_text="Measured readiness status for this check.",
    )
    detail = serializers.CharField(
        allow_blank=True,
        max_length=500,
        help_text="Plain-English status detail displayed in the run plan.",
    )


class HarnessRunPlanBlockerSerializer(serializers.Serializer):
    """An actionable preflight or readiness blocker that can be fixed inline from the run plan."""

    code = serializers.CharField(
        max_length=128,
        help_text="Machine-readable blocker code (e.g. runtime_native_command_missing).",
    )
    field = serializers.CharField(
        allow_null=True,
        max_length=128,
        help_text="Inline editable agent field name (e.g. start_command, session_id), or null.",
    )
    message = serializers.CharField(
        max_length=500,
        help_text="Plain-English explanation of what blocks this run.",
    )
    fix = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        max_length=500,
        help_text="Actionable fix instruction shown beside the inline control, or null.",
    )


class HarnessRunCostEstimateSerializer(serializers.Serializer):
    """History-based credit estimate at list rates for a planned run, or an honest unavailable state."""

    available = serializers.BooleanField()
    reason = serializers.ChoiceField(
        choices=("no_history", "no_price", "billing_off"),
        allow_null=True,
    )
    low = serializers.FloatField(allow_null=True, min_value=0)
    high = serializers.FloatField(allow_null=True, min_value=0)
    per_call_low = serializers.FloatField(allow_null=True, min_value=0)
    per_call_high = serializers.FloatField(allow_null=True, min_value=0)
    basis_runs = serializers.IntegerField(min_value=0)
    assumptions = serializers.ListField(child=serializers.CharField())
    # Workspace maximum credits per run, or null when unset.
    max_allowed = serializers.IntegerField(
        allow_null=True,
        min_value=1,
    )


class HarnessRunPlanSelectionSerializer(serializers.Serializer):
    """Ready-release cases admitted by the saved binding proof."""

    requested = serializers.IntegerField(min_value=0)
    running = serializers.IntegerField(min_value=0)
    held_back = HarnessRunHeldBackSerializer()
    reasons = serializers.DictField(child=serializers.CharField())


class HarnessRunPlanSerializer(serializers.Serializer):
    """What a run of the picked versions would use and should be warned about."""

    versions = HarnessRunPinnedVersionsSerializer()
    warnings = HarnessRunWarningSerializer(many=True)
    bundle_cached = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether the run replays a cached bundle (true) or prepares one (false);"
            " null when it runs without one, as the defaults do before their bundle"
            " is cached."
        ),
    )
    blocked_tools = HarnessBlockedToolSerializer(
        many=True,
        help_text="Tools blocked in this controlled test because they reach production, each with the selected "
        "scenarios that need it; empty when none is. A run whose every selected scenario needs one is refused.",
    )
    runnable = serializers.BooleanField(
        help_text=(
            "False when every selected scenario is blocked by a production-only tool"
            " or readiness gate: the run would be refused."
        )
    )
    blocked_code = serializers.ChoiceField(
        choices=("production_only", "all_cases_blocked"),
        allow_null=True,
        help_text="Why the run would be refused; null when it is runnable.",
    )
    held_back = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Selected scenarios held back by the ready release's binding proof, or"
            " by blocked tools or readiness when the run would be refused."
        ),
    )
    scenario_keys = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="The scenarios a split or ready-release run would run, in suite order.",
    )
    selection = HarnessRunPlanSelectionSerializer(
        required=False,
        help_text="For ready-release environments, runnable cases and the binding proof's held-back reasons.",
    )
    conversations = serializers.IntegerField(
        min_value=0,
        required=False,
        help_text="Total conversations this run will execute (runnable scenarios multiplied by trials).",
    )
    readiness_lines = HarnessRunPlanReadinessLineSerializer(
        many=True,
        required=False,
        help_text="Per-check readiness lines sourced from the readiness catalogue, including cancel status.",
    )
    blockers = HarnessRunPlanBlockerSerializer(
        many=True,
        required=False,
        help_text="Actionable preflight blockers surfaced with optional inline field repair metadata.",
    )
    trials = serializers.IntegerField(help_text="Trials per scenario, as asked.")
    calls = serializers.IntegerField(
        help_text="The calls the run would make: selected scenarios × trials."
    )
    max_executions = serializers.IntegerField(
        help_text="The most calls one run may make; a larger run is refused."
    )
    # List-rate credit estimate from earlier runs of this environment, or why unavailable.
    cost = HarnessRunCostEstimateSerializer()


class HarnessSuiteMembersQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=200,
        help_text="Matches the scenario key, name or use case, ignoring case.",
    )
    limit = serializers.IntegerField(
        required=False, min_value=1, max_value=200, help_text="Page size; 50 if unset."
    )
    cursor = serializers.IntegerField(
        min_value=0,
        max_value=2**31 - 1,
        required=False,
        help_text="The previous page's next.",
    )
    split = serializers.ChoiceField(
        choices=TaskSplit.choices,
        required=False,
        help_text="Only the scenarios a run of this split would run, as the run plan "
        "names them: send the run plan's environment_version_id and agent_version_id "
        "picks, absent for the defaults. Absent lists every scenario.",
    )
    agent_version_id = serializers.UUIDField(required=False)
    environment_version_id = serializers.UUIDField(required=False)

    def validate(self, attrs: dict) -> dict:
        if "split" not in attrs and (
            "agent_version_id" in attrs or "environment_version_id" in attrs
        ):
            raise serializers.ValidationError(
                "agent_version_id and environment_version_id pick a split's versions; "
                "send them with a split."
            )
        return attrs


class HarnessSuiteMemberSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    number = serializers.IntegerField()
    name = serializers.CharField(allow_blank=True)
    use_case = serializers.CharField(allow_blank=True)
    # The Error Feed issue whose traces Run Epoch drafted this scenario from; null for
    # any other scenario.
    issue_cluster_id = serializers.CharField(allow_null=True)
    issue_project_id = serializers.UUIDField(allow_null=True)
    evidence_origin = HarnessScenarioEvidenceOriginSerializer(
        allow_null=True, required=False
    )


class HarnessSuiteMemberPageSerializer(serializers.Serializer):
    items = HarnessSuiteMemberSerializer(many=True)
    next = serializers.CharField(
        allow_null=True, help_text="The cursor for the next page; null on the last."
    )
    total = serializers.IntegerField(help_text="Every match, across all pages.")


class HarnessVerifyCreateSerializer(serializers.Serializer):
    agent_version_id = serializers.UUIDField(
        help_text=(
            "The agent version to verify. Its completed verify is final; after one"
            " that failed or was canceled, a new one starts."
        )
    )
    trials = serializers.IntegerField(min_value=1, max_value=20, default=3)


class HarnessVerifyCreateResponseSerializer(serializers.Serializer):
    verify_id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=HostedHarnessJob.State.values)


class HarnessVerifyResultSerializer(serializers.Serializer):
    """How an agent version did on the held-back cases: counts only, never a case."""

    state = serializers.ChoiceField(choices=HostedHarnessJob.State.values)
    passed = serializers.IntegerField(min_value=0)
    failed = serializers.IntegerField(min_value=0)
    # Trials asked for; those neither passed nor failed are unfinished or undecided.
    total = serializers.IntegerField(min_value=0)
    trials = serializers.IntegerField(min_value=1, max_value=20)
    held_back_pass_rate = serializers.ListField(
        child=serializers.FloatField(min_value=0, max_value=1),
        min_length=2,
        max_length=2,
        allow_null=True,
        help_text=(
            "95% range of the mean per-case pass rate (each case is one sampling"
            " unit), [low, high]; null until the run ends or while fewer than 10"
            " cases have a decided trial. May differ from pooled"
            " passed/(passed+failed)."
        ),
    )
    limited_validation = serializers.BooleanField(
        help_text="Too few cases were held back to call a version verified."
    )
    held_back_by = serializers.ChoiceField(
        choices=("sample", "lock"),
        help_text="How the held-back cases were chosen: a sample of the scenarios, or the"
        " test split of the locked versions. A verify from before a lock stays a sample.",
    )
    locked_version = RunLockedVersionLabelSerializer(
        allow_null=True,
        help_text="The locked version whose test split was held back; null for a sample.",
    )
    read_cases_left_out = serializers.IntegerField(
        min_value=0,
        help_text="Cases of the lock's test split a coding agent had already read, left"
        " out of the held-back cases; 0 for a sample.",
    )


NUDGE_STATES = tuple(HarnessNudge.State.values)


class HarnessNudgeFileSerializer(serializers.Serializer):
    path = serializers.CharField()
    status = serializers.ChoiceField(
        choices=("added", "removed", "modified", "renamed", "copied")
    )
    previous_path = serializers.CharField(allow_null=True)
    additions = serializers.IntegerField(allow_null=True)
    deletions = serializers.IntegerField(allow_null=True)
    has_patch = serializers.BooleanField()
    patch_omitted = serializers.CharField(
        allow_null=True,
        help_text=(
            "Why the file's patch isn't kept: secret_path, too_large, binary, budget"
            " or redaction_unavailable."
        ),
    )


class HarnessNudgeVariablesSerializer(serializers.Serializer):
    """Variable names only; never a value."""

    added = serializers.ListField(child=serializers.CharField())
    removed = serializers.ListField(child=serializers.CharField())
    changed = serializers.ListField(child=serializers.CharField())
    unknown = serializers.ListField(
        child=serializers.CharField(),
        help_text="Names whose values couldn't be read, so they may have changed.",
    )


class HarnessNudgeReuseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=("checking", "keep", "start_over"))
    runs_again_from = serializers.ChoiceField(
        choices=("start", "world", "scenarios", "validation", "checks"),
        allow_null=True,
    )
    steps_again = serializers.ListField(child=serializers.CharField())
    reason = serializers.CharField()


class HarnessNudgeFactsSerializer(serializers.Serializer):
    """What changed: an environment nudge's agent facts, or a suite nudge's environment
    diff. Names, paths, statuses and counts; never a value or a patch."""

    source = serializers.JSONField(
        required=False,
        help_text="The agent source's kind, whether it changed, and its from/to ids.",
    )
    changed_files = HarnessNudgeFileSerializer(many=True, required=False)
    files_total = serializers.IntegerField(required=False, allow_null=True)
    files_truncated = serializers.BooleanField(required=False)
    reversed = serializers.BooleanField(
        required=False, help_text="A roll back to an earlier commit."
    )
    files_unavailable = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Why the file changes aren't listed: private_repository, no_commit,"
            " repository_changed, not_linear, rate_limited, github_error,"
            " archive_missing, archive_unreadable or archive_too_large."
        ),
    )
    prompt_changed = serializers.BooleanField(required=False)
    variables = HarnessNudgeVariablesSerializer(required=False)
    settings_changed = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    agent_default_moved = serializers.BooleanField(
        required=False,
        help_text="Whether the agent version is already this environment's default.",
    )
    first_build = serializers.BooleanField(
        required=False,
        help_text="An offer to try a stopped first build again on a newer version.",
    )
    reuse = HarnessNudgeReuseSerializer(
        required=False,
        help_text=(
            "What a first build tried again on the version keeps: checking while the"
            " version is read, keep to resume from runs_again_from, or start_over."
        ),
    )
    environment_diff = serializers.JSONField(required=False, allow_null=True)
    environment_summary = serializers.CharField(required=False, allow_blank=True)
    from_environment_version_id = serializers.UUIDField(required=False, allow_null=True)


class HarnessNudgeReplacementSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    trigger_label = serializers.CharField(allow_null=True)


class HarnessNudgeProblemSerializer(serializers.Serializer):
    item = serializers.CharField(allow_blank=True)
    kind = serializers.CharField(allow_blank=True)
    message = serializers.CharField(allow_blank=True)
    in_your_unsaved_edits = serializers.BooleanField()


class HarnessNudgeErrorSerializer(serializers.Serializer):
    code = serializers.CharField(
        help_text=(
            "stopped_by_user, stopped_by_newer, environment_deleted, checks_failed,"
            " no_report, not_runnable, turn_failed, turn_interrupted,"
            " rebuild_not_started, rebuild_stuck, landing_failed, or a refused save's"
            " code."
        )
    )
    message = serializers.CharField(required=False)
    problems = HarnessNudgeProblemSerializer(many=True, required=False)


class HarnessNudgeSerializer(serializers.Serializer):
    """An offer to rebuild the environment or its suite after a change."""

    id = serializers.UUIDField()
    target = serializers.ChoiceField(choices=HarnessNudge.Target.values)
    state = serializers.ChoiceField(choices=NUDGE_STATES)
    facts = HarnessNudgeFactsSerializer()
    missing_values = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Required names the version a rebuild would use has no value for, read"
            " now; names only, and empty once the offer can't be answered."
        ),
    )
    trigger_agent_version = RunVersionLabelSerializer(allow_null=True)
    base_agent_version = RunVersionLabelSerializer(allow_null=True)
    base_environment_version = RunVersionLabelSerializer(allow_null=True)
    base_suite_version = RunVersionLabelSerializer(allow_null=True)
    result_environment_version = RunVersionLabelSerializer(allow_null=True)
    result_suite_version = RunVersionLabelSerializer(allow_null=True)
    summary = serializers.JSONField(allow_null=True)
    error = HarnessNudgeErrorSerializer(allow_null=True)
    closed_at = serializers.DateTimeField(allow_null=True)
    queued_behind_input = serializers.BooleanField()
    can_stop = serializers.BooleanField()
    replaced_by = HarnessNudgeReplacementSerializer(allow_null=True)
    card_message_id = serializers.UUIDField(
        allow_null=True, help_text="The nudge's card in the environment's chat."
    )
    answered_by = HarnessVersionPersonSerializer(allow_null=True)
    answered_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()


class HarnessNudgeListQuerySerializer(serializers.Serializer):
    state = serializers.CharField(
        required=False, help_text="Comma-separated nudge states to list."
    )

    def validate_state(self, value):
        states = [one.strip() for one in value.split(",") if one.strip()]
        unknown = sorted(set(states) - set(NUDGE_STATES))
        if unknown:
            raise serializers.ValidationError(f"Unknown state: {', '.join(unknown)}")
        return states


class HarnessNudgeAnswerSerializer(serializers.Serializer):
    answer = serializers.ChoiceField(choices=("yes", "no"))


class HarnessEnvironmentStoreConfigurationSerializer(serializers.Serializer):
    source = serializers.ChoiceField(  # type: ignore[assignment]  # the API field is named source, as Field's own
        choices=("environment", "file", "provider_field", "system_prompt")
    )
    ref = serializers.CharField()
    section = serializers.CharField(required=False, allow_null=True)


class HarnessEnvironmentDataStoreV2Serializer(serializers.Serializer):
    kind = serializers.CharField(required=False, allow_blank=True)
    version = serializers.CharField(required=False, allow_blank=True)
    configured_by = HarnessEnvironmentStoreConfigurationSerializer(allow_null=True)
    configured_by_legacy = serializers.CharField(allow_null=True, allow_blank=True)
    configuration = HarnessEnvironmentStoreConfigurationSerializer(
        required=False, allow_null=True
    )
    location = serializers.ChoiceField(
        choices=("external_db", "in_process", "prompt_embedded", "provider_kb", "none"),
        required=False,
        allow_null=True,
    )
    config_key = serializers.CharField(required=False, allow_blank=True)
    host = serializers.CharField(required=False, allow_blank=True)
    port = serializers.IntegerField(required=False, allow_null=True)
    database = serializers.CharField(required=False, allow_blank=True)
    user = serializers.CharField(required=False, allow_blank=True)
    password_from = serializers.CharField(required=False, allow_blank=True)
    schema_from = serializers.CharField(required=False, allow_blank=True)
    loaded_by = serializers.CharField(required=False, allow_blank=True)
    loader_module = serializers.CharField(required=False, allow_blank=True)


class HarnessEnvironmentProviderFunctionSerializer(serializers.Serializer):
    url = serializers.CharField(required=False, allow_null=True)
    parameters = serializers.JSONField(required=False, allow_null=True)


class HarnessEnvironmentToolSourceSerializer(serializers.Serializer):
    path = serializers.CharField()
    line_start = serializers.IntegerField(min_value=1)
    line_end = serializers.IntegerField(min_value=1)
    code = serializers.CharField(trim_whitespace=False)


class HarnessEnvironmentToolEntrypointV2Serializer(serializers.Serializer):
    tool = serializers.CharField()
    mode = serializers.CharField(required=False, allow_blank=True)
    module = serializers.CharField(required=False, allow_blank=True)
    callable = serializers.CharField(required=False, allow_blank=True)
    factory = serializers.CharField(required=False, allow_blank=True)
    first_arg = serializers.CharField(required=False, allow_blank=True)
    service = serializers.CharField(required=False, allow_blank=True)
    endpoint = serializers.CharField(required=False, allow_blank=True)
    method = serializers.CharField(required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)
    origin = serializers.ChoiceField(
        choices=("provider_builtin", "provider_custom_function", "source"),
        allow_null=True,
    )
    origin_evidence = HarnessEnvironmentOriginSerializer(allow_null=True)
    implementation_origin = serializers.ChoiceField(
        choices=("provider_builtin", "provider_custom_function", "source"),
        required=False,
        allow_null=True,
    )
    source = HarnessEnvironmentToolSourceSerializer(  # type: ignore[assignment]
        required=False, allow_null=True
    )
    provider_function = HarnessEnvironmentProviderFunctionSerializer(
        required=False, allow_null=True
    )


class HarnessEnvironmentAmendmentV2Serializer(serializers.Serializer):
    subject = serializers.CharField(allow_blank=True)
    kind = serializers.ChoiceField(
        choices=("unreachable_tool", "contract_change"),
        allow_null=True,
    )
    reason = serializers.CharField()


class HarnessEnvironmentEffectEvidenceSerializer(serializers.Serializer):
    origin = HarnessEnvironmentOriginSerializer()
    excerpt = serializers.CharField(trim_whitespace=False)


class HarnessEnvironmentToolV2Serializer(serializers.Serializer):
    name = serializers.CharField()
    args = serializers.ListField(child=serializers.CharField(), required=False)
    arg_types = serializers.DictField(child=serializers.CharField(), required=False)
    arg_values = serializers.JSONField(required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    origin = HarnessEnvironmentOriginSerializer(required=False, allow_null=True)
    effect = serializers.ChoiceField(
        choices=("read", "write", "external", "control"), allow_null=True
    )
    effect_legacy = serializers.CharField(allow_null=True, allow_blank=True)
    effect_kind = serializers.ChoiceField(
        choices=("read", "write", "external", "control"),
        required=False,
        allow_null=True,
    )
    effect_evidence = HarnessEnvironmentEffectEvidenceSerializer(
        required=False, allow_null=True
    )
    requires = serializers.ListField(child=serializers.CharField(), required=False)


class HarnessEnvironmentContractV2Serializer(HarnessEnvironmentContractSerializer):
    tools = HarnessEnvironmentToolV2Serializer(many=True, allow_null=True)
    hard_constraints = HarnessEnvironmentContractItemSerializer(
        many=True, allow_null=True
    )
    real_use_cases = HarnessEnvironmentContractItemSerializer(
        many=True, allow_null=True
    )
    data_schema = serializers.DictField(
        child=serializers.ListField(child=HarnessEnvironmentSchemaColumnSerializer()),
        allow_null=True,
    )
    data_schema_legacy = serializers.JSONField(allow_null=True)
    data_store = HarnessEnvironmentDataStoreV2Serializer(allow_null=True)
    amendments = HarnessEnvironmentAmendmentV2Serializer(many=True)
    amendments_legacy = HarnessEnvironmentAmendmentSerializer(many=True)
    tool_entrypoints = HarnessEnvironmentToolEntrypointV2Serializer(
        many=True, allow_null=True
    )


class HarnessEnvironmentDetailV2Serializer(HarnessEnvironmentDetailSerializer):
    contract_version = serializers.ChoiceField(choices=(2,))
    contract = HarnessEnvironmentContractV2Serializer(allow_null=True)


class HarnessScenarioValidateSerializer(serializers.Serializer):
    agent_version_id = serializers.UUIDField(required=False, allow_null=True)
    environment_version_id = serializers.UUIDField(required=False, allow_null=True)
    suite_version_id = serializers.UUIDField(required=False, allow_null=True)
    if_fresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Answer ready without a new job when the newest proving finished after the pair's last change.",
    )
    keys = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=50,
        help_text="Prove only these scenario keys; the other cases keep their proofs.",
    )
    reprove_all = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Prove every case again. Without it, only the cases with no proof of their own on these versions "
        "for this agent version are proved, so a validation the window stopped carries on.",
    )


class HarnessScenarioValidateResponseSerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=["validating", "ready", "unavailable"])
    job_id = serializers.CharField(required=False, allow_null=True)
    deadline_at = serializers.CharField(required=False, allow_null=True)
    finished_at = serializers.CharField(required=False, allow_null=True)
    message = serializers.CharField(required=False, allow_null=True)


class HarnessScenarioValidationQuerySerializer(serializers.Serializer):
    job_id = serializers.UUIDField()


class HarnessScenarioValidationStatusSerializer(serializers.Serializer):
    state = serializers.ChoiceField(
        choices=["validating", "finished", "failed", "unavailable"]
    )
    job_id = serializers.CharField()
    deadline_at = serializers.CharField(allow_null=True)
    finished_at = serializers.CharField(allow_null=True)
    proofs_recorded = serializers.BooleanField()
    message = serializers.CharField(allow_null=True)
    proved = serializers.IntegerField(
        min_value=0,
        help_text="How many of the pair's cases hold a proof made with this agent version on these versions.",
    )
    total = serializers.IntegerField(
        min_value=0, help_text="How many cases the pair holds, archived ones aside."
    )


class HarnessScenarioRunningValidationSerializer(serializers.Serializer):
    job_id = serializers.CharField(
        allow_null=True,
        help_text="The default pair's validation still running, the one a Validate press returns; null when none.",
    )
    scenario_keys = serializers.ListField(
        child=serializers.CharField(),
        allow_null=True,
        help_text="The cases it proves; null when it proves every case.",
    )
    to_prove = serializers.IntegerField(
        min_value=0,
        help_text=(
            "While a validation runs, how many cases it proves; otherwise how many a Validate of the cases "
            "not yet proved would prove."
        ),
    )
    message = serializers.CharField(
        allow_null=True,
        help_text="Why there is nothing to prove, when there is nothing and no validation runs.",
    )


class HarnessScenarioArchiveSerializer(serializers.Serializer):
    reason = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=255
    )


class HarnessScenarioRestoreSerializer(serializers.Serializer):
    pass


class HarnessScenarioRecordsQuerySerializer(serializers.Serializer):
    table = serializers.CharField(max_length=255)


class HarnessScenarioRecordsResponseSerializer(serializers.Serializer):
    table = serializers.CharField()
    rows = serializers.ListField(child=serializers.DictField())
    available = serializers.BooleanField(
        help_text="False when the world's records live only in the agent's own service."
    )


class HarnessScenarioLifecycleResponseSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    lifecycle = HarnessScenarioLifecycleSerializer(allow_null=True)
    # Restore only: true when the case was still in the saved suite and runs again at once.
    live = serializers.BooleanField(required=False)


class HarnessScenarioBulkArchiveSerializer(StrictInputSerializer):
    scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SCENARIO_KEY_LENGTH),
        min_length=1,
        max_length=ARCHIVE_KEYS_MAX,
    )
    reason = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=255
    )


class HarnessScenarioBulkArchiveSkippedSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    code = serializers.ChoiceField(
        choices=tuple(code.value for code in BulkArchiveSkipCode)
    )
    message = serializers.CharField()


class HarnessScenarioBulkArchiveResponseSerializer(serializers.Serializer):
    archived = HarnessScenarioLifecycleResponseSerializer(many=True)
    skipped = HarnessScenarioBulkArchiveSkippedSerializer(many=True)


class HarnessScenarioRunsQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False, default=10, min_value=1, max_value=25
    )
    suite_version_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional suite version id to evaluate staleness against; defaults to the environment's active suite.",
    )


class HarnessScenarioTrialOutcomeSerializer(serializers.Serializer):
    trial_index = serializers.IntegerField(min_value=1)
    call_execution_id = serializers.UUIDField()
    outcome = serializers.CharField()
    comparable = serializers.BooleanField()


class HarnessScenarioRunDetailSerializer(HarnessScenarioRecentRunSerializer):
    trials = HarnessScenarioTrialOutcomeSerializer(many=True)


class HarnessScenarioRunsResponseSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    runs = HarnessScenarioRunDetailSerializer(many=True)
    truncated = serializers.BooleanField()


class HarnessHistoryQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False, default=25, min_value=1, max_value=100
    )
    before = serializers.DateTimeField(required=False)
    before_id = serializers.UUIDField(required=False, allow_null=True)
    kind = serializers.ListField(
        child=serializers.ChoiceField(
            choices=tuple(kind.value for kind in HistoryKindChoice)
        ),
        required=False,
    )

    def validate(self, attrs):
        if attrs.get("before_id") is not None and attrs.get("before") is None:
            raise serializers.ValidationError(
                {"before_id": ["before is required when before_id is provided."]}
            )
        return attrs


class HarnessHistoryEntrySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.ChoiceField(
        choices=tuple(kind.value for kind in HistoryKindChoice)
    )
    occurred_at = serializers.DateTimeField()
    title = serializers.CharField()
    summary = serializers.CharField(allow_blank=True)
    actor = HarnessScenarioActorRefSerializer(allow_null=True)
    origin = serializers.CharField(allow_null=True)
    version_label = serializers.CharField(allow_null=True)
    status = serializers.CharField(allow_null=True)
    scenario_count = serializers.IntegerField(allow_null=True)
    run_id = serializers.UUIDField(allow_null=True)
    test_execution_id = serializers.UUIDField(allow_null=True)
    run_number = serializers.IntegerField(allow_null=True)
    pass_rate = serializers.IntegerField(allow_null=True)
    outcome_status = serializers.CharField(allow_null=True)


class HarnessHistoryResponseSerializer(serializers.Serializer):
    results = HarnessHistoryEntrySerializer(many=True)
    next_before = serializers.DateTimeField(allow_null=True)
    next_before_id = serializers.UUIDField(allow_null=True)
    has_more = serializers.BooleanField()


class HarnessScenarioRevisionSerializer(serializers.Serializer):
    revision = serializers.IntegerField()
    digest = serializers.CharField()
    suite_versions = serializers.ListField(
        child=serializers.IntegerField(allow_null=True)
    )
    first_suite_version = serializers.IntegerField(allow_null=True)
    changed_fields = serializers.ListField(child=serializers.CharField())
    lifecycle_on_default_environment = HarnessScenarioLifecycleSerializer(
        allow_null=True
    )


class HarnessScenarioRevisionsSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    revisions = HarnessScenarioRevisionSerializer(many=True)
    truncated = serializers.BooleanField()


class HarnessSourceChangeSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["rule", "file"])
    ref = serializers.CharField(allow_blank=True)
    before = serializers.CharField(allow_null=True)
    after = serializers.CharField(allow_null=True)
    cited_by = serializers.ListField(child=serializers.CharField())


class HarnessSourceChangesSerializer(serializers.Serializer):
    from_version = serializers.IntegerField(allow_null=True)
    to_version = serializers.IntegerField(allow_null=True)
    changes = HarnessSourceChangeSerializer(many=True)
    truncated = serializers.BooleanField()


class HarnessSecretCompareSerializer(serializers.Serializer):
    values = serializers.DictField(
        child=serializers.CharField(trim_whitespace=False, allow_blank=True),
        write_only=True,
    )

    def validate_values(self, secret_values):
        from simulate.credential_validation import check_credential_values

        problems = check_credential_values(secret_values)
        if problems:
            raise serializers.ValidationError(problems)
        return secret_values


class HarnessSecretCompareResponseSerializer(serializers.Serializer):
    """Only comparison statuses, keyed by credential name; never secret values."""

    class Meta:
        swagger_schema_fields = {
            "type": "object",
            "additionalProperties": {
                "type": "string",
                "enum": ["new", "unchanged", "different"],
            },
        }

    def to_internal_value(self, data):
        return serializers.DictField(
            child=serializers.ChoiceField(choices=["new", "unchanged", "different"]),
        ).run_validation(data)

    def to_representation(self, instance):
        return self.to_internal_value(instance)


class HarnessEnvironmentObservabilityRequestSerializer(StrictInputSerializer):
    """Turn observability on/off or link an Observe project for an environment's own agent."""

    observability_enabled = serializers.BooleanField(required=False)
    production_project_id = serializers.UUIDField(required=False, allow_null=True)
    production_project_name = serializers.CharField(
        required=False, allow_blank=False, trim_whitespace=True, max_length=255
    )
    reserve_project = serializers.BooleanField(required=False, default=False)
    confirm_move = serializers.BooleanField(required=False, default=False)
