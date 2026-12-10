"""Isolated v3 APIs for simulation run results."""

from __future__ import annotations

import csv
import functools
import json
import re
import uuid
from collections.abc import Iterator
from dataclasses import asdict
from itertools import islice
from typing import Any, get_args

import structlog
from django.db.models import QuerySet
from django.http import Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.constants.run_outcome import OUTCOME_STATUSES, SCENARIO_RESULTS
from simulate.constants.run_unfinished import RUN_STATUS_REASON_CHOICES
from simulate.models import CallExecution, TestExecution
from simulate.models.harness_versioning import TaskSplit
from simulate.selectors.call_detail import (
    call_actors,
    comparability,
    earlier_attempts,
    has_customer,
    participants,
    tagged_function_calls,
    tool_call_count,
    transcript_turns,
    trial_state,
)
from simulate.selectors.call_workers import call_workers, scenario_trial_routes
from simulate.selectors.debug_failures import connected_call_count
from simulate.selectors.failing_case_evidence import enrich_reliability_rows
from simulate.selectors.held_back import coding_agent_key
from simulate.selectors.run_cost import run_cost_summary
from simulate.selectors.run_resume import ResumeState, resume_state, status_reasons
from simulate.selectors.runs import run_agent_version, user_executions
from simulate.serializers.call_detail_v3 import (
    CallCallActorSerializer,
    CallParticipantSerializer,
    EarlierAttemptSerializer,
    FunctionCallSerializer,
    TrialStateSerializer,
)
from simulate.serializers.call_workers_v3 import (
    CallWorkersPendingSerializer,
    CallWorkersQuerySerializer,
    CallWorkersResponseSerializer,
    TrialRoutesQuerySerializer,
    TrialRoutesResponseSerializer,
)
from simulate.serializers.harness_environment import HarnessCapabilityReportSerializer
from simulate.serializers.harness_job import (
    HarnessRunReadinessSelectionSerializer,
    RunCostSummarySerializer,
    RunStopSerializer,
)
from simulate.serializers.hosted_harness import HARNESS_FAILURE_DOMAINS
from simulate.serializers.response.run_test import (
    RunLockedVersionLabelSerializer,
    RunVersionLabelSerializer,
)
from simulate.serializers.run_dashboard_v3 import RunDashboardV3Serializer
from simulate.serializers.test_execution import CallExecutionDetailSerializer
from simulate.serializers.trial_pass import TrialPassFieldsSerializer, TrialSerializer
from simulate.services.harness_cancel import stop_summary
from simulate.services.harness_evals import runnable_eval_config_ids
from simulate.services.harness_trial_routes import TrialNotCompared
from simulate.services.harness_versioning.read import run_version_labels
from simulate.services.harness_versioning.versions import actors_enabled
from simulate.services.hosted_harness_ingestion import (
    extract_bot_challenge_step,
    extract_live_web_health,
    extract_surface_measurement_status,
    live_web_run_metrics,
    sanitize_remote_browser_metadata,
)
from simulate.services.run_call_match import MATCH_FILTERS
from simulate.services.run_dashboard_v3 import GOAL_OUTCOMES
from simulate.services.run_regrade import regrade_drift_for_execution
from simulate.services.run_reliability_v3 import (
    ScenarioRollup,
    call_rollups,
    cause_trial,
    eval_choices,
    run_ended,
    run_scenario_totals,
    scenario_scores,
    trial_cause,
)
from simulate.services.run_results_v3 import (
    OUTCOME_LABELS,
    build_call_rows,
    build_evaluation_catalog,
    function_calls,
    receipt_sub_goal_names,
)
from simulate.services.run_results_v3_page import (
    ACTOR_GROUP,
    SCENARIO_ORDERINGS,
    SCENARIO_PAGE_SIZE_MAX,
    page_calls,
    page_groups,
    run_calls_page,
    scenario_calls_query,
    scenario_page,
)
from simulate.services.run_results_v3_queries import (
    GROUP_FIELDS,
    apply_run_call_query,
    build_run_analytics,
    build_run_reliability,
    facet_level_labels,
    run_call_facets,
    run_call_rows_queryset,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scan import scan_call_values
from simulate.services.run_results_v3_scoring import (
    HARNESS_FAILED,
    HARNESS_PASSED,
    LiveEvals,
    live_eval_specs,
)
from simulate.services.run_traces_v3 import CallNotInRun, list_run_traces
from simulate.services.scoring_status import (
    CSAT_STATUSES,
    EVAL_STATUSES,
    SCORING_STATUSES,
    scoring_counts,
)
from simulate.services.test_executor import build_eval_configs_map
from simulate.types import SubjectKind
from simulate.utils.recording_visibility import (
    RECORDINGS_KEPT_CONTEXT_KEY,
    call_recording_source,
    call_recordings_kept,
    run_test_recordings_kept,
    withhold_call_recordings,
    withhold_every_url,
    without_urls,
)
from simulate.views.scoping import run_test_workspace_filter
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.serializer_fields import JsonValueField
from tfc.utils.storage_client import PRIVATE_PREFIXES, get_storage_client
from tracer.services.clickhouse.client import CHError

logger = structlog.get_logger(__name__)


class JsonObjectField(serializers.JSONField):
    """Accept a JSON object both in query strings and request bodies."""

    swagger_empty_input_default = "{}"

    def to_internal_value(self, data):
        if data in (None, ""):
            return {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as exc:
                raise serializers.ValidationError("Value must be valid JSON.") from exc
        if not isinstance(data, dict):
            raise serializers.ValidationError("Value must be an object.")
        return data


CALL_ORDERINGS = [
    "started_at",
    "-started_at",
    "duration_seconds",
    "-duration_seconds",
    "latency_ms",
    "-latency_ms",
    "turn_count",
    "-turn_count",
    "tokens",
    "-tokens",
    "cost_cents",
    "-cost_cents",
    "scenario",
    "-scenario",
    "goal",
    "-goal",
    "outcome",
    "-outcome",
]


class RunCallFiltersSerializer(serializers.Serializer):
    search = serializers.CharField(default="", allow_blank=True, required=False)
    filters = JsonObjectField(default=dict, required=False)
    ordering = serializers.ChoiceField(
        choices=CALL_ORDERINGS, default="-started_at", required=False
    )

    def validate_filters(self, value):
        allowed = {
            *MATCH_FILTERS,
            "actor",
            "actor_not",
            "goal_outcome",
            "call_execution_id",
        }
        unknown = set(value) - allowed
        if unknown:
            raise serializers.ValidationError(
                f"Unsupported filters: {', '.join(sorted(unknown))}."
            )
        for field, selected in value.items():
            if not isinstance(selected, list) or not all(
                isinstance(item, str) for item in selected
            ):
                raise serializers.ValidationError(
                    f"Filter '{field}' must be a list of strings."
                )
            # Refuses null and surrogate characters, which the database cannot hold.
            serializers.ListField(
                child=serializers.CharField(allow_blank=True)
            ).run_validation(selected)
        invalid_statuses = {
            *value.get("status", []),
            *value.get("status_not", []),
        } - set(OUTCOME_LABELS)
        if invalid_statuses:
            raise serializers.ValidationError(
                f"Unsupported statuses: {', '.join(sorted(invalid_statuses))}."
            )
        invalid_goal_outcomes = set(value.get("goal_outcome", [])) - set(GOAL_OUTCOMES)
        if invalid_goal_outcomes:
            raise serializers.ValidationError(
                "Unsupported goal outcomes: "
                f"{', '.join(sorted(invalid_goal_outcomes))}."
            )
        for call_id in value.get("call_execution_id", []):
            try:
                uuid.UUID(call_id)
            except ValueError as exc:
                raise serializers.ValidationError(
                    f"Invalid call_execution_id: {call_id}."
                ) from exc
        return value


class RunCallsV3QuerySerializer(RunCallFiltersSerializer):
    page = serializers.IntegerField(default=1, min_value=1, required=False)
    page_size = serializers.IntegerField(
        default=50,
        min_value=1,
        max_value=500,
        required=False,
        help_text=f"With rows=scenarios, at most {SCENARIO_PAGE_SIZE_MAX} scenarios.",
    )
    rows = serializers.ChoiceField(
        choices=["calls", "scenarios"],
        default="calls",
        required=False,
        help_text="calls: one row per call; scenarios: one row per scenario, with all"
        " of its trials. Filters pick a scenario when any of its trials matches.",
    )
    ordering = serializers.ChoiceField(
        choices=[
            *CALL_ORDERINGS,
            *(
                f"{sign}{one}"
                for one in sorted(SCENARIO_ORDERINGS)
                for sign in ("", "-")
            ),
        ],
        default="-started_at",
        required=False,
        help_text="result and trials_passed need rows=scenarios.",
    )
    group_by = serializers.ChoiceField(
        choices=["", *GROUP_FIELDS, ACTOR_GROUP],
        allow_blank=True,
        required=False,
        default="",
        help_text="actor needs rows=scenarios.",
    )
    group_key = serializers.CharField(allow_blank=True, required=False, allow_null=True)

    def validate_filters(self, value):
        result = value.get("result")
        value = super().validate_filters(
            {key: one for key, one in value.items() if key != "result"}
        )
        if result is not None:
            if not isinstance(result, list) or not set(result) <= set(SCENARIO_RESULTS):
                raise serializers.ValidationError(
                    f"Filter 'result' must be a list of {', '.join(SCENARIO_RESULTS)}."
                )
            value["result"] = result
        return value

    def validate(self, attrs):
        if attrs.get("rows") != "scenarios" and (
            "result" in attrs.get("filters", {})
            or attrs.get("ordering", "").lstrip("-") in SCENARIO_ORDERINGS
            or attrs.get("group_by") == ACTOR_GROUP
        ):
            raise serializers.ValidationError(
                "The result filter, result and trials_passed orderings and the actor"
                " grouping need rows=scenarios."
            )
        return attrs


class RunExportV3RequestSerializer(RunCallFiltersSerializer):
    format = serializers.ChoiceField(
        choices=["csv", "rlds_jsonl", "sft_jsonl"],
        default="csv",
        required=False,
        help_text="Export format: csv (default), rlds_jsonl, or sft_jsonl.",
    )
    include_unmeasured = serializers.BooleanField(
        default=False,
        required=False,
        help_text=(
            "Include unmeasured live-web calls (bot_challenge, provider_error) "
            "in rlds_jsonl and sft_jsonl exports; excluded by default."
        ),
    )


class MetricStatsSerializer(serializers.Serializer):
    average = serializers.FloatField(allow_null=True)
    p50 = serializers.FloatField(allow_null=True)
    p75 = serializers.FloatField(allow_null=True)
    p90 = serializers.FloatField(allow_null=True)
    p95 = serializers.FloatField(allow_null=True)
    p99 = serializers.FloatField(allow_null=True)
    measured = serializers.IntegerField()
    total = serializers.IntegerField()


class TotalMetricStatsSerializer(MetricStatsSerializer):
    total_value = serializers.FloatField(allow_null=True)


class OutcomeCountsSerializer(serializers.Serializer):
    queued = serializers.IntegerField()
    in_progress = serializers.IntegerField()
    passed = serializers.IntegerField()
    failed = serializers.IntegerField()
    error = serializers.IntegerField()
    cancelled = serializers.IntegerField()
    inconclusive = serializers.IntegerField()
    no_score = serializers.IntegerField()


class RunSummarySerializer(serializers.Serializer):
    total = serializers.IntegerField()
    outcomes = OutcomeCountsSerializer()
    measured = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    duration = MetricStatsSerializer()
    latency = MetricStatsSerializer()
    tokens = TotalMetricStatsSerializer()
    cost_cents = TotalMetricStatsSerializer()


class ScoringCountsSerializer(serializers.Serializer):
    not_applicable = serializers.IntegerField(min_value=0)
    pending = serializers.IntegerField(min_value=0)
    succeeded = serializers.IntegerField(min_value=0)
    failed = serializers.IntegerField(min_value=0)
    timed_out = serializers.IntegerField(min_value=0)

    class Meta:
        ref_name = "SimulateRunV3ScoringCounts"


class LiveWebRunMetricsSerializer(serializers.Serializer):
    total_calls = serializers.IntegerField(min_value=0)
    measured_calls = serializers.IntegerField(min_value=0)
    bot_challenge_count = serializers.IntegerField(min_value=0)
    provider_error_count = serializers.IntegerField(min_value=0)
    agent_induced_block_count = serializers.IntegerField(min_value=0)
    bot_challenge_rate = serializers.FloatField()
    provider_error_rate = serializers.FloatField()
    measured_pass_rate = serializers.FloatField(allow_null=True)

    class Meta:
        ref_name = "SimulateRunV3LiveWebMetrics"


class RunCallsSummarySerializer(RunSummarySerializer):
    scoring = ScoringCountsSerializer()
    live_web_metrics = LiveWebRunMetricsSerializer(allow_null=True, required=False)

    class Meta:
        ref_name = "SimulateRunV3CallsSummary"


class RunFixRunSerializer(serializers.Serializer):
    """The fix that started a check run."""

    id = serializers.UUIDField()
    # The engine's name for the run ("baseline", "c2-target").
    label = serializers.CharField(allow_blank=True)
    source_execution_id = serializers.UUIDField(allow_null=True, required=False)


class RunResumeEntrySerializer(serializers.Serializer):
    at = serializers.DateTimeField()
    by = serializers.UUIDField(allow_null=True)
    calls = serializers.IntegerField()


class RunResumeSerializer(serializers.Serializer):
    # True when the run's job stopped or failed with a call left unfinished.
    resumable = serializers.BooleanField()
    # Calls that finished and calls that did not; null unless the run can resume.
    finished = serializers.IntegerField(allow_null=True)
    unfinished = serializers.IntegerField(allow_null=True)
    history = RunResumeEntrySerializer(many=True)


class RunRegradeEvalChangeSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class RunRegradeAvailableSerializer(serializers.Serializer):
    """Present when a re-gradable eval or tool-call setting changed since this
    run was graded, so the run can be re-graded from saved calls."""

    changed_evals = RunRegradeEvalChangeSerializer(many=True)
    tool_evaluation_added = serializers.BooleanField()
    regrade_call_count = serializers.IntegerField(min_value=0)
    scenario_count = serializers.IntegerField(min_value=0)
    estimated_credits = serializers.FloatField(allow_null=True)


class RunExecutionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    run_test_id = serializers.UUIDField()
    name = serializers.CharField()
    status = serializers.CharField()
    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)
    ordinal = serializers.IntegerField(allow_null=True)
    agent_version = serializers.CharField(allow_null=True)
    environment_version = RunVersionLabelSerializer(allow_null=True, required=False)
    suite_version = RunVersionLabelSerializer(allow_null=True, required=False)
    # ``agent_version`` is the version's name; this is the run's agent pin.
    pinned_agent_version = RunVersionLabelSerializer(allow_null=True, required=False)
    agent_differs = serializers.BooleanField(required=False, default=False)
    capability_snapshot = HarnessCapabilityReportSerializer(
        allow_null=True,
        required=False,
        help_text=(
            "The run readiness of the run's versions when it was created; null for a"
            " coding agent's key."
        ),
    )
    readiness_selection = HarnessRunReadinessSelectionSerializer(
        allow_null=True,
        required=False,
        help_text=(
            "The selected cases readiness held back from this run, and why; null for"
            " a coding agent's key."
        ),
    )
    split = serializers.ChoiceField(
        choices=TaskSplit.choices,
        allow_null=True,
        required=False,
        help_text="The split the run ran; null for the scenarios selected.",
    )
    locked_version = RunLockedVersionLabelSerializer(
        allow_null=True,
        required=False,
        help_text="The locked version the run of a split ran under; null without a split.",
    )
    build_notice = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="Said when the run replayed a build without its environment's actors.",
    )
    stop = RunStopSerializer(
        allow_null=True,
        required=False,
        help_text="The run's Stop and how far it got confirmed; null for a run never"
        " stopped.",
    )
    status_reason = serializers.ChoiceField(
        choices=RUN_STATUS_REASON_CHOICES,
        allow_null=True,
        required=False,
        help_text="Why a failed or cancelled run ended (stopped, timed_out, usage_limit, platform_error, "
        "could_not_start); null for live, completed, or unclassified runs.",
    )
    selected_scenario_keys = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    trials = serializers.IntegerField(required=False, min_value=1, default=1)
    connected_calls = serializers.IntegerField(
        help_text="Calls that connected: a chat that completed, a voice call that ran"
        " for any time. Debug failures needs enough of them."
    )
    # The seed the run drew its personas and variations from: the same seed draws them again. Decimal text: a drawn
    # seed is up to 2^63 - 1, past what a JSON number keeps exactly.
    seed = serializers.CharField(allow_null=True, required=False)
    agent_type = serializers.CharField(allow_null=True)
    resume = RunResumeSerializer()
    summary = RunSummarySerializer()
    # Set on a fix's check run, which is not one of the user's runs; null otherwise.
    fix_run = RunFixRunSerializer(allow_null=True, required=False)
    # Names of the must-pass cases this run failed; a failure here blocks the release.
    must_pass_failed = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    regrade_available = RunRegradeAvailableSerializer(
        allow_null=True,
        required=False,
        help_text=(
            "Re-gradable eval edits or tool-call evaluation turned on since this "
            "run was graded; null when unchanged or not re-gradable."
        ),
    )
    # The run's scenarios with no filter, as its runs list row counts them; sent
    # by the calls endpoint.
    scenarios_total = serializers.IntegerField(required=False)
    scenarios_passed = serializers.IntegerField(required=False)
    scenarios_flaky = serializers.IntegerField(required=False)
    scenarios_failed = serializers.IntegerField(required=False)
    scenarios_running = serializers.IntegerField(required=False)
    scenarios_not_scored = serializers.IntegerField(required=False)
    scenario_pass_rate = serializers.FloatField(allow_null=True, required=False)
    # List-rate run cost summary (running, provisional or final), limit state, and late-usage adjustment.
    cost = RunCostSummarySerializer(allow_null=True, required=False)


