"""The agent runs API: a page of runs, and one run with its breakdowns."""

from rest_framework import serializers

from agentcc.services.agent_runs import DEFAULT_ORDERING, DEFAULT_PERIOD, ORDERINGS

_LONGEST_PERIOD_DAYS = 3650


def _leaves_room_for_the_period(value):
    # The start of the period is counted back from this time, and there is no
    # date before year 1.
    if value.year <= 1 + _LONGEST_PERIOD_DAYS // 365:
        raise serializers.ValidationError("Choose a later date.")


class AgentRunListQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(
        required=False, min_value=1, help_text="Runs per page."
    )
    as_of = serializers.DateTimeField(
        required=False,
        validators=[_leaves_room_for_the_period],
        help_text=(
            "The list as it was stored at this time; now by default. Send the "
            "as_of of the first answer with the next pages: a run that goes on "
            "working then keeps its place in the list."
        ),
    )
    days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=_LONGEST_PERIOD_DAYS,
        default=DEFAULT_PERIOD.days,
        help_text="Length of the period up to its end, without a started_after.",
    )
    started_after = serializers.DateTimeField(
        required=False, help_text="Start of the period."
    )
    started_before = serializers.DateTimeField(
        required=False,
        validators=[_leaves_room_for_the_period],
        help_text="End of the period; as_of by default.",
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
    as_of = serializers.DateTimeField(
        help_text="When the list was read; send it back with the next pages."
    )
    total_pages = serializers.IntegerField(required=False)
    current_page = serializers.IntegerField(required=False)


class AgentRunSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentRunSummarySerializer()
