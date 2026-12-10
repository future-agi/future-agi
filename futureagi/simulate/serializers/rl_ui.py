"""Serializers for RL UI endpoints (runs, run page, held-out evaluations, compare)."""

from rest_framework import serializers

from simulate.serializers.rl_evaluations import RlEvaluationPolicySerializer


class RlUiRunsQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(required=False, min_value=1)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=100)


class RlUiHeldOutQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(required=False, min_value=1)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=100)
    run = serializers.CharField(required=False, allow_blank=True)


class RlUiCompareQuerySerializer(serializers.Serializer):
    runs = serializers.CharField(required=False, allow_blank=True)
    checkpoints = serializers.CharField(required=False, allow_blank=True)
    run = serializers.CharField(required=False, allow_blank=True)


class RlUiHeldOutSummarySerializer(serializers.Serializer):
    evaluation_id = serializers.UUIDField()
    state = serializers.CharField()
    checkpoint = serializers.CharField()
    pass_rate = serializers.FloatField(allow_null=True)
    ci95 = serializers.ListField(child=serializers.FloatField(), allow_null=True)
    coverage_too_low = serializers.BooleanField()
    change_vs_previous = serializers.FloatField(allow_null=True)


class RlUiRunRowSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    kind = serializers.CharField()
    trains = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    rounds = serializers.IntegerField()
    last_checkpoint = serializers.CharField(allow_null=True)
    attempts = serializers.IntegerField()
    scored = serializers.IntegerField()
    passed = serializers.IntegerField()
    not_scored = serializers.IntegerField()
    training_pass_rate = serializers.FloatField(allow_null=True)
    trend = serializers.ListField(child=serializers.FloatField())
    change_vs_previous = serializers.FloatField(allow_null=True)
    credits = serializers.CharField(allow_null=True)
    credits_partial = serializers.BooleanField()
    held_out = RlUiHeldOutSummarySerializer(allow_null=True)
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField(allow_null=True)


class RlUiRunListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = RlUiRunRowSerializer(many=True)


class RlUiRunTilesSerializer(serializers.Serializer):
    training_pass_rate = serializers.FloatField(allow_null=True)
    change_vs_previous = serializers.FloatField(allow_null=True)
    attempts = serializers.IntegerField()
    not_scored = serializers.IntegerField()
    credits = serializers.CharField(allow_null=True)
    credits_partial = serializers.BooleanField()


class RlUiByRoundSerializer(serializers.Serializer):
    round = serializers.IntegerField(allow_null=True)
    date = serializers.CharField(allow_null=True)
    attempts = serializers.IntegerField()
    scored = serializers.IntegerField()
    passed = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    checkpoint = serializers.CharField(allow_null=True)


class RlUiPreviousByRoundSerializer(serializers.Serializer):
    round = serializers.IntegerField(allow_null=True)
    date = serializers.CharField(allow_null=True)
    pass_rate = serializers.FloatField(allow_null=True)


class RlUiPreviousRunSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    name = serializers.CharField()
    by_round = RlUiPreviousByRoundSerializer(many=True)


class RlUiRunHeldOutItemSerializer(serializers.Serializer):
    evaluation_id = serializers.UUIDField()
    checkpoint = serializers.CharField()
    state = serializers.CharField()
    pass_rate = serializers.FloatField(allow_null=True)
    ci95 = serializers.ListField(child=serializers.FloatField(), allow_null=True)
    coverage_too_low = serializers.BooleanField()


class RlUiRunDetailSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    kind = serializers.CharField()
    trains = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    tiles = RlUiRunTilesSerializer()
    by_round = RlUiByRoundSerializer(many=True)
    previous_run = RlUiPreviousRunSerializer(allow_null=True)
    held_out = RlUiRunHeldOutItemSerializer(many=True)


class RlUiHeldOutStartRequestSerializer(serializers.Serializer):
    checkpoint = serializers.CharField(min_length=1, max_length=128)
    trains = serializers.ChoiceField(choices=["model", "agent"])
    trials = serializers.IntegerField(min_value=1, max_value=3, default=1)
    run_ref = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    policy = RlEvaluationPolicySerializer()
    agent_prompt = serializers.CharField(
        required=False, allow_blank=True, max_length=8000
    )


class RlUiHeldOutSerializer(serializers.Serializer):
    evaluation_id = serializers.UUIDField()
    checkpoint = serializers.CharField()
    trains = serializers.CharField()
    run_ref = serializers.CharField(allow_null=True)
    state = serializers.CharField()
    auto_started = serializers.BooleanField()
    total = serializers.IntegerField()
    graded = serializers.IntegerField()
    running = serializers.IntegerField()
    waiting = serializers.IntegerField()
    ungraded = serializers.IntegerField()
    eta_seconds = serializers.IntegerField(allow_null=True)
    pass_rate = serializers.FloatField(allow_null=True)
    ci95 = serializers.ListField(child=serializers.FloatField(), allow_null=True)
    coverage_too_low = serializers.BooleanField()
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField(allow_null=True)


class RlUiHeldOutListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = RlUiHeldOutSerializer(many=True)


class RlUiCompareHeldOutSerializer(serializers.Serializer):
    checkpoint = serializers.CharField()
    pass_rate = serializers.FloatField(allow_null=True)
    ci95 = serializers.ListField(child=serializers.FloatField(), allow_null=True)


class RlUiCompareRunSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    name = serializers.CharField()
    held_out = RlUiCompareHeldOutSerializer(allow_null=True)
    training_pass_rate = serializers.FloatField(allow_null=True)


class RlUiCompareHeadlineSerializer(serializers.Serializer):
    basis = serializers.CharField()
    baseline = serializers.CharField()
    delta = serializers.FloatField(allow_null=True)
    verdict = serializers.CharField()


class RlUiCompareCountsSerializer(serializers.Serializer):
    better = serializers.IntegerField()
    worse = serializers.IntegerField()
    same = serializers.IntegerField()
    too_few = serializers.IntegerField()


class RlUiCompareScenarioRunSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    pass_rate = serializers.FloatField(allow_null=True)
    scored = serializers.IntegerField()


class RlUiCompareScenarioSerializer(serializers.Serializer):
    scenario = serializers.CharField()
    title = serializers.CharField()
    by_run = RlUiCompareScenarioRunSerializer(many=True)


class RlUiCompareSerializer(serializers.Serializer):
    runs = RlUiCompareRunSerializer(many=True)
    headline = RlUiCompareHeadlineSerializer()
    counts = RlUiCompareCountsSerializer()
    scenarios = RlUiCompareScenarioSerializer(many=True)
