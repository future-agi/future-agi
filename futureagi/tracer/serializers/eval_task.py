from datetime import datetime, timedelta
from typing import cast

from django.conf import settings
from django.utils.dateparse import parse_datetime
from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import (
    EvalTask,
    EvalTaskLogger,
    EvalTaskStatus,
    RowType,
    RunType,
)
from tracer.models.project import Project
from tracer.serializers.eval_sampling import SamplingPolicySerializer
from tracer.serializers.eval_task_conditions import (
    RunConditionSerializer,
    validate_run_condition,
)
from tracer.serializers.eval_task_webhook import (
    WebhookConditionSerializer,
    WebhookURLField,
    validate_task_webhook,
)
from tracer.serializers.filters import (
    SortParamListQueryParamField,
    StrictInputSerializer,
    eval_task_filters_field,
    filter_list_query_param_field,
)
from tracer.services.eval_tasks.configuration import update_task_configuration
from tracer.services.eval_tasks.sampling.policy import (
    ATTRIBUTE_SEMANTICS,
    OVERFLOW_V1,
    InvalidSamplingPolicy,
    policy_task_filters,
    validate_live_filter_sources,
    validate_policy,
)
from tracer.services.eval_tasks.sampling.semantics import resolve_policy_update
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)
from tracer.services.user_filter_capabilities import is_native_user_id_filter

EVAL_TASK_USAGE_DEFAULT_PAGE_SIZE = settings.EVAL_TASK_USAGE_DEFAULT_PAGE_SIZE
EVAL_TASK_USAGE_MAX_PAGE_SIZE = settings.EVAL_TASK_USAGE_MAX_PAGE_SIZE
EVAL_TASK_USAGE_MAX_PAGE = settings.EVAL_TASK_USAGE_MAX_PAGE_NUMBER
EVAL_TASK_LIST_DEFAULT_PAGE_SIZE = settings.EVAL_TASK_LIST_DEFAULT_PAGE_SIZE
EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE = (
    settings.EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE
)
EVAL_TASK_USAGE_MAX_RANGE = timedelta(days=366)
# A DST rollback can add two elapsed hours between the picker's local midnights.
EVAL_TASK_USAGE_DST_ALLOWANCE = timedelta(hours=2)

RUN_CONDITION_HELP = (
    "Evaluate a row only when another task's result for the same row meets this "
    "condition. Null evaluates every row. Not available for session tasks."
)
WEBHOOK_URL_HELP = (
    "Public HTTPS address that receives each matching span or trace result of the "
    "task, signed. Write-only; an empty string turns delivery off."
)
WEBHOOK_CONDITION_HELP = (
    "Which results are sent. Required while a webhook URL is set; null clears it."
)


def _in_sent_offset(raw, value):
    """Return ``value`` in the UTC offset its client wrote, if it wrote one.

    ``DateTimeField`` converts aware input to the server timezone, so the
    offset is read back from the raw input.
    """
    sent = parse_datetime(raw) if isinstance(raw, str) else raw
    if not isinstance(sent, datetime) or sent.utcoffset() is None:
        return value
    return value.astimezone(sent.tzinfo)


class PageSizeQuerySerializer(serializers.Serializer):
    """``page_size`` and its clamp, for endpoints that page.

    Split out from ``PaginationQuerySerializer`` so the usage contract can
    reuse the clamp without also re-declaring ``page`` — that one is owned by
    ``ExtendedPageNumberPagination``.
    """

    page_size = serializers.IntegerField(
        required=False,
        default=EVAL_TASK_USAGE_DEFAULT_PAGE_SIZE,
        min_value=1,
    )

    def validate_page_size(self, value):
        return min(value, EVAL_TASK_USAGE_MAX_PAGE_SIZE)