class PersonaDetailsSerializer(serializers.Serializer):
    name = serializers.CharField(allow_null=True)
    voice = serializers.CharField(allow_null=True)
    age = serializers.CharField(allow_null=True)
    traits = serializers.ListField(child=serializers.CharField())


class EvaluationResultSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    # Blank on an entry with no stored output type: pending, timed out, skipped.
    type = serializers.CharField(allow_blank=True)
    # An eval's output: a string, a number, a boolean or an object.
    value = JsonValueField(allow_null=True)
    score = serializers.FloatField(allow_null=True)
    passed = serializers.BooleanField(allow_null=True)
    reason = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(choices=EVAL_STATUSES)
    required = serializers.BooleanField(  # type: ignore[assignment]  # the API field is named required, as Field's own
        help_text="Marked required on the environment: a failing score fails the call."
    )

    class Meta:
        ref_name = "SimulateRunV3EvaluationResult"


class CostBreakdownSerializer(serializers.Serializer):
    stt = serializers.FloatField(allow_null=True)
    llm = serializers.FloatField(allow_null=True)
    tts = serializers.FloatField(allow_null=True)
    storage = serializers.FloatField(allow_null=True)
    customer = serializers.FloatField(allow_null=True)


class SubGoalResultSerializer(serializers.Serializer):
    name = serializers.CharField()
    passed = serializers.BooleanField(allow_null=True)
    result = serializers.ChoiceField(
        choices=["not_applicable", "inconclusive", "unmeasured"], required=False
    )
    reason = serializers.CharField(required=False, allow_blank=True)
    evidence = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="What the check was decided from: world_state, tool_calls, transcript, recording.",
    )
    # `worker:<id>` for a worker's own check, reported beside the task verdict; absent for the task's.
    subject = serializers.CharField(required=False)
    subject_kind = serializers.ChoiceField(
        choices=get_args(SubjectKind), default="task"
    )
    worker_id = serializers.CharField(
        required=False, help_text="The worker whose own check this is."
    )
    display_name = serializers.CharField(
        help_text="What the results show: its name, with the worker's name when it is one worker's own check."
    )


class RunCallSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    scenario = serializers.CharField()
    scenario_details = serializers.CharField(allow_null=True)
    goal = serializers.CharField()
    ideal_outcome = serializers.CharField(allow_null=True)
    conversation_branch = serializers.CharField(allow_null=True)
    persona = serializers.CharField(allow_null=True)
    persona_details = PersonaDetailsSerializer(allow_null=True)
    sub_goals = serializers.ListField(child=serializers.CharField())
    sub_goal_results = SubGoalResultSerializer(many=True)
    harness_outcome_status = serializers.CharField(allow_null=True)
    source_scenario_key = serializers.CharField(allow_null=True)
    trial_index = serializers.IntegerField(allow_null=True)
    outcome = serializers.ChoiceField(choices=list(OUTCOME_LABELS))
    required_evals_failed = serializers.ListField(
        child=serializers.CharField(),
        help_text="Names of the required evaluations this call failed; any one fails the call.",
    )
    outcome_reason = serializers.CharField(required=False, allow_null=True)
    execution_status = serializers.CharField()
    modality = serializers.CharField()
    provider = serializers.CharField(allow_null=True)
    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)
    duration_seconds = serializers.FloatField(allow_null=True)
    latency_ms = serializers.FloatField(allow_null=True)
    avg_stop_time_after_interruption = serializers.IntegerField(
        allow_null=True,
        help_text="Average stop time after caller interruption in milliseconds.",
    )
    ai_interruption_count = serializers.IntegerField(allow_null=True)
    turn_count = serializers.IntegerField(allow_null=True)
    tokens = serializers.IntegerField(allow_null=True)
    cost_cents = serializers.FloatField(allow_null=True)
    cost_breakdown_cents = CostBreakdownSerializer()
    csat = serializers.FloatField(allow_null=True)
    # Blank on a call that ended without a reason or an error.
    ended_reason = serializers.CharField(allow_null=True, allow_blank=True)
    error_message = serializers.CharField(allow_null=True, allow_blank=True)
    evaluations = EvaluationResultSerializer(many=True)
    scoring_status = serializers.ChoiceField(choices=SCORING_STATUSES)
    csat_status = serializers.ChoiceField(choices=CSAT_STATUSES)
    csat_reason = serializers.CharField(allow_null=True)
    failure_domain = serializers.ChoiceField(
        choices=HARNESS_FAILURE_DOMAINS, allow_null=True
    )
    failure_code = serializers.CharField(allow_null=True)


class FacetValueSerializer(serializers.Serializer):
    value = serializers.CharField()
    count = serializers.IntegerField()


class LevelLabelsField(serializers.DictField):
    """The Scenarios tab's names for the attack, task and sub-goal facet values."""

    child = serializers.CharField()


class LabelledFacetValueSerializer(FacetValueSerializer):
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label


class CallActorFacetValueSerializer(LabelledFacetValueSerializer):
    delivered = serializers.IntegerField(
        help_text="Calls where at least one of the actor's lines reached the agent."
    )
    acted = serializers.IntegerField(
        help_text="Calls where the actor said no line but took part through the world, by its actions."
    )
    dropped = serializers.IntegerField(
        help_text="Calls where the actor was due but neither spoke a line nor acted in the world."
    )
    not_triggered = serializers.IntegerField(
        help_text="Calls the actor was planned for but never triggered in."
    )


class RunFacetsSerializer(serializers.Serializer):
    goal = FacetValueSerializer(many=True)
    sub_goal = FacetValueSerializer(many=True)
    actor = CallActorFacetValueSerializer(many=True, required=False)
    status = FacetValueSerializer(many=True)
    persona = FacetValueSerializer(many=True)
    age = FacetValueSerializer(many=True)
    attack = FacetValueSerializer(many=True)
    task = FacetValueSerializer(many=True)


class EvaluationColumnSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    kind = serializers.ChoiceField(choices=["evaluation", "sub_goal"])


class GroupAggregatesSerializer(serializers.Serializer):
    csat = serializers.FloatField(allow_null=True)
    turns = serializers.FloatField(allow_null=True)
    latency_ms = serializers.FloatField(allow_null=True)
    avg_stop_time_after_interruption = serializers.FloatField(
        allow_null=True,
        help_text="Mean call stop latency in milliseconds, excluding unmeasured calls.",
    )
    ai_interruptions = serializers.FloatField(
        allow_null=True,
        help_text="Mean AI interruption count per call, excluding unmeasured calls.",
    )
    tokens = serializers.FloatField(allow_null=True)
    evaluations = serializers.JSONField()


class ScenarioResultCountsSerializer(serializers.Serializer):
    passed = serializers.IntegerField()
    flaky = serializers.IntegerField()
    failed = serializers.IntegerField()
    running = serializers.IntegerField()
    not_scored = serializers.IntegerField()


class RunGroupSerializer(RunSummarySerializer):
    key = serializers.CharField()
    label = serializers.CharField()
    result_ids = serializers.ListField(child=serializers.UUIDField())
    aggregates = GroupAggregatesSerializer()
    scenario_keys = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="rows=scenarios: the page's scenarios in this group.",
    )
    result_counts = ScenarioResultCountsSerializer(
        required=False,
        help_text="rows=scenarios: the group's scenarios by result, under every"
        " filter but result, as the top-level result_counts.",
    )
    matched_result_counts = ScenarioResultCountsSerializer(
        required=False,
        help_text="rows=scenarios: the group's scenarios by result under every"
        " filter, result included; they add up to total, which then counts"
        " scenarios rather than calls.",
    )


class ScenarioMetricsSerializer(serializers.Serializer):
    duration_seconds = serializers.FloatField(allow_null=True)
    latency_ms = serializers.FloatField(allow_null=True)
    turn_count = serializers.FloatField(allow_null=True)
    tokens = serializers.FloatField(allow_null=True)
    cost_cents = serializers.FloatField(allow_null=True)


class ScenarioEvaluationSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    type = serializers.CharField(allow_blank=True)
    required = serializers.BooleanField()  # type: ignore[assignment]  # the API field is named required, as Field's own
    passed = serializers.IntegerField(help_text="Trials that passed it.")
    failed = serializers.IntegerField(help_text="Trials that failed it.")
    scored = serializers.IntegerField(help_text="Trials it scored.")
    total = serializers.IntegerField(help_text="The scenario's trials.")
    score_mean = serializers.FloatField(
        allow_null=True, help_text="The mean score, 0-1, of the scored trials."
    )
    status = serializers.CharField(
        allow_null=True, help_text="pending while any trial's is."
    )
    values = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Trials by choice picked, for an eval with no pass or fail.",
    )


class RunScenarioRowSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    scenario = serializers.CharField(allow_blank=True)
    goal = serializers.CharField(allow_null=True, allow_blank=True)
    result = serializers.ChoiceField(
        choices=SCENARIO_RESULTS,
        help_text="Over all of the scenario's trials in the run, never the filtered ones.",
    )
    trials_passed = serializers.IntegerField()
    trials_scored = serializers.IntegerField()
    trials_total = serializers.IntegerField()
    trials = TrialSerializer(
        many=True, help_text="Every trial, in trial order; each call is in results."
    )
    metrics = ScenarioMetricsSerializer(help_text="Averages over its trials.")
    cause = serializers.CharField(
        allow_null=True,
        help_text="Why the first failed trial failed, else the first trial that did"
        " not pass, in the reader's words; null when every trial passed.",
    )
    csat = serializers.FloatField(
        allow_null=True, help_text="The mean CSAT of the scored trials."
    )
    csat_status = serializers.CharField(
        allow_null=True, help_text="pending while any trial's CSAT is."
    )
    csat_scored = serializers.IntegerField(help_text="Trials with a CSAT.")
    evaluations = ScenarioEvaluationSerializer(
        many=True, help_text="Each eval over the scenario's trials."
    )


class RunCallsV3ResponseSerializer(serializers.Serializer):
    execution = RunExecutionSerializer()
    summary = RunCallsSummarySerializer()
    rows = serializers.ChoiceField(choices=["calls", "scenarios"])
    count = serializers.IntegerField(
        help_text="Calls, or scenarios with rows=scenarios."
    )
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    results = RunCallSerializer(
        many=True,
        help_text="The page's calls; with rows=scenarios, every trial of its"
        " scenarios, scenario by scenario.",
    )
    scenarios = RunScenarioRowSerializer(
        many=True, required=False, help_text="rows=scenarios: the page's scenarios."
    )
    result_counts = ScenarioResultCountsSerializer(
        required=False,
        help_text="rows=scenarios: scenarios by result under every filter but result.",
    )
    groups = RunGroupSerializer(many=True)
    facets = RunFacetsSerializer()
    level_labels = LevelLabelsField()
    # Outcome counts under every filter but the status ones, for the status chips.
    status_counts = OutcomeCountsSerializer()
    evaluation_columns = EvaluationColumnSerializer(many=True)


class RunTraceSerializer(serializers.Serializer):
    trace_id = serializers.CharField()
    name = serializers.CharField(allow_null=True, allow_blank=True)
    start_time = serializers.DateTimeField(allow_null=True)
    status = serializers.CharField(allow_null=True, allow_blank=True)
    latency_ms = serializers.IntegerField(allow_null=True)
    call_execution_id = serializers.UUIDField(allow_null=True)


class RunTracesV3QuerySerializer(serializers.Serializer):
    call_execution_id = serializers.UUIDField()


class RunTracesV3ResponseSerializer(serializers.Serializer):
    project_id = serializers.UUIDField(allow_null=True)
    traces = RunTraceSerializer(many=True)


class AnalyticsExecutionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)


class AnalyticsSummarySerializer(RunSummarySerializer, TrialPassFieldsSerializer):
    evaluators = serializers.IntegerField()
    outcome_status = serializers.ChoiceField(
        choices=OUTCOME_STATUSES,
        help_text="The run's verdict from its calls: no_score when it completed with only unscored calls.",
    )
    live_web_metrics = LiveWebRunMetricsSerializer(allow_null=True, required=False)


class RiskSerializer(RunSummarySerializer):
    scenario = serializers.CharField()
    scenario_key = serializers.CharField()


class ReliabilityIntervalSerializer(serializers.Serializer):
    low = serializers.FloatField()
    high = serializers.FloatField()
    effective_n = serializers.FloatField()
    scenarios = serializers.IntegerField()
    evaluated = serializers.IntegerField()


class ReliabilityFailureCheckSerializer(serializers.Serializer):
    name = serializers.CharField()
    kind = serializers.ChoiceField(choices=("sub_goal", "evaluation"))
    reason = serializers.CharField(allow_blank=True)


class ReliabilityFailureContextSerializer(serializers.Serializer):
    failed_checks = ReliabilityFailureCheckSerializer(many=True)
    primary_failure_name = serializers.CharField(allow_blank=True)
    primary_failure_reason = serializers.CharField(allow_blank=True)
    quote = serializers.CharField(allow_blank=True)
    quote_role = serializers.CharField(allow_blank=True)
    quote_turn = serializers.IntegerField(allow_null=True)
    sample_call_id = serializers.UUIDField(allow_null=True)


