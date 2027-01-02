"""Isolated v3 APIs for simulation run results."""

from __future__ import annotations

import csv
import functools
import hashlib
import json
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from itertools import islice
from typing import Any, get_args

import structlog
from django.core.cache import cache
from django.db.models import Count, Max, Q, QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import parse_etags
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesMcpKey
from accounts.stream_access import (
    IncrementalStreamingHttpResponse,
    stream_while_member,
)
from simulate.constants.run_outcome import OUTCOME_STATUSES, SCENARIO_RESULTS
from simulate.constants.run_unfinished import RUN_STATUS_REASON_CHOICES
from simulate.models import CallExecution, SimulateEvalConfig, TestExecution
from simulate.models.harness_versioning import TaskSplit
from simulate.selectors.call_detail import (
    call_actors,
    comparability,
    earlier_attempts,
    has_customer,
    participants,
    project_alk_detail_times,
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
    CapacityQueueSerializer,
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
from simulate.serializers.run_resume import RunResumeSerializer
from simulate.serializers.test_execution import CallExecutionDetailSerializer
from simulate.serializers.trial_pass import TrialPassFieldsSerializer, TrialSerializer
from simulate.services.agent_answers import compact_call
from simulate.services.agent_run_answers import (
    RUN_CALLS_PAGE_SIZE,
    compact_analytics,
    compact_reliability,
    compact_run_calls,
    compact_workers,
)
from simulate.services.browser_surface import build_visual_evidence
from simulate.services.eval_config_edit import has_own_mapping, is_harness_managed
from simulate.services.harness_cancel import stop_summary
from simulate.services.harness_evals import runnable_eval_config_ids
from simulate.services.harness_trial_routes import TrialNotCompared
from simulate.services.harness_versioning.read import run_version_labels
from simulate.services.harness_versioning.versions import actors_enabled
from simulate.services.hosted_harness_ingestion import (
    live_web_run_metrics_from_rows,
)
from simulate.services.run_call_match import MATCH_FILTERS
from simulate.services.run_dashboard_v3 import GOAL_OUTCOMES
from simulate.services.run_export import (
    has_step_trajectories,
    rlds_jsonl_from_queryset,
    sft_jsonl_from_queryset,
)
from simulate.services.run_limit_unit import CallersCreditUnitMixin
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
    call_scenario_name,
    function_calls,
    receipt_sub_goal_names,
)
from simulate.services.run_results_v3_page import (
    ACTOR_GROUP,
    SCENARIO_ORDERINGS,
    SCENARIO_PAGE_SIZE_MAX,
    facets_cache_spec,
    page_calls,
    page_groups,
    run_calls_page,
    scenario_calls_query,
    scenario_page,
)
from simulate.services.run_results_v3_queries import (
    GROUP_FIELDS,
    TRIAL_SCOPES,
    RunTrialScope,
    apply_run_call_query,
    build_run_analytics,
    build_run_reliability,
    facet_level_labels,
    filter_finished_trial_calls,
    run_call_facets,
    run_call_rows_queryset,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scan import scan_call_values
from simulate.services.run_results_v3_scoring import LiveEvals, live_eval_specs
from simulate.services.run_traces_v3 import CallNotInRun, list_run_traces
from simulate.services.scoring_status import (
    CSAT_STATUSES,
    EVAL_STATUSES,
    SCORING_STATUSES,
    ScoringInput,
    derive_call_scoring,
    scoring_counts,
    scoring_input_from_call,
)
from simulate.services.test_executor import build_eval_configs_map
from simulate.types import SubGoalVerdict, SubjectKind
from simulate.utils.csv_export import escape_csv_cell as _escape_csv_cell
from simulate.utils.recording_visibility import (
    RECORDINGS_KEPT_CONTEXT_KEY,
    call_recording_source,
    call_recordings_kept,
    withhold_call_recordings,
    withhold_every_url,
    without_urls,
)
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.serializer_fields import JsonValueField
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
            "trial_scope",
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
        invalid_trial_scopes = set(value.get("trial_scope", [])) - set(TRIAL_SCOPES)
        if invalid_trial_scopes:
            raise serializers.ValidationError(
                f"Unsupported trial scopes: {', '.join(sorted(invalid_trial_scopes))}."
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
    # Whether any call in the run recorded step-level visual trajectories, the
    # data the RLDS and SFT exports read.
    has_step_trajectories = serializers.BooleanField(required=False)

    class Meta:
        ref_name = "SimulateRunV3CallsSummary"


class RunFixRunSerializer(serializers.Serializer):
    """The fix that started a check run."""

    id = serializers.UUIDField()
    # The engine's name for the run ("baseline", "c2-target").
    label = serializers.CharField(allow_blank=True)
    source_execution_id = serializers.UUIDField(allow_null=True, required=False)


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
    evals_updated_at = serializers.DateTimeField(allow_null=True, required=False)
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
    capacity_queue = CapacityQueueSerializer(
        allow_null=True,
        required=False,
        help_text="Capacity queue state and ordinal position while waiting for a sandbox; null otherwise.",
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
    optional = serializers.BooleanField(
        help_text="A failing score never fails the call: another evaluation is required and this one is not."
    )
    pass_threshold = serializers.FloatField(
        allow_null=True,
        help_text="The score, 0-1, it had to reach; null when it is not judged by one.",
    )
    subject = serializers.CharField(required=False)
    subject_kind = serializers.ChoiceField(
        choices=get_args(SubjectKind), required=False
    )
    worker_id = serializers.CharField(
        required=False, help_text="The worker whose own check this is."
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
    verdict = serializers.ChoiceField(
        choices=[verdict.value for verdict in SubGoalVerdict],
        required=False,
        help_text="Sub-goal grading verdict: passed, failed, skipped, or pending.",
    )
    result = serializers.ChoiceField(
        choices=["not_applicable", "inconclusive", "unmeasured"], required=False
    )
    reason = serializers.CharField(required=False, allow_blank=True)
    evidence = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="What the check was decided from: world_state, tool_calls, transcript, recording.",
    )
    cited_turn = serializers.IntegerField(
        min_value=1,
        required=False,
        help_text="1-based transcript turn cited by the grader, when given.",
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
    persona_attribution = serializers.CharField(allow_null=True, required=False)
    persona_details = PersonaDetailsSerializer(allow_null=True)
    sub_goals = serializers.ListField(child=serializers.CharField())
    sub_goal_results = SubGoalResultSerializer(many=True)
    harness_outcome_status = serializers.CharField(allow_null=True)
    source_scenario_key = serializers.CharField(allow_null=True)
    trial_index = serializers.IntegerField(allow_null=True)
    attempt_number = serializers.IntegerField(default=1)
    outcome = serializers.ChoiceField(choices=list(OUTCOME_LABELS))
    required_evals_failed = serializers.ListField(
        child=serializers.CharField(),
        help_text="Names of the required evaluations that failed or could not score. One that failed fails the "
        "call; one that could not score leaves a passing call inconclusive.",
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
    background_noise = serializers.CharField(allow_null=True)
    background_noise_label = serializers.CharField(allow_null=True)
    background_noise_on = serializers.BooleanField(allow_null=True)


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
    subject = serializers.CharField(required=False)
    subject_kind = serializers.ChoiceField(
        choices=get_args(SubjectKind), required=False
    )
    worker_id = serializers.CharField(
        required=False, help_text="The worker whose own check this is."
    )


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
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Grader reason from the first failing trial, else the first trial with a reason.",
    )
    subject = serializers.CharField(required=False)
    subject_kind = serializers.ChoiceField(
        choices=get_args(SubjectKind), required=False
    )
    worker_id = serializers.CharField(
        required=False, help_text="The worker whose own check this is."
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
    input_missing = serializers.IntegerField()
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
        help_text="Names of the required evaluations that failed or could not score. One that failed fails the "
        "call; one that could not score leaves a passing call inconclusive.",
    )
    outcome_reason = serializers.CharField(required=False, allow_null=True)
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
    failure_domain = serializers.ChoiceField(
        choices=HARNESS_FAILURE_DOMAINS, allow_null=True
    )
    failure_code = serializers.CharField(allow_null=True)
    background_noise = serializers.CharField(allow_null=True)
    background_noise_label = serializers.CharField(allow_null=True)
    background_noise_on = serializers.BooleanField(allow_null=True)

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
            "outcome_reason",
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
            "failure_domain",
            "failure_code",
            "background_noise",
            "background_noise_label",
            "background_noise_on",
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


def _cached_connected_calls(
    execution: TestExecution,
    *,
    total: int | None = None,
    watermark: Any = None,
) -> int:
    """Return ``connected_call_count(execution)``, cached for settled runs."""
    facets_key, timeout = facets_cache_spec(
        execution,
        total=total,
        watermark=watermark,
    )
    if facets_key is None:
        return connected_call_count(execution)
    cache_key = f"{facets_key}:connected_calls"
    cached = cache.get(cache_key)
    if cached is not None:
        return int(cached)
    count = connected_call_count(execution)
    cache.set(cache_key, count, timeout)
    return count


def _execution_capacity_queue(job: Any) -> dict[str, Any] | None:
    if job is None:
        return None
    from simulate.services.sandbox_admission import get_capacity_queue_summary

    return get_capacity_queue_summary(job)


def _live_evals_updated_at(live_evals: LiveEvals) -> datetime | None:
    candidates: list[datetime] = []
    for live in live_evals.values():
        cfg_ts = getattr(live.config, "updated_at", None)
        if cfg_ts is not None:
            candidates.append(cfg_ts)
        tpl = getattr(live.config, "eval_template", None)
        tpl_ts = getattr(tpl, "updated_at", None)
        if tpl_ts is not None:
            candidates.append(tpl_ts)
    return max(candidates) if candidates else None


def _execution_evals_updated_at(execution: TestExecution) -> datetime | None:
    meta = getattr(execution, "execution_metadata", None)
    if not isinstance(meta, dict):
        return None
    raw = meta.get("evals_updated_at")
    if not isinstance(raw, str) or not raw:
        return None
    parsed = parse_datetime(raw)
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, UTC)
    return parsed


def _evals_updated_at(
    execution: TestExecution,
    *,
    live_evals: LiveEvals | None = None,
) -> datetime | None:
    """Latest timestamp when an eval attached to this run or a verdict changed."""
    candidates: list[datetime] = []
    if live_evals is not None:
        live_ts = _live_evals_updated_at(live_evals)
        if live_ts is not None:
            candidates.append(live_ts)
    else:
        config_agg = SimulateEvalConfig.objects.filter(
            run_test_id=execution.run_test_id,
            deleted=False,
        ).aggregate(
            last_config=Max("updated_at"),
            last_template=Max("eval_template__updated_at"),
        )
        for key in ("last_config", "last_template"):
            ts = config_agg.get(key)
            if ts is not None:
                candidates.append(ts)
    exec_ts = _execution_evals_updated_at(execution)
    if exec_ts is not None:
        candidates.append(exec_ts)
    return max(candidates) if candidates else None


def _evals_updated_at_by_execution(
    executions: list[TestExecution],
    *,
    live_evals: LiveEvals,
) -> dict[Any, datetime | None]:
    """Zero-query ``_evals_updated_at`` for runs sharing ``live_evals``."""
    base_ts = _live_evals_updated_at(live_evals)
    result: dict[Any, datetime | None] = {}
    for execution in executions:
        exec_ts = _execution_evals_updated_at(execution)
        if base_ts is not None and exec_ts is not None:
            result[execution.id] = max(base_ts, exec_ts)
        else:
            result[execution.id] = exec_ts or base_ts
    return result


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
    evals_updated_at: datetime | None = None,
    cost: dict[str, Any] | None = _UNSET,
    capacity_queue: dict[str, Any] | None = _UNSET,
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
        "evals_updated_at": evals_updated_at,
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
        "resume": asdict(resume or resume_state(execution, job)),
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
        "capacity_queue": (
            _execution_capacity_queue(job)
            if capacity_queue is _UNSET
            else capacity_queue
        ),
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
                resolve_missing_roots=True,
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
    *,
    finished_only: bool = False,
) -> list[dict[str, Any]]:
    """The run's call values, narrowed to a hand-off's calls or finished trials.

    Cached page rows can lag the calls, so facets scan them unless this
    request already read them.
    """
    scoped_ids: set[str] | None = (
        {str(uuid.UUID(call_id)) for call_id in call_ids} if call_ids else None
    )
    if finished_only:
        finished_ids = {
            str(call_id)
            for call_id in filter_finished_trial_calls(
                CallExecution.objects.filter(test_execution=execution)
            ).values_list("id", flat=True)
        }
        scoped_ids = (
            finished_ids & scoped_ids if scoped_ids is not None else finished_ids
        )
        if not scoped_ids:
            return []

    if not calls_page["execution_rows_fresh"]:
        return scan_call_values(
            execution,
            [],
            live_evals=live_evals,
            call_ids=list(scoped_ids) if scoped_ids is not None else None,
            scoring=False,
        )
    rows = calls_page["execution_rows"]
    if scoped_ids is None:
        return rows
    return [row for row in rows if row["id"] in scoped_ids]


def _facet_calls(
    execution: TestExecution,
    call_ids: list[str] | None,
    *,
    finished_only: bool = False,
) -> QuerySet[CallExecution]:
    calls = CallExecution.objects.filter(test_execution=execution)
    if finished_only:
        calls = filter_finished_trial_calls(calls)
    return calls.filter(id__in=call_ids) if call_ids else calls


class RunCallsV3View(CallersCreditUnitMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=RunCallsV3QuerySerializer,
        responses={200: RunCallsV3ResponseSerializer},
        operation_id="simulate_v3_test_execution_calls",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        query = request.validated_query_data
        for_agent = getattr(request, "mcp_response", False)
        if for_agent and "page_size" not in request.query_params:
            query = {**query, "page_size": RUN_CALLS_PAGE_SIZE}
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
        # The live configs are loaded once per request; a runnable one is user-owned
        # and has a mapping, matching ``runnable_eval_config_ids``.
        runnable_ids = {
            eval_id
            for eval_id, live in live_evals.items()
            if not is_harness_managed(live.config) and has_own_mapping(live.config)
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
        facets_cache_key: str | None = None
        facets_timeout = 60 * 60
        # Facets span the whole run so filter options never vanish, except under
        # a hand-off of specific calls, which scopes the counts too. The key carries
        # the grading rules version, so a rules change misses cached facets.
        filters = query.get("filters") or {}
        call_ids = filters.get("call_execution_id")
        finished_only = RunTrialScope.FINISHED in (filters.get("trial_scope") or [])
        if not call_ids and not finished_only:
            facets_cache_key, facets_timeout = facets_cache_spec(
                execution,
                total=calls_page["execution_summary"]["total"],
                watermark=calls_page.get("watermark"),
            )
        facets = run_call_facets(
            lambda: _facet_rows(
                calls_page,
                execution,
                call_ids,
                live_evals,
                finished_only=finished_only,
            ),
            lambda: _facet_calls(execution, call_ids, finished_only=finished_only),
            facets_cache_key,
            timeout=facets_timeout,
        )
        is_coding_agent = coding_agent_key(request) is not None
        regrade_available = (
            None
            if is_coding_agent
            else regrade_drift_for_execution(execution, live_evals=live_evals)
        )
        connected_calls = _cached_connected_calls(
            execution,
            total=calls_page["execution_summary"]["total"],
            watermark=calls_page.get("watermark"),
        )
        response = {
            "execution": {
                **_execution_payload(
                    execution,
                    calls_page["execution_summary"],
                    connected_calls=connected_calls,
                    coding_agent=is_coding_agent,
                    regrade_available=regrade_available,
                    evals_updated_at=_evals_updated_at(
                        execution, live_evals=live_evals
                    ),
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
                "live_web_metrics": live_web_run_metrics_from_rows(
                    calls_page["execution_rows"], only_if_present=True
                ),
                # Over the whole run, so the RLDS and SFT exports are offered
                # only where some call recorded a step trajectory.
                "has_step_trajectories": any(
                    bool(row.get("result_has_step_trajectory"))
                    for row in calls_page["execution_rows"]
                ),
            },
            "rows": "scenarios" if scenarios is not None else "calls",
            "count": count,
            "page": page,
            "page_size": page_size,
            "total_pages": (
                max(1, (count + page_size - 1) // page_size)
                if scenarios is not None
                else calls_page["total_pages"]
            ),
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
        if for_agent:
            response = compact_run_calls(response)
        return Response(response)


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
    turns = data.get("transcript") or []
    calls = tagged_function_calls(function_calls(call))
    project_alk_detail_times(call, turns, calls)
    data["transcript"] = transcript_turns(
        turns,
        actors,
        chat=call.simulation_call_type == CallExecution.SimulationCallType.TEXT,
        traced_agent_calls=any(one["kind"] != "world_actor_action" for one in calls),
    )
    # A sub-goal check is a harness verdict too, but it belongs to the
    # scenario, not the eval list. Tag each metric so the UI can tell.
    sub_goal_names = receipt_sub_goal_names(call.call_metadata)
    for metric in (data.get("eval_metrics") or {}).values():
        if isinstance(metric, dict) and metric:
            metric["kind"] = (
                "sub_goal" if metric.get("name") in sub_goal_names else "evaluation"
            )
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
            "outcome_reason": normalized["outcome_reason"],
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
            "failure_domain": normalized["failure_domain"],
            "failure_code": normalized["failure_code"],
            "background_noise": normalized.get("background_noise"),
            "background_noise_label": normalized.get("background_noise_label"),
            "background_noise_on": normalized.get("background_noise_on"),
            "visual_evidence": build_visual_evidence(call),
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
    all (``without_urls``), as is every field with ``every_url``. Phase 2
    graded/visual replay panels (``document_grade``, ``geo_replay``,
    ``proof_trace``, ``aesthetic_verdict``) are stripped whenever recordings
    are withheld. Changes ``data`` in place.
    """
    from simulate.services.browser_surface import VISUAL_EVIDENCE_WITHHOLD_KEYS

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
    visual_evidence = data.get("visual_evidence")
    if isinstance(visual_evidence, dict):
        for panel_key in VISUAL_EVIDENCE_WITHHOLD_KEYS:
            visual_evidence.pop(panel_key, None)
    if every_url:
        withhold_every_url(data)


def _relation_stamp(relation: Any) -> tuple[int, str]:
    agg = relation.aggregate(n=Count("id"), max_u=Max("updated_at"))
    max_u = agg.get("max_u")
    return (int(agg.get("n") or 0), max_u.isoformat() if max_u else "")


def _obj_stamp(obj: Any, *extra_attrs: str) -> tuple[Any, ...]:
    if obj is None:
        return ()
    updated = getattr(obj, "updated_at", None)
    return (
        str(getattr(obj, "id", "") or ""),
        updated.isoformat() if updated else "",
        *(getattr(obj, attr, None) for attr in extra_attrs),
    )


def _eval_configs_stamp(run_test_id: Any) -> tuple[int, int, str, str]:
    if not run_test_id:
        return (0, 0, "", "")
    agg = SimulateEvalConfig.all_objects.filter(run_test_id=run_test_id).aggregate(
        total=Count("id"),
        active=Count("id", filter=Q(deleted=False)),
        max_u=Max("updated_at"),
        max_d=Max("deleted_at"),
    )
    max_u = agg.get("max_u")
    max_d = agg.get("max_d")
    return (
        int(agg.get("total") or 0),
        int(agg.get("active") or 0),
        max_u.isoformat() if max_u else "",
        max_d.isoformat() if max_d else "",
    )


def _scenario_graph_stamp(scenario_id: Any) -> tuple[int, str]:
    if not scenario_id:
        return (0, "")
    from simulate.models.scenario_graph import ScenarioGraph

    agg = ScenarioGraph.objects.filter(
        scenario_id=scenario_id, is_active=True
    ).aggregate(n=Count("id"), max_u=Max("updated_at"))
    max_u = agg.get("max_u")
    return (int(agg.get("n") or 0), max_u.isoformat() if max_u else "")


def _earlier_attempts_stamp(call: CallExecution) -> tuple[int, str]:
    test_exec_id = getattr(call, "test_execution_id", None) or getattr(
        getattr(call, "test_execution", None), "id", None
    )
    scenario_id = getattr(call, "scenario_id", None) or getattr(
        getattr(call, "scenario", None), "id", None
    )
    if not test_exec_id or not scenario_id:
        return (0, "")
    agg = (
        CallExecution.objects.filter(
            test_execution_id=test_exec_id,
            scenario_id=scenario_id,
        )
        .exclude(id=call.id)
        .aggregate(n=Count("id"), max_u=Max("updated_at"))
    )
    max_u = agg.get("max_u")
    return (int(agg.get("n") or 0), max_u.isoformat() if max_u else "")


_CALL_ETAG_FIELDS = (
    "status",
    "surface_measurement_status",
    "started_at",
    "completed_at",
    "ended_at",
    "duration_seconds",
    "overall_score",
    "ended_reason",
    "error_message",
    "call_summary",
    "recording_url",
    "stereo_recording_url",
    "recording_available",
    "transcript_available",
    "message_count",
    "cost_cents",
    "customer_cost_cents",
    "customer_cost_breakdown",
    "stt_cost_cents",
    "llm_cost_cents",
    "tts_cost_cents",
    "storage_cost_cents",
    "vapi_cost_cents",
    "avg_agent_latency_ms",
    "user_interruption_count",
    "ai_interruption_count",
    "avg_stop_time_after_interruption_ms",
    "logs_ingested_at",
    "logs_summary",
    "customer_logs_summary",
    "customer_log_url",
    "customer_latency_metrics",
    "tool_outputs",
    "eval_outputs",
    "call_metadata",
    "analysis_data",
    "evaluation_data",
    "provider_call_data",
    "monitor_call_data",
    "conversation_metrics_data",
    "response_time_ms",
    "user_wpm",
    "bot_wpm",
    "talk_ratio",
    "user_interruption_rate",
    "ai_interruption_rate",
    "customer_call_id",
    "customer_number",
    "phone_number",
    "simulation_call_type",
    "row_id",
)


def _error_localizer_tasks_stamp(
    call: CallExecution, workspace: Any = None
) -> list[tuple[str, str, str, str, str]]:
    if not getattr(call, "id", None):
        return []
    from model_hub.selectors.error_localizer import (
        list_error_localizer_tasks_for_call_execution,
    )

    qs = list_error_localizer_tasks_for_call_execution(call.id, workspace=workspace)
    rows = qs.order_by("id").values_list(
        "id",
        "status",
        "selected_input_key",
        "error_message",
        "updated_at",
    )
    return [
        (
            str(task_id),
            str(task_status or ""),
            str(selected_input_key or ""),
            str(error_message or ""),
            updated_at.isoformat() if updated_at else "",
        )
        for task_id, task_status, selected_input_key, error_message, updated_at in rows
    ]


def _has_visual_evidence_artifacts(call: CallExecution) -> bool:
    meta = getattr(call, "call_metadata", None)
    if not isinstance(meta, Mapping):
        return False
    visual = meta.get("alk_visual_artifacts")
    rec_artifacts = meta.get("alk_recording_artifacts")
    return bool(
        (isinstance(visual, Mapping) and visual)
        or (isinstance(rec_artifacts, Mapping) and rec_artifacts)
    )


def _visual_presign_bucket(call: CallExecution) -> int | None:
    if not _has_visual_evidence_artifacts(call):
        return None
    from tfc.utils.storage_client import DEFAULT_PRESIGN_EXPIRY

    bucket_seconds = max(60, int(DEFAULT_PRESIGN_EXPIRY.total_seconds()) // 2)
    return int(time.time() // bucket_seconds)


_SCORING_CLOCK_BUCKET_SECONDS = 60


def _scoring_input_safe(call: CallExecution) -> ScoringInput:
    """Build ScoringInput from a CallExecution (or lightweight test stand-in)."""
    try:
        return scoring_input_from_call(call)
    except AttributeError:
        metrics = getattr(call, "conversation_metrics_data", None)
        metrics_dict = metrics if isinstance(metrics, Mapping) else {}
        csat_scored = metrics_dict.get("csat_score") is not None
        meta = getattr(call, "call_metadata", None)
        eval_outputs = getattr(call, "eval_outputs", None)
        raw_anchor = (
            getattr(call, "completed_at", None)
            or getattr(call, "ended_at", None)
            or getattr(call, "created_at", None)
            or getattr(call, "updated_at", None)
        )
        anchor = raw_anchor if isinstance(raw_anchor, datetime) else timezone.now()
        return ScoringInput(
            call_status=str(getattr(call, "status", "") or ""),
            metadata=meta if isinstance(meta, Mapping) else {},
            eval_entries=(
                {str(k): v for k, v in eval_outputs.items() if isinstance(v, Mapping)}
                if isinstance(eval_outputs, Mapping)
                else {}
            ),
            csat_scored=csat_scored,
            has_csat_value=(
                csat_scored or getattr(call, "overall_score", None) is not None
            ),
            anchor=anchor,
        )


def _scoring_clock_stamp(
    call: CallExecution,
    *,
    run_test_id: Any = None,
    now: Any = None,
) -> tuple[Any, ...]:
    """Stamp clock-derived scoring/CSAT statuses and a 60s bucket while non-terminal.

    Pending scoring or CSAT states can transition to ``timed_out`` purely from
    wall-clock deadlines (10m/30m) with no DB write. Including the derived
    statuses plus a 60s clock bucket while non-terminal ensures clients do not
    stay on stale 304s past timeout, while terminal calls keep a stable ETag.
    """
    current_now = now or timezone.now()
    test_exec = getattr(call, "test_execution", None)
    run_status = str(getattr(test_exec, "status", "") or "")
    inp = _scoring_input_safe(call)
    active_ids: set[str] = set()
    if run_test_id:
        raw_ids = SimulateEvalConfig.all_objects.filter(
            run_test_id=run_test_id, deleted=False
        ).values_list("id", flat=True)
        active_ids = {str(eid) for eid in raw_ids}
    visible_ids = active_ids | set(inp.eval_entries)
    scoring = derive_call_scoring(
        inp,
        visible_ids=visible_ids,
        runnable_ids=active_ids,
        run_status=run_status,
        now=current_now,
    )
    is_non_terminal = (
        scoring.status == "pending"
        or scoring.csat_status == "pending"
        or any(entry.status == "pending" for entry in scoring.evals.values())
    )
    clock_bucket = (
        int(current_now.timestamp() // _SCORING_CLOCK_BUCKET_SECONDS)
        if is_non_terminal
        else None
    )
    return (
        scoring.status,
        scoring.csat_status,
        scoring.csat_reason or "",
        tuple(
            sorted(
                (eval_id, entry.status, entry.reason or "")
                for eval_id, entry in scoring.evals.items()
            )
        ),
        clock_bucket,
    )


def _scenario_columns_stamp(call: CallExecution) -> tuple[Any, ...]:
    """Stamp the scenario dataset Row, Column definitions, and Cell aggregate."""
    meta = getattr(call, "call_metadata", None)
    row_id = getattr(call, "row_id", None) or (
        meta.get("row_id") if isinstance(meta, Mapping) else None
    )
    if not row_id:
        return ()
    from model_hub.models.develop_dataset import Cell, Column, Row

    row = (
        Row.all_objects.select_related("dataset")
        .only(
            "id",
            "updated_at",
            "dataset__id",
            "dataset__column_order",
            "dataset__updated_at",
        )
        .filter(id=row_id)
        .first()
    )
    if row is None or getattr(row, "dataset", None) is None:
        return (str(row_id), None)
    dataset = row.dataset
    col_order = list(getattr(dataset, "column_order", None) or [])
    if col_order:
        col_rows = (
            Column.all_objects.filter(id__in=col_order)
            .order_by("id")
            .values_list("id", "name", "data_type", "updated_at")
        )
        cols_stamp = [
            (
                str(cid),
                str(cname or ""),
                str(dtype or ""),
                cu.isoformat() if cu else "",
            )
            for cid, cname, dtype, cu in col_rows
        ]
        cell_agg = Cell.all_objects.filter(
            row_id=row.id, column_id__in=col_order
        ).aggregate(n=Count("id"), max_u=Max("updated_at"))
    else:
        cols_stamp = []
        cell_agg = {"n": 0, "max_u": None}
    cell_max_u = cell_agg.get("max_u")
    row_u = getattr(row, "updated_at", None)
    ds_u = getattr(dataset, "updated_at", None)
    return (
        str(row.id),
        row_u.isoformat() if row_u else "",
        str(dataset.id),
        ds_u.isoformat() if ds_u else "",
        [str(cid) for cid in col_order],
        cols_stamp,
        int(cell_agg.get("n") or 0),
        cell_max_u.isoformat() if cell_max_u else "",
    )


def _call_detail_etag(call: CallExecution, *, workspace: Any = None) -> str:
    """Compute a weak ETag from response-affecting call fields and related-row stamps."""
    test_exec = getattr(call, "test_execution", None)
    run_test = getattr(test_exec, "run_test", None) if test_exec is not None else None
    run_test_id = (
        getattr(test_exec, "run_test_id", None) if test_exec is not None else None
    ) or (getattr(run_test, "id", None) if run_test is not None else None)
    scenario = getattr(call, "scenario", None)
    scenario_id = getattr(call, "scenario_id", None) or (
        getattr(scenario, "id", None) if scenario is not None else None
    )
    hosted_exec = getattr(call, "hosted_harness_execution", None)
    source_scenario = (
        getattr(hosted_exec, "source_scenario", None)
        if hosted_exec is not None
        else None
    )
    fingerprint: dict[str, Any] = {
        "id": str(call.id),
        "updated_at": call.updated_at.isoformat() if call.updated_at else "",
        **{field: getattr(call, field, None) for field in _CALL_ETAG_FIELDS},
        "test_execution_updated_at": (
            test_exec.updated_at.isoformat()
            if test_exec is not None and getattr(test_exec, "updated_at", None)
            else ""
        ),
        "run_test_updated_at": (
            run_test.updated_at.isoformat()
            if run_test is not None and getattr(run_test, "updated_at", None)
            else ""
        ),
        "simulator_agent": _obj_stamp(
            getattr(test_exec, "simulator_agent", None)
            if test_exec is not None
            else None,
            "name",
        ),
        "agent_definition_used": _obj_stamp(
            getattr(test_exec, "agent_definition", None)
            if test_exec is not None
            else None,
            "agent_name",
        ),
        "scenario": _obj_stamp(scenario, "name", "description"),
        "scenario_name": call_scenario_name(
            call, source_scenario or getattr(call, "hosted_registration", None)
        ),
        "source_scenario": _obj_stamp(source_scenario, "name", "persona"),
        "hosted_registration": _obj_stamp(getattr(call, "hosted_registration", None)),
        "scenario_graph": _scenario_graph_stamp(scenario_id),
        "eval_configs": _eval_configs_stamp(run_test_id),
        "earlier_attempts": _earlier_attempts_stamp(call),
        "recordings_kept": _call_detail_recordings_kept(call, {}),
        "error_localizer_tasks": _error_localizer_tasks_stamp(
            call, workspace=workspace
        ),
        "visual_presign_bucket": _visual_presign_bucket(call),
        "scoring_clock": _scoring_clock_stamp(call, run_test_id=run_test_id),
        "scenario_columns": _scenario_columns_stamp(call),
        "transcripts": _relation_stamp(call.transcripts),
        "chat_messages": _relation_stamp(call.chat_messages),
        "snapshots": _relation_stamp(call.snapshots),
    }
    digest = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    return f'W/"{digest}"'


def _strip_weak_prefix(tag: str) -> str:
    stripped = tag.strip()
    if stripped.startswith(("W/", "w/")):
        return stripped[2:]
    return stripped


def _if_none_match_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    target = _strip_weak_prefix(etag)
    for candidate in parse_etags(header_value):
        if candidate == "*" or _strip_weak_prefix(candidate) == target:
            return True
    return False


class CallExecutionV3DetailView(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: CallExecutionV3DetailResponseSerializer},
        operation_id="simulate_v3_call_execution_detail",
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        lightweight_call = _call_for_request(
            request,
            call_execution_id,
            CallExecution.objects.select_related(
                "scenario",
                "hosted_harness_execution__source_scenario",
                "hosted_registration",
                "test_execution__run_test",
                "test_execution__agent_definition",
                "test_execution__simulator_agent",
            ),
        )
        etag = _call_detail_etag(
            lightweight_call, workspace=getattr(request, "workspace", None)
        )
        cache_headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if _if_none_match_matches(
            (getattr(request, "META", None) or {}).get("HTTP_IF_NONE_MATCH"), etag
        ):
            return Response(status=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)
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
        detail = build_call_execution_detail(call, request=request)
        if getattr(request, "mcp_response", False):
            detail = compact_call(detail)
        return Response(detail, headers=cache_headers)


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
            record: dict = CallWorkersResponseSerializer(reply.record).data
            if getattr(request, "mcp_response", False):
                record = compact_workers(record)
            return Response(record, status=reply.status)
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
        if getattr(request, "mcp_response", False):
            analytics = compact_analytics(analytics)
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
        if getattr(request, "mcp_response", False):
            reliability = compact_reliability(reliability)
        return Response(reliability)


_CSV_UNSCORED_LABELS = {
    "not_applicable": "Not applicable",
    "unmeasured": "Not measured",
}


class _CsvEcho:
    def write(self, value: str) -> str:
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
        "started_at",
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
            # passed is None for three different verdicts; result tells them apart.
            if goal.get("result") in _CSV_UNSCORED_LABELS:
                label = _CSV_UNSCORED_LABELS[goal["result"]]
            else:
                verdict = (
                    "passed"
                    if goal["passed"] is True
                    else "failed"
                    if goal["passed"] is False
                    else "inconclusive"
                )
                label = OUTCOME_LABELS[verdict]
            # display_name carries the worker, so same-named checks stay distinct.
            sub_goals.append(f"{goal.get('display_name') or goal['name']} ({label})")
        rollup = rollups.get(str(row["id"]))
        started_at = row.get("started_at")
        yield writer.writerow(
            [
                _escape_csv_cell(value)
                for value in [
                    row["id"],
                    row["scenario"],
                    row.get("trial_index"),
                    rollup["result"] if rollup else None,
                    rollup["trials_passed"] if rollup else None,
                    rollup["trials_scored"] if rollup else None,
                    rollup["trials_total"] if rollup else None,
                    # Explicit ISO text; str(datetime) uses a space separator.
                    started_at.isoformat() if started_at else None,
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


class RunExportV3View(APIView):
    # Streams goals, ideal outcomes and transcripts after the response exists.
    permission_classes = [IsAuthenticated, RefusesMcpKey]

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
            response = IncrementalStreamingHttpResponse(
                stream_while_member(
                    _csv_rows_from_queryset(execution, queryset),
                    request,
                    execution.run_test.organization_id,
                ),
                content_type="text/csv; charset=utf-8",
                status=status.HTTP_200_OK,
            )
            response["Content-Disposition"] = (
                f'attachment; filename="simulation-run-{execution.id}.csv"'
            )
            return response

        if not has_step_trajectories(queryset):
            return GeneralMethods(request=request).custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "RLDS and SFT exports need step trajectories, which only browser "
                "runs record. Export this run as CSV instead.",
                code="run_export_needs_step_trajectories",
            )

        include_unmeasured = bool(data.get("include_unmeasured", False))
        if export_format == "rlds_jsonl":
            stream = rlds_jsonl_from_queryset(
                execution, queryset, include_unmeasured=include_unmeasured
            )
            filename = f"simulation-run-{execution.id}.rlds.jsonl"
        else:
            stream = sft_jsonl_from_queryset(
                execution, queryset, include_unmeasured=include_unmeasured
            )
            filename = f"simulation-run-{execution.id}.sft.jsonl"

        response = IncrementalStreamingHttpResponse(
            stream_while_member(
                stream,
                request,
                execution.run_test.organization_id,
            ),
            content_type="application/x-ndjson; charset=utf-8",
            status=status.HTTP_200_OK,
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