class EvalTaskUsageQuerySerializer(StrictInputSerializer):
    """Bounded query contract for the task usage chart and log page."""

    eval_task_id = serializers.UUIDField(required=True)
    period = serializers.ChoiceField(
        choices=("30m", "1h", "6h", "1d", "7d", "30d", "90d", "180d", "365d"),
        required=False,
        default="30d",
    )
    eval_id = serializers.UUIDField(required=False)
    page = serializers.IntegerField(
        required=False,
        default=1,
        min_value=1,
        max_value=EVAL_TASK_USAGE_MAX_PAGE,
    )
    page_size = serializers.IntegerField(
        required=False,
        default=EVAL_TASK_USAGE_DEFAULT_PAGE_SIZE,
        min_value=1,
        max_value=EVAL_TASK_USAGE_MAX_PAGE_SIZE,
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=EVAL_TASK_USAGE_MAX_PAGE_SIZE,
        help_text="Legacy alias for page_size.",
    )
    eval_aggregation = serializers.BooleanField(required=False, default=False)
    span_aggregation = serializers.BooleanField(required=False, default=False)
    include_summary = serializers.BooleanField(required=False, default=True)
    start_date = serializers.DateTimeField(required=False)
    end_date = serializers.DateTimeField(required=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        start_date = attrs.get("start_date")
        end_date = attrs.get("end_date")
        is_aggregation = attrs["eval_aggregation"] or attrs["span_aggregation"]
        if not is_aggregation and (start_date is None) != (end_date is None):
            raise serializers.ValidationError(
                "start_date and end_date must be provided together."
            )
        if start_date is not None and end_date is not None and start_date >= end_date:
            raise serializers.ValidationError("start_date must be before end_date.")
        if (
            start_date is not None
            and end_date is not None
            and not self._within_max_range(start_date, end_date)
        ):
            raise serializers.ValidationError(
                "Evaluation usage date range cannot exceed 366 days."
            )
        legacy_limit = attrs.pop("limit", None)
        if legacy_limit is not None:
            if "page_size" in self.initial_data:
                raise serializers.ValidationError(
                    "Use either page_size or its legacy limit alias, not both."
                )
            attrs["page_size"] = legacy_limit
        return attrs

    def _within_max_range(self, start_date, end_date):
        """Whether ``[start_date, end_date)`` covers at most 366 calendar dates.

        Each bound's date is read in the UTC offset it was sent with, so a pick
        of 366 local dates passes whatever the offsets of its endpoints. Bounds
        sent in one offset (the web app sends both in UTC) cannot show a clock
        change between the picker's local midnights, so those also pass when
        the elapsed time fits 366 days plus the clock-change allowance.
        """
        local_start = _in_sent_offset(self.initial_data.get("start_date"), start_date)
        local_end = _in_sent_offset(self.initial_data.get("end_date"), end_date)
        last_date = (local_end - timedelta(microseconds=1)).date()
        calendar_dates = (last_date - local_start.date()).days + 1
        if calendar_dates <= EVAL_TASK_USAGE_MAX_RANGE.days:
            return True
        return (
            local_start.utcoffset() == local_end.utcoffset()
            and end_date - start_date
            <= EVAL_TASK_USAGE_MAX_RANGE + EVAL_TASK_USAGE_DST_ALLOWANCE
        )


class EvalTaskUsageStatsSerializer(serializers.Serializer):
    total_runs = serializers.IntegerField(min_value=0)
    runs_period = serializers.IntegerField(min_value=0)
    success_count = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Deprecated compatibility field. Usage counts only successful "
            "runs, so this always equals runs_period."
        ),
    )
    error_count = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Deprecated compatibility field. Usage counts only successful "
            "runs, so this is always 0; failed runs stay in the task logs."
        ),
    )
    pass_rate = serializers.FloatField(
        min_value=0,
        max_value=100,
        help_text=(
            "Deprecated compatibility field. Usage counts only successful "
            "runs, so this is 100 when runs_period is above 0, otherwise 0."
        ),
    )
    total_runs_is_lower_bound = serializers.BooleanField(required=False)
    runs_period_is_lower_bound = serializers.BooleanField(required=False)


class EvalTaskUsageEvalSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    output_type = serializers.CharField()
    template_id = serializers.UUIDField(allow_null=True)
    model = serializers.CharField(allow_null=True, allow_blank=True)


class EvalTaskUsageChartPointSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField()
    calls = serializers.IntegerField(min_value=0)
    pass_count = serializers.IntegerField(min_value=0)
    fail_count = serializers.IntegerField(min_value=0)
    avg_score = serializers.FloatField(allow_null=True)
    avg_latency_ms = serializers.FloatField(min_value=0)


class EvalTaskUsageLogDetailSerializer(serializers.Serializer):
    detail_complete = serializers.BooleanField()
    omitted_fields = serializers.ListField(child=serializers.CharField())
    eval_name = serializers.CharField(allow_null=True, allow_blank=True)
    model = serializers.CharField(allow_null=True, allow_blank=True)
    warnings = JsonValueField()
    output_type = serializers.CharField(allow_null=True, allow_blank=True)
    target_type = serializers.CharField(allow_null=True, allow_blank=True)
    span_name = serializers.CharField(allow_null=True, allow_blank=True)
    span_id = serializers.CharField(allow_null=True, allow_blank=True)
    trace_id = serializers.CharField(allow_null=True, allow_blank=True)
    session_id = serializers.CharField(allow_null=True, allow_blank=True)
    session_name = serializers.CharField(allow_null=True, allow_blank=True)
    output_bool = serializers.BooleanField(allow_null=True)
    output_float = serializers.FloatField(allow_null=True)
    output_str = serializers.CharField(allow_null=True, allow_blank=True)
    results_explanation = JsonValueField(allow_null=True)
    error_message = serializers.CharField(allow_null=True, allow_blank=True)
    input_variables = JsonValueField()
    # Sent only while EVAL_RAN_ON_LABEL_ENABLED is on.
    ran_on_label = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )


class EvalTaskUsageLogSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    input = serializers.CharField(allow_blank=True)
    result = serializers.CharField(allow_blank=True)
    score = serializers.FloatField(allow_null=True)
    reason = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(choices=("success", "error"))
    source = serializers.CharField()
    warnings = JsonValueField()
    created_at = serializers.DateTimeField()
    span_id = serializers.CharField(allow_null=True, allow_blank=True)
    trace_id = serializers.CharField(allow_null=True, allow_blank=True)
    session_id = serializers.CharField(allow_null=True, allow_blank=True)
    eval_id = serializers.UUIDField(allow_null=True)
    eval_name = serializers.CharField(allow_null=True, allow_blank=True)
    model = serializers.CharField(allow_null=True, allow_blank=True)
    detail = EvalTaskUsageLogDetailSerializer()


class EvalTaskUsageLogsSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    results = EvalTaskUsageLogSerializer(many=True)
    total_pages = serializers.IntegerField(min_value=0)
    current_page = serializers.IntegerField(min_value=1)
    has_more = serializers.BooleanField(required=False)
    count_is_lower_bound = serializers.BooleanField(required=False)
    page_limit_reached = serializers.BooleanField(required=False)


class EvalTaskUsageAggregationMetadataSerializer(serializers.Serializer):
    query_complete = serializers.BooleanField()
    sampled = serializers.BooleanField()
    error = serializers.ChoiceField(choices=("sample_limit",), allow_null=True)
    provenance = serializers.CharField()
    row_limit = serializers.IntegerField(min_value=1)
    rows_scanned = serializers.IntegerField(min_value=0)
    rows_matched = serializers.IntegerField(min_value=0)


class EvalTaskUsageResultSerializer(serializers.Serializer):
    eval_task_id = serializers.UUIDField()
    stats = EvalTaskUsageStatsSerializer(required=False)
    evals = EvalTaskUsageEvalSerializer(many=True, required=False)
    chart = EvalTaskUsageChartPointSerializer(many=True, required=False)
    logs = EvalTaskUsageLogsSerializer(required=False)
    period_requested = serializers.CharField(required=False)
    period_used = serializers.CharField(required=False)
    eval_aggregation = JsonValueField(required=False)
    span_aggregation = JsonValueField(required=False)
    aggregation_metadata = EvalTaskUsageAggregationMetadataSerializer(required=False)
    query_complete = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=("complete", "sampled"), required=False
    )
    query_sampled = serializers.BooleanField(required=False)
    error = serializers.ChoiceField(choices=("sample_limit",), required=False)
    provenance = serializers.CharField(required=False)


class EvalTaskUsageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalTaskUsageResultSerializer()


class EvalTaskDetailsQuerySerializer(serializers.Serializer):
    # Not strict: clients (and browsers) add cache-busting query parameters
    # to this GET; unknown keys are ignored, eval_id must still be a UUID.
    eval_id = serializers.UUIDField(required=True)


class EvalTaskDetailsEvalSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True, allow_blank=True)
    template_id = serializers.UUIDField(allow_null=True)
    templateId = serializers.UUIDField(allow_null=True)
    mapping = serializers.DictField(child=JsonValueField())
    model = serializers.CharField(allow_null=True, allow_blank=True)
    config = serializers.DictField(child=JsonValueField())
    error_localizer = serializers.BooleanField()
    evalType = serializers.CharField(allow_null=True, allow_blank=True)
    templateType = serializers.CharField(allow_null=True, allow_blank=True)
    outputType = serializers.CharField(allow_null=True, allow_blank=True)
    pinned_version = serializers.UUIDField(
        allow_null=True,
        required=False,
        help_text="The evaluator version runs use; null is its default version.",
    )
    pinned_version_number = serializers.IntegerField(allow_null=True, required=False)


class EvalTaskDetailsSamplingPolicySerializer(SamplingPolicySerializer):
    class Meta:
        # A separate response definition keeps request policy schemas strict.
        swagger_schema_fields = {"x-nullable": True}


class EvalTaskDetailsResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True, allow_blank=True)
    project_id = serializers.UUIDField()
    project_name = serializers.CharField(allow_null=True, allow_blank=True)
    status = serializers.ChoiceField(
        choices=[*EvalTaskStatus.choices, ("", "")], allow_null=True, allow_blank=True
    )
    failure_reason = serializers.CharField(allow_null=True, required=False)
    filters_applied = eval_task_filters_field(allow_null=True)
    created_at = serializers.DateTimeField()
    evals_applied = EvalTaskDetailsEvalSerializer(many=True)
    spans_limit = serializers.IntegerField(allow_null=True)
    sampling_rate = serializers.FloatField(allow_null=True)
    sampling_policy = EvalTaskDetailsSamplingPolicySerializer(allow_null=True)
    last_run = serializers.DateTimeField(allow_null=True)
    run_type = serializers.ChoiceField(
        choices=[*RunType.choices, ("", "")], allow_null=True, allow_blank=True
    )
    row_type = serializers.ChoiceField(choices=RowType.choices)
    # Always sent; null when the task has no weekly limit.
    weekly_spend_limit_usd = serializers.DecimalField(
        max_digits=18, decimal_places=6, allow_null=True, required=True
    )
    spend_limit_reached = serializers.BooleanField(
        required=False, help_text="Whether the limit holds new evaluations back now."
    )
    spend_limit_reason = serializers.ChoiceField(
        choices=("limit_reached", "spend_unknown"),
        allow_null=True,
        required=False,
        help_text="Why new evaluations are held back; null when they are not.",
    )
    spend_limit_holds_rows = serializers.BooleanField(
        required=False,
        help_text="Whether the limit left rows of this task unevaluated.",
    )
    run_condition = RunConditionSerializer(allow_null=True, required=False)
    webhook_configured = serializers.BooleanField(
        required=False,
        help_text="Whether a result webhook is set. Its URL is never returned.",
    )
    webhook_condition = WebhookConditionSerializer(allow_null=True, required=False)
    webhook_signing_secret = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "The key that signs the task's deliveries: X-FutureAGI-Signature is "
            '"v1=" and the hex HMAC-SHA256 of X-FutureAGI-Timestamp, a dot and '
            "the request body. Null without a webhook, or without edit access."
        ),
    )


class EvalTaskDetailsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalTaskDetailsResultSerializer()


class EvalTaskLogsErrorGroupSerializer(serializers.Serializer):
    normalized = serializers.CharField()
    count = serializers.IntegerField()
    sample = serializers.CharField(allow_blank=True)


class EvalTaskLogsWarningGroupSerializer(serializers.Serializer):
    type = serializers.CharField()
    empty_keys = serializers.ListField(child=serializers.CharField(allow_blank=True))
    filled_keys = serializers.ListField(child=serializers.CharField(allow_blank=True))
    message = serializers.CharField(allow_blank=True)
    count = serializers.IntegerField()


