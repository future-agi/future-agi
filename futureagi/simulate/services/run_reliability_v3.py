"""Per-scenario reliability across trials, and a pass-rate range that respects them."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypedDict, overload

from django.db.models import (
    BooleanField,
    Case,
    ExpressionWrapper,
    Q,
    QuerySet,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import In

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.constants.run_outcome import ScenarioResult
from simulate.services.run_results_v3 import (
    _FIXED_FAILURE_REASONS,
    OUTCOME_LABELS,
    truncate_reason,
)
from simulate.services.run_results_v3_expressions import _json_text
from simulate.services.run_results_v3_scoring import HARNESS_INCONCLUSIVE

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
# A run in one of these will start or finish no more trials.
RUN_ENDED_STATUSES = frozenset({"completed", "failed", "cancelled"})


def run_ended(execution: Any) -> bool:
    return getattr(execution, "status", None) in RUN_ENDED_STATUSES


# A run in one of these was stopped or cancelled before all its trials ran.
RUN_STOPPED_STATUSES = frozenset({"cancelled", "cancelling"})


def stopped_skip(outcome: str | None, harness_status: Any, run_status: Any) -> bool:
    """A trial the harness skipped (or left inconclusive) in a run that was
    stopped or cancelled: the stop cut it off, so nothing about it failed."""
    return (
        outcome == "error"
        and run_status in RUN_STOPPED_STATUSES
        and harness_status in HARNESS_INCONCLUSIVE
    )


def stopped_skip_expression() -> Case:
    """``stopped_skip`` over a call queryset annotated with ``result_outcome``.

    Twin: ``stopped_skip`` above and its callers in run_results_v3_scan.
    """
    return Case(
        When(_stopped_skip_q(), then=Value(True)),
        default=Value(False),
        output_field=BooleanField(),
    )


def _stopped_skip_q() -> Q:
    return (
        Q(result_outcome="error")
        & Q(call_metadata__harness_outcome_status__in=HARNESS_INCONCLUSIVE)
        & Q(test_execution__status__in=RUN_STOPPED_STATUSES)
    )


def unscored_error_expression() -> Case:
    """True for an error trial the rollup keeps ``not_scored``: a hosted-environment
    error (``result_environment_error``) or a skip in a stopped run."""
    return Case(
        When(Q(result_environment_error=True) | _stopped_skip_q(), then=Value(True)),
        default=Value(False),
        output_field=BooleanField(),
    )


@overload
def rollup_trial_outcome(
    outcome: str, *, environment_error: bool = False, stopped_skip: bool = False
) -> str: ...


@overload
def rollup_trial_outcome(
    outcome: None, *, environment_error: bool = False, stopped_skip: bool = False
) -> None: ...


def rollup_trial_outcome(
    outcome: str | None,
    *,
    environment_error: bool = False,
    stopped_skip: bool = False,
) -> str | None:
    """Normalise a trial outcome for scenario rollup: an errored call without a
    proven hosted-environment cause counts as ``failed`` (matching the Analytics
    pass rate), while hosted-environment errors stay ``error`` (``not_scored``).

    A trial skipped because its run was stopped or cancelled (``stopped_skip``)
    also stays ``error`` (``not_scored``): the user's stop cut it off, so its
    scenario must not read as failed. A skip in a run that was not stopped keeps
    the failed rule above."""
    if outcome == "error" and not environment_error and not stopped_skip:
        return "failed"
    return outcome


def scenario_result(
    trial_outcomes: Iterable[str | None], *, ended: bool = False
) -> ScenarioResult:
    """A scenario's result from the outcomes of all of its trials.

    - running: a trial is still queued or in progress, in a run that has not
      ``ended``; in one that has, such a trial never finished and is not scored.
    - passed: every trial passed.
    - failed: no trial passed and at least one failed.
    - not_scored: no trial passed or failed.
    - flaky: anything else. A trial that did not pass (failed, errored, unscored
      or not comparable) next to a pass makes the scenario flaky.

    This is the agreed product rule; every surface reads a scenario's result from here.
    """
    outcomes = list(trial_outcomes)
    if not ended and any(outcome in UNFINISHED_OUTCOMES for outcome in outcomes):
        return "running"
    passed = outcomes.count("passed")
    if not passed:
        return "failed" if "failed" in outcomes else "not_scored"
    return "passed" if passed == len(outcomes) else "flaky"


def majority_passed(trial_outcomes: Sequence[str | None]) -> bool | None:
    """Whether a scenario passed in most of its trials: True once its passes are a strict
    majority, False once they can no longer be, None while its undecided trials could
    still tip it or it has none. A verify gate reads both versions with this rule, so one
    lucky trial is never a fix and one unlucky trial is never a regression."""
    total = len(trial_outcomes)
    if not total:
        return None
    need = total // 2 + 1
    if trial_outcomes.count("passed") >= need:
        return True
    if total - trial_outcomes.count("failed") < need:
        return False
    return None


def cause_trial(trials: Iterable[tuple[str, str | None]]) -> str | None:
    """The ``(call_id, outcome)`` trial, in trial order, a scenario's cause is read
    from: its first failed trial, else its first that did not pass."""
    trials = list(trials)
    return next(
        (call_id for call_id, outcome in trials if outcome == "failed"),
        next((call_id for call_id, outcome in trials if outcome != "passed"), None),
    )


def trial_cause(row: Mapping[str, Any] | None) -> str | None:
    """A built call row's cause in the reader's words: its outcome reason, else
    its failure code as words ("tool_error": "Tool error")."""
    row = row or {}
    if reason := row.get("outcome_reason"):
        return str(reason)
    code = str(row.get("failure_code") or "").replace("_", " ").strip()
    return code[:1].upper() + code[1:] or None


def eval_choices(value: Any) -> list[str]:
    """The choices a choice eval's stored value picked; none for any other value."""
    if isinstance(value, Mapping):
        value = value.get("choices", value.get("choice"))
        if isinstance(value, str):
            return [value] if value else []
    if isinstance(value, list):
        return [str(one) for one in value if one not in (None, "")]
    return []