class ReliabilityRowSerializer(OutcomeCountsSerializer):
    scenario = serializers.CharField()
    scenario_key = serializers.CharField()
    runs = serializers.IntegerField()
    evaluated = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    verdict = serializers.ChoiceField(
        choices=SCENARIO_RESULTS, help_text="The scenario's result over all its trials."
    )
    trials = TrialSerializer(many=True, help_text="Every trial, in trial order.")
    failure_context = ReliabilityFailureContextSerializer(required=False)
    already_added = serializers.BooleanField(required=False)
    already_drafted = serializers.BooleanField(required=False)


class RunReliabilityV3QuerySerializer(serializers.Serializer):
    failing_only = serializers.BooleanField(required=False, default=False)
    include = serializers.ChoiceField(
        choices=("", "failure_context"),
        required=False,
        allow_blank=True,
        default="",
    )


class ReliabilitySerializer(serializers.Serializer):
    trials = serializers.IntegerField()
    scenarios = serializers.IntegerField()
    consistent_pass = serializers.IntegerField(help_text="Scenarios that passed.")
    scenarios_failed = serializers.IntegerField()
    scenarios_running = serializers.IntegerField(
        help_text="Scenarios with a trial still queued or in progress."
    )
    not_scored = serializers.IntegerField(help_text="Scenarios no trial scored.")
    scenario_pass_rate = serializers.FloatField(
        allow_null=True,
        help_text="Passed scenarios over the scored ones, in percent; null when none.",
    )
    passed_at_least_once = serializers.IntegerField()
    repeated = serializers.IntegerField()
    flaky = serializers.IntegerField()
    flip_rate = serializers.FloatField(allow_null=True)
    k = serializers.IntegerField(allow_null=True)
    inconclusive = serializers.IntegerField()
    pass_hat_1 = serializers.FloatField(allow_null=True)
    pass_hat_k = serializers.FloatField(allow_null=True)
    pass_hat_k_scenarios = serializers.IntegerField()
    pass_hat_k_passed = serializers.IntegerField()
    pass_hat_k_excluded = serializers.IntegerField()
    excluded_not_comparable = serializers.IntegerField(
        help_text="Trials left out because they did not start from the seeded records."
    )
    trials_passed = serializers.IntegerField()
    trials_evaluated = serializers.IntegerField()
    pass_rate_interval = ReliabilityIntervalSerializer(allow_null=True)
    rows = ReliabilityRowSerializer(many=True)


class TurnDistributionSerializer(OutcomeCountsSerializer):
    turn_count = serializers.IntegerField()


class EvaluationSummarySerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    passed = serializers.IntegerField()
    failed = serializers.IntegerField()
    measured = serializers.IntegerField()
    errored = serializers.IntegerField()
    missing = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    average_score = serializers.FloatField(allow_null=True)
    required = serializers.BooleanField(  # type: ignore[assignment]  # the API field is named required, as Field's own
        help_text="Marked required on the environment; a failing score fails the call."
    )


class FailureBreakdownSerializer(serializers.Serializer):
    reason = serializers.CharField()
    failures = serializers.IntegerField()
    share = serializers.FloatField()


class CostComponentSerializer(serializers.Serializer):
    total = serializers.FloatField(allow_null=True)
    measured = serializers.IntegerField()
    calls = serializers.IntegerField()


class CostComponentsSerializer(serializers.Serializer):
    stt = CostComponentSerializer()
    llm = CostComponentSerializer()
    tts = CostComponentSerializer()
    storage = CostComponentSerializer()
    customer = CostComponentSerializer()


class DistributionsSerializer(serializers.Serializer):
    duration_seconds = MetricStatsSerializer()
    latency_ms = MetricStatsSerializer()
    tokens = TotalMetricStatsSerializer()
    cost_cents = TotalMetricStatsSerializer()


class ProviderBreakdownSerializer(RunSummarySerializer):
    provider = serializers.CharField()


class ModalityBreakdownSerializer(RunSummarySerializer):
    modality = serializers.CharField()


class TrendSerializer(RunSummarySerializer):
    execution_id = serializers.UUIDField()
    started_at = serializers.DateTimeField(allow_null=True)
    excluded_not_comparable = serializers.IntegerField()


class RunAnalyticsV3ResponseSerializer(serializers.Serializer):
    dashboard = RunDashboardV3Serializer()
    execution = AnalyticsExecutionSerializer()
    summary = AnalyticsSummarySerializer()
    scenario_risk = RiskSerializer(many=True)
    reliability = ReliabilitySerializer()
    turn_distribution = TurnDistributionSerializer(many=True)
    evaluations = EvaluationSummarySerializer(many=True)
    failure_breakdown = FailureBreakdownSerializer(many=True)
    distributions = DistributionsSerializer()
    cost_breakdown_cents = CostComponentsSerializer()
    provider_breakdown = ProviderBreakdownSerializer(many=True)
    modality_breakdown = ModalityBreakdownSerializer(many=True)
    trends = TrendSerializer(many=True)


class CallExecutionV3DetailResponseSerializer(CallExecutionDetailSerializer):
    goal = serializers.CharField()
    scenario_details = serializers.CharField(allow_null=True)
    ideal_outcome = serializers.CharField(allow_null=True)
    conversation_branch = serializers.CharField(allow_null=True)
    persona = serializers.CharField(allow_null=True)
    persona_details = PersonaDetailsSerializer(allow_null=True)
    sub_goals = serializers.ListField(child=serializers.CharField())
    sub_goal_results = SubGoalResultSerializer(many=True)
    outcome = serializers.ChoiceField(choices=list(OUTCOME_LABELS))
    required_evals_failed = serializers.ListField(
        child=serializers.CharField(),
        help_text="Names of the required evaluations this call failed; any one fails the call.",
    )
    cost_breakdown_cents = CostBreakdownSerializer()
    evaluations = EvaluationResultSerializer(many=True)
    function_calls = FunctionCallSerializer(many=True)
    tool_call_count = serializers.IntegerField(
        help_text="The agent's tool calls, from the tool trace when the call has one, else the transcript; a world "
        "actor's action is not one, and a hand-off to another agent is a Participants step, not one of them."
    )
    call_actors = CallCallActorSerializer(many=True)
    participants = CallParticipantSerializer(
        many=True,
        help_text="Who else took part: each actor who spoke, in the order they first spoke, then each world actor "
        "who acted. Never an actor planned for the call who did not join.",
    )
    has_customer = serializers.BooleanField(
        help_text="The simulated person spoke in the call; false when an actor's message or the scenario's task "
        "started it and the person never spoke."
    )
    trial_state = TrialStateSerializer(allow_null=True)
    earlier_attempts = EarlierAttemptSerializer(many=True)
    attempt_number = serializers.IntegerField(
        help_text="Which attempt this call is, counted from 1: one more than its earlier attempts."
    )
    actors_enabled = serializers.BooleanField(
        help_text="Whether actors, test conditions and the World changes record are on for this deployment; false "
        "hides the World changes view."
    )
    comparable = serializers.BooleanField(
        help_text="False when the trial did not start from the seeded records; it is then left out of "
        "repeatability, pass^k and run comparisons."
    )
    not_comparable_reason = serializers.CharField(allow_null=True)
    scoring_status = serializers.ChoiceField(choices=SCORING_STATUSES)
    csat_status = serializers.ChoiceField(choices=CSAT_STATUSES)
    csat_reason = serializers.CharField(allow_null=True)

    class Meta(CallExecutionDetailSerializer.Meta):
        fields = [
            *CallExecutionDetailSerializer.Meta.fields,
            "goal",
            "scenario_details",
            "ideal_outcome",
            "conversation_branch",
            "persona",
            "persona_details",
            "sub_goals",
            "sub_goal_results",
            "outcome",
            "required_evals_failed",
            "cost_breakdown_cents",
            "evaluations",
            "function_calls",
            "tool_call_count",
            "call_actors",
            "participants",
            "has_customer",
            "trial_state",
            "earlier_attempts",
            "attempt_number",
            "actors_enabled",
            "comparable",
            "not_comparable_reason",
            "scoring_status",
            "csat_status",
            "csat_reason",
        ]


def _execution_for_request(request, execution_id) -> TestExecution:
    organization = getattr(request, "organization", None) or getattr(
        request.user, "organization", None
    )
    if organization is None:
        # Never a filter on a null organization.
        raise Http404
    return get_object_or_404(
        TestExecution.objects.select_related(
            "run_test",
            "agent_definition",
            "agent_version",
            "run_test__agent_version",
            "hosted_harness_job",
            "hosted_harness_job__fix_run__source_run",
        ),
        run_test_workspace_filter(request, "run_test"),
        id=execution_id,
        run_test__organization=organization,
        run_test__deleted=False,
    )


def must_pass_failures(execution: TestExecution) -> list[str]:
    from simulate.services.harness_scenario_lifecycle import must_pass_failures as read

    return read(execution)


_UNSET: Any = object()


