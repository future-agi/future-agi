from rest_framework import serializers


class RunSummaryQuerySerializer(serializers.Serializer):
    class Meta:
        ref_name = "TracerRunSummaryQuery"

    window = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        help_text="Rolling window ending now: 24h (default), 7d or 30d.",
    )


class RunSummaryBatchQuerySerializer(RunSummaryQuerySerializer):
    class Meta:
        ref_name = "TracerRunSummaryBatchQuery"

    project_ids = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Comma-separated project ids, at most 50. Ids outside the caller's "
            "scope are omitted from the items."
        ),
    )


class RunSummaryLatencySerializer(serializers.Serializer):
    class Meta:
        ref_name = "TracerRunSummaryLatency"

    p50 = serializers.FloatField(allow_null=True)
    p95 = serializers.FloatField(allow_null=True)


class RunSummaryCostSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TracerRunSummaryCost"

    estimated_usd = serializers.FloatField()
    source = serializers.ChoiceField(choices=["traces"])  # type: ignore[assignment]  # shadows Field.source


class RunSummarySerializer(serializers.Serializer):
    class Meta:
        ref_name = "TracerRunSummary"

    project_id = serializers.UUIDField()
    window = serializers.ChoiceField(choices=["24h", "7d", "30d"])
    window_start = serializers.DateTimeField()
    window_end = serializers.DateTimeField()
    runs = serializers.IntegerField(min_value=0)
    errors = serializers.IntegerField(min_value=0)  # type: ignore[assignment]  # shadows Serializer.errors
    error_rate = serializers.FloatField(min_value=0, max_value=1, allow_null=True)
    latency_ms = RunSummaryLatencySerializer(allow_null=True)
    cost = RunSummaryCostSerializer(allow_null=True)
    last_run_at = serializers.DateTimeField(allow_null=True)


class RunSummaryResponseSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TracerRunSummaryResponse"

    status = serializers.BooleanField(default=True)
    result = RunSummarySerializer()


class RunSummaryBatchResultSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TracerRunSummaryBatchResult"

    window = serializers.ChoiceField(choices=["24h", "7d", "30d"])
    items = RunSummarySerializer(many=True)


class RunSummaryBatchResponseSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TracerRunSummaryBatchResponse"

    status = serializers.BooleanField(default=True)
    result = RunSummaryBatchResultSerializer()