class EvalTaskLogsResultSerializer(serializers.Serializer):
    start_time = serializers.DateTimeField(allow_null=True)
    end_time = serializers.DateTimeField(allow_null=True)
    status = serializers.CharField(allow_null=True, allow_blank=True)
    failure_reason = serializers.CharField(allow_null=True, required=False)
    run_type = serializers.CharField(allow_null=True, allow_blank=True)
    errors_count = serializers.IntegerField()
    success_count = serializers.IntegerField()
    skipped_count = serializers.IntegerField()
    warnings_count = serializers.IntegerField()
    total_count = serializers.IntegerField()
    target_count = serializers.IntegerField()
    # True when a continuous task's counts cover only its newest
    # ``counts_row_limit`` entries rather than its whole history.
    counts_sampled = serializers.BooleanField()
    counts_row_limit = serializers.IntegerField(min_value=1)
    error_groups = EvalTaskLogsErrorGroupSerializer(many=True)
    warning_groups = EvalTaskLogsWarningGroupSerializer(many=True)
    error_groups_truncated = serializers.BooleanField()
    warning_groups_truncated = serializers.BooleanField()
    row_type = serializers.CharField()


class EvalTaskLogsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalTaskLogsResultSerializer()


class PaginationQuerySerializer(PageSizeQuerySerializer):
    """Shared query-params validator for eval-log endpoints."""

    page = serializers.IntegerField(required=False, default=0, min_value=0)


class EvalTaskListQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=False)
    name = serializers.CharField(required=False, allow_blank=True)
    filters = filter_list_query_param_field(required=False, default=list)
    sort_params = SortParamListQueryParamField(required=False, default=list)
    page_number = serializers.IntegerField(required=False, default=0, min_value=0)
    page_size = serializers.IntegerField(
        required=False,
        default=EVAL_TASK_LIST_DEFAULT_PAGE_SIZE,
        min_value=1,
        max_value=settings.INTERACTIVE_READ_DEFAULT_MAX_PAGE_SIZE,
    )


class EvalTaskListWithProjectNameQuerySerializer(EvalTaskListQuerySerializer):
    page_size = serializers.IntegerField(
        required=False,
        default=EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE,
        min_value=1,
        max_value=settings.INTERACTIVE_READ_DEFAULT_MAX_PAGE_SIZE,
    )


class EvalTaskIdQuerySerializer(StrictInputSerializer):
    eval_task_id = serializers.UUIDField(required=True)


class EvalTaskResumeQuerySerializer(EvalTaskIdQuerySerializer):
    from_now = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "For a continuous task: go on with what arrives from now on. What "
            "came while it was stopped, and what it had not answered before, "
            "stays unanswered and costs nothing. Without it a resumed task "
            "answers those too."
        ),
    )


class EvalTaskDeleteRequestSerializer(StrictInputSerializer):
    eval_task_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
    )


class EvalTaskCreateResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    matched_status = serializers.ChoiceField(
        choices=EvalTaskStatus.choices,
        required=False,
        allow_null=True,
        help_text=(
            "Set only when reuse_existing handed back a matching live task "
            "instead of saving one: that task's status."
        ),
    )


class EvalTaskCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalTaskCreateResultSerializer()


class EvalTaskMessageResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class EvalTaskMessageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalTaskMessageResultSerializer()


class EvalTaskUpdateResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    edit_type = serializers.ChoiceField(
        choices=[("edit_rerun", "edit_rerun"), ("fresh_run", "fresh_run")]
    )
    task_id = serializers.UUIDField()


class EvalTaskUpdateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalTaskUpdateResultSerializer()


def _reject_empty_user_selection(filters):
    """A User ID filter that must match a user but names none is refused: read
    as the Sessions view reads it, it would match every row."""

    if not isinstance(filters, dict):
        return
    for key in ("filters", "span_attributes_filters"):
        for item in filters.get(key) or []:
            if not isinstance(item, dict) or not is_native_user_id_filter(item):
                continue
            config = item.get("filter_config") or {}
            if (config.get("filter_op") or "in") not in ("in", "equals"):
                continue
            values = config.get("filter_value")
            values = values if isinstance(values, list) else [values]
            if all(value in (None, "") for value in values):
                raise serializers.ValidationError(
                    "A User ID filter needs at least one user."
                )


