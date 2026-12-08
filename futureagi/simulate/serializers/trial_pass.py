"""A run's trials as its header reads them, served on every surface that shows the run's pass."""

from rest_framework import serializers


class TrialPassFieldsSerializer(serializers.Serializer):
    trials_passed = serializers.IntegerField(help_text="Comparable trials that passed.")
    trials_evaluated = serializers.IntegerField(
        help_text="Comparable trials that passed or failed: the trial pass rate's base."
    )
    trials_inconclusive = serializers.IntegerField(
        help_text="Comparable trials that errored or were inconclusive, counted apart from the base."
    )
    trials_excluded_not_comparable = serializers.IntegerField(
        help_text="Trials left out because they did not start from the seeded records."
    )
    trial_pass_rate = serializers.FloatField(
        allow_null=True,
        help_text="Trials passed over trials evaluated, as a percent; null when none was evaluated.",
    )


class ScenarioSummaryFieldsSerializer(serializers.Serializer):
    """A run's scenarios by their result over all trials, and the change since the
    previous completed run of its run test."""

    scenarios_passed = serializers.IntegerField(help_text="Every trial passed.")
    scenarios_flaky = serializers.IntegerField(
        help_text="Some trials passed, others did not."
    )
    scenarios_failed = serializers.IntegerField(
        help_text="No trial passed and one failed."
    )
    scenarios_running = serializers.IntegerField(
        help_text="A trial is still queued or in progress."
    )
    scenarios_not_scored = serializers.IntegerField(help_text="No trial was scored.")
    scenario_pass_rate = serializers.FloatField(
        allow_null=True,
        help_text="Passed scenarios over the scored ones, in percent; null when none.",
    )
    previous_run_id = serializers.UUIDField(
        allow_null=True, help_text="The previous completed run; null for the first."
    )
    delta_scenario_pass_rate = serializers.FloatField(
        allow_null=True, help_text="Points since the previous run; null without one."
    )
    delta_trial_pass_rate = serializers.FloatField(
        allow_null=True, help_text="Points since the previous run; null without one."
    )
    delta_flaky = serializers.IntegerField(
        allow_null=True, help_text="Flaky scenarios since the previous run."
    )


class TrialSerializer(serializers.Serializer):
    trial_index = serializers.IntegerField(
        help_text="1-based; a call from before trials were numbered is trial 1."
    )
    outcome = serializers.CharField(
        help_text="The trial's call outcome, as the run's calls report it."
    )
    call_execution_id = serializers.UUIDField()

    class Meta:
        ref_name = "SimulateRunV3Trial"
