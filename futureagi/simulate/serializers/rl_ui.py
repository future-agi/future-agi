"""Serializers for RL UI endpoints (runs, run page, held-out evaluations, compare)."""

from rest_framework import serializers

from simulate.serializers.rl_evaluations import (
    RlEvaluationPerHarnessSerializer,
    RlEvaluationPolicySerializer,
)
from simulate.serializers.rl_runs import RlHarnessSerializer
from simulate.services.rl_ui_runs import RUN_ORDERINGS
from tfc.utils.serializer_fields import JsonValueField


class RlUiRunsQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(required=False, min_value=1)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=200)


class RlUiHeldOutQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(required=False, min_value=1)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=200)
    run = serializers.CharField(required=False, allow_blank=True)


class RlUiWorkspaceRunFiltersSerializer(serializers.Serializer):
    """Filters are combined with AND. An environment with no run is
    found by search, environment_id and suite_release_id only."""

    search = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Part of the run's name or the environment's name, any case.",
    )
    environment_id = serializers.UUIDField(
        required=False, help_text="One built environment."
    )
    suite_release_id = serializers.UUIDField(
        required=False,
        help_text="One ready-made environment; not together with environment_id.",
    )
    status = serializers.ChoiceField(
        required=False,
        choices=("running", "finished", "cancelled"),
        help_text="The run's state.",
    )
    trains = serializers.ChoiceField(required=False, choices=("model", "agent"))
    started_after = serializers.DateTimeField(
        required=False, help_text="Runs started at or after this time."
    )
    started_before = serializers.DateTimeField(
        required=False, help_text="Runs started before this time."
    )

    def validate(self, attrs):
        if "environment_id" in attrs and "suite_release_id" in attrs:
            raise serializers.ValidationError(
                "Give environment_id or suite_release_id, not both."
            )
        return attrs


class RlUiWorkspaceRunsQuerySerializer(
    RlUiWorkspaceRunFiltersSerializer, RlUiRunsQuerySerializer
):
    ordering = serializers.ChoiceField(
        required=False,
        choices=RUN_ORDERINGS,
        help_text="Runs with no value come last either way, then environments with no "
        "run. held_out is the score the row shows. Without it, newest first.",
    )


class RlUiWorkspaceRunsDeleteRequestSerializer(RlUiWorkspaceRunFiltersSerializer):
    run_refs = serializers.ListField(
        child=serializers.CharField(max_length=64),
        required=False,
        default=list,
        max_length=1000,
        help_text="The runs to delete; with select_all, the runs to keep.",
    )
    select_all = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Delete every run that matches the filters, except run_refs.",
    )
    expected_count = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="Required with select_all: how many runs the caller agreed to delete. "
        "Any other number now matching is refused with runs_changed, deleting none.",
    )

    def validate(self, attrs):
        if not attrs["select_all"] and not attrs["run_refs"]:
            raise serializers.ValidationError("Give run_refs or select_all.")
        if attrs["select_all"] and "expected_count" not in attrs:
            raise serializers.ValidationError("Give expected_count with select_all.")
        return super().validate(attrs)


class RlUiWorkspaceRunsDeleteResponseSerializer(serializers.Serializer):
    deleted = serializers.IntegerField()
    skipped = serializers.IntegerField(
        help_text="Asked for and kept: running, hosted, untagged or no longer listed."
    )


class RlUiCompareQuerySerializer(serializers.Serializer):
    runs = serializers.CharField(required=False, allow_blank=True)
    checkpoints = serializers.CharField(required=False, allow_blank=True)
    run = serializers.CharField(required=False, allow_blank=True)
    lock = serializers.UUIDField(
        required=False,
        help_text="Compare on this lock, active or not: its attempts, held-out scores and scenarios only.",
    )


class RlUiHeldOutSummarySerializer(serializers.Serializer):
    evaluation_id = serializers.UUIDField()
    lock = serializers.UUIDField(allow_null=True)
    state = serializers.CharField()
    checkpoint = serializers.CharField()
    pass_rate = serializers.FloatField(allow_null=True)
    ci95 = serializers.ListField(child=serializers.FloatField(), allow_null=True)
    coverage_too_low = serializers.BooleanField()
    harnesses = serializers.ListField(child=serializers.CharField(), required=False)
    per_harness = serializers.DictField(
        child=RlEvaluationPerHarnessSerializer(), required=False, allow_null=True
    )