class EvalTaskSerializer(serializers.ModelSerializer):
    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.all(), many=False
    )
    # Primary: a task is usually created right after its eval configs, and
    # a replica that has not applied them yet would reject their ids.
    evals = serializers.PrimaryKeyRelatedField(
        queryset=CustomEvalConfig.objects.using("default"), many=True
    )
    name = serializers.CharField(min_length=1, max_length=255)
    sampling_rate = serializers.FloatField(min_value=1.0, max_value=100.0)
    sampling_policy = SamplingPolicySerializer(required=False, allow_null=True)
    weekly_spend_limit_usd = serializers.DecimalField(
        max_digits=18,
        decimal_places=6,
        min_value=0,
        required=False,
        allow_null=True,
        help_text=(
            "Soft weekly spend limit in USD: new evaluation runs stop once recorded "
            "spend reaches this limit. Runs already in progress finish and can take "
            "spend past it. Null means no limit. Resets Monday 00:00 UTC."
        ),
    )
    run_condition = RunConditionSerializer(
        required=False, allow_null=True, help_text=RUN_CONDITION_HELP
    )
    webhook_url = WebhookURLField(
        required=False,
        allow_blank=True,
        max_length=2048,
        write_only=True,
        help_text=WEBHOOK_URL_HELP,
    )
    webhook_condition = WebhookConditionSerializer(
        required=False, allow_null=True, help_text=WEBHOOK_CONDITION_HELP
    )
    spans_limit = serializers.IntegerField(
        min_value=1, max_value=1000000, required=False, allow_null=True
    )
    run_type = serializers.ChoiceField(choices=RunType.choices)
    row_type = serializers.ChoiceField(
        choices=RowType.choices,
        required=False,
        default=RowType.SPANS,
    )
    failure_reason = serializers.CharField(
        source="visible_failure_reason", read_only=True, allow_null=True
    )
    # Progress block so the UI can render an "X of Y complete" bar while a
    # historical task is draining. Not persisted — computed on read from the
    # task's entry status counts. ``None`` for continuous tasks, which run
    # indefinitely and don't have a meaningful "expected" total.
    progress = serializers.SerializerMethodField()
    filters = eval_task_filters_field(required=False, allow_null=True, default=dict)
    # Create only, never stored: hand back a live task with the same row type,
    # evaluators, filters and sampling instead of saving a second one.
    reuse_existing = serializers.BooleanField(required=False, write_only=True)
    webhook_configured = serializers.SerializerMethodField()

    def get_fields(self):
        fields = super().get_fields()
        # The task view resolves project and evaluator ids in the caller's
        # scope. The contract checks, the create and the edits all pass the
        # view here, so an id outside that scope is answered exactly like an
        # unknown id.
        view = self.context.get("view")
        scope_relations = getattr(view, "scope_eval_task_relations", None)
        if scope_relations is not None:
            scope_relations(fields)
            return fields
        # Without the view there is no caller scope, so no project or
        # evaluator id resolves. Reading a saved task does not use these
        # querysets, and neither does a partial edit that omits both fields.
        if "project" in fields:
            project = cast(serializers.PrimaryKeyRelatedField, fields["project"])
            project.queryset = Project.objects.none()
        if "evals" in fields:
            # many=True validates through the child, not ManyRelatedField itself.
            evals = cast(serializers.ManyRelatedField, fields["evals"])
            evals.child_relation.queryset = CustomEvalConfig.objects.none()
        return fields

    def validate_filters(self, value):
        """Never persist a client-selected principal for user-relative filters."""

        _reject_empty_user_selection(value)
        request = self.context.get("request")
        try:
            return bind_request_my_annotations_principal(request, value)
        except FilterPrincipalContextError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    class Meta:
        model = EvalTask
        fields = [
            "id",
            "project",
            "name",
            "filters",
            "sampling_rate",
            "sampling_policy",
            "weekly_spend_limit_usd",
            "run_condition",
            "webhook_url",
            "webhook_condition",
            "last_run",
            "spans_limit",
            "run_type",
            "row_type",
            "status",
            "failure_reason",
            "start_time",
            "end_time",
            "created_at",
            "updated_at",
            "evals_details",
            "evals",
            "failed_spans",
            "progress",
            "reuse_existing",
            "webhook_configured",
        ]
        read_only_fields = ["start_time", "end_time"]

    def create(self, validated_data):
        # Lifecycle timestamps are server-owned. A new continuous task's
        # coverage floor is its creation time; a client start_time would
        # backfill history from before the task existed, or skip arrivals
        # until a future time.
        validated_data.pop("start_time", None)
        validated_data.pop("end_time", None)
        validated_data.pop("reuse_existing", None)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        validated_data.pop("reuse_existing", None)
        return update_task_configuration(instance, validated_data)

    def get_webhook_configured(self, obj) -> bool:
        return bool(obj.webhook_url)

    def get_progress(self, obj):
        if obj.run_type != RunType.HISTORICAL:
            return None
        from tracer.selectors.eval_tasks.progress import (
            count_by_status,
            progress_block,
        )

        # The arithmetic lives in the selector because the root list route
        # answers the same question from its own batched query; see
        # ``progress_block`` for why skipped is counted apart.
        return progress_block(count_by_status(obj))

    def validate_evals(self, value):
        if not value:
            raise serializers.ValidationError("At least one eval config is required.")
        return value

    def validate(self, attrs):
        try:
            if self.context.get("sampling_edit_preflight"):
                # The contract decorator validates without the stored instance.
                # Check the union of valid wire policies here; the scoped
                # instance serializer below is authoritative before any save.
                policy = attrs.get("sampling_policy")
                if policy is not None:
                    row_type = attrs.get("row_type", RowType.SPANS)
                    contact = getattr(
                        attrs.get("project"), "sampling_contact_attribute", ""
                    )
                    try:
                        attrs["sampling_policy"] = validate_policy(
                            policy,
                            row_type=row_type,
                            contact_attribute=contact,
                        )
                    except InvalidSamplingPolicy:
                        if ATTRIBUTE_SEMANTICS in policy or not policy.get(
                            "cell_quotas"
                        ):
                            raise
                        # A quota copied from a marked task may contain [1,null].
                        attrs["sampling_policy"] = validate_policy(
                            {**policy, ATTRIBUTE_SEMANTICS: OVERFLOW_V1},
                            row_type=row_type,
                            contact_attribute=contact,
                        )
            else:
                resolve_policy_update(self.instance, attrs)
        except InvalidSamplingPolicy as exc:
            raise serializers.ValidationError({"sampling_policy": str(exc)}) from exc
        run_type = attrs.get("run_type")
        spans_limit = attrs.get("spans_limit")
        has_policy = attrs.get(
            "sampling_policy", getattr(self.instance, "sampling_policy", None)
        )
        if (
            "sampling_policy" in attrs
            and not has_policy
            and getattr(self.instance, "run_type", None) == RunType.HISTORICAL
            and not attrs.get(
                "spans_limit", getattr(self.instance, "spans_limit", None)
            )
        ):
            raise serializers.ValidationError(
                {"spans_limit": "Set a row limit before disabling the sampling policy."}
            )
        if has_policy:
            # The policy window is the only event-time range of a policy task:
            # drop the task form's hidden date window instead of intersecting.
            stored_filters = getattr(self.instance, "filters", None) or {}
            current_filters = attrs.get("filters", stored_filters)
            try:
                clean_filters = policy_task_filters(current_filters)
            except InvalidSamplingPolicy as exc:
                raise serializers.ValidationError({"filters": str(exc)}) from exc
            if "filters" in attrs or clean_filters != stored_filters:
                attrs["filters"] = clean_filters
        if (
            has_policy
            and has_policy.get("mode", "closed") == "live"
            and attrs.get("run_type", getattr(self.instance, "run_type", None))
            != RunType.CONTINUOUS
        ):
            raise serializers.ValidationError(
                {
                    "sampling_policy": "Live percentage policies require a continuous task."
                }
            )
        try:
            validate_live_filter_sources(
                has_policy, attrs.get("filters", getattr(self.instance, "filters", {}))
            )
        except InvalidSamplingPolicy as exc:
            raise serializers.ValidationError({"sampling_policy": str(exc)}) from exc
        if has_policy:
            project = attrs.get("project") or getattr(self.instance, "project", None)
            evals = attrs.get("evals")
            if evals is None and self.instance is not None:
                evals = self.instance.evals.all()
            if project is not None and any(
                config.project_id != project.id for config in (evals or [])
            ):
                raise serializers.ValidationError(
                    {"evals": "Evaluators must belong to the sampling task project."}
                )
        if run_type == RunType.HISTORICAL and not spans_limit and not has_policy:
            raise serializers.ValidationError(
                {"spans_limit": "spans_limit is required for historical runs."}
            )
        if run_type == RunType.CONTINUOUS:
            attrs.pop("spans_limit", None)
        if not self.context.get("sampling_edit_preflight"):
            # The preflight has no stored task to check these against; the
            # scoped instance serializer checks them before any save.
            preserved = self.context.get("preserved_eval_ids") or ()
            if "evals" in attrs and preserved:
                preserved_configs = list(
                    CustomEvalConfig.objects.using("default").filter(id__in=preserved)
                )
                check_attrs = {**attrs, "evals": [*attrs["evals"], *preserved_configs]}
            else:
                check_attrs = attrs
            if any(
                key in attrs
                for key in ("run_condition", "evals", "project", "row_type")
            ):
                validate_run_condition(check_attrs, instance=self.instance)
            if any(
                key in attrs
                for key in (
                    "webhook_url",
                    "webhook_condition",
                    "evals",
                    "project",
                    "row_type",
                )
            ):
                validate_task_webhook(check_attrs, instance=self.instance)
        return attrs


