"""Per-scenario reliability across trials, and a pass-rate range that respects them."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypedDict

from django.db.models import (
    BooleanField,
    ExpressionWrapper,
    Q,
    QuerySet,
    TextField,
    Value,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import In

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.constants.run_outcome import ScenarioResult
from simulate.services.run_results_v3 import OUTCOME_LABELS
from simulate.services.run_results_v3_expressions import _json_text

if TYPE_CHECKING:
    from simulate.services.run_results_v3_scoring import LiveEvals

# Fewer scenarios than this give a range too wide to act on; show counts only.
MIN_INTERVAL_SCENARIOS = 10
_Z = 1.96
# A trial that did not start from the seeded records, or whose start could not be read, says nothing about whether
# its scenario repeats. Coalesced so a trial with no recorded start reads as clean: excluding a bare key lookup would
# drop it as NULL.
NOT_COMPARABLE = Q(
    In(
        Coalesce(
            KT(f"call_metadata__{TRIAL_STATE_KEY}__start__state"),
            Value(""),
            output_field=TextField(),
        ),
        ["differs", "unknown"],
    )
)


# A call's ``result_outcome`` while it has not finished.
UNFINISHED_OUTCOMES = frozenset({"queued", "in_progress"})


def scenario_result(trial_outcomes: Iterable[str | None]) -> ScenarioResult:
    """A scenario's result from the outcomes of all of its trials.

    - running: a trial is still queued or in progress.
    - passed: every trial passed.
    - failed: no trial passed and at least one failed.
    - not_scored: no trial passed or failed.
    - flaky: anything else. A trial that did not pass (failed, errored, unscored
      or not comparable) next to a pass makes the scenario flaky.

    This is the agreed product rule; every surface reads a scenario's result from here.
    """
    outcomes = list(trial_outcomes)
    if any(outcome in UNFINISHED_OUTCOMES for outcome in outcomes):
        return "running"
    passed = outcomes.count("passed")
    if not passed:
        return "failed" if "failed" in outcomes else "not_scored"
    return "passed" if passed == len(outcomes) else "flaky"


def cause_trial(trials: Iterable[tuple[str, str | None]]) -> str | None:
    """The ``(call_id, outcome)`` trial, in trial order, a scenario's cause is read
    from: its first failed trial, else its first that did not pass."""
    trials = list(trials)
    return next(
        (call_id for call_id, outcome in trials if outcome == "failed"),
        next((call_id for call_id, outcome in trials if outcome != "passed"), None),
    )


def trial_cause(row: Mapping[str, Any] | None) -> str | None:
    """A built call row's cause: its failure code, else its outcome reason."""
    row = row or {}
    return row.get("failure_code") or row.get("outcome_reason")


class Trial(TypedDict):
    trial_index: int
    outcome: str
    call_execution_id: str


class ScenarioRollup(TypedDict):
    result: ScenarioResult
    trials_passed: int
    trials_scored: int
    trials_total: int
    trials: list[Trial]


class ScenarioCounts(TypedDict):
    scenarios_passed: int
    scenarios_flaky: int
    scenarios_failed: int
    scenarios_running: int
    scenarios_not_scored: int
    # Percent, two places, of the scored scenarios; None when none was scored.
    scenario_pass_rate: float | None


