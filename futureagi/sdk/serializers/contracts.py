from rest_framework import serializers

from sdk.serializers.analytics import (
    AnalyticsResponseSerializer,
    CallMetricsSerializer,
    CallRunDetailSerializer,
    ExecutionMetricsSerializer,
    ExecutionRunsSerializer,
)
from sdk.serializers.evaluations import ConfigureEvaluationsSerializer


class SDKErrorResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    message = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    errors = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
    )


class SDKEvaluationDenialResponseSerializer(SDKErrorResponseSerializer):
    """Usage refusal; completed_results must not be rerun after a batch denial."""

    code = serializers.CharField()
    error_code = serializers.CharField(required=False, allow_blank=True)
    dimension = serializers.CharField(required=False, allow_blank=True)
    current_usage = serializers.FloatField(required=False)
    limit = serializers.FloatField(required=False)
    upgrade_cta = serializers.JSONField(required=False)
    completed_results = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    failed_index = serializers.IntegerField(required=False, min_value=0)
    window = serializers.CharField(required=False, allow_blank=True)
    reset_at = serializers.DateTimeField(required=False)


class SDKEvaluationFailedResponseSerializer(SDKErrorResponseSerializer):
    """An evaluation that could not be graded; a batch stops at that item."""

    code = serializers.CharField(required=False, allow_blank=True)
    completed_results = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    failed_index = serializers.IntegerField(required=False, min_value=0)


class SDKEvaluationServerErrorResponseSerializer(SDKErrorResponseSerializer):
    """An unexpected server failure; a stopped batch keeps its earlier results."""

    code = serializers.CharField(required=False, allow_blank=True)
    completed_results = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    failed_index = serializers.IntegerField(required=False, min_value=0)


class ConfigureEvaluationsRequestSerializer(serializers.Serializer):
    eval_config = ConfigureEvaluationsSerializer()
    platform = serializers.CharField()
    custom_eval_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )

    class Meta:
        ref_name = "SDKConfigureEvaluationsRequest"
        # The view forwards undeclared JSON values from request.data as provider
        # credentials (including scalar strings); they are not object-only.
        # Swagger UI shows nothing for additionalProperties: true, so the
        # description is what tells SDK users where the credentials go.
        swagger_schema_fields = {
            "description": (
                "Provider credential fields go at the top level of this request, "
                "next to eval_config and platform. The langfuse platform requires "
                "non-empty langfuse_secret_key, langfuse_public_key and "
                "langfuse_host. Every undeclared top-level field is stored as a "
                "credential."
            ),
            "additional_properties": True,
        }


class SDKMessageResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class SDKConfigureEvaluationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKMessageResultSerializer()


class SDKStandaloneEvalInputSerializer(serializers.Serializer):
    input = serializers.CharField(required=False, allow_blank=True)
    max_tokens = serializers.IntegerField(required=False, min_value=1)

    class Meta:
        ref_name = "SDKStandaloneEvalInput"
        # DRF ignores undeclared nested input fields regardless of JSON type.
        # Keep their existing acceptance without claiming object-only values.
        swagger_schema_fields = {
            "description": (
                "One evaluation input. Only input and max_tokens are read; extra "
                "fields of any JSON type in this object are accepted and ignored."
            ),
            "additional_properties": True,
        }


class SDKStandaloneEvalRequestSerializer(serializers.Serializer):
    inputs = SDKStandaloneEvalInputSerializer(many=True)
    config = serializers.DictField()
    protect_flash = serializers.BooleanField(required=False, default=False)


class SDKStandaloneEvalV2RequestSerializer(serializers.Serializer):
    eval_name = serializers.CharField()
    inputs = serializers.DictField()
    model = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    span_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    custom_eval_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    trace_eval = serializers.BooleanField(required=False, default=False)
    is_async = serializers.BooleanField(required=False, default=False)
    error_localizer = serializers.BooleanField(required=False, default=False)
    config = serializers.DictField(required=False)


class SDKStandaloneEvalResultItemSerializer(serializers.Serializer):
    evaluations = serializers.ListField(child=serializers.JSONField())


class SDKStandaloneEvalResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKStandaloneEvalResultItemSerializer(many=True)


class SDKStandaloneEvalV2QuerySerializer(serializers.Serializer):
    eval_id = serializers.UUIDField()


class SDKStandaloneEvalV2ResultSerializer(serializers.Serializer):
    eval_status = serializers.CharField()
    result = serializers.JSONField()


