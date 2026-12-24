"""The agent runs API: a page of runs, and one run with its breakdowns."""

from rest_framework import serializers

from agentcc.services.agent_runs import DEFAULT_ORDERING, DEFAULT_PERIOD, ORDERINGS


class AgentRunListQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(
        required=False, min_value=1, help_text="Runs per page."
    )
    started_after = serializers.DateTimeField(
        required=False,
        help_text=(
            f"Start of the period; {DEFAULT_PERIOD.days} days before its end by "
            "default."
        ),
    )
    started_before = serializers.DateTimeField(
        required=False, help_text="End of the period; now by default."
    )
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Text in a run's id, agent, workflow, steps or models.",
    )
    ordering = serializers.ChoiceField(
        choices=ORDERINGS, required=False, default=DEFAULT_ORDERING
    )


class AgentRunSummaryQuerySerializer(serializers.Serializer):
    run_id = serializers.CharField()


class _TotalsSerializer(serializers.Serializer):
    request_count = serializers.IntegerField()
    error_count = serializers.IntegerField(
        help_text="Failed requests. A request its caller stopped is not one."
    )
    unpriced_request_count = serializers.IntegerField(
        help_text="Requests without a known price; total_cost leaves them out."
    )
    total_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=6,
        allow_null=True,
        help_text="Null when no request has a known price.",
    )
    total_tokens = serializers.IntegerField()
    total_latency_ms = serializers.IntegerField()
    first_request_at = serializers.DateTimeField(allow_null=True)
    last_request_at = serializers.DateTimeField(allow_null=True)
    duration_ms = serializers.IntegerField(
        help_text="From the first request's start to the last one's end."
    )


class AgentRunSerializer(_TotalsSerializer):
    run_id = serializers.CharField()
    agent_id = serializers.CharField(allow_blank=True)
    workflow = serializers.CharField(allow_blank=True)
    env = serializers.CharField(allow_blank=True)
    framework = serializers.CharField(allow_blank=True)
    parent_run_id = serializers.CharField(allow_blank=True)
    root_run_id = serializers.CharField(allow_blank=True)
    steps = serializers.ListField(child=serializers.CharField())
    models = serializers.ListField(child=serializers.CharField())


class AgentRunGroupSerializer(_TotalsSerializer):
    key = serializers.CharField(
        allow_blank=True, help_text="The step or model; empty when not set."
    )


class AgentRunSummarySerializer(AgentRunSerializer):
    by_step = AgentRunGroupSerializer(many=True)
    by_model = AgentRunGroupSerializer(many=True)


class AgentRunPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    results = AgentRunSerializer(many=True)
    total_pages = serializers.IntegerField(required=False)
    current_page = serializers.IntegerField(required=False)


class AgentRunSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentRunSummarySerializer()
