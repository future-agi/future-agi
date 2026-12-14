"""The N-run compare endpoint's query and response.

Kept out of the serializers package's eager imports: the response reuses the v3
calls page's serializers, whose module imports that package.
"""

from __future__ import annotations

from uuid import UUID

from rest_framework import serializers

from simulate.constants.run_outcome import SCENARIO_RESULTS
from simulate.services import run_compare
from simulate.services.run_call_match import MATCH_FILTERS
from simulate.services.run_results_v3 import OUTCOME_LABELS
from simulate.services.run_results_v3_queries import GROUP_FIELDS
from simulate.views.run_results_v3 import (
    EvaluationColumnSerializer,
    LevelLabelsField,
    OutcomeCountsSerializer,
    PersonaDetailsSerializer,
    RunCallFiltersSerializer,
    RunCallSerializer,
    RunCallsSummarySerializer,
    RunExecutionSerializer,
    RunFacetsSerializer,
    RunGroupSerializer,
)

MIN_COMPARE_RUNS, MAX_COMPARE_RUNS = 2, 8


class HarnessCompareRunsQuerySerializer(RunCallFiltersSerializer):
    """The runs to compare and the run detail's search and filters, by scenario row."""

    runs = serializers.CharField(
        help_text="2-8 comma-separated run ids; the first is the baseline."
    )
    group_by = serializers.ChoiceField(
        choices=["", *GROUP_FIELDS], allow_blank=True, required=False, default=""
    )
    ordering = serializers.ChoiceField(
        choices=["movement", "scenario"], required=False, default="movement"
    )
    page = serializers.IntegerField(default=1, min_value=1, required=False)
    page_size = serializers.IntegerField(
        default=25, min_value=1, max_value=100, required=False
    )

    def validate_runs(self, value: str) -> list[UUID]:
        try:
            runs = [UUID(one.strip()) for one in value.split(",") if one.strip()]
        except ValueError as exc:
            raise serializers.ValidationError("Runs must be run ids.") from exc
        if not MIN_COMPARE_RUNS <= len(runs) <= MAX_COMPARE_RUNS:
            raise serializers.ValidationError(
                f"Pick {MIN_COMPARE_RUNS} to {MAX_COMPARE_RUNS} runs."
            )
        if len(set(runs)) != len(runs):
            raise serializers.ValidationError("Each run can be picked once.")
        return runs

    def validate_filters(self, value):
        result = value.get("scenario_result")
        value = super().validate_filters(
            {key: one for key, one in value.items() if key != "scenario_result"}
        )
        unsupported = set(value) - set(MATCH_FILTERS)
        if unsupported:
            raise serializers.ValidationError(
                f"Unsupported filters: {', '.join(sorted(unsupported))}."
            )
        if result is not None:
            if not isinstance(result, list) or not set(result) <= set(SCENARIO_RESULTS):
                raise serializers.ValidationError(
                    "Filter 'scenario_result' must be a list of"
                    f" {', '.join(SCENARIO_RESULTS)}."
                )
            value["scenario_result"] = result
        return value


class HarnessCompareRunComparabilitySerializer(serializers.Serializer):
    """Whether a run's results against the baseline's mean better or worse."""

    comparable = serializers.BooleanField(
        help_text="False when the run or the baseline ran a split and the two differ in environment version, suite "
        "version or split."
    )
    reasons = serializers.ListField(
        child=serializers.ChoiceField(
            choices=(run_compare.DIFFERENT_VERSIONS, run_compare.DIFFERENT_SPLIT)
        )
    )


class HarnessCompareScenarioCountsSerializer(serializers.Serializer):
    passed = serializers.IntegerField()
    flaky = serializers.IntegerField()
    failed = serializers.IntegerField()
    running = serializers.IntegerField()
    not_scored = serializers.IntegerField()
    scored = serializers.IntegerField(help_text="Passed, flaky and failed.")


class HarnessCompareStatusCountsSerializer(serializers.Serializer):
    all = serializers.IntegerField(help_text="Every matching scenario.")
    passed = serializers.IntegerField()
    flaky = serializers.IntegerField()
    failed = serializers.IntegerField()
    running = serializers.IntegerField()
    not_scored = serializers.IntegerField()


class HarnessCompareRunSerializer(serializers.Serializer):
    execution = RunExecutionSerializer()
    is_baseline = serializers.BooleanField()
    comparability = HarnessCompareRunComparabilitySerializer(
        help_text="Against the baseline; the baseline's own is always comparable."
    )
    # The run's calls that match the search and filters.
    summary = RunCallsSummarySerializer()
    status_counts = OutcomeCountsSerializer()
    histograms = serializers.DictField(
        child=serializers.ListField(child=serializers.IntegerField()),
        help_text="Per evaluation, matching calls' scores in ten 10% bands.",
    )
    scenario_pass_rate = serializers.FloatField(
        allow_null=True,
        help_text="The whole run's passed scenarios over its scored ones, in"
        " percent; null when none was scored.",
    )
    scenario_result_counts = HarnessCompareScenarioCountsSerializer(
        help_text="The whole run's scenarios by result over all their trials."
    )