def trial_number(value: Any) -> int:
    """A trial's index; a call from before trials were numbered is trial 1."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1
    return max(number, 1)


def scenario_trials(calls: Iterable[tuple[Any, Any, str]]) -> list[Trial]:
    """``(call_id, trial_index, outcome)`` as trials, by index; calls sharing an
    index keep the order given, which callers make their start order."""
    return sorted(
        (
            {
                "trial_index": trial_number(index),
                "outcome": outcome,
                "call_execution_id": str(call_id),
            }
            for call_id, index, outcome in calls
        ),
        key=lambda trial: trial["trial_index"],
    )


def scenario_rollup(trials: list[Trial]) -> ScenarioRollup:
    outcomes = [trial["outcome"] for trial in trials]
    passed = outcomes.count("passed")
    return {
        "result": scenario_result(outcomes),
        "trials_passed": passed,
        "trials_scored": passed + outcomes.count("failed"),
        "trials_total": len(outcomes),
        "trials": trials,
    }


def scenario_counts(results: Iterable[str]) -> ScenarioCounts:
    counts = Counter(results)
    scored = counts["passed"] + counts["flaky"] + counts["failed"]
    return {
        "scenarios_passed": counts["passed"],
        "scenarios_flaky": counts["flaky"],
        "scenarios_failed": counts["failed"],
        "scenarios_running": counts["running"],
        "scenarios_not_scored": counts["not_scored"],
        "scenario_pass_rate": (
            round(counts["passed"] * 100 / scored, 2) if scored else None
        ),
    }


def scenario_ref() -> Coalesce:
    """The scenario a call is a trial of, keyed as Compare keys it: its harness key,
    its receipt's, its dataset row, its scenario, else the call itself."""
    return Coalesce(
        _json_text("call_metadata", "harness_scenario_key"),
        _json_text("call_metadata", "hosted_harness_receipt", "scenario_key"),
        Cast("row_id", TextField()),
        Cast("scenario_id", TextField()),
        Cast("id", TextField()),
        output_field=TextField(),
    )


def wilson(passed: float, n: float, z: float = _Z) -> tuple[float, float] | None:
    """The Wilson score interval of one proportion, in percent."""
    if n <= 0:
        return None
    p = passed / n
    denominator = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, centre - half) * 100, min(1.0, centre + half) * 100


def scenario_interval(clusters: list[tuple[int, int]]) -> dict[str, Any] | None:
    """95% range for pass^1 with scenarios, not trials, as the sampling unit.

    Trials of one scenario share its script, persona and world, so they are not
    independent draws. The spread of per-scenario rates (the variance a resample
    of whole scenarios would show) sets the effective sample size, and a Wilson
    interval on that keeps its width at 0% and 100%, where a percentile bootstrap
    collapses to a point. ``clusters`` holds (passed, evaluated) per scenario;
    scenarios with no conclusive trial are left out.
    """
    clusters = [(passed, evaluated) for passed, evaluated in clusters if evaluated]
    scenarios = len(clusters)
    if scenarios < MIN_INTERVAL_SCENARIOS:
        return None
    evaluated = sum(n for _, n in clusters)
    rates = [passed / n for passed, n in clusters]
    p = sum(rates) / scenarios
    variance = sum((rate - p) ** 2 for rate in rates) / (scenarios - 1) / scenarios
    # Identical scenario rates carry no spread to measure, so fall back to one
    # independent verdict per scenario. The tolerance absorbs float residue
    # (e.g. ten 2/3 rates), which would otherwise read as near-infinite n.
    effective_n = float(scenarios)
    if variance > 1e-12 and 0 < p < 1:
        effective_n = min(float(evaluated), max(1.0, p * (1 - p) / variance))
    low, high = wilson(p * effective_n, effective_n)
    return {
        "low": round(low, 2),
        "high": round(high, 2),
        "effective_n": round(effective_n, 2),
        "scenarios": scenarios,
        "evaluated": evaluated,
    }


def comparable_trials(queryset: QuerySet) -> tuple[QuerySet, int]:
    """The trials that started from the seeded records, and how many others were left out."""
    return queryset.exclude(NOT_COMPARABLE), queryset.filter(NOT_COMPARABLE).count()


class TrialPass(TypedDict):
    """A run's trials as its header reads them: passed over passed and failed. Errored and inconclusive trials say
    nothing about the agent and are counted apart; trials that did not start from the seed are left out."""

    trials_passed: int
    trials_evaluated: int
    trials_inconclusive: int
    trials_excluded_not_comparable: int
    # Percent, two places; None when no trial was evaluated.
    trial_pass_rate: float | None


def trial_pass_from(
    outcomes: Mapping[str, int], excluded_not_comparable: int
) -> TrialPass:
    """The run's trial reliability from its comparable trials' outcomes; the run's pass rate is counted apart."""
    passed, failed = outcomes.get("passed", 0), outcomes.get("failed", 0)
    evaluated = passed + failed
    return {
        "trials_passed": passed,
        "trials_evaluated": evaluated,
        "trials_inconclusive": outcomes.get("error", 0)
        + outcomes.get("inconclusive", 0),
        "trials_excluded_not_comparable": excluded_not_comparable,
        "trial_pass_rate": round(passed * 100 / evaluated, 2) if evaluated else None,
    }


def trial_outcomes(queryset: QuerySet) -> tuple[dict[str, int], int]:
    """The comparable trials of a run's calls by outcome, and how many trials were left out as not comparable."""
    from django.db.models import Count

    comparable, excluded = comparable_trials(queryset)
    counts = dict(
        comparable.order_by()
        .values_list("result_outcome")
        .annotate(count=Count("id"))
        .values_list("result_outcome", "count")
    )
    return counts, excluded


def trial_passes(
    executions: Sequence[Any], specs: Mapping[Any, LiveEvals] | None = None
) -> dict[Any, TrialPass]:
    """Count all listed runs' trial verdicts in one grouped read across suites."""
    from django.db.models import Count

    from simulate.services.run_results_v3_queries import trial_calls_queryset

    if not executions:
        return {}
    run_ids_by_test: dict[Any, list[Any]] = defaultdict(list)
    for execution in executions:
        run_ids_by_test[execution.run_test_id].append(execution.id)
    calls = trial_calls_queryset(run_ids_by_test, specs)
    outcomes: dict[Any, dict[str, int]] = defaultdict(dict)
    excluded: dict[Any, int] = defaultdict(int)
    rows = (
        calls.order_by()
        .values_list("test_execution_id", "result_outcome")
        .annotate(
            comparable=Count("id", filter=~NOT_COMPARABLE),
            left_out=Count("id", filter=NOT_COMPARABLE),
        )
        .values_list("test_execution_id", "result_outcome", "comparable", "left_out")
    )
    for run_id, outcome, comparable, left_out in rows:
        outcomes[run_id][outcome] = comparable
        excluded[run_id] += left_out
    return {
        execution.id: trial_pass_from(outcomes[execution.id], excluded[execution.id])
        for execution in executions
    }


def trial_pass(execution: Any) -> TrialPass:
    """One run's trial pass, read from its calls as the run's own page reads them."""
    return trial_passes([execution])[execution.id]