class RlUiRunsListQuerySerializer(RlUiRunsQuerySerializer):
    lock = serializers.UUIDField(
        required=False,
        help_text="Keep only the attempts played on this lock and the runs that have any.",
    )


class RlUiLockRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    label = serializers.CharField()  # type: ignore[assignment]
    locked_at = serializers.DateTimeField()
    unlocked_at = serializers.DateTimeField(allow_null=True)


class RlUiLockListItemSerializer(RlUiLockRefSerializer):
    stale = serializers.BooleanField(
        help_text="The environment's scenario or environment version is no longer the one this lock froze."
    )
    changed_at = serializers.DateTimeField(
        allow_null=True,
        help_text=(
            "When the environment's current versions became its default (or last changed "
            "their default agent), if after the lock; else null."
        ),
    )


class RlUiLockListSerializer(serializers.Serializer):
    results = RlUiLockListItemSerializer(many=True)


class RlUiCompareWithSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    name = serializers.CharField()
    basis = serializers.ChoiceField(choices=("previous",))
    lock_id = serializers.UUIDField(
        allow_null=True,
        help_text="The lock both runs were played on, to send as Compare's ``lock``; null for a ready-made environment.",
    )


class RlUiRunRowSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    kind = serializers.CharField()
    trains = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    lock = RlUiLockRefSerializer(
        allow_null=True,
        help_text="The lock the run's first attempt was played on; null before any attempt.",
    )
    rounds = serializers.IntegerField()
    last_checkpoint = serializers.CharField(allow_null=True)
    attempts = serializers.IntegerField()
    scored = serializers.IntegerField()
    passed = serializers.IntegerField()
    not_scored = serializers.IntegerField()
    training_pass_rate = serializers.FloatField(allow_null=True)
    trend = serializers.ListField(child=serializers.FloatField())
    credits = serializers.CharField(allow_null=True)
    credits_partial = serializers.BooleanField()
    held_out = RlUiHeldOutSummarySerializer(allow_null=True)
    reward_versions = serializers.ListField(
        child=serializers.CharField(),
        help_text="The reward definitions its scored training attempts and its latest rated held-out trials name, as Compare lists them; empty when none names one.",
    )
    compare_with = RlUiCompareWithSerializer(
        allow_null=True,
        help_text="The run started just before it with the same kind on the same lock; null when there is none and for untagged attempts.",
    )
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField(allow_null=True)


class RlUiRunListSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        help_text="Every row, the untagged bucket included when there is one."
    )
    named_count = serializers.IntegerField(
        help_text="The named runs only: ``count`` without the untagged bucket."
    )
    environment_name = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Display name of the target environment or ready release.",
    )
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = RlUiRunRowSerializer(many=True)


class RlUiWorkspaceRunRowSerializer(serializers.Serializer):
    environment_id = serializers.UUIDField(allow_null=True)
    suite_release_id = serializers.UUIDField(allow_null=True, required=False)
    environment_name = serializers.CharField()
    active_lock = RlUiLockRefSerializer(allow_null=True)
    run = RlUiRunRowSerializer(
        allow_null=True,
        help_text="Null for an environment that has been locked and has no run yet.",
    )
    environment_run_count = serializers.IntegerField(
        help_text="Named runs of this environment that match the filters, on every page."
    )


class RlUiWorkspaceEnvironmentSerializer(serializers.Serializer):
    environment_id = serializers.UUIDField(allow_null=True)
    suite_release_id = serializers.UUIDField(allow_null=True)
    name = serializers.CharField()
    run_count = serializers.IntegerField(
        help_text="All its named runs, whatever the filters."
    )


class RlUiWorkspaceRunStatusCountsSerializer(serializers.Serializer):
    running = serializers.IntegerField()
    finished = serializers.IntegerField()
    cancelled = serializers.IntegerField()


class RlUiWorkspaceRunListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    environments = RlUiWorkspaceEnvironmentSerializer(
        many=True,
        help_text="Every environment of the unfiltered list, whatever the page or filters.",
    )
    status_counts = RlUiWorkspaceRunStatusCountsSerializer(
        help_text="Every named run of the workspace by state, whatever the filters."
    )
    named_count = serializers.IntegerField(
        help_text="Named runs that match the filters, on every page."
    )
    deletable_count = serializers.IntegerField(
        help_text="Runs that match the filters and can be deleted, on every page."
    )
    results = RlUiWorkspaceRunRowSerializer(many=True)


class RlUiRunTilesSerializer(serializers.Serializer):
    training_pass_rate = serializers.FloatField(allow_null=True)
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


class RlUiRunHeldOutItemSerializer(serializers.Serializer):
    evaluation_id = serializers.UUIDField()
    lock = serializers.UUIDField(allow_null=True)
    checkpoint = serializers.CharField()
    state = serializers.CharField()
    pass_rate = serializers.FloatField(allow_null=True)
    ci95 = serializers.ListField(child=serializers.FloatField(), allow_null=True)
    coverage_too_low = serializers.BooleanField()
    harnesses = serializers.ListField(child=serializers.CharField(), required=False)
    per_harness = serializers.DictField(
        child=RlEvaluationPerHarnessSerializer(), required=False, allow_null=True
    )


class RlUiRunDetailSerializer(serializers.Serializer):
    run_ref = serializers.CharField()
    kind = serializers.CharField()
    trains = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    lock = RlUiLockRefSerializer(allow_null=True)
    tiles = RlUiRunTilesSerializer()
    by_round = RlUiByRoundSerializer(many=True)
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
    harness = RlHarnessSerializer(required=False, allow_null=True)


class RlUiHeldOutSerializer(serializers.Serializer):
    evaluation_id = serializers.UUIDField()
    lock = serializers.UUIDField(allow_null=True)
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
    harnesses = serializers.ListField(child=serializers.CharField(), required=False)
    per_harness = serializers.DictField(
        child=RlEvaluationPerHarnessSerializer(), required=False, allow_null=True
    )
    mean_reward = serializers.FloatField(required=False, allow_null=True)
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
    reward_versions = serializers.ListField(
        child=serializers.CharField(),
        help_text="The reward definitions its scored held-out and training attempts name; empty when none names one.",
    )


class RlUiCompareTrainingSerializer(serializers.Serializer):
    delta = serializers.FloatField(
        allow_null=True,
        help_text="Last run's training pass rate minus the first's; null when either has none scored.",
    )
    verdict = serializers.ChoiceField(
        choices=("improved", "worse", "not enough to tell"),
        allow_null=True,
        help_text="A change of 10 points or more with 3 or more scored on each side is a call; null when reward_versions_differ.",
    )
    verdict_reason = serializers.ChoiceField(
        choices=("too_few_scored", "change_too_small", "reward_versions_differ"),
        allow_null=True,
        help_text="Why no call was made; null when verdict is improved or worse.",
    )


class RlUiCompareHeadlineSerializer(serializers.Serializer):
    basis = serializers.CharField()
    baseline = serializers.CharField()
    delta = serializers.FloatField(allow_null=True)
    verdict = serializers.CharField(
        allow_null=True,
        help_text='The call on ``delta``: "no_held_out" when the basis is training; null when reward_versions_differ.',
    )
    verdict_reason = serializers.ChoiceField(
        choices=(
            "too_few_scored",
            "change_too_small",
            "no_held_out",
            "reward_versions_differ",
        ),
        allow_null=True,
        help_text="Why no call was made; null when verdict is improved or worse.",
    )
    training = RlUiCompareTrainingSerializer(
        help_text="The training change and its own call, whichever basis the headline takes."
    )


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
    reward_versions_differ = serializers.BooleanField(
        help_text="Whether two of the compared runs name different reward definitions on their training attempts or on their held-out trials (a run that names none differs from none). No call is made on a side where the first and the last run differ: its verdict is null, and counts are zero when that side is training."
    )
    headline = RlUiCompareHeadlineSerializer()
    counts = RlUiCompareCountsSerializer()
    scenarios = RlUiCompareScenarioSerializer(many=True)


class RlUiRunScopedQuerySerializer(serializers.Serializer):
    run = serializers.CharField(required=False, allow_blank=True)
    checkpoint = serializers.CharField(required=False, allow_blank=True)