class SDKStandaloneEvalV2ResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKStandaloneEvalV2ResultSerializer()


class SDKEvalTemplateSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True, allow_null=True)
    organization = serializers.CharField(allow_blank=True, allow_null=True)
    owner = serializers.CharField(allow_blank=True, allow_null=True)
    eval_tags = serializers.JSONField(required=False, allow_null=True)
    config = serializers.JSONField(required=False, allow_null=True)
    eval_id = serializers.CharField(allow_blank=True, allow_null=True)
    criteria = serializers.JSONField(required=False, allow_null=True)
    choices = serializers.JSONField(required=False, allow_null=True)
    multi_choice = serializers.BooleanField(required=False, allow_null=True)


class SDKEvalTemplateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKEvalTemplateSerializer()


class SDKGetEvalsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKEvalTemplateSerializer(many=True)


class SDKCICDEvaluationRunAcceptedSerializer(serializers.Serializer):
    message = serializers.CharField()
    project_name = serializers.CharField()
    version = serializers.CharField()
    evaluation_run_id = serializers.UUIDField()


class SDKCICDVerdictCheckSerializer(serializers.Serializer):
    eval_template = serializers.CharField()
    metric = serializers.ChoiceField(
        choices=("pass_rate", "average_score"), allow_null=True
    )
    value = serializers.FloatField(allow_null=True)
    min_value = serializers.FloatField(allow_null=True)
    completed_count = serializers.IntegerField()
    # Completed evaluations holding a usable result for the metric; a verdict
    # fails the eval when this is lower than completed_count.
    usable_count = serializers.IntegerField(allow_null=True)
    failed_count = serializers.IntegerField()
    baseline_value = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)
    max_regression = serializers.FloatField(allow_null=True)
    passed = serializers.BooleanField()
    reasons = serializers.ListField(child=serializers.CharField())


class SDKCICDBaselineDiffChoiceSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    baseline_value = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)


class SDKCICDBaselineDiffSerializer(serializers.Serializer):
    eval_template = serializers.CharField()
    value = serializers.FloatField(required=False, allow_null=True)
    baseline_value = serializers.FloatField(required=False, allow_null=True)
    delta = serializers.FloatField(required=False, allow_null=True)
    choices = serializers.DictField(
        child=SDKCICDBaselineDiffChoiceSerializer(), required=False
    )


class SDKCICDVerdictSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=("pass", "fail", "neutral"))
    passed = serializers.BooleanField()
    checks = SDKCICDVerdictCheckSerializer(many=True)
    baseline_version = serializers.CharField(allow_null=True)
    baseline_found = serializers.BooleanField(allow_null=True)
    baseline_diff = SDKCICDBaselineDiffSerializer(many=True, allow_null=True)


class SDKCICDEvaluationRunSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project = serializers.CharField()
    version = serializers.CharField()
    results_summary = serializers.DictField()
    # Present only for runs submitted with thresholds or a baseline_version.
    verdict = SDKCICDVerdictSerializer(required=False)


class SDKCICDEvaluationRunsResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    status = serializers.ChoiceField(choices=("processing", "completed"))
    evaluation_runs = SDKCICDEvaluationRunSummarySerializer(many=True, required=False)


class SDKCICDEvaluationRunAcceptedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKCICDEvaluationRunAcceptedSerializer()


class SDKCICDEvaluationRunsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKCICDEvaluationRunsResultSerializer()


class SDKPaginatedExecutionMetricsResultSerializer(serializers.Serializer):
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    count = serializers.IntegerField()
    results = ExecutionMetricsSerializer(many=True)


class SDKPaginatedExecutionRunsResultSerializer(serializers.Serializer):
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    count = serializers.IntegerField()
    results = ExecutionRunsSerializer(many=True)


class SDKExecutionRunsDetailResultSerializer(ExecutionRunsSerializer):
    call_results = serializers.DictField(required=False)
    eval_explanation_summary = serializers.JSONField(required=False, allow_null=True)
    eval_explanation_summary_status = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    eval_explanation_summary_requested = serializers.BooleanField(required=False)