def build_reliability(queryset: QuerySet, trials: int) -> dict[str, Any]:
    """Group trial verdicts by the scenario they repeated.

    A scenario's result reads all of its trials; the trial rates read only the
    comparable ones (``NOT_COMPARABLE``).
    """
    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: dict.fromkeys(OUTCOME_LABELS, 0)
    )
    labels: dict[str, str] = {}
    calls: dict[str, list[tuple[Any, Any, str]]] = defaultdict(list)
    excluded_not_comparable = 0
    for call_id, scenario_key, scenario_label, outcome, trial_index, comparable in (
        queryset.order_by("started_at", "id")
        .annotate(
            reliability_ref=scenario_ref(),
            reliability_trial=KT("call_metadata__harness_trial_index"),
            reliability_comparable=ExpressionWrapper(
                ~NOT_COMPARABLE, output_field=BooleanField()
            ),
        )
        .values_list(
            "id",
            "reliability_ref",
            "result_scenario",
            "result_outcome",
            "reliability_trial",
            "reliability_comparable",
        )
        .iterator(chunk_size=2000)
    ):
        key = str(scenario_key)
        labels[key] = str(scenario_label or key)
        calls[key].append((call_id, trial_index, outcome))
        if comparable:
            counts[key][outcome] += 1
        else:
            excluded_not_comparable += 1

    rows: list[dict[str, Any]] = []
    for scenario_key, scenario_calls in calls.items():
        outcome_counts = counts[scenario_key]
        passed, failed = outcome_counts["passed"], outcome_counts["failed"]
        ran = sum(outcome_counts.values())
        evaluated = passed + failed
        scenario_trial_list = scenario_trials(scenario_calls)
        rows.append(
            {
                "scenario": labels[scenario_key],
                "scenario_key": scenario_key,
                "runs": ran,
                **outcome_counts,
                "evaluated": evaluated,
                "pass_rate": round(passed * 100 / evaluated, 2) if evaluated else None,
                "verdict": scenario_result(
                    trial["outcome"] for trial in scenario_trial_list
                ),
                "trials": scenario_trial_list,
            }
        )
    order = {"running": 0, "flaky": 1, "failed": 2, "not_scored": 3, "passed": 4}
    rows.sort(key=lambda row: (order[row["verdict"]], row["scenario"]))
    repeated = [row for row in rows if len(row["trials"]) >= 2]
    results = scenario_counts(row["verdict"] for row in rows)
    flaky = results["scenarios_flaky"]
    conclusive = [row for row in rows if row["evaluated"]]
    # pass^k needs one k shared by every scenario; at k = 1 it is pass^1 again.
    run_counts = {row["runs"] for row in rows if row["runs"]}
    k = run_counts.pop() if len(run_counts) == 1 else None
    pass_hat_k_shown = bool(k and k > 1)
    # A scenario with an inconclusive trial cannot show k of k passing.
    complete = [row for row in rows if pass_hat_k_shown and row["evaluated"] == k]
    all_passed = sum(row["passed"] == k for row in complete)
    pooled = trial_pass_from(
        {
            outcome: sum(scenario[outcome] for scenario in counts.values())
            for outcome in OUTCOME_LABELS
        },
        excluded_not_comparable,
    )
    return {
        "trials": trials,
        "scenarios": len(rows),
        # Strict reliability: every trial of the scenario ran and passed.
        "consistent_pass": results["scenarios_passed"],
        "scenarios_failed": results["scenarios_failed"],
        "scenarios_running": results["scenarios_running"],
        "not_scored": results["scenarios_not_scored"],
        "scenario_pass_rate": results["scenario_pass_rate"],
        "passed_at_least_once": sum(1 for row in rows if row["passed"]),
        "repeated": len(repeated),
        "flaky": flaky,
        "flip_rate": round(flaky * 100 / len(repeated), 2) if repeated else None,
        "k": k,
        # Infra, simulator and evidence failures say nothing about the agent, so
        # they sit outside every denominator below.
        "inconclusive": pooled["trials_inconclusive"],
        "pass_hat_1": (
            round(
                sum(row["passed"] / row["evaluated"] for row in conclusive)
                * 100
                / len(conclusive),
                2,
            )
            if conclusive
            else None
        ),
        "pass_hat_k": (
            round(all_passed * 100 / len(complete), 2) if complete else None
        ),
        "pass_hat_k_scenarios": len(complete),
        "pass_hat_k_passed": all_passed,
        # Scenarios pass^k could not judge, so the header can say what it covers.
        "pass_hat_k_excluded": len(rows) - len(complete) if pass_hat_k_shown else 0,
        # Pooled counts for runs too small for rates, so the header need not sum rows: the run's one trial pass.
        "trials_passed": pooled["trials_passed"],
        "trials_evaluated": pooled["trials_evaluated"],
        "excluded_not_comparable": excluded_not_comparable,
        "pass_rate_interval": scenario_interval(
            [(row["passed"], row["evaluated"]) for row in rows]
        ),
        "rows": rows,
    }


class ScenarioSummary(ScenarioCounts):
    """A run's scenario results, and how they moved since the run before it."""

    previous_run_id: str | None
    delta_scenario_pass_rate: float | None
    delta_trial_pass_rate: float | None
    delta_flaky: int | None


