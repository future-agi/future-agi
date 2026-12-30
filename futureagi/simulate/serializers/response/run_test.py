"""
Response serializers for the run_test module — public output contract.

All serializers here are read-only. Their field names and shapes exactly match
what the views currently return, so the frontend is not affected.

Used by:
  - views (via @swagger_auto_schema) for OpenAPI schema documentation
  - views (for wrapping response data in typed serializers)

The actual business logic (to_representation overrides, N+1 optimisations)
stays in RunTestSerializer in simulate.serializers.run_test.
"""

from rest_framework import serializers

from simulate.constants.run_outcome import OUTCOME_STATUSES
from simulate.constants.run_unfinished import (
    RUN_STATUS_REASON_CHOICES,
    UnfinishedReason,
)
from simulate.models import RunTest
from simulate.models.harness_versioning import TaskSplit
from simulate.serializers.graded_pass import GradedPassFieldsSerializer
from simulate.serializers.harness_job import (
    CapacityQueueSerializer,
    RunCostSummarySerializer,
    RunLockedVersionLabelSerializer,
    RunStopSerializer,
    RunVersionLabelSerializer,
)
from simulate.serializers.trial_pass import (
    ScenarioSummaryFieldsSerializer,
    TrialPassFieldsSerializer,
)
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tracer.serializers.filters import json_object_field, skill_filter_list_field


class SimulateEvalConfigResponseSerializer(serializers.Serializer):
    """
    Read-only response shape for a SimulateEvalConfig object.
    Mirrors SimulateEvalConfigSimpleSerializer — used for swagger docs and
    response wrapping in AddEvalConfigResponseSerializer.
    """

    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True, allow_null=True)
    config = json_object_field(read_only=True, allow_null=True)
    mapping = json_object_field(read_only=True, allow_null=True)
    filters = skill_filter_list_field(read_only=True, default=list)
    error_localizer = serializers.BooleanField(read_only=True)
    model = serializers.CharField(read_only=True, allow_null=True)
    status = serializers.CharField(read_only=True, allow_null=True)
    eval_group = serializers.CharField(read_only=True, allow_null=True)
    template_id = serializers.UUIDField(read_only=True, allow_null=True)
    eval_type = serializers.CharField(read_only=True)
    regradable = serializers.BooleanField(read_only=True)
    editable = serializers.BooleanField(read_only=True)


class RunTestResponseSerializer(serializers.ModelSerializer):
    """
    Core read-only response serializer for a RunTest object.
    Field names and order exactly match RunTestSerializer — no frontend breakage.

    This serializer is used as a pure output contract for @swagger_auto_schema
    documentation. The actual serialization (with to_representation logic,
    agent_version snapshot handling, etc.) continues to use RunTestSerializer.
    """

    description = serializers.CharField(
        read_only=True, allow_null=True, allow_blank=True
    )
    agent_definition_detail = serializers.JSONField(read_only=True, allow_null=True)
    source_type_display = serializers.CharField(read_only=True, allow_null=True)
    scenarios_detail = serializers.ListField(
        child=serializers.JSONField(), read_only=True
    )
    simulator_agent_detail = serializers.JSONField(read_only=True, allow_null=True)
    simulate_eval_configs_detail = SimulateEvalConfigResponseSerializer(
        many=True, read_only=True
    )
    evals_detail = SimulateEvalConfigResponseSerializer(many=True, read_only=True)
    last_run_at = serializers.DateTimeField(read_only=True, allow_null=True)
    prompt_template_detail = serializers.JSONField(read_only=True, allow_null=True)
    prompt_version_detail = serializers.JSONField(read_only=True, allow_null=True)
    agent_version = serializers.JSONField(read_only=True, allow_null=True)

    class Meta:
        model = RunTest
        fields = [
            "id",
            "name",
            "description",
            "agent_definition",
            "agent_version",
            "agent_definition_detail",
            "source_type",
            "source_type_display",
            "prompt_template",
            "prompt_template_detail",
            "prompt_version",
            "prompt_version_detail",
            "scenarios",
            "scenarios_detail",
            "dataset_row_ids",
            "simulator_agent",
            "simulator_agent_detail",
            "simulate_eval_configs",
            "simulate_eval_configs_detail",
            "evals_detail",
            "organization",
            "enable_tool_evaluation",
            "created_at",
            "updated_at",
            "last_run_at",
            "deleted",
            "deleted_at",
        ]
        read_only_fields = fields


class RunTestListPaginatedResponseSerializer(serializers.Serializer):
    """Paginated envelope for GET /simulate/run-tests/ — matches
    ExtendedPageNumberPagination shape (count/next/previous/results plus
    total_pages/current_page)."""

    count = serializers.IntegerField(read_only=True)
    next = serializers.CharField(read_only=True, allow_null=True)
    previous = serializers.CharField(read_only=True, allow_null=True)
    results = RunTestResponseSerializer(many=True, read_only=True)
    total_pages = serializers.IntegerField(read_only=True)
    current_page = serializers.IntegerField(read_only=True)


