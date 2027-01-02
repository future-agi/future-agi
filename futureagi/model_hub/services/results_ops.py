"""Latency, token and stored price-figure figures for the run comparison.

Read-only. A run with no stored value for a figure reports null, never zero.
Paired deltas follow the score rules: same dataset version and plan, or, with
``overlap=shared``, only the examples and trials both plans contain.
"""

from math import ceil, fsum, isfinite

from model_hub.models.experiments import ExperimentRunItem
from model_hub.services.experiment_run_writes import same_dataset_snapshot

OPS_FIGURES = (
    ("ops:latency", "Latency", "latency_ms", False),
    ("ops:tokens", "Tokens", "tokens", False),
    ("ops:cost", "Price", "cost", False),
)


def _number(value):
    if type(value) in (int, float) and isfinite(value) and value >= 0:
        return float(value)
    return None


def _tokens(usage):
    if not isinstance(usage, dict):
        return None
    total = _number(usage.get("total_tokens"))
    if total is not None:
        return total
    for left, right in (
        ("input_tokens", "output_tokens"),
        ("prompt_tokens", "completion_tokens"),
    ):
        a, b = _number(usage.get(left)), _number(usage.get(right))
        if a is not None and b is not None:
            return a + b
    return None


# p99 rests on too few rows below this many samples to be more than the max.
MIN_P99_SAMPLES = 20


def _percentile(sorted_values, q):
    """Nearest rank: an observed value, never one between two observations."""
    return sorted_values[max(ceil(len(sorted_values) * q), 1) - 1]


def _mean(values):
    return fsum(values) / len(values)


def load_run_figures(entry):
    """{figure: {(example_id, trial): value}} for one run's selected items."""
    figures = {"latency_ms": {}, "tokens": {}, "cost": {}}
    ids = [item.id for item in entry["items"]]
    if not ids:
        return figures
    rows = ExperimentRunItem.no_workspace_objects.filter(
        run=entry["run"], id__in=ids, deleted=False
    ).values_list("example_id", "trial_number", "latency_ms", "token_usage", "cost")
    for example_id, trial, latency, usage, price in rows:
        key = (str(example_id), trial)
        for name, value in (
            ("latency_ms", _number(latency)),
            ("tokens", _tokens(usage)),
            ("cost", _number(price)),
        ):
            if value is not None:
                figures[name][key] = value
    return figures


def _incompatibility(before, after, shared):
    if shared:
        return None
    if not same_dataset_snapshot(before["run"], after["run"]):
        return "Runs use different immutable dataset versions."
    if before["plan"] != after["plan"]:
        return "Runs do not share the exact example/trial plan."
    return None


def _per_run(run_id, values, expected_n, with_percentiles):
    ordered = sorted(values.values())
    row = {
        "run_id": run_id,
        "value": _mean(ordered) if ordered else None,
        "n": len(ordered),
        "expected_n": expected_n,
    }
    if with_percentiles:
        row["p50"] = _percentile(ordered, 0.5) if ordered else None
        row["p99"] = (
            _percentile(ordered, 0.99) if len(ordered) >= MIN_P99_SAMPLES else None
        )
    return row


def _versus(loaded, baseline, run_id, per_run, name, shared):
    before, after = loaded[baseline], loaded[run_id]
    row = {
        "run_id": run_id,
        "baseline_run_id": baseline,
        "delta": None,
        "n": 0,
        "n_shared": 0,
        "ci95": None,
        "p_value": None,
        "significant": None,
    }
    reason = _incompatibility(before, after, shared)
    if reason:
        row["availability"] = {"state": "incompatible", "reason": reason}
        return row
    left, right = per_run[baseline][name], per_run[run_id][name]
    deltas = [right[key] - left[key] for key in left.keys() & right.keys()]
    row["n"] = row["n_shared"] = len(deltas)
    row["delta"] = _mean(deltas) if deltas else None
    row["availability"] = {
        "state": "available" if deltas else "unavailable",
        "reason": None if deltas else "No paired trials with stored values.",
    }
    return row


def build_ops(loaded, baseline, selected, shared=False):
    """Return (ops metrics or None, {run_id: price total and its coverage}).

    A run's price total is reported only when every recorded trial in view has
    a stored price; otherwise ``total`` is None and ``n`` / ``expected_n`` say
    how many of its recorded trials carry one.
    """
    per_run = {key: load_run_figures(entry) for key, entry in loaded.items()}
    totals = {}
    for key, figures in per_run.items():
        priced, recorded = len(figures["cost"]), len(loaded[key]["items"])
        totals[key] = {
            "total": fsum(figures["cost"].values())
            if priced and priced == recorded
            else None,
            "n": priced,
            "expected_n": recorded,
        }
    if not any(figures[name] for figures in per_run.values() for name in figures):
        return None, totals
    metrics = []
    for key, label, name, higher in OPS_FIGURES:
        if not any(figures[name] for figures in per_run.values()):
            continue
        rows = [
            _per_run(
                run_id,
                per_run[run_id][name],
                sum(e in selected for e, _ in entry["plan"]),
                name == "latency_ms",
            )
            for run_id, entry in loaded.items()
        ]
        metrics.append(
            {
                "key": key,
                "name": label,
                "family": "ops",
                "higher_is_better": higher,
                "per_run": rows,
                "vs_baseline": []
                if baseline is None
                else [
                    _versus(loaded, baseline, run_id, per_run, name, shared)
                    for run_id in loaded
                    if run_id != baseline
                ],
            }
        )
    return metrics, totals