class SDKSimulationMetricsResultSerializer(serializers.Serializer):
    call_execution_id = serializers.UUIDField(required=False)
    execution_id = serializers.UUIDField(required=False)
    status = serializers.CharField(required=False)
    duration_seconds = serializers.FloatField(required=False, allow_null=True)
    started_at = serializers.DateTimeField(required=False, allow_null=True)
    completed_at = serializers.DateTimeField(required=False, allow_null=True)
    total_calls = serializers.IntegerField(required=False)
    completed_calls = serializers.IntegerField(required=False)
    failed_calls = serializers.IntegerField(required=False)
    latency = serializers.JSONField(required=False)
    cost = serializers.JSONField(required=False)
    conversation = serializers.JSONField(required=False)
    chat_metrics = serializers.JSONField(required=False, allow_null=True)
    metrics = serializers.JSONField(required=False)
    total_pages = serializers.IntegerField(required=False)
    current_page = serializers.IntegerField(required=False)
    count = serializers.IntegerField(required=False)
    results = ExecutionMetricsSerializer(many=True, required=False)


class SDKSimulationMetricsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKSimulationMetricsResultSerializer()


class SDKSimulationRunsResultSerializer(serializers.Serializer):
    call_execution_id = serializers.UUIDField(required=False)
    execution_id = serializers.UUIDField(required=False)
    scenario_id = serializers.UUIDField(required=False)
    scenario_name = serializers.CharField(required=False, allow_blank=True)
    status = serializers.CharField(required=False)
    started_at = serializers.DateTimeField(required=False, allow_null=True)
    completed_at = serializers.DateTimeField(required=False, allow_null=True)
    duration_seconds = serializers.FloatField(required=False, allow_null=True)
    ended_reason = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    call_summary = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    total_calls = serializers.IntegerField(required=False)
    completed_calls = serializers.IntegerField(required=False)
    failed_calls = serializers.IntegerField(required=False)
    eval_outputs = serializers.JSONField(required=False)
    eval_results = serializers.ListField(child=serializers.JSONField(), required=False)
    latency = serializers.JSONField(required=False)
    cost = serializers.JSONField(required=False)
    call_results = serializers.JSONField(required=False)
    eval_explanation_summary = serializers.JSONField(required=False, allow_null=True)
    eval_explanation_summary_status = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    eval_explanation_summary_requested = serializers.BooleanField(required=False)
    total_pages = serializers.IntegerField(required=False)
    current_page = serializers.IntegerField(required=False)
    count = serializers.IntegerField(required=False)
    results = ExecutionRunsSerializer(many=True, required=False)


class SDKSimulationRunsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKSimulationRunsResultSerializer()


class SDKSimulationAnalyticsNoCompletedSerializer(serializers.Serializer):
    run_test_name = serializers.CharField()
    message = serializers.CharField()
    eval_results = serializers.ListField(child=serializers.JSONField())
    eval_averages = serializers.DictField()
    system_summary = serializers.DictField()


class SDKSimulationAnalyticsResultSerializer(serializers.Serializer):
    execution_id = serializers.UUIDField(required=False)
    run_test_name = serializers.CharField()
    status = serializers.CharField(required=False)
    message = serializers.CharField(required=False)
    eval_results = serializers.ListField(child=serializers.JSONField())
    eval_averages = serializers.JSONField()
    system_summary = serializers.JSONField()
    eval_explanation_summary = serializers.JSONField(required=False, allow_null=True)
    eval_explanation_summary_status = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    eval_explanation_summary_requested = serializers.BooleanField(required=False)


class SDKSimulationAnalyticsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SDKSimulationAnalyticsResultSerializer()


__all__ = [
    "AnalyticsResponseSerializer",
    "CallMetricsSerializer",
    "CallRunDetailSerializer",
    "ConfigureEvaluationsRequestSerializer",
    "SDKCICDEvaluationRunAcceptedResponseSerializer",
    "SDKCICDEvaluationRunsResponseSerializer",
    "SDKConfigureEvaluationsResponseSerializer",
    "SDKEvalTemplateResponseSerializer",
    "SDKErrorResponseSerializer",
    "SDKGetEvalsResponseSerializer",
    "SDKPaginatedExecutionMetricsResultSerializer",
    "SDKPaginatedExecutionRunsResultSerializer",
    "SDKSimulationAnalyticsResponseSerializer",
    "SDKSimulationMetricsResponseSerializer",
    "SDKSimulationRunsResponseSerializer",
    "SDKStandaloneEvalRequestSerializer",
    "SDKStandaloneEvalResponseSerializer",
    "SDKStandaloneEvalV2QuerySerializer",
    "SDKStandaloneEvalV2RequestSerializer",
    "SDKStandaloneEvalV2ResponseSerializer",
]