class RlUiScenariosQuerySerializer(RlUiRunsQuerySerializer):
    run = serializers.CharField(required=False, allow_blank=True)
    checkpoint = serializers.CharField(required=False, allow_blank=True)


class RlUiAttemptsQuerySerializer(RlUiScenariosQuerySerializer):
    scenario = serializers.CharField(required=False, allow_blank=True)
    result = serializers.CharField(required=False, allow_blank=True)


class RlUiSupportLockSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]
    train_tasks = serializers.IntegerField()
    test_tasks = serializers.IntegerField()


class RlUiUnservedScenarioItemSerializer(serializers.Serializer):
    scenario = serializers.CharField()
    reason = serializers.CharField(allow_null=True, required=False)


class RlUiUnservedScenariosSerializer(serializers.Serializer):
    known = serializers.BooleanField()
    count = serializers.IntegerField()
    items = RlUiUnservedScenarioItemSerializer(many=True)


class RlUiOutsideAgentSupportSerializer(serializers.Serializer):
    supported = serializers.BooleanField()
    reason_code = serializers.CharField(allow_null=True)
    reason = serializers.CharField(allow_null=True)
    unserved_scenarios = RlUiUnservedScenariosSerializer()


class RlUiHostedAgentSupportSerializer(serializers.Serializer):
    supported = serializers.BooleanField()
    reason_code = serializers.CharField(allow_null=True)
    reason = serializers.CharField(allow_null=True)


class RlUiHeldOutSupportSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    reason_code = serializers.CharField(allow_null=True)
    reason = serializers.CharField(allow_null=True)


class RlUiSupportSerializer(serializers.Serializer):
    locked = serializers.BooleanField()
    lock = RlUiSupportLockSerializer(allow_null=True)
    outside_agent = RlUiOutsideAgentSupportSerializer()
    hosted_agent = RlUiHostedAgentSupportSerializer()
    held_out = RlUiHeldOutSupportSerializer()
    world_runtime = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    unserved = serializers.DictField(child=serializers.CharField(), required=False)
    license_spdx = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    license_label = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    commercial_use = serializers.BooleanField(required=False, allow_null=True)
    backed_task_count = serializers.IntegerField(required=False, allow_null=True)
    upstream_total_tasks = serializers.IntegerField(required=False, allow_null=True)
    evaluation_only = serializers.BooleanField(required=False, allow_null=True)
    domain = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    module = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    attribution = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )


class RlUiScenarioFailureSerializer(serializers.Serializer):
    rule = serializers.CharField()
    what = serializers.CharField(allow_blank=True)
    kind = serializers.CharField()
    missed = serializers.IntegerField()
    sentence = serializers.CharField(allow_null=True)


class RlUiScenarioRowSerializer(serializers.Serializer):
    scenario = serializers.CharField()
    title = serializers.CharField()
    category = serializers.CharField(allow_null=True)
    attempts = serializers.IntegerField()
    scored = serializers.IntegerField()
    passed = serializers.IntegerField()
    not_scored = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    last_20 = serializers.ListField(child=serializers.IntegerField(allow_null=True))
    most_common_failure = RlUiScenarioFailureSerializer(allow_null=True)


class RlUiScenarioListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = RlUiScenarioRowSerializer(many=True)


class RlUiPassRuleRowSerializer(serializers.Serializer):
    rule = serializers.CharField()
    what = serializers.CharField(allow_blank=True)
    kind = serializers.CharField()
    scenarios = serializers.IntegerField()
    checked = serializers.IntegerField()
    passed = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    common_sentence = serializers.CharField(allow_null=True)


class RlUiPassRuleListSerializer(serializers.Serializer):
    results = RlUiPassRuleRowSerializer(many=True)


class RlUiWeightedProgressSerializer(serializers.Serializer):
    met_weight = serializers.FloatField()
    credited_weight = serializers.FloatField()
    total_weight = serializers.FloatField()


class RlUiWeightedSubGoalSerializer(serializers.Serializer):
    role = serializers.CharField(required=False)
    met = serializers.BooleanField(allow_null=True)
    weight = serializers.FloatField(required=False)