class HarnessCompareGroupSerializer(serializers.Serializer):
    """A group of scenario rows; ``row_ids`` are the ones on this page."""

    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]
    row_ids = serializers.ListField(child=serializers.CharField())
    row_count = serializers.IntegerField(
        help_text="The scenario rows in this group on every page."
    )
    runs = serializers.DictField(
        child=RunGroupSerializer(),
        help_text="By run id: that run's calls page group for the same filters.",
    )


class HarnessCompareChangeSerializer(serializers.Serializer):
    """A value's change against the baseline call's, at the precision shown."""

    up = serializers.BooleanField()
    better = serializers.BooleanField(
        allow_null=True,
        help_text="Null when the run isn't comparable with the baseline: the change shows, better or worse doesn't.",
    )
    change = serializers.FloatField(
        help_text="The absolute change: ms, a tenth of CSAT, points of a score."
    )


class HarnessCompareCallDiffSerializer(serializers.Serializer):
    """Show diff: a call against the baseline run's call of the same trial."""

    was = serializers.ChoiceField(
        choices=list(OUTCOME_LABELS),
        allow_null=True,
        help_text="The baseline call's outcome, when this call's differs.",
    )
    sub_goals = HarnessCompareChangeSerializer(
        allow_null=True, help_text="Sub-goals met; null when neither has sub-goals."
    )
    measures = serializers.DictField(
        child=HarnessCompareChangeSerializer(allow_null=True),
        help_text=(
            "By measure: duration (ms), csat, turns, latency (ms), stop_latency"
            " (ms), ai_interruptions, tokens; null when unchanged or missing."
        ),
    )
    evals = serializers.DictField(
        child=HarnessCompareChangeSerializer(allow_null=True),
        help_text="By evaluation id, in percentage points; null when unchanged.",
    )


class HarnessCompareCallSerializer(RunCallSerializer):
    diff = HarnessCompareCallDiffSerializer(
        allow_null=True,
        help_text="Null on the baseline's calls and when the baseline has none.",
    )


class HarnessCompareScenarioResultSerializer(serializers.Serializer):
    result = serializers.ChoiceField(
        choices=[*SCENARIO_RESULTS, "not_run"],
        help_text="Over all the scenario's trials in the run; not_run without one.",
    )
    trials_passed = serializers.IntegerField()
    trials_scored = serializers.IntegerField()
    trials_run = serializers.IntegerField()
    cause = serializers.CharField(
        allow_null=True,
        help_text="The first failed trial's failure code or reason, else the first"
        " trial's that did not pass; null when every trial passed.",
    )


class HarnessCompareTrialSerializer(serializers.Serializer):
    trial_index = serializers.IntegerField(
        allow_null=True, help_text="Null for a call from before trials were numbered."
    )
    calls = serializers.DictField(
        child=HarnessCompareCallSerializer(many=True),
        help_text="By run id: that run's calls of this trial; empty when it has none.",
    )


class HarnessCompareRowSerializer(serializers.Serializer):
    """One scenario, with every run's calls of all its trials."""

    row_id = serializers.CharField()
    scenario_key = serializers.CharField()
    scenario = serializers.CharField()
    use_case = serializers.CharField()
    persona = serializers.CharField(allow_null=True)
    persona_details = PersonaDetailsSerializer(allow_null=True)
    situation = serializers.CharField(allow_null=True)
    ideal_outcome = serializers.CharField(allow_null=True)
    trials = HarnessCompareTrialSerializer(many=True, help_text="In trial order.")
    movement = serializers.ChoiceField(
        choices=["regressed", "mixed", "improved", "inconclusive", "same"]
    )
    results = serializers.DictField(
        child=HarnessCompareScenarioResultSerializer(),
        help_text="By run id: the scenario over all of its trials in that run.",
    )
    edited_run_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text="Runs that played this row's scenario unlike the baseline did.",
    )
    unverified_run_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Runs pinned to a scenario version unlike the baseline, so whether"
            " they played the same scenario can't be checked."
        ),
    )


class HarnessCompareRunsSerializer(serializers.Serializer):
    """Runs of one environment, scenario version by scenario version."""

    baseline_execution_id = serializers.UUIDField()
    runs = HarnessCompareRunSerializer(many=True)
    evaluation_columns = EvaluationColumnSerializer(many=True)
    facets = RunFacetsSerializer()
    level_labels = LevelLabelsField()
    changed_count = serializers.IntegerField()
    scenario_status_counts = HarnessCompareStatusCountsSerializer(
        help_text="The matching scenarios by result, under every filter but"
        " scenario_result; a scenario counts under each result one of its runs has."
    )
    count = serializers.IntegerField(help_text="Matching scenarios.")
    page = serializers.IntegerField()
    page_size = serializers.IntegerField(
        help_text="Rows a page holds at most: fewer when its rows hold many calls."
    )
    total_pages = serializers.IntegerField()
    groups = HarnessCompareGroupSerializer(many=True)
    rows = HarnessCompareRowSerializer(many=True)