def scenario_outcomes(
    executions: Sequence[Any], specs: Mapping[Any, LiveEvals] | None = None
) -> dict[Any, dict[str, list[str]]]:
    """Each run's trial outcomes by scenario, from one grouped read of its calls."""
    from django.db.models import Count

    from simulate.services.run_results_v3_queries import trial_calls_queryset

    run_ids_by_test: dict[Any, list[Any]] = defaultdict(list)
    for execution in executions:
        run_ids_by_test[execution.run_test_id].append(execution.id)
    outcomes: dict[Any, dict[str, list[str]]] = {
        execution.id: defaultdict(list) for execution in executions
    }
    if not executions:
        return outcomes
    rows = (
        trial_calls_queryset(run_ids_by_test, specs)
        .order_by()
        .annotate(ref=scenario_ref())
        .values_list("test_execution_id", "ref", "result_outcome")
        .annotate(count=Count("id"))
        .values_list("test_execution_id", "ref", "result_outcome", "count")
    )
    for run_id, ref, outcome, count in rows:
        outcomes[run_id][ref].extend([outcome] * count)
    return outcomes


def _scenario_counts_of(
    executions: Sequence[Any], specs: Mapping[Any, LiveEvals] | None = None
) -> dict[Any, ScenarioCounts]:
    return {
        run_id: scenario_counts(scenario_result(one) for one in by_scenario.values())
        for run_id, by_scenario in scenario_outcomes(executions, specs).items()
    }


def _delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return round(current - previous, 2)


def scenario_summaries(
    executions: Sequence[Any],
    trials: Mapping[Any, TrialPass],
    specs: Mapping[Any, LiveEvals] | None = None,
) -> dict[Any, ScenarioSummary]:
    """Each run's scenario results and their change since the previous completed run
    of its run test, wherever that run is listed. ``trials`` is ``trial_passes`` of
    ``executions``; ``specs`` is the eval specs ``trial_passes`` read, if passed.
    A completed run's counts are cached as its calls page is."""
    from django.db.models import OuterRef, Subquery

    from simulate.models import TestExecution
    from simulate.selectors.runs import user_executions
    from simulate.services.run_results_v3_page import cached_run_values
    from simulate.services.run_results_v3_scoring import live_eval_specs_by_run_test

    if not executions:
        return {}
    if specs is None:
        # A previous run shares its listed run's run test, so these specs cover it.
        specs = live_eval_specs_by_run_test({one.run_test_id for one in executions})
    previous_ids = dict(
        TestExecution.objects.filter(id__in=[one.id for one in executions])
        .annotate(
            previous=Subquery(
                user_executions()
                .filter(
                    run_test_id=OuterRef("run_test_id"),
                    created_at__lt=OuterRef("created_at"),
                    status=TestExecution.ExecutionStatus.COMPLETED,
                )
                .order_by("-created_at", "-id")
                .values("id")[:1]
            )
        )
        .values_list("id", "previous")
    )
    listed = {one.id for one in executions}
    previous = list(
        TestExecution.objects.filter(
            id__in={one for one in previous_ids.values() if one} - listed
        )
    )
    everyone = [*executions, *previous]
    counts = cached_run_values(
        everyone,
        lambda missed: _scenario_counts_of(missed, specs),
        shape="scenarios:v3",
    )
    trial_rates = {
        **{run_id: one["trial_pass_rate"] for run_id, one in trials.items()},
        **{
            run_id: one["trial_pass_rate"]
            for run_id, one in trial_passes(previous, specs).items()
        },
    }
    summaries: dict[Any, ScenarioSummary] = {}
    for execution in executions:
        own = counts[execution.id]
        before = previous_ids.get(execution.id)
        summaries[execution.id] = {
            "scenarios_passed": own["scenarios_passed"],
            "scenarios_flaky": own["scenarios_flaky"],
            "scenarios_failed": own["scenarios_failed"],
            "scenarios_running": own["scenarios_running"],
            "scenarios_not_scored": own["scenarios_not_scored"],
            "scenario_pass_rate": own["scenario_pass_rate"],
            "previous_run_id": str(before) if before else None,
            "delta_scenario_pass_rate": (
                _delta(own["scenario_pass_rate"], counts[before]["scenario_pass_rate"])
                if before
                else None
            ),
            "delta_trial_pass_rate": (
                _delta(trial_rates.get(execution.id), trial_rates.get(before))
                if before
                else None
            ),
            "delta_flaky": (
                own["scenarios_flaky"] - counts[before]["scenarios_flaky"]
                if before
                else None
            ),
        }
    return summaries