def _execution_payload(
    execution: TestExecution,
    summary: dict[str, Any],
    *,
    ordinal: int | None = None,
    pinned: dict[str, Any] | None = None,
    resume: ResumeState | None = None,
    connected_calls: int | None = None,
    coding_agent: bool = False,
    regrade_available: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = _UNSET,
) -> dict[str, Any]:
    """``ordinal``, ``pinned``, ``resume``, ``connected_calls`` and ``cost`` let a caller of many runs batch them."""
    version = run_agent_version(execution)
    if pinned is None:
        pinned = (
            run_version_labels([execution.id], readiness=True).get(str(execution.id))
            or {}
        )
    # A check run is not counted among the user's runs, so it has no run number and names its fix instead.
    job = getattr(execution, "hosted_harness_job", None)
    check_job = job if job is not None and job.fix_run_id else None
    if check_job is not None:
        ordinal = None
    elif ordinal is None:
        ordinal = (
            user_executions()
            .filter(run_test=execution.run_test, created_at__lte=execution.created_at)
            .count()
        )
    fix_run: dict[str, Any] | None = None
    if check_job is not None:
        source_run = (
            check_job.fix_run.source_run
            if check_job.fix_run is not None
            and check_job.fix_run.source_run_id is not None
            else None
        )
        source_execution_id = (
            str(source_run.test_execution_id)
            if source_run is not None and source_run.test_execution_id is not None
            else None
        )
        fix_run = {
            "id": str(check_job.fix_run_id),
            "label": check_job.fix_label,
            "source_execution_id": source_execution_id,
        }
    return {
        "id": str(execution.id),
        "run_test_id": str(execution.run_test_id),
        "name": execution.run_test.name,
        "status": execution.status,
        "started_at": execution.started_at,
        "completed_at": execution.completed_at,
        "ordinal": ordinal,
        "agent_version": getattr(version, "version_name", None),
        "environment_version": pinned.get("environment_version"),
        "suite_version": pinned.get("suite_version"),
        "pinned_agent_version": pinned.get("agent_version"),
        "agent_differs": bool(pinned.get("agent_differs")),
        # Readiness names the suite's cases, held-back ones included: a coding agent
        # reads neither.
        "capability_snapshot": (
            None if coding_agent else pinned.get("capability_snapshot")
        ),
        "readiness_selection": (
            None if coding_agent else pinned.get("readiness_selection")
        ),
        "split": pinned.get("split"),
        "locked_version": pinned.get("locked_version"),
        "agent_type": (
            execution.agent_definition.agent_type
            if execution.agent_definition
            else None
        ),
        "selected_scenario_keys": list(
            (execution.execution_metadata or {}).get("selected_scenario_keys") or []
        ),
        "trials": execution.trials or 1,
        "connected_calls": (
            connected_call_count(execution)
            if connected_calls is None
            else connected_calls
        ),
        "seed": str(job.seed) if job is not None else None,
        "resume": asdict(resume or resume_state(execution)),
        "summary": summary,
        "fix_run": fix_run,
        "must_pass_failed": must_pass_failures(execution),
        "stop": stop_summary(job) if job is not None else None,
        "status_reason": status_reasons([execution])[execution.id],
        # Said when the run replayed a build without its environment's actors.
        "build_notice": (
            ((job.payload or {}).get("metadata") or {}).get("assembly") or {}
        ).get("notice")
        if job is not None
        else None,
        "regrade_available": None if coding_agent else regrade_available,
        "cost": run_cost_summary(execution, job) if cost is _UNSET else cost,
    }