class RlUiWeightedScoreSerializer(serializers.Serializer):
    value = serializers.FloatField()
    pass_threshold = serializers.FloatField(allow_null=True, required=False)
    verifier_id = serializers.CharField()


class RlUiWeightedRewardSerializer(serializers.Serializer):
    definition = serializers.CharField()
    value = serializers.FloatField(allow_null=True)
    reason = serializers.CharField(allow_null=True, required=False)
    partial_cap = serializers.FloatField(allow_null=True, required=False)
    progress = RlUiWeightedProgressSerializer(allow_null=True, required=False)
    sub_goals = serializers.DictField(
        child=RlUiWeightedSubGoalSerializer(), allow_null=True, required=False
    )
    score = RlUiWeightedScoreSerializer(allow_null=True, required=False)


class RlUiAttemptRowSerializer(serializers.Serializer):
    attempt_ref = serializers.CharField()
    kind = serializers.CharField()
    number = serializers.IntegerField()
    round = serializers.IntegerField(allow_null=True)
    checkpoint = serializers.CharField(allow_null=True)
    scenario = serializers.CharField()
    title = serializers.CharField()
    result = serializers.CharField()
    reward = serializers.FloatField(allow_null=True)
    weighted_reward = RlUiWeightedRewardSerializer(allow_null=True, required=False)
    weighted_reward_definition = serializers.CharField(allow_null=True, required=False)
    status = serializers.CharField()
    not_scored_reason = serializers.CharField(allow_null=True)
    steps = serializers.IntegerField()
    credits = serializers.CharField(allow_null=True)
    opened_at = serializers.DateTimeField(allow_null=True)
    finished_at = serializers.DateTimeField(allow_null=True)
    harness = serializers.CharField(required=False, allow_null=True)


class RlUiAttemptListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = RlUiAttemptRowSerializer(many=True)


class RlUiAttemptRuleSerializer(serializers.Serializer):
    rule = serializers.CharField()
    what = serializers.CharField(allow_blank=True)
    kind = serializers.CharField()
    held = serializers.BooleanField(allow_null=True)
    sentence = serializers.CharField(allow_null=True)


class RlUiAttemptReplayItemSerializer(serializers.Serializer):
    role = serializers.CharField()
    text = serializers.CharField(required=False, allow_blank=True)
    tool = serializers.CharField(required=False, allow_blank=True)
    arguments = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    ok = serializers.BooleanField(required=False)
    output = JsonValueField(required=False, allow_null=True)


class RlUiAttemptDetailSerializer(serializers.Serializer):
    attempt_ref = serializers.CharField()
    kind = serializers.CharField()
    scenario = serializers.CharField()
    title = serializers.CharField()
    result = serializers.CharField()
    reward = serializers.FloatField(allow_null=True)
    reward_version = serializers.CharField(allow_null=True)
    weighted_reward = RlUiWeightedRewardSerializer(allow_null=True, required=False)
    weighted_reward_definition = serializers.CharField(allow_null=True, required=False)
    credits = serializers.CharField(allow_null=True)
    round = serializers.IntegerField(allow_null=True)
    checkpoint = serializers.CharField(allow_null=True)
    run_ref = serializers.CharField()
    rules = RlUiAttemptRuleSerializer(many=True)
    replay = RlUiAttemptReplayItemSerializer(many=True)
    not_scored_reason = serializers.CharField(allow_null=True)
    has_log = serializers.BooleanField()
    harness = serializers.CharField(required=False, allow_null=True)


class RlUiAttemptLogLineSerializer(serializers.Serializer):
    at = serializers.CharField(allow_null=True)
    level = serializers.CharField()
    text = serializers.CharField(allow_blank=True)


class RlUiAttemptLogSerializer(serializers.Serializer):
    lines = RlUiAttemptLogLineSerializer(many=True)
    truncated = serializers.BooleanField()


class RlUiRunLogRowSerializer(serializers.Serializer):
    attempt_ref = serializers.CharField()
    scenario = serializers.CharField()
    result = serializers.CharField()
    errors = serializers.IntegerField()  # type: ignore[assignment]
    finished_at = serializers.DateTimeField(allow_null=True)


class RlUiRunLogListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = RlUiRunLogRowSerializer(many=True)