class EvalTaskLoggerSerializer(serializers.ModelSerializer):
    eval_task = serializers.PrimaryKeyRelatedField(
        queryset=EvalTask.objects.all(), many=False
    )

    class Meta:
        model = EvalTaskLogger
        fields = ["id", "eval_task", "status", "errors"]


class EvalConfigUpdateItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    eval_template = serializers.UUIDField(required=False)
    name = serializers.CharField(required=False)
    model = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    mapping = serializers.DictField(required=False)
    config = serializers.DictField(required=False)
    error_localizer = serializers.BooleanField(required=False)
    pinned_version = serializers.UUIDField(required=False, allow_null=True)


class EditEvalTaskSerializer(serializers.Serializer):
    sampling_policy = SamplingPolicySerializer(required=False, allow_null=True)
    weekly_spend_limit_usd = serializers.DecimalField(
        max_digits=18,
        decimal_places=6,
        min_value=0,
        required=False,
        allow_null=True,
        help_text=(
            "Soft weekly spend limit in USD: new evaluation runs stop once recorded "
            "spend reaches this limit. Runs already in progress finish and can take "
            "spend past it. Null means no limit. Resets Monday 00:00 UTC."
        ),
    )
    run_condition = RunConditionSerializer(
        required=False, allow_null=True, help_text=RUN_CONDITION_HELP
    )
    webhook_url = WebhookURLField(
        required=False,
        allow_blank=True,
        max_length=2048,
        write_only=True,
        help_text=WEBHOOK_URL_HELP,
    )
    webhook_condition = WebhookConditionSerializer(
        required=False, allow_null=True, help_text=WEBHOOK_CONDITION_HELP
    )
    name = serializers.CharField(
        required=False, allow_blank=False, min_length=1, max_length=255
    )
    filters = eval_task_filters_field(required=False, allow_null=True)
    sampling_rate = serializers.FloatField(
        required=False, allow_null=True, min_value=1.0, max_value=100.0
    )
    spans_limit = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=1000000
    )
    run_type = serializers.ChoiceField(choices=RunType.choices, required=False)
    row_type = serializers.ChoiceField(choices=RowType.choices, required=False)
    status = serializers.ChoiceField(
        choices=[(tag.value, tag.name) for tag in EvalTaskStatus], required=False
    )
    evals = serializers.ListField(child=serializers.UUIDField(), required=False)
    eval_config_updates = EvalConfigUpdateItemSerializer(many=True, required=False)
    edit_type = serializers.ChoiceField(
        choices=[("edit_rerun", "edit_rerun"), ("fresh_run", "fresh_run")],
        required=True,
    )

    def validate_row_type(self, value):
        raise serializers.ValidationError(
            "row_type cannot be changed after task creation. "
            "Create a new evaluation task with the desired row_type instead."
        )

    def validate_filters(self, value):
        _reject_empty_user_selection(value)
        return value

    def validate_evals(self, value):
        # The view checks each id in the caller's scope and against the task's
        # project, and answers every id it cannot use with one message.
        if not value:
            raise serializers.ValidationError("At least one eval config is required.")
        return value


class EvalTaskUpdateRequestSerializer(EditEvalTaskSerializer):
    eval_task_id = serializers.UUIDField(required=True)