class AddEvalConfigResponseSerializer(serializers.Serializer):
    """
    Response for POST /run-tests/{run_test_id}/eval-configs/ — HTTP 201.
    Shape: {"message": "...", "created_eval_configs": [...], "run_test_id": "...", "errors": [...]}
    """

    message = serializers.CharField(read_only=True)
    created_eval_configs = SimulateEvalConfigResponseSerializer(
        many=True, read_only=True
    )
    run_test_id = serializers.UUIDField(read_only=True)
    errors = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )


class RunUnfinishedReasonSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(choices=UnfinishedReason.choices, read_only=True)
    count = serializers.IntegerField(read_only=True, min_value=1)


class RunUnfinishedSerializer(serializers.Serializer):
    count = serializers.IntegerField(read_only=True, min_value=1)
    total = serializers.IntegerField(read_only=True, min_value=1)
    reasons = RunUnfinishedReasonSerializer(many=True, read_only=True)
    resumable = serializers.BooleanField(read_only=True)


class DefaultBaselineResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    run_number = serializers.IntegerField(read_only=True, allow_null=True)
    graded_pass_rate = serializers.FloatField(read_only=True, allow_null=True)
    scenario_pass_rate = serializers.FloatField(read_only=True, allow_null=True)
    scenarios_flaky = serializers.IntegerField(read_only=True, allow_null=True)


class RunExecutionCostSummarySerializer(RunCostSummarySerializer):
    """Header-level run cost summary preserving decimal credit limits."""

    max_credits = serializers.DecimalField(  # type: ignore[assignment]
        max_digits=12,
        decimal_places=2,
        coerce_to_string=False,
        read_only=True,
        allow_null=True,
    )


class TestExecutionItemResponseSerializer(
    GradedPassFieldsSerializer,
    TrialPassFieldsSerializer,
    ScenarioSummaryFieldsSerializer,
):
    """
    Response shape for a single item in GET /run-tests/{run_test_id}/executions/.
    Exactly matches the dict built in RunTestExecutionsView.get().
    """

    id = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    scenarios = serializers.CharField(read_only=True)
    start_time = serializers.CharField(read_only=True, allow_null=True)
    duration = serializers.IntegerField(read_only=True)
    error_reason = serializers.CharField(read_only=True, allow_null=True)
    success_rate = serializers.FloatField(read_only=True)
    avg_response_time = serializers.FloatField(read_only=True)
    calls = serializers.IntegerField(read_only=True)
    calls_attempted = serializers.IntegerField(read_only=True)
    connected_calls = serializers.IntegerField(read_only=True)
    agent_version = serializers.CharField(read_only=True)
    agent_definition = serializers.CharField(read_only=True)
    calls_connected_percentage = serializers.FloatField(read_only=True)
    total_chats = serializers.IntegerField(read_only=True)
    agent_type = serializers.CharField(read_only=True)
    total_number_of_fagi_agent_turns = serializers.IntegerField(read_only=True)
    source_type = serializers.CharField(read_only=True)
    scenario_keys = serializers.ListField(child=serializers.CharField(), read_only=True)
    selected_scenarios = serializers.IntegerField(read_only=True)
    trials = serializers.IntegerField(read_only=True)
    total_calls = serializers.IntegerField(read_only=True)
    completed_calls = serializers.IntegerField(read_only=True)
    failed_calls = serializers.IntegerField(read_only=True)
    pending_calls = serializers.IntegerField(read_only=True)
    completed_at = serializers.CharField(read_only=True, allow_null=True)
    outcome_passed = serializers.IntegerField(read_only=True, allow_null=True)
    outcome_failed = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Failed verdicts, including errors attributed to the agent.",
    )
    outcome_errored = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Non-agent errors, excluded from failed verdicts and scoring.",
    )
    outcome_skipped = serializers.IntegerField(read_only=True, allow_null=True)
    outcome_cancelled = serializers.IntegerField(read_only=True, allow_null=True)
    outcome_no_score = serializers.IntegerField(read_only=True, allow_null=True)
    outcome_status = serializers.ChoiceField(
        choices=OUTCOME_STATUSES,
        read_only=True,
        help_text="The run's verdict: running, cancelled, passed, failed, or no_score when it completed with only "
        "unscored calls. A run without receipts is judged by its completed calls (passed) and failed calls.",
    )
    pass_rate = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        min_value=0,
        max_value=100,
        help_text="Passed as a whole percent of scored calls; null if none are scored.",
    )
    scored = serializers.IntegerField(
        read_only=True,
        help_text="Passed, failed, and skipped receipts, or completed and failed calls for a run without receipts.",
    )
    environment_version = RunVersionLabelSerializer(read_only=True, allow_null=True)
    suite_version = RunVersionLabelSerializer(read_only=True, allow_null=True)
    # ``agent_version`` is the version's name; this is the run's agent pin.
    pinned_agent_version = RunVersionLabelSerializer(read_only=True, allow_null=True)
    # The run's agent is not the one its environment version was built with.
    agent_differs = serializers.BooleanField(read_only=True)
    stop = RunStopSerializer(
        read_only=True,
        allow_null=True,
        help_text="The run's Stop and how far it got confirmed; null for a run never"
        " stopped.",
    )
    split = serializers.ChoiceField(
        choices=TaskSplit.choices,
        read_only=True,
        allow_null=True,
        help_text="The split the run ran; null for the scenarios selected.",
    )
    locked_version = RunLockedVersionLabelSerializer(
        read_only=True,
        allow_null=True,
        help_text="The locked version the run of a split ran under; null without a split.",
    )
    unfinished = RunUnfinishedSerializer(
        read_only=True,
        allow_null=True,
        help_text="Calls of a settled run that did not finish (the resume and billing rule), by reason; null while "
        "the run is live, for a run with none, and for a run without per-call allocations.",
    )
    status_reason = serializers.ChoiceField(
        choices=RUN_STATUS_REASON_CHOICES,
        read_only=True,
        allow_null=True,
        help_text="Why a failed or cancelled run ended (stopped, timed_out, usage_limit, platform_error, "
        "could_not_start); null for live, completed, or unclassified runs.",
    )
    capacity_queue = CapacityQueueSerializer(
        read_only=True,
        allow_null=True,
        required=False,
        help_text="Capacity queue state and ordinal position while waiting for a sandbox; null otherwise.",
    )
    run_number = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="1-based chronological ordinal of the run within its run test.",
    )
    default_baseline = DefaultBaselineResponseSerializer(
        read_only=True,
        allow_null=True,
        help_text="Earliest completed, scored run on the same environment and scenario version pin; "
        "null for unpinned runs or pins with no scored candidate.",
    )
    total_tokens = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Sum of per-call total_tokens across non-deleted calls in the run; "
        "null when no call recorded tokens.",
    )
    cost = RunExecutionCostSummarySerializer(
        read_only=True,
        allow_null=True,
        help_text="Header-level run cost summary at list rates matching Run Detail; "
        "null when unavailable.",
    )