class RunTracesV3View(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=RunTracesV3QuerySerializer,
        responses={
            200: RunTracesV3ResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
        operation_id="simulate_v3_test_execution_traces",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        execution = _execution_for_request(request, test_execution_id)
        try:
            result = list_run_traces(
                execution,
                call_execution_id=request.validated_query_data["call_execution_id"],
            )
        except CallNotInRun:
            return GeneralMethods(request=request).bad_request(
                "call_execution_id is not a call of this run."
            )
        except (CHError, TimeoutError) as exc:
            logger.warning(
                "run_traces_read_failed",
                test_execution_id=str(execution.id),
                error=type(exc).__name__,
            )
            return GeneralMethods(request=request).custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Traces are unavailable right now",
                code="run_traces_unavailable",
            )
        return Response(RunTracesV3ResponseSerializer(asdict(result)).data)


def _facet_rows(
    calls_page: dict[str, Any],
    execution: TestExecution,
    call_ids: list[str] | None,
    live_evals: LiveEvals,
) -> list[dict[str, Any]]:
    """The run's call values, narrowed to a hand-off's calls.

    Cached page rows can lag the calls, so facets scan them unless this
    request already read them.
    """
    if not calls_page["execution_rows_fresh"]:
        return scan_call_values(
            execution,
            [],
            live_evals=live_evals,
            call_ids=call_ids or None,
            scoring=False,
        )
    rows = calls_page["execution_rows"]
    if not call_ids:
        return rows
    scoped = {str(uuid.UUID(call_id)) for call_id in call_ids}
    return [row for row in rows if row["id"] in scoped]


def _facet_calls(
    execution: TestExecution, call_ids: list[str] | None
) -> QuerySet[CallExecution]:
    calls = CallExecution.objects.filter(test_execution=execution)
    return calls.filter(id__in=call_ids) if call_ids else calls


class RunCallsV3View(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=RunCallsV3QuerySerializer,
        responses={200: RunCallsV3ResponseSerializer},
        operation_id="simulate_v3_test_execution_calls",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        query = request.validated_query_data
        execution = _execution_for_request(request, test_execution_id)
        page = query["page"]
        page_size = query["page_size"]

        live_evals = live_eval_specs(execution.run_test_id)

        @functools.cache
        def base_queryset():
            return run_calls_queryset(execution, live_evals=live_evals)

        columns, live_eval_ids = build_evaluation_catalog(execution)
        by_scenario = query.get("rows") == "scenarios"
        calls_query = scenario_calls_query(query) if by_scenario else query
        calls_page = run_calls_page(
            execution, calls_query, columns, base_queryset, live_evals
        )
        ended = run_ended(execution)
        scenarios = (
            scenario_page(calls_page, query, columns, ended=ended)
            if by_scenario
            else None
        )
        if scenarios is not None:
            page_size = scenarios["page_size"]
            # The page's calls are every trial of its scenarios, matching or not.
            calls_page = {**calls_page, "page_ids": scenarios["page_ids"]}
        count = scenarios["count"] if scenarios is not None else calls_page["count"]
        # One clock and one runnable set per request, shared by the rows and the
        # scoring counts. A finished run's pass can be minutes old, but it holds
        # stored state only, so both still read the scoring clocks as of now.
        now = timezone.now()
        # The live configs are loaded once per request; a runnable one has a
        # mapping, as ``runnable_eval_config_ids`` reads it.
        runnable_ids = {
            eval_id for eval_id, live in live_evals.items() if live.config.mapping
        }
        page_rows, columns = build_call_rows(
            execution,
            page_calls(
                (
                    {**calls_page, "rows": calls_page["execution_rows"]}
                    if scenarios is not None
                    else calls_page
                ),
                execution,
            ),
            columns,
            live_eval_ids,
            live_evals,
            runnable_ids=runnable_ids,
            now=now,
        )
        facets_cache_key = None
        # Facets span the whole run so filter options never vanish, except under
        # a hand-off of specific calls, which scopes the counts too.
        call_ids = (query.get("filters") or {}).get("call_execution_id")
        if not call_ids and execution.status == TestExecution.ExecutionStatus.COMPLETED:
            version = execution.completed_at or execution.updated_at
            # A deleted call moves the run's total and nothing else in this key.
            facets_cache_key = (
                f"simulate:v3:facets:outcomes-v6:{execution.id}:{version.timestamp()}"
                f":{calls_page['execution_summary']['total']}"
            )
        facets = run_call_facets(
            lambda: _facet_rows(calls_page, execution, call_ids, live_evals),
            lambda: _facet_calls(execution, call_ids),
            facets_cache_key,
        )
        is_coding_agent = coding_agent_key(request) is not None
        regrade_available = (
            None
            if is_coding_agent
            else regrade_drift_for_execution(execution, live_evals=live_evals)
        )
        response = {
            "execution": {
                **_execution_payload(
                    execution,
                    calls_page["execution_summary"],
                    coding_agent=is_coding_agent,
                    regrade_available=regrade_available,
                ),
                **run_scenario_totals(calls_page["execution_rows"], ended=ended),
            },
            "summary": {
                **calls_page["summary"],
                # Counted over the pass the rest of the summary reads, so the
                # counts add up to its total. A call on this page counts as its
                # row reads, so no row of a response disagrees with the counts.
                "scoring": scoring_counts(
                    calls_page["rows"],
                    visible_ids=live_eval_ids,
                    runnable_ids=runnable_ids,
                    run_status=execution.status,
                    now=now,
                    derived={row["id"]: row["scoring_status"] for row in page_rows},
                ),
                "live_web_metrics": live_web_run_metrics(
                    execution, only_if_present=True
                ),
            },
            "rows": "scenarios" if scenarios is not None else "calls",
            "count": count,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, (count + page_size - 1) // page_size),
            "results": page_rows,
            "groups": (
                scenarios["groups"]
                if scenarios is not None
                else page_groups(
                    execution, calls_page, query, columns, base_queryset, live_evals
                )
            ),
            "facets": facets,
            "level_labels": facet_level_labels(facets),
            "status_counts": calls_page["status_counts"],
            "evaluation_columns": columns,
        }
        if scenarios is not None:
            # Every trial of the page's scenarios is built above, so each cause is too.
            built = {str(row["id"]): row for row in page_rows}
            response["scenarios"] = [
                {
                    **one,
                    **scenario_scores(
                        [
                            built[trial["call_execution_id"]]
                            for trial in one["trials"]
                            if trial["call_execution_id"] in built
                        ]
                    ),
                    "cause": trial_cause(
                        built.get(
                            cause_trial(
                                (trial["call_execution_id"], trial["outcome"])
                                for trial in one["trials"]
                            )
                            or ""
                        )
                    ),
                }
                for one in scenarios["scenarios"]
            ]
            response["result_counts"] = scenarios["result_counts"]
        return Response(response)


def _visual_evidence_for_call(call: CallExecution) -> dict[str, Any] | None:
    from simulate.services.browser_surface import build_visual_evidence

    evidence = build_visual_evidence(call)
    if evidence is None:
        return None
    enriched = dict(evidence)
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    visual = (
        meta.get("alk_visual_artifacts")
        if isinstance(meta.get("alk_visual_artifacts"), dict)
        else {}
    )
    raw_remote = visual.get("remote_browser")
    if raw_remote is None and isinstance(visual.get("timeline"), dict):
        raw_remote = visual["timeline"].get("remote_browser")
    remote_browser = sanitize_remote_browser_metadata(raw_remote)
    if remote_browser is not None:
        enriched["remote_browser"] = remote_browser

    measurement_status = getattr(
        call, "surface_measurement_status", None
    ) or extract_surface_measurement_status(meta)
    if measurement_status is not None:
        enriched["surface_measurement_status"] = measurement_status

    bot_challenge_step = extract_bot_challenge_step(meta)
    if bot_challenge_step is not None:
        enriched["bot_challenge_step"] = bot_challenge_step

    return enriched


def build_call_execution_detail(
    call: CallExecution, request=None, workspace=None, *, every_url: bool = False
) -> dict[str, Any]:
    """Build the v3 call-detail payload; shared-link resolve reuses it.

    ``workspace`` scopes the error-localizer lookups when there is no request
    workspace (a shared link passes its own). Where the call's run keeps no
    recordings, the payload is served without them (``_withhold_call_detail``).
    With ``every_url`` it is served without them and with no URL at all,
    whatever the run keeps, for a caller that cannot check the call (a shared
    link whose organization is unknown).
    """
    # Shared with the serializer, so the run's level is asked once.
    recordings_memo: dict = {}
    row, _ = build_call_rows(call.test_execution, [call])
    data = dict(
        CallExecutionDetailSerializer(
            call,
            context={
                "request": request,
                "workspace": workspace,
                "eval_configs": build_eval_configs_map(call),
                "detail_mode": True,
                RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
            },
        ).data
    )
    normalized = row[0]
    actors = call_actors(call.call_metadata)
    data["transcript"] = transcript_turns(
        data.get("transcript") or [],
        actors,
        chat=call.simulation_call_type == CallExecution.SimulationCallType.TEXT,
    )
    # A sub-goal check is a harness verdict too, but it belongs to the
    # scenario, not the eval list. Tag each metric so the UI can tell.
    sub_goal_names = receipt_sub_goal_names(call.call_metadata)
    for metric in (data.get("eval_metrics") or {}).values():
        if isinstance(metric, dict) and metric:
            metric["kind"] = (
                "sub_goal" if metric.get("name") in sub_goal_names else "evaluation"
            )
    calls = tagged_function_calls(function_calls(call))
    # ``added``: the fields the detail builds beyond the serializer's own.
    data.update(
        added := {
            "goal": normalized["goal"],
            "scenario_details": normalized["scenario_details"],
            "ideal_outcome": normalized["ideal_outcome"],
            "conversation_branch": normalized["conversation_branch"],
            "persona": normalized["persona"],
            "persona_details": normalized["persona_details"],
            "sub_goals": normalized["sub_goals"],
            "sub_goal_results": normalized["sub_goal_results"],
            "outcome": normalized["outcome"],
            "required_evals_failed": normalized["required_evals_failed"],
            "overall_score": normalized["csat"],
            "csat_score": normalized["csat"],
            "cost_breakdown_cents": normalized["cost_breakdown_cents"],
            "evaluations": normalized["evaluations"],
            "function_calls": calls,
            "tool_call_count": tool_call_count(data["transcript"], calls),
            "call_actors": actors,
            "participants": participants(call.call_metadata, data["transcript"], calls),
            "has_customer": has_customer(data["transcript"]),
            # Attempted, refused and committed per participant, and what each actor chose: kept apart.
            "trial_state": trial_state(call, calls=calls),
            "earlier_attempts": (attempts := earlier_attempts(call)),
            "attempt_number": len(attempts) + 1,
            "actors_enabled": actors_enabled(),
            **comparability(call),
            "scoring_status": normalized["scoring_status"],
            "csat_status": normalized["csat_status"],
            "csat_reason": normalized["csat_reason"],
            "visual_evidence": _visual_evidence_for_call(call),
        }
    )
    if every_url or not _call_detail_recordings_kept(call, recordings_memo):
        _withhold_call_detail(call, data, added, every_url=every_url)
    return data


def _call_detail_recordings_kept(call: CallExecution, memo: dict) -> bool:
    """Whether the call's v3 detail serves its recordings: its run keeps them
    (``call_recordings_kept``, answered from ``memo`` once the serializer has
    asked). A lookup that fails reads as not kept."""
    try:
        return call_recordings_kept(call, memo)
    except Exception as error:  # noqa: BLE001 - any failure reads as not kept
        logger.warning(
            "call_detail_recordings_unresolved",
            call_execution_id=str(call.id),
            error_type=type(error).__name__,
        )
        return False


def _withhold_call_detail(
    call: CallExecution,
    data: dict[str, Any],
    added: dict[str, Any],
    *,
    every_url: bool = False,
) -> None:
    """Serve ``data``, a call's v3 detail, without its recordings.

    Every field passes through ``withhold_call_recordings``, which also leaves
    out, under any key, the recording URLs the call and its rerun snapshots
    hold themselves. The fields the detail builds beyond the serializer's own
    (``added``: read from the call's metadata, provider data, eval results and
    earlier attempts) and the merged eval metrics are served with no URL at
    all (``without_urls``), as is every field with ``every_url``. Changes
    ``data`` in place.
    """
    source = {
        **call_recording_source(call),
        # Read from the prefetch both callers make.
        "snapshots": [
            {
                "recording_url": snapshot.recording_url,
                "stereo_recording_url": snapshot.stereo_recording_url,
                "provider_call_data": snapshot.provider_call_data,
            }
            for snapshot in call.snapshots.all()
        ],
    }
    withhold_call_recordings(data, source)
    for key in (*added, "eval_metrics"):
        if key in data:
            data[key] = without_urls(data[key])
    if every_url:
        withhold_every_url(data)


class CallExecutionV3DetailView(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: CallExecutionV3DetailResponseSerializer},
        operation_id="simulate_v3_call_execution_detail",
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        call = _call_for_request(
            request,
            call_execution_id,
            CallExecution.objects.select_related(
                "scenario",
                "hosted_harness_execution__source_scenario",
                "hosted_registration",
                "test_execution__run_test",
                "test_execution__agent_definition",
                "test_execution__simulator_agent",
            ).prefetch_related("transcripts", "chat_messages", "snapshots"),
        )
        return Response(build_call_execution_detail(call, request=request))


def _call_for_request(
    request: Request,
    call_execution_id: uuid.UUID | str,
    calls: QuerySet[CallExecution] | None = None,
) -> CallExecution:
    """One call the requester's organization and workspace may read, or 404."""
    organization = getattr(request, "organization", None) or getattr(
        request.user, "organization", None
    )
    if organization is None:
        raise Http404
    return get_object_or_404(
        (
            calls
            if calls is not None
            else CallExecution.objects.select_related("test_execution__run_test")
        ),
        run_test_workspace_filter(request, "test_execution__run_test"),
        id=call_execution_id,
        test_execution__run_test__organization=organization,
        test_execution__run_test__deleted=False,
    )


class CallExecutionV3WorkersView(APIView):
    """Which of a multi-agent app's participants did what in this trial, read from the traces the app sent."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=CallWorkersQuerySerializer,
        responses={
            200: CallWorkersResponseSerializer,
            202: CallWorkersPendingSerializer,
            204: "No hand-off to other agents was seen in this call or in the earlier attempt asked for",
        },
        operation_id="simulate_v3_call_execution_workers",
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        call = _call_for_request(request, call_execution_id)
        reply = call_workers(
            call, request.validated_query_data.get("attempt"), timezone.now()
        )
        if reply.record is not None:
            return Response(
                CallWorkersResponseSerializer(reply.record).data, status=reply.status
            )
        if reply.next_read_at is not None:
            return Response(
                CallWorkersPendingSerializer(
                    {
                        "pending": True,
                        "next_read_at": reply.next_read_at,
                        "participants_declared": reply.participants_declared,
                    }
                ).data,
                status=reply.status,
            )
        return Response(status=reply.status)


class RunTrialRoutesV3View(APIView):
    """One scenario's trials in the run lined up by who asked whom, and the first step where they went different ways."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=TrialRoutesQuerySerializer,
        responses={200: TrialRoutesResponseSerializer},
        operation_id="simulate_v3_test_execution_trial_routes",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        execution = _execution_for_request(request, test_execution_id)
        query = request.validated_query_data
        try:
            routes = scenario_trial_routes(
                execution,
                query["scenario_key"],
                timezone.now(),
                tool_calls=query.get("tool_calls", False),
                compare=query.get("compare"),
            )
        except TrialNotCompared:
            return GeneralMethods(request=request).custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                "Both trials must be trials of this scenario whose routes can be compared.",
                code="trial_not_compared",
            )
        return Response(TrialRoutesResponseSerializer(routes).data)


class RunAnalyticsV3View(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: RunAnalyticsV3ResponseSerializer},
        operation_id="simulate_v3_test_execution_analytics",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        execution = _execution_for_request(request, test_execution_id)
        analytics = build_run_analytics(execution)
        if isinstance(analytics, dict) and isinstance(analytics.get("summary"), dict):
            analytics = {
                **analytics,
                "summary": {
                    **analytics["summary"],
                    "live_web_metrics": live_web_run_metrics(
                        execution, only_if_present=True
                    ),
                },
            }
        return Response(analytics)


class RunReliabilityV3View(APIView):
    """The reliability block alone, for the run header and failing-case picker."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=RunReliabilityV3QuerySerializer,
        responses={200: ReliabilitySerializer},
        operation_id="simulate_v3_test_execution_reliability",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        execution = _execution_for_request(request, test_execution_id)
        reliability = build_run_reliability(execution)
        query = request.validated_query_data
        if query.get("failing_only") or query.get("include") == "failure_context":
            reliability = enrich_reliability_rows(
                execution,
                reliability,
                failing_only=bool(query.get("failing_only")),
                include_failure_context=query.get("include") == "failure_context",
            )
        return Response(reliability)


class _CsvEcho:
    def write(self, value: str) -> str:
        return value


def _escape_csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return f"'{value}"
    return value


_UNSCORED_CELLS = {
    "pending": "Scoring",
    "failed": "Scoring failed",
    "error": "Scoring failed",
    "timed_out": "Timed out",
    "skipped": "Not scored",
}


def _percent(score: Any) -> str | None:
    if isinstance(score, bool) or not isinstance(score, int | float):
        return None
    return f"{round(score * 100)}%"


def _choice_label(value: Any) -> str | None:
    return ", ".join(eval_choices(value)) or None


def _eval_cell(evaluation: dict[str, Any] | None) -> str:
    if evaluation is None:
        return ""
    unscored = _UNSCORED_CELLS.get(str(evaluation.get("status") or "").lower())
    if unscored is not None:
        return unscored
    value, score = evaluation.get("value"), evaluation.get("score")
    choice = _choice_label(value)
    if choice is not None:
        shown = _percent(score)
        return f"{choice} ({shown})" if shown else choice
    passed = evaluation.get("passed")
    if isinstance(value, str) and value.strip():
        if passed is True:
            return OUTCOME_LABELS["passed"]
        if passed is False:
            return OUTCOME_LABELS["failed"]
        return value
    return _percent(score) or ""


def _csat_cell(row: dict[str, Any]) -> Any:
    unscored = _UNSCORED_CELLS.get(str(row.get("csat_status") or "").lower())
    return unscored if unscored is not None else row.get("csat")


def _csv_rows(
    rows: list[dict[str, Any]],
    columns: list[dict[str, str]],
    rollups: dict[str, ScenarioRollup] | None = None,
) -> Iterator[str]:
    """``rollups``: each call's scenario over the whole run, by call id."""
    rollups = rollups or {}
    eval_headers = [f"evaluation:{column['name']}" for column in columns]
    headers = [
        "call_id",
        "scenario",
        "trial",
        "scenario_result",
        "trials_passed",
        "trials_scored",
        "trials_total",
        "scenario_details",
        "goal",
        "ideal_outcome",
        "conversation_branch",
        "sub_goals",
        "persona",
        "outcome",
        "outcome_reason",
        "required_evals_failed",
        "execution_status",
        "provider",
        "modality",
        "duration_seconds",
        "latency_ms",
        "turn_count",
        "tokens",
        "cost_cents",
        "csat",
        "ended_reason",
        "error_message",
        *eval_headers,
    ]
    writer = csv.writer(_CsvEcho())
    yield writer.writerow([_escape_csv_cell(value) for value in headers])
    for row in rows:
        evaluations = {item["id"]: item for item in row["evaluations"]}
        sub_goals = []
        for goal in row["sub_goal_results"]:
            verdict = (
                "passed"
                if goal["passed"] is True
                else "failed"
                if goal["passed"] is False
                else "inconclusive"
            )
            sub_goals.append(f"{goal['name']} ({OUTCOME_LABELS[verdict]})")
        rollup = rollups.get(str(row["id"]))
        yield writer.writerow(
            [
                _escape_csv_cell(value)
                for value in [
                    row["id"],
                    row.get("source_scenario_key") or row["scenario"],
                    row.get("trial_index"),
                    rollup["result"] if rollup else None,
                    rollup["trials_passed"] if rollup else None,
                    rollup["trials_scored"] if rollup else None,
                    rollup["trials_total"] if rollup else None,
                    row["scenario_details"],
                    row["goal"],
                    row["ideal_outcome"],
                    row["conversation_branch"],
                    ", ".join(sub_goals),
                    row["persona"],
                    OUTCOME_LABELS.get(row["outcome"], row["outcome"]),
                    row.get("outcome_reason"),
                    ", ".join(row.get("required_evals_failed") or []),
                    row["execution_status"],
                    row["provider"],
                    row["modality"],
                    row["duration_seconds"],
                    row["latency_ms"],
                    row["turn_count"],
                    row["tokens"],
                    row["cost_cents"],
                    _csat_cell(row),
                    row["ended_reason"],
                    row["error_message"],
                    *[_eval_cell(evaluations.get(column["id"])) for column in columns],
                ]
            ]
        )


def _csv_rows_from_queryset(execution: TestExecution, queryset) -> Iterator[str]:
    columns, live_eval_ids = build_evaluation_catalog(execution)
    # Read once for the whole export, not once per 500-row chunk.
    runnable_ids = set(runnable_eval_config_ids(execution.run_test_id))
    now = timezone.now()
    # Over every trial of the run, so a filtered export reads as the table does.
    rollups = call_rollups(run_calls_queryset(execution), ended=run_ended(execution))
    yield from _csv_rows([], columns)
    iterator = run_call_rows_queryset(queryset).iterator(chunk_size=500)
    while chunk := list(islice(iterator, 500)):
        rows, _ = build_call_rows(
            execution,
            chunk,
            columns,
            live_eval_ids,
            runnable_ids=runnable_ids,
            now=now,
        )
        chunk_rows = _csv_rows(rows, columns, rollups)
        next(chunk_rows)
        yield from chunk_rows


_UNMEASURED_SURFACE_STATUSES = (
    CallExecution.SurfaceMeasurementStatus.BOT_CHALLENGE,
    CallExecution.SurfaceMeasurementStatus.PROVIDER_ERROR,
)

_PRIVATE_URL_QUERY_SIGNATURES = (
    "x-amz-signature=",
    "x-goog-signature=",
    "signature=",
    "awsaccesskeyid=",
    "googleaccessid=",
)

_INLINE_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def _is_private_storage_url(value: str) -> bool:
    lowered = value.lower()
    if not lowered.startswith(("http://", "https://")):
        return False
    if any(prefix.lower() in lowered for prefix in PRIVATE_PREFIXES):
        return True
    return any(sig in lowered for sig in _PRIVATE_URL_QUERY_SIGNATURES)


def _scrub_inline_private_storage_urls(value: str) -> str:
    if "http://" not in value.lower() and "https://" not in value.lower():
        return value
    return _INLINE_URL_RE.sub(
        lambda m: "" if _is_private_storage_url(m.group(0)) else m.group(0),
        value,
    )


def _strip_private_storage_urls(value: Any) -> Any:
    """Walk a JSON-like payload iteratively and drop raw private/presigned storage URLs."""
    if isinstance(value, str):
        return (
            None
            if _is_private_storage_url(value)
            else _scrub_inline_private_storage_urls(value)
        )
    if not isinstance(value, (dict, list)):
        return value

    root: Any = {} if isinstance(value, dict) else []
    stack: list[tuple[Any, Any]] = [(value, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            for key, item in src.items():
                if isinstance(item, str):
                    if _is_private_storage_url(item):
                        continue
                    dst[key] = _scrub_inline_private_storage_urls(item)
                elif isinstance(item, dict):
                    child_dict: dict[str, Any] = {}
                    dst[key] = child_dict
                    stack.append((item, child_dict))
                elif isinstance(item, list):
                    child_list: list[Any] = []
                    dst[key] = child_list
                    stack.append((item, child_list))
                else:
                    dst[key] = item
        else:
            for item in src:
                if isinstance(item, str):
                    if _is_private_storage_url(item):
                        continue
                    dst.append(_scrub_inline_private_storage_urls(item))
                elif isinstance(item, dict):
                    child_dict = {}
                    dst.append(child_dict)
                    stack.append((item, child_dict))
                elif isinstance(item, list):
                    child_list = []
                    dst.append(child_list)
                    stack.append((item, child_list))
                else:
                    dst.append(item)
    return root


def _execution_recordings_kept(execution: TestExecution) -> bool:
    """Fail-closed check whether the run's environment keeps recordings."""
    try:
        return run_test_recordings_kept(execution.run_test_id, {})
    except Exception as error:  # noqa: BLE001 - fail closed when unresolved
        logger.warning(
            "run_export_recordings_unresolved",
            test_execution_id=str(execution.id),
            error_type=type(error).__name__,
        )
        return False


def _scrub_export_record(
    record: dict[str, Any], *, recordings_kept: bool
) -> dict[str, Any]:
    cleaned = _strip_private_storage_urls(record)
    if not recordings_kept:
        return without_urls(cleaned)
    return cleaned


def _call_export_outcome(call: CallExecution, measurement_status: str | None) -> str:
    if (
        measurement_status
        == CallExecution.SurfaceMeasurementStatus.AGENT_INDUCED_BLOCK
    ):
        return "failed"
    annotated = getattr(call, "result_outcome", None)
    if isinstance(annotated, str) and annotated:
        return annotated
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    harness_outcome = str(meta.get("harness_outcome_status") or "").strip().lower()
    if harness_outcome in HARNESS_PASSED:
        return "passed"
    if harness_outcome in HARNESS_FAILED:
        return "failed"
    if harness_outcome:
        return harness_outcome
    if call.status == CallExecution.CallStatus.FAILED:
        return "failed"
    if call.status == CallExecution.CallStatus.CANCELLED:
        return "cancelled"
    return str(call.status or "unknown")


def _call_export_scenario_name(call: CallExecution) -> str:
    annotated = getattr(call, "result_scenario", None)
    if isinstance(annotated, str) and annotated.strip():
        return annotated.strip()
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    scenario_key = meta.get("harness_scenario_key")
    if isinstance(scenario_key, str) and scenario_key.strip():
        return scenario_key.strip()
    scenario = getattr(call, "scenario", None)
    name = getattr(scenario, "name", None)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return str(getattr(call, "scenario_id", "") or call.id)


def _call_export_task_prompt(call: CallExecution, scenario_name: str) -> str:
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    visual = (
        meta.get("alk_visual_artifacts")
        if isinstance(meta.get("alk_visual_artifacts"), dict)
        else {}
    )
    timeline = (
        visual.get("timeline") if isinstance(visual.get("timeline"), dict) else {}
    )
    row_data = meta.get("row_data") if isinstance(meta.get("row_data"), dict) else {}
    scenario = getattr(call, "scenario", None)
    for candidate in (
        visual.get("task"),
        timeline.get("task"),
        meta.get("goal"),
        row_data.get("task"),
        row_data.get("goal"),
        getattr(scenario, "prompt", None),
        getattr(scenario, "description", None),
        scenario_name,
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return scenario_name


def _synthesize_steps_from_timeline(visual: dict[str, Any]) -> list[dict[str, Any]]:
    timeline = visual.get("timeline")
    raw_steps = (
        timeline.get("steps")
        if isinstance(timeline, dict)
        else (timeline if isinstance(timeline, list) else [])
    )
    if not isinstance(raw_steps, list):
        return []
    steps: list[dict[str, Any]] = []
    for idx, step_obj in enumerate(raw_steps):
        if not isinstance(step_obj, dict):
            continue
        raw_step_num = step_obj.get("step")
        step_num = (
            raw_step_num
            if isinstance(raw_step_num, int) and not isinstance(raw_step_num, bool)
            else idx + 1
        )
        entry: dict[str, Any] = {
            "step": step_num,
            "action": step_obj.get("action"),
        }
        for key in (
            "url",
            "at",
            "t_s",
            "before_frame",
            "after_frame",
            "changed",
            "observation",
            "dom_text",
            "thought",
            "reasoning",
            "reward",
            "is_terminal",
        ):
            if key in step_obj and step_obj[key] is not None:
                entry[key] = step_obj[key]
        steps.append(entry)
    return steps


def _read_call_rlds_steps(call: CallExecution) -> tuple[list[dict[str, Any]], str]:
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    visual = (
        meta.get("alk_visual_artifacts")
        if isinstance(meta.get("alk_visual_artifacts"), dict)
        else {}
    )
    rlds_meta = (
        visual.get("rlds_trajectory")
        if isinstance(visual.get("rlds_trajectory"), dict)
        else {}
    )
    schema_version = str(rlds_meta.get("schema_version") or "alk.rlds-verl.v1")
    object_key = rlds_meta.get("object_key")
    rlds_format = str(rlds_meta.get("format") or "jsonl").lower()

    if isinstance(object_key, str) and object_key.strip() and rlds_format == "jsonl":
        response = None
        try:
            response = get_storage_client().get_object(
                UPLOAD_BUCKET_NAME, object_key.strip()
            )
            raw = response.read().decode("utf-8")
            parsed_steps: list[dict[str, Any]] = []
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    parsed_steps.append(row)
            if parsed_steps:
                return parsed_steps, schema_version
        except Exception as error:  # noqa: BLE001 - fall back to timeline synthesis
            logger.warning(
                "rlds_artifact_read_failed_falling_back",
                call_execution_id=str(call.id),
                error_type=type(error).__name__,
            )
        finally:
            if response is not None:
                try:
                    response.close()
                    response.release_conn()
                except (OSError, AttributeError) as cleanup_error:
                    logger.debug(
                        "rlds_artifact_stream_cleanup_failed",
                        call_execution_id=str(call.id),
                        error_type=type(cleanup_error).__name__,
                    )

    return _synthesize_steps_from_timeline(visual), schema_version


def _call_export_reward(steps: list[dict[str, Any]], outcome: str) -> float | None:
    for step in reversed(steps):
        val = step.get("reward")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    if outcome == "passed":
        return 1.0
    if outcome == "failed":
        return 0.0
    return None


def _build_rlds_record(
    execution: TestExecution,
    call: CallExecution,
    *,
    measurement_status: str | None,
    recordings_kept: bool,
) -> dict[str, Any]:
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    visual = (
        meta.get("alk_visual_artifacts")
        if isinstance(meta.get("alk_visual_artifacts"), dict)
        else {}
    )
    steps, schema_version = _read_call_rlds_steps(call)
    outcome = _call_export_outcome(call, measurement_status)
    reward = _call_export_reward(steps, outcome)
    scenario_name = _call_export_scenario_name(call)
    live_web_health = extract_live_web_health(meta)
    raw_remote = visual.get("remote_browser")
    if raw_remote is None and isinstance(visual.get("timeline"), dict):
        raw_remote = visual["timeline"].get("remote_browser")
    remote_browser = sanitize_remote_browser_metadata(raw_remote)
    if remote_browser is not None and not recordings_kept:
        remote_browser = {k: v for k, v in remote_browser.items() if k != "viewer_url"}

    record: dict[str, Any] = {
        "schema_version": schema_version,
        "call_id": str(call.id),
        "test_execution_id": str(execution.id),
        "scenario": scenario_name,
        "surface_measurement_status": measurement_status,
        "live_web_health": live_web_health,
        "outcome": outcome,
        "reward": reward,
        "remote_browser": remote_browser,
        "steps": steps,
    }
    return _scrub_export_record(record, recordings_kept=recordings_kept)


def _format_step_observation(step: dict[str, Any], index: int) -> str:
    parts: list[str] = []
    step_num = step.get("step")
    label = (
        step_num
        if isinstance(step_num, int) and not isinstance(step_num, bool)
        else index + 1
    )
    parts.append(f"Step {label}")
    url = step.get("url")
    if isinstance(url, str) and url.strip():
        parts.append(f"URL: {url.strip()}")
    obs = step.get("observation")
    if isinstance(obs, str) and obs.strip():
        parts.append(obs.strip())
    elif isinstance(obs, dict) and obs:
        obs_url = obs.get("url")
        if isinstance(obs_url, str) and obs_url.strip() and not url:
            parts.append(f"URL: {obs_url.strip()}")
        obs_text = obs.get("dom_text") or obs.get("text") or obs.get("summary")
        if isinstance(obs_text, str) and obs_text.strip():
            parts.append(obs_text.strip()[:2000])
    dom_text = step.get("dom_text")
    if isinstance(dom_text, str) and dom_text.strip():
        parts.append(dom_text.strip()[:2000])
    before_frame = step.get("before_frame")
    if isinstance(before_frame, str) and before_frame.strip():
        parts.append(f"Frame: {before_frame.strip()}")
    return "\n".join(parts)


def _format_step_action(step: dict[str, Any]) -> str:
    thought = step.get("thought") or step.get("reasoning")
    action = step.get("action")
    if isinstance(action, (dict, list)):
        action_text = json.dumps(action, sort_keys=True, default=str)
    elif action is not None:
        action_text = str(action)
    else:
        action_text = json.dumps({"action": "noop"}, sort_keys=True)
    if isinstance(thought, str) and thought.strip():
        return f"Thought: {thought.strip()}\nAction: {action_text}"
    return action_text


def _build_sft_record(
    execution: TestExecution,
    call: CallExecution,
    *,
    measurement_status: str | None,
    recordings_kept: bool,
) -> dict[str, Any]:
    rlds = _build_rlds_record(
        execution,
        call,
        measurement_status=measurement_status,
        recordings_kept=recordings_kept,
    )
    meta = call.call_metadata if isinstance(call.call_metadata, dict) else {}
    visual = (
        meta.get("alk_visual_artifacts")
        if isinstance(meta.get("alk_visual_artifacts"), dict)
        else {}
    )
    allowed_sites = visual.get("allowed_sites")
    system_content = (
        "You are an autonomous browser agent executing a live-web task. "
        "Respond with the next structured browser action based on the current observation."
    )
    if isinstance(allowed_sites, list) and allowed_sites:
        sites_csv = ", ".join(str(s) for s in allowed_sites if str(s).strip())
        if sites_csv:
            system_content = f"{system_content} Allowed sites: {sites_csv}."

    task_prompt = _call_export_task_prompt(call, rlds["scenario"])
    messages: list[dict[str, str]] = [{"role": "system", "content": system_content}]
    steps = rlds.get("steps") or []
    if steps:
        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            obs_text = _format_step_observation(step, idx)
            if idx == 0:
                user_content = (
                    f"Task: {task_prompt}\n\n{obs_text}"
                    if obs_text
                    else f"Task: {task_prompt}"
                )
            else:
                user_content = obs_text or f"Step {idx + 1} observation."
            messages.append({"role": "user", "content": user_content})
            messages.append(
                {"role": "assistant", "content": _format_step_action(step)}
            )
    if len(messages) == 1:
        messages.append({"role": "user", "content": f"Task: {task_prompt}"})
        messages.append(
            {
                "role": "assistant",
                "content": json.dumps(
                    {"action": "finish", "outcome": rlds["outcome"]}, sort_keys=True
                ),
            }
        )

    sft_metadata: dict[str, Any] = {
        "call_id": rlds["call_id"],
        "test_execution_id": rlds["test_execution_id"],
        "scenario": rlds["scenario"],
        "surface_measurement_status": measurement_status,
        "outcome": rlds["outcome"],
        "reward": rlds["reward"],
        "step_count": len(steps),
    }
    if rlds.get("live_web_health") is not None:
        sft_metadata["live_web_health"] = rlds["live_web_health"]
    if rlds.get("remote_browser") is not None:
        sft_metadata["remote_browser"] = rlds["remote_browser"]

    return _scrub_export_record(
        {"messages": messages, "metadata": sft_metadata},
        recordings_kept=recordings_kept,
    )


def _iter_export_calls(
    queryset: QuerySet[CallExecution], *, include_unmeasured: bool
) -> Iterator[tuple[CallExecution, str | None]]:
    scoped = queryset
    if not include_unmeasured:
        scoped = scoped.exclude(
            surface_measurement_status__in=_UNMEASURED_SURFACE_STATUSES
        )
    for call in scoped.iterator(chunk_size=200):
        measurement_status = call.surface_measurement_status or (
            extract_surface_measurement_status(call.call_metadata)
        )
        if not include_unmeasured and measurement_status in _UNMEASURED_SURFACE_STATUSES:
            continue
        yield call, measurement_status


def _rlds_jsonl_from_queryset(
    execution: TestExecution,
    queryset: QuerySet[CallExecution],
    *,
    include_unmeasured: bool = False,
) -> Iterator[str]:
    recordings_kept = _execution_recordings_kept(execution)
    for call, measurement_status in _iter_export_calls(
        queryset, include_unmeasured=include_unmeasured
    ):
        record = _build_rlds_record(
            execution,
            call,
            measurement_status=measurement_status,
            recordings_kept=recordings_kept,
        )
        yield json.dumps(record, separators=(",", ":"), default=str) + "\n"


def _sft_jsonl_from_queryset(
    execution: TestExecution,
    queryset: QuerySet[CallExecution],
    *,
    include_unmeasured: bool = False,
) -> Iterator[str]:
    recordings_kept = _execution_recordings_kept(execution)
    for call, measurement_status in _iter_export_calls(
        queryset, include_unmeasured=include_unmeasured
    ):
        outcome = _call_export_outcome(call, measurement_status)
        if (
            measurement_status
            == CallExecution.SurfaceMeasurementStatus.AGENT_INDUCED_BLOCK
            or outcome != "passed"
            or call.status != CallExecution.CallStatus.COMPLETED
        ):
            continue
        record = _build_sft_record(
            execution,
            call,
            measurement_status=measurement_status,
            recordings_kept=recordings_kept,
        )
        yield json.dumps(record, separators=(",", ":"), default=str) + "\n"


class RunExportV3View(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=RunExportV3RequestSerializer,
        responses={
            200: openapi.Response(
                "Filtered simulation calls export (CSV, RLDS JSONL, or SFT JSONL)"
            )
        },
        operation_id="simulate_v3_test_execution_export",
    )
    def post(self, request, test_execution_id, *args, **kwargs):
        execution = _execution_for_request(request, test_execution_id)
        data = request.validated_data
        export_format = data.get("format") or "csv"
        queryset = apply_run_call_query(run_calls_queryset(execution), data)
        if export_format == "csv":
            response = StreamingHttpResponse(
                _csv_rows_from_queryset(execution, queryset),
                content_type="text/csv; charset=utf-8",
                status=status.HTTP_200_OK,
            )
            response["Content-Disposition"] = (
                f'attachment; filename="simulation-run-{execution.id}.csv"'
            )
            return response

        include_unmeasured = bool(data.get("include_unmeasured", False))
        if export_format == "rlds_jsonl":
            stream = _rlds_jsonl_from_queryset(
                execution, queryset, include_unmeasured=include_unmeasured
            )
            filename = f"simulation-run-{execution.id}.rlds.jsonl"
        else:
            stream = _sft_jsonl_from_queryset(
                execution, queryset, include_unmeasured=include_unmeasured
            )
            filename = f"simulation-run-{execution.id}.sft.jsonl"

        response = StreamingHttpResponse(
            stream,
            content_type="application/x-ndjson; charset=utf-8",
            status=status.HTTP_200_OK,
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