def _aggregate_status(statuses: Sequence[str | None], scored: bool) -> str | None:
    """Pending while any trial is; else a scored trial's status; else the first's."""
    known = [str(status).lower() for status in statuses if status]
    if "pending" in known:
        return "pending"
    if scored:
        return "succeeded"
    return known[0] if known else None


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _scored_eval(entry: Mapping[str, Any]) -> bool:
    if str(entry.get("status") or "").lower() in UNSCORED_EVAL_STATUSES:
        return False
    return (
        entry.get("passed") is not None
        or _numeric(entry.get("score")) is not None
        or bool(eval_choices(entry.get("value")))
    )


# A trial's eval in one of these has no score to count.
UNSCORED_EVAL_STATUSES = frozenset(
    {"pending", "failed", "error", "timed_out", "skipped"}
)


def _scenario_eval_reason(
    entries: list[Mapping[str, Any]], scored: list[Mapping[str, Any]]
) -> str:
    for group in (
        (entry for entry in scored if entry.get("passed") is False),
        scored,
        entries,
    ):
        for entry in group:
            reason = truncate_reason(entry.get("reason"))
            if reason:
                return reason
    return ""


def _scenario_eval(entries: list[Mapping[str, Any]], total: int) -> dict[str, Any]:
    scored = [entry for entry in entries if _scored_eval(entry)]
    passed = sum(entry.get("passed") is True for entry in scored)
    failed = sum(entry.get("passed") is False for entry in scored)
    scores = [
        score for entry in scored if (score := _numeric(entry.get("score"))) is not None
    ]
    first = entries[0]
    subject = next(
        (entry["subject"] for entry in entries if entry.get("subject")), None
    )
    worker_id = next(
        (entry["worker_id"] for entry in entries if entry.get("worker_id")), None
    )
    subject_kind = (
        "worker"
        if any(entry.get("subject_kind") == "worker" for entry in entries)
        or worker_id is not None
        else "task"
    )
    result: dict[str, Any] = {
        "id": str(first["id"]),
        "name": first.get("name") or str(first["id"]),
        "type": next((entry["type"] for entry in entries if entry.get("type")), ""),
        "required": any(entry.get("required") for entry in entries),
        "passed": passed,
        "failed": failed,
        "scored": len(scored),
        "total": total,
        "score_mean": round(sum(scores) / len(scores), 4) if scores else None,
        "status": _aggregate_status(
            [entry.get("status") for entry in entries], bool(scored)
        ),
        "reason": _scenario_eval_reason(entries, scored),
        "subject_kind": subject_kind,
        # A tally of the choices picked, for an eval with no pass or fail.
        "values": (
            dict(
                Counter(
                    choice
                    for entry in scored
                    for choice in eval_choices(entry.get("value"))
                )
            )
            if not passed + failed
            else {}
        ),
    }
    if subject is not None:
        result["subject"] = str(subject)
    if worker_id is not None:
        result["worker_id"] = str(worker_id)
    return result


def scenario_scores(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """A scenario's CSAT and evals over its trials' built call rows: CSAT is the
    mean of the scored trials; each eval counts the trials that passed, failed and
    were scored, and is pending while any trial's is."""
    csats = [csat for row in rows if (csat := _numeric(row.get("csat"))) is not None]
    by_eval: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        for entry in row.get("evaluations") or []:
            by_eval.setdefault(str(entry["id"]), []).append(entry)
    return {
        "csat": round(sum(csats) / len(csats), 2) if csats else None,
        "csat_status": _aggregate_status(
            [row.get("csat_status") for row in rows], bool(csats)
        ),
        "csat_scored": len(csats),
        "evaluations": [
            _scenario_eval(entries, len(rows)) for entries in by_eval.values()
        ],
    }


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


def scenario_rollup(
    trials: list[Trial],
    *,
    ended: bool = False,
    rollup_outcomes: Sequence[str | None] | None = None,
) -> ScenarioRollup:
    outcomes = (
        list(rollup_outcomes)
        if rollup_outcomes is not None
        else [trial["outcome"] for trial in trials]
    )
    passed = outcomes.count("passed")
    return {
        "result": scenario_result(outcomes, ended=ended),
        "trials_passed": passed,
        "trials_scored": passed + outcomes.count("failed"),
        "trials_total": len(trials),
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


class RunScenarioTotals(ScenarioCounts):
    scenarios_total: int


def run_scenario_totals(
    rows: Iterable[Mapping[str, Any]], *, ended: bool = False
) -> RunScenarioTotals:
    """A run's scenarios by result from its call value rows (``result_scenario_ref``
    and ``result_outcome``), as its runs list row counts them."""
    by_scenario: dict[str, list[str | None]] = defaultdict(list)
    for row in rows:
        by_scenario[row["result_scenario_ref"]].append(
            rollup_trial_outcome(
                row["result_outcome"],
                environment_error=bool(row.get("result_environment_error")),
                stopped_skip=bool(row.get("result_stopped_skip")),
            )
        )
    return {
        "scenarios_total": len(by_scenario),
        **scenario_counts(
            scenario_result(outcomes, ended=ended) for outcomes in by_scenario.values()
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


def call_rollups(
    queryset: QuerySet, *, ended: bool = False
) -> dict[str, ScenarioRollup]:
    """Each call's scenario rollup over all of that scenario's trials in
    ``queryset``, keyed by call id: a run's calls, read unfiltered."""
    calls: dict[str, list[tuple[Any, Any, str, bool]]] = defaultdict(list)
    for call_id, ref, trial_index, outcome, env_error in (
        queryset.order_by("started_at", "id")
        .annotate(
            rollup_ref=scenario_ref(),
            rollup_trial=KT("call_metadata__harness_trial_index"),
            # Hosted-environment errors and skips in a stopped run stay not scored.
            rollup_env_error=unscored_error_expression(),
        )
        .values_list(
            "id",
            "rollup_ref",
            "rollup_trial",
            "result_outcome",
            "rollup_env_error",
        )
        .iterator(chunk_size=2000)
    ):
        calls[str(ref)].append((call_id, trial_index, outcome, bool(env_error)))
    by_call: dict[str, ScenarioRollup] = {}
    for entries in calls.values():
        ordered = sorted(entries, key=lambda entry: trial_number(entry[1]))
        rollup = scenario_rollup(
            scenario_trials((cid, idx, out) for cid, idx, out, _ in ordered),
            ended=ended,
            rollup_outcomes=[
                rollup_trial_outcome(out, environment_error=env_err)
                for _, _, out, env_err in ordered
            ],
        )
        for trial in rollup["trials"]:
            by_call[trial["call_execution_id"]] = rollup
    return by_call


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
    independent draws. Each scenario counts as one sample, weighted by its pass
    rate, and a Wilson interval on that keeps its width at 0% and 100%, where a
    percentile bootstrap collapses to a point. ``clusters`` holds (passed,
    evaluated) per scenario; scenarios with no conclusive trial are left out.
    """
    clusters = [(passed, evaluated) for passed, evaluated in clusters if evaluated]
    scenarios = len(clusters)
    if scenarios < MIN_INTERVAL_SCENARIOS:
        return None
    evaluated = sum(n for _, n in clusters)
    p = sum(passed / n for passed, n in clusters) / scenarios
    # The sample size stays at the scenario count whatever the spread of rates.
    # Sizing it from that spread let one more failed trial narrow the range and
    # lift its floor; at a fixed size the floor only falls as the rate falls.
    effective_n = float(scenarios)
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
    executions: Sequence[Any],
    specs: Mapping[Any, LiveEvals] | None = None,
    *,
    key_inputs: tuple[dict[Any, list[tuple[Any, ...]]], dict[Any, int]] | None = None,
) -> dict[Any, TrialPass]:
    """Count all listed runs' trial verdicts in one fixed-size scan, caching completed runs."""
    from simulate.services.run_results_v3_page import TRIALS_SHAPE, cached_run_values
    from simulate.services.run_results_v3_scan import scan_run_verdicts

    if not executions:
        return {}
    return cached_run_values(
        list(executions),
        lambda missed: {
            run_id: rollup["trial_pass"]
            for run_id, rollup in scan_run_verdicts(missed, specs).items()
        },
        shape=TRIALS_SHAPE,
        key_inputs=key_inputs,
    )


def trial_pass(execution: Any) -> TrialPass:
    """One run's trial pass, read from its calls as the run's own page reads them."""
    return trial_passes([execution])[execution.id]


def build_reliability(
    queryset: QuerySet, trials: int, *, ended: bool = False
) -> dict[str, Any]:
    """Group trial verdicts by the scenario they repeated.

    A scenario's result reads all of its trials; the trial rates read only the
    comparable ones (``NOT_COMPARABLE``). ``ended``: the run has ended.
    """
    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: dict.fromkeys(OUTCOME_LABELS, 0)
    )
    labels: dict[str, str] = {}
    calls: dict[str, list[tuple[Any, Any, str]]] = defaultdict(list)
    rollup_outcomes_by_key: dict[str, list[str | None]] = defaultdict(list)
    excluded_not_comparable = 0
    failure_codes: set[str | None] = set()
    for row in (
        queryset.order_by("started_at", "id")
        .annotate(
            reliability_ref=scenario_ref(),
            reliability_trial=KT("call_metadata__harness_trial_index"),
            reliability_comparable=ExpressionWrapper(
                ~NOT_COMPARABLE, output_field=BooleanField()
            ),
            reliability_failure_code=KT(
                "call_metadata__hosted_harness_receipt__failure__code"
            ),
            # Hosted-environment errors and skips in a stopped run stay not scored.
            reliability_env_error=unscored_error_expression(),
        )
        .values_list(
            "id",
            "reliability_ref",
            "result_scenario",
            "result_outcome",
            "reliability_trial",
            "reliability_comparable",
            "reliability_failure_code",
            "reliability_env_error",
        )
        .iterator(chunk_size=2000)
    ):
        (
            call_id,
            scenario_key,
            scenario_label,
            outcome,
            trial_index,
            comparable,
            failure_code,
            env_error,
        ) = row
        code = str(failure_code).strip() if failure_code else None
        key = str(scenario_key)
        labels[key] = str(scenario_label or key)
        calls[key].append((call_id, trial_index, outcome))
        rollup_outcomes_by_key[key].append(
            rollup_trial_outcome(outcome, environment_error=bool(env_error))
        )
        failure_codes.add(code)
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
                    rollup_outcomes_by_key[scenario_key], ended=ended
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
    # pass^k reads the run's configured k, so one scenario that lost a trial
    # does not hide it for the rest; at k = 1 it is pass^1 again.
    k: int | None
    if trials:
        k = trials
    else:
        run_counts = {row["runs"] for row in rows if row["runs"]}
        k = run_counts.pop() if len(run_counts) == 1 else None
    pass_hat_k_shown = bool(k and k > 1)
    # A scenario with an inconclusive or not-comparable trial cannot show k of k
    # passing.
    complete = [row for row in rows if pass_hat_k_shown and row["evaluated"] == k]
    all_passed = sum(row["passed"] == k for row in complete)
    pooled = trial_pass_from(
        {
            outcome: sum(scenario[outcome] for scenario in counts.values())
            for outcome in OUTCOME_LABELS
        },
        excluded_not_comparable,
    )
    only_failure_code = next(iter(failure_codes)) if len(failure_codes) == 1 else None
    not_scored_cause = (
        _FIXED_FAILURE_REASONS.get(only_failure_code)
        if (
            results["scenario_pass_rate"] is None
            and results["scenarios_not_scored"] > 0
            and results["scenarios_running"] == 0
            and isinstance(only_failure_code, str)
        )
        else None
    )
    return {
        "trials": trials,
        "scenarios": len(rows),
        # Strict reliability: every trial of the scenario ran and passed.
        "consistent_pass": results["scenarios_passed"],
        "scenarios_failed": results["scenarios_failed"],
        "scenarios_running": results["scenarios_running"],
        "not_scored": results["scenarios_not_scored"],
        "not_scored_cause": not_scored_cause,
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
    """Each run's trial outcomes by scenario, from one fixed-size scan of its calls."""
    from simulate.services.run_results_v3_scan import scan_run_verdicts

    if not executions:
        return {}
    return {
        run_id: rollup["scenario_outcomes"]
        for run_id, rollup in scan_run_verdicts(executions, specs).items()
    }


def scenario_rollup_outcomes(
    executions: Sequence[Any], specs: Mapping[Any, LiveEvals] | None = None
) -> dict[Any, dict[str, list[str]]]:
    """Each run's rollup-normalised trial outcomes by scenario, from one scan."""
    from simulate.services.run_results_v3_scan import scan_run_verdicts

    if not executions:
        return {}
    return {
        run_id: rollup["scenario_rollup_outcomes"]
        for run_id, rollup in scan_run_verdicts(executions, specs).items()
    }


def _scenario_counts_of(
    executions: Sequence[Any], specs: Mapping[Any, LiveEvals] | None = None
) -> dict[Any, ScenarioCounts]:
    from simulate.services.run_results_v3_scan import scan_run_verdicts

    return {
        run_id: rollup["scenario_counts"]
        for run_id, rollup in scan_run_verdicts(executions, specs).items()
    }


def _delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return round(current - previous, 2)


def scenario_summaries(
    executions: Sequence[Any],
    trials: Mapping[Any, TrialPass],
    specs: Mapping[Any, LiveEvals] | None = None,
    *,
    key_inputs: tuple[dict[Any, list[tuple[Any, ...]]], dict[Any, int]] | None = None,
) -> dict[Any, ScenarioSummary]:
    """Each run's scenario results and their change since the previous completed run
    of its run test, wherever that run is listed. ``trials`` is ``trial_passes`` of
    ``executions``; ``specs`` is the eval specs ``trial_passes`` read, if passed.
    A completed run's counts are cached as its calls page is."""
    from django.db.models import OuterRef, Subquery

    from simulate.models import TestExecution
    from simulate.selectors.runs import user_executions
    from simulate.services.run_results_v3_page import (
        SCENARIOS_SHAPE,
        _run_key_inputs,
        cached_run_values,
    )

    if not executions:
        return {}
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
    shared_keys = key_inputs or _run_key_inputs(everyone)
    counts = cached_run_values(
        everyone,
        lambda missed: _scenario_counts_of(missed, specs),
        shape=SCENARIOS_SHAPE,
        key_inputs=shared_keys,
    )
    trial_rates = {
        **{run_id: one["trial_pass_rate"] for run_id, one in trials.items()},
        **{
            run_id: one["trial_pass_rate"]
            for run_id, one in trial_passes(
                previous, specs, key_inputs=shared_keys
            ).items()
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


def run_verdict_summaries(
    executions: Sequence[Any],
    *,
    include_run_numbers: bool = False,
) -> tuple[
    dict[Any, TrialPass],
    dict[Any, ScenarioSummary],
    dict[Any, dict[str, Any]],
    dict[Any, int | None],
]:
    """Compute ``trial_passes``, ``scenario_summaries`` and each run's graded pass (plus optional
    ``run_numbers``) for ``executions`` in one shared cache lookup and at most one fixed-size
    call scan for all missed runs."""
    from django.db.models import Count, OuterRef, Subquery

    from simulate.models import TestExecution
    from simulate.selectors.runs import user_executions
    from simulate.services.run_results_v3_page import (
        RUN_VERDICTS_SHAPE,
        _run_key_inputs,
        cached_run_values,
    )
    from simulate.services.run_results_v3_scan import scan_run_verdicts

    if not executions:
        return {}, {}, {}, {}

    ids = [one.id for one in executions]
    meta_qs = TestExecution.no_workspace_objects.filter(id__in=ids).annotate(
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
    if include_run_numbers:
        meta_qs = meta_qs.annotate(
            run_number=Subquery(
                user_executions()
                .filter(
                    run_test=OuterRef("run_test"),
                    created_at__lte=OuterRef("created_at"),
                )
                .values("run_test")
                .annotate(total=Count("id"))
                .values("total")
            )
        )
        previous_ids: dict[Any, Any] = {}
        run_numbers: dict[Any, int | None] = {}
        for run_id, prev_id, run_no in meta_qs.values_list(
            "id", "previous", "run_number"
        ):
            previous_ids[run_id] = prev_id
            run_numbers[run_id] = run_no
    else:
        previous_ids = dict(meta_qs.values_list("id", "previous"))
        run_numbers = {}

    listed = set(ids)
    missing_prev_ids = {one for one in previous_ids.values() if one} - listed
    previous = (
        list(TestExecution.objects.filter(id__in=missing_prev_ids))
        if missing_prev_ids
        else []
    )
    everyone = [*executions, *previous]
    shared_keys = _run_key_inputs(everyone)

    def _read_missed(missed: list[Any]) -> dict[Any, dict[str, Any]]:
        rolled = scan_run_verdicts(missed)
        return {
            run_id: {
                "trial_pass": one["trial_pass"],
                "scenario_counts": one["scenario_counts"],
                "graded_pass": {
                    "graded_passed": one["graded_passed"],
                    "graded_measured": one["graded_measured"],
                    "graded_pass_rate": one["graded_pass_rate"],
                },
            }
            for run_id, one in rolled.items()
        }

    cached = cached_run_values(
        everyone,
        _read_missed,
        shape=RUN_VERDICTS_SHAPE,
        key_inputs=shared_keys,
    )

    trials: dict[Any, TrialPass] = {}
    scenario_rollups: dict[Any, ScenarioSummary] = {}
    graded: dict[Any, dict[str, Any]] = {}
    for execution in executions:
        entry = cached[execution.id]
        own_counts = entry["scenario_counts"]
        own_trial = entry["trial_pass"]
        trials[execution.id] = own_trial
        graded[execution.id] = entry["graded_pass"]
        before = previous_ids.get(execution.id)
        before_entry = cached[before] if before else None
        scenario_rollups[execution.id] = {
            "scenarios_passed": own_counts["scenarios_passed"],
            "scenarios_flaky": own_counts["scenarios_flaky"],
            "scenarios_failed": own_counts["scenarios_failed"],
            "scenarios_running": own_counts["scenarios_running"],
            "scenarios_not_scored": own_counts["scenarios_not_scored"],
            "scenario_pass_rate": own_counts["scenario_pass_rate"],
            "previous_run_id": str(before) if before else None,
            "delta_scenario_pass_rate": (
                _delta(
                    own_counts["scenario_pass_rate"],
                    before_entry["scenario_counts"]["scenario_pass_rate"],
                )
                if before_entry
                else None
            ),
            "delta_trial_pass_rate": (
                _delta(
                    own_trial["trial_pass_rate"],
                    before_entry["trial_pass"]["trial_pass_rate"],
                )
                if before_entry
                else None
            ),
            "delta_flaky": (
                own_counts["scenarios_flaky"]
                - before_entry["scenario_counts"]["scenarios_flaky"]
                if before_entry
                else None
            ),
        }
    return trials, scenario_rollups, graded, run_numbers


BASELINE_CANDIDATES_PER_PIN = 20
VersionPin = tuple[str | None, str | None]  # (environment_version_id, suite_version_id)


def pin_of(held: Mapping[str, Any] | None) -> VersionPin | None:
    """A run's (environment version, suite version) ids; None when unpinned."""
    env = ((held or {}).get("environment_version") or {}).get("id")
    suite = ((held or {}).get("suite_version") or {}).get("id")
    return (
        (str(env) if env else None, str(suite) if suite else None)
        if env or suite
        else None
    )


def default_baseline_candidates(
    run_test_id: Any, version_labels: Mapping[str, Mapping[str, Any]]
) -> dict[VersionPin, list[Any]]:
    """The earliest completed runs of the run test on each pin the page shows,
    oldest first, at most BASELINE_CANDIDATES_PER_PIN each. Two queries."""
    from simulate.models import HostedHarnessJob, TestExecution
    from simulate.selectors.runs import user_executions

    pins: set[VersionPin] = {
        pin for held in version_labels.values() if (pin := pin_of(held)) is not None
    }
    if not pins:
        return {}

    env_ids = {env for env, _ in pins if env}
    suite_ids = {suite for _, suite in pins if suite}
    pin_filter = Q()
    if env_ids:
        pin_filter |= Q(environment_version_id__in=env_ids)
    if suite_ids:
        pin_filter |= Q(suite_version_id__in=suite_ids)

    completed_ids = (
        user_executions()
        .filter(
            run_test_id=run_test_id,
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        .values("id")
    )
    rows = (
        HostedHarnessJob.no_workspace_objects.filter(
            pin_filter,
            test_execution__in=completed_ids,
        )
        .exclude(
            environment_version__isnull=True,
            suite_version__isnull=True,
            locked_version__isnull=True,
        )
        .order_by("test_execution__created_at", "test_execution_id", "created_at")
        .values_list("test_execution_id", "environment_version_id", "suite_version_id")
    )

    newest: dict[Any, VersionPin] = {}
    for execution_id, env_id, suite_id in rows:
        newest[execution_id] = (
            str(env_id) if env_id else None,
            str(suite_id) if suite_id else None,
        )

    picked: dict[VersionPin, list[Any]] = defaultdict(list)
    for execution_id, pin in newest.items():
        if pin in pins and len(picked[pin]) < BASELINE_CANDIDATES_PER_PIN:
            picked[pin].append(execution_id)

    all_picked_ids = [
        execution_id for group in picked.values() for execution_id in group
    ]
    if not all_picked_ids:
        return {}

    by_id = {
        execution.id: execution
        for execution in user_executions().filter(id__in=all_picked_ids)
    }
    return {
        pin: [by_id[eid] for eid in ids if eid in by_id] for pin, ids in picked.items()
    }


def default_baselines(
    version_labels: Mapping[str, Mapping[str, Any]],
    candidates: Mapping[VersionPin, list[Any]],
    scenario_rollups: Mapping[Any, Mapping[str, Any]],
    graded: Mapping[Any, Mapping[str, Any]],
    run_numbers: Mapping[Any, int | None],
) -> dict[str, dict[str, Any] | None]:
    """Each listed run's default baseline: the earliest completed, scored run on its pin."""
    by_pin: dict[VersionPin, dict[str, Any] | None] = {}
    for pin, group in candidates.items():
        chosen: dict[str, Any] | None = None
        for execution in group:
            grade = graded.get(execution.id) or {}
            rollup = scenario_rollups.get(execution.id) or {}
            if (
                grade.get("graded_pass_rate") is not None
                or rollup.get("scenario_pass_rate") is not None
            ):
                chosen = {
                    "id": str(execution.id),
                    "run_number": run_numbers.get(execution.id),
                    "graded_pass_rate": grade.get("graded_pass_rate"),
                    "scenario_pass_rate": rollup.get("scenario_pass_rate"),
                    "scenarios_flaky": rollup.get("scenarios_flaky"),
                }
                break
        by_pin[pin] = chosen

    return {
        execution_id: (
            by_pin.get(held_pin) if (held_pin := pin_of(held)) is not None else None
        )
        for execution_id, held in version_labels.items()
    }