class RunTestExecutionsResponseSerializer(serializers.Serializer):
    """Paginated envelope returned by GET /run-tests/{run_test_id}/executions/.

    Runtime shape comes from ``paginator.get_paginated_response(...)``:
    ``{count, next, previous, results: [TestExecutionItem, ...]}`` plus
    ``covered_scenario_count``, the distinct scenarios every execution of the
    run test has covered (not only this page).
    """

    count = serializers.IntegerField(read_only=True)
    next = serializers.CharField(read_only=True, allow_null=True)
    previous = serializers.CharField(read_only=True, allow_null=True)
    results = TestExecutionItemResponseSerializer(many=True, read_only=True)
    covered_scenario_count = serializers.IntegerField(read_only=True)


class RunTestScenarioItemResponseSerializer(serializers.Serializer):
    """
    Response shape for a single item in GET /run-tests/{run_test_id}/scenarios/.
    Shape: {"id": "...", "name": "...", "row_count": 0}
    """

    id = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    row_count = serializers.IntegerField(read_only=True)


class RunTestMessageResponseSerializer(serializers.Serializer):
    """
    Simple message response — used for soft-delete (HTTP 200).
    Shape: {"message": "..."}
    """

    message = serializers.CharField(read_only=True)


class RunTestExecutionResponseSerializer(serializers.Serializer):
    """Response for POST /run-tests/{run_test_id}/execute/."""

    message = serializers.CharField(read_only=True)
    execution_id = serializers.UUIDField(read_only=True)
    run_test_id = serializers.UUIDField(read_only=True)
    status = serializers.CharField(read_only=True)
    total_scenarios = serializers.IntegerField(read_only=True)
    total_calls = serializers.IntegerField(read_only=True)
    skipped_dataset_row_count = serializers.IntegerField(read_only=True, required=False)
    scenario_ids = serializers.ListField(child=serializers.UUIDField(), read_only=True)
    max_credits = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        coerce_to_string=False,
        read_only=True,
        allow_null=True,
        required=False,
    )


class RunTestCallExecutionsResponseSerializer(serializers.Serializer):
    """Paginated response for call executions attached to a run test."""

    count = serializers.IntegerField(read_only=True)
    next = serializers.CharField(read_only=True, allow_null=True)
    previous = serializers.CharField(read_only=True, allow_null=True)
    results = serializers.ListField(child=serializers.DictField(), read_only=True)
    total_pages = serializers.IntegerField(read_only=True)
    current_page = serializers.IntegerField(read_only=True)


class RunTestErrorResponseSerializer(ApiTextErrorResponseSerializer):
    """
    Standard error response shape for all run-test endpoints.
    """
