"""Read contract for persisted voice facts consumed by Results and Matrix."""

from uuid import UUID

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer


class DatasetVoiceSummaryQuerySerializer(StrictInputSerializer):
    runs = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=19000
    )
    baseline = serializers.CharField(
        required=False, allow_blank=True, default="none", max_length=36
    )

    def validate_runs(self, value):
        parts = [part.strip() for part in value.split(",") if part.strip()]
        try:
            ids = [str(UUID(part)) for part in parts]
        except ValueError as exc:
            raise serializers.ValidationError("Enter valid run UUIDs.") from exc
        if len(ids) > 500 or len(set(ids)) != len(ids):
            raise serializers.ValidationError("Select at most 500 distinct runs.")
        return ids

    def validate_baseline(self, value):
        if value in ("", "none"):
            return None
        try:
            return str(UUID(value))
        except ValueError as exc:
            raise serializers.ValidationError(
                "Enter a valid baseline UUID or none."
            ) from exc


class VoiceSourcesSerializer(serializers.Serializer):
    recording = serializers.IntegerField()
    provider = serializers.IntegerField()


class VoiceThresholdsSerializer(serializers.Serializer):
    latency_p90_ms = serializers.IntegerField()
    kept_talking_ms = serializers.IntegerField()
    wer = serializers.FloatField()
    talk_ratio = serializers.ListField(child=serializers.FloatField())


class VoicePersonaSerializer(serializers.Serializer):
    key = serializers.CharField()
    p = serializers.IntegerField()
    label = serializers.CharField()  # type: ignore[assignment]
    short = serializers.CharField()


class VoiceShaSerializer(serializers.Serializer):
    sha = serializers.CharField()
    n = serializers.IntegerField()


class VoiceTriesSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    by_sha = VoiceShaSerializer(many=True)


class VoiceStagesSerializer(serializers.Serializer):
    stt = serializers.FloatField(allow_null=True)
    llm = serializers.FloatField(allow_null=True)
    tts = serializers.FloatField(allow_null=True)


class VoiceGapSerializer(VoiceStagesSerializer):
    ms = serializers.FloatField()
    tool = serializers.BooleanField()
    turn = serializers.IntegerField(allow_null=True)


class VoiceCostSerializer(VoiceStagesSerializer):
    total = serializers.FloatField()
    telephony = serializers.FloatField(allow_null=True)


class VoiceCallSerializer(serializers.Serializer):
    row_id = serializers.UUIDField()
    row_no = serializers.IntegerField()
    trial = serializers.IntegerField()
    scenario = serializers.JSONField(allow_null=True)
    persona = serializers.CharField(allow_null=True)
    call_id = serializers.CharField(allow_null=True)
    depth = serializers.CharField(allow_null=True)
    acoustic_available = serializers.BooleanField()
    trials = serializers.ListField(child=serializers.JSONField(allow_null=True))
    gaps = VoiceGapSerializer(many=True)
    barge_in_stops_ms = serializers.ListField(
        child=serializers.FloatField(allow_null=True)
    )
    wer_words = serializers.IntegerField(allow_null=True)
    wer_edits = serializers.IntegerField(allow_null=True)
    cost_usd = VoiceCostSerializer()
    duration_ms = serializers.FloatField(allow_null=True)
    talk_agent = serializers.FloatField(allow_null=True)
    ended_reason = serializers.CharField(allow_null=True)
    recording_status = serializers.CharField(allow_null=True)
    latency_source = serializers.CharField(allow_null=True)
    failed_tool = serializers.BooleanField()


class VoiceCompletionSerializer(serializers.Serializer):
    k = serializers.IntegerField()
    n = serializers.IntegerField()


class VoiceLatencySerializer(serializers.Serializer):
    p50 = serializers.FloatField(allow_null=True)
    p90 = serializers.FloatField(allow_null=True)
    p99 = serializers.FloatField(allow_null=True)
    n = serializers.IntegerField()


class VoiceInterruptionsSerializer(serializers.Serializer):
    caller_barge_ins = serializers.IntegerField()
    agent_kept_talking = serializers.IntegerField()
    avg_stop_ms = serializers.FloatField(allow_null=True)


class VoiceProviderSourceSerializer(serializers.Serializer):
    text = serializers.CharField()
    preview = serializers.BooleanField()


class VoiceRunSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    label = serializers.CharField(allow_null=True)  # type: ignore[assignment]
    name = serializers.CharField(allow_null=True, allow_blank=True)
    tries = VoiceTriesSerializer()
    voice = serializers.BooleanField()
    depth = serializers.CharField(required=False, allow_null=True)
    provider = serializers.CharField(required=False, allow_null=True)
    provider_source = VoiceProviderSourceSerializer(required=False, allow_null=True)
    task_completion = VoiceCompletionSerializer(required=False)
    latency_ms = VoiceLatencySerializer(required=False, allow_null=True)
    latency_source = serializers.CharField(required=False, allow_null=True)
    latency_sources = VoiceSourcesSerializer(required=False)
    stage_p50_ms = VoiceStagesSerializer(required=False, allow_null=True)
    interruptions = VoiceInterruptionsSerializer(required=False, allow_null=True)
    wer = serializers.FloatField(required=False, allow_null=True)
    cost_per_call = serializers.FloatField(required=False, allow_null=True)
    duration_p50_ms = serializers.FloatField(required=False, allow_null=True)
    calls = VoiceCallSerializer(many=True, required=False)


class DatasetVoiceSummaryResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    voice = serializers.BooleanField()
    thresholds = VoiceThresholdsSerializer()
    personas = VoicePersonaSerializer(many=True)
    runs = VoiceRunSerializer(many=True)
    sources = VoiceSourcesSerializer()


class DatasetVoiceSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVoiceSummaryResultSerializer()
