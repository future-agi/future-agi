"""
Pass/fail verdicts for CI/CD evaluation runs.

A run submitted with thresholds or a baseline version stores that gate in
EvaluationRun.eval_data["gate"]. Once its evaluations finish, the gate is
checked against the same 0-100 numbers the run's results_summary reports:
the pass rate for Pass/Fail evals and the average score x 100 for score evals.
Nothing in this module touches the database.
"""

import math
from decimal import Decimal

GATE_KEY = "gate"

# Threshold field -> the metric name the verdict reports for it.
METRIC_BY_THRESHOLD_FIELD = {
    "min_pass_rate": "pass_rate",
    "min_average_score": "average_score",
}

# Metric -> the count of completed evaluations holding a usable result for it,
# and the words a reason uses for that result.
_USABLE_COUNT_BY_METRIC: dict[str, tuple[str, str]] = {
    "pass_rate": ("with_pass_fail", "Pass/Fail result"),
    "average_score": ("with_score", "finite score"),
}

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
# A gate with a baseline but no thresholds only reports the diff.
VERDICT_NEUTRAL = "neutral"

_PRECISION = 4


def build_gate_config(validated_data):
    """The eval_data stored on a new run: its gate, or {} when it has none."""
    thresholds = validated_data.get("thresholds") or []
    baseline_version = validated_data.get("baseline_version")
    if not thresholds and not baseline_version:
        return {}
    return {
        GATE_KEY: {
            "thresholds": [dict(threshold) for threshold in thresholds],
            "baseline_version": baseline_version,
        }
    }


def get_gate(evaluation_run):
    """The gate stored on a run, or None for runs submitted without one."""
    eval_data = evaluation_run.eval_data
    if not isinstance(eval_data, dict):
        return None
    gate = eval_data.get(GATE_KEY)
    return gate if isinstance(gate, dict) else None


def _number(value):
    """A summary value as a rounded float, or None when it is not one finite number."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, _PRECISION)


def _delta(value, baseline_value):
    if value is None or baseline_value is None:
        return None
    return round(value - baseline_value, _PRECISION)


def _metric(threshold):
    if threshold.get("metric"):
        return threshold["metric"]
    for field, metric in METRIC_BY_THRESHOLD_FIELD.items():
        if field in threshold:
            return metric
    return None


def _check(threshold, summary, counts, baseline_summary):
    name = threshold["eval_template"]
    metric = _metric(threshold)
    template_counts = counts.get(name) or {}
    completed = int(template_counts.get("completed", 0))
    failed = int(template_counts.get("failed", 0))
    raw_value = summary.get(name)
    value = _number(raw_value)

    # Completed evaluations with a usable result for the gated metric. The
    # summary averages only those, so when some completed evaluations have none
    # the value describes part of the run and the eval must not pass on it. A
    # missing count is read as 0, so an incomplete count fails closed. A stored
    # threshold always names its metric; without one there is nothing to count.
    count_key, usable_words = _USABLE_COUNT_BY_METRIC.get(metric, (None, ""))
    usable = int(template_counts.get(count_key, 0)) if count_key else None

    minimum = None
    for field in METRIC_BY_THRESHOLD_FIELD:
        if threshold.get(field) is not None:
            minimum = float(threshold[field])

    max_regression = threshold.get("max_regression")
    baseline_value = None
    if baseline_summary is not None:
        baseline_value = _number(baseline_summary.get(name))
    delta = _delta(value, baseline_value)

    reasons = []
    if failed:
        reasons.append(f"{failed} evaluation(s) errored.")
    if usable is not None and usable < completed:
        reasons.append(
            f"{completed - usable} of {completed} completed evaluation(s) "
            f"have no {usable_words}."
        )
    if value is None:
        if raw_value is None and not completed:
            reasons.append("No completed results.")
        else:
            reasons.append("No finite result value.")
    elif minimum is not None and value < minimum:
        reasons.append(f"{value} is below the minimum of {minimum}.")
    if max_regression is not None:
        max_regression = float(max_regression)
        if baseline_value is None:
            reasons.append("The baseline has no result for this eval.")
        elif delta is not None and delta < -max_regression:
            reasons.append(
                f"Dropped {-delta} points from the baseline; "
                f"at most {max_regression} is allowed."
            )

    return {
        "eval_template": name,
        "metric": metric,
        "value": value,
        "min_value": minimum,
        "completed_count": completed,
        "usable_count": usable,
        "failed_count": failed,
        "baseline_value": baseline_value,
        "delta": delta,
        "max_regression": max_regression,
        "passed": not reasons,
        "reasons": reasons,
    }


def _diff_entry(name, value, baseline_value):
    if isinstance(value, dict) or isinstance(baseline_value, dict):
        value = value if isinstance(value, dict) else {}
        baseline_value = baseline_value if isinstance(baseline_value, dict) else {}
        choices = {}
        for choice in sorted(set(value) | set(baseline_value)):
            current = _number(value.get(choice))
            baseline = _number(baseline_value.get(choice))
            choices[choice] = {
                "value": current,
                "baseline_value": baseline,
                "delta": _delta(current, baseline),
            }
        return {"eval_template": name, "choices": choices}

    current = _number(value)
    baseline = _number(baseline_value)
    return {
        "eval_template": name,
        "value": current,
        "baseline_value": baseline,
        "delta": _delta(current, baseline),
    }


def build_baseline_diff(summary, baseline_summary):
    """Per-eval change from the baseline run, on the results_summary scale."""
    names = sorted(set(summary) | set(baseline_summary or {}))
    return [
        _diff_entry(name, summary.get(name), (baseline_summary or {}).get(name))
        for name in names
    ]


def build_verdict(gate, summary, counts, baseline_summary=None):
    """
    Check one run against its gate.

    ``summary`` is the run's results_summary, ``counts`` maps eval template
    names to {"completed": n, "failed": n, "with_pass_fail": n,
    "with_score": n}, and ``baseline_summary`` is the baseline run's
    results_summary, or None when the gate names a baseline that no longer
    exists. A gated eval fails when it has no completed results, any of its
    evaluations errored, some completed evaluations hold no usable result, or
    its value is not a finite number, so a broken run never passes.
    """
    summary = summary or {}
    counts = counts or {}
    baseline_version = gate.get("baseline_version")
    if not baseline_version:
        baseline_summary = None

    checks = [
        _check(threshold, summary, counts, baseline_summary)
        for threshold in gate.get("thresholds") or []
    ]
    if not checks:
        status = VERDICT_NEUTRAL
    elif all(check["passed"] for check in checks):
        status = VERDICT_PASS
    else:
        status = VERDICT_FAIL

    verdict = {
        "status": status,
        "passed": status != VERDICT_FAIL,
        "checks": checks,
        "baseline_version": baseline_version,
        "baseline_found": None,
        "baseline_diff": None,
    }
    if baseline_version:
        verdict["baseline_found"] = baseline_summary is not None
        if baseline_summary is not None:
            verdict["baseline_diff"] = build_baseline_diff(summary, baseline_summary)
    return verdict
