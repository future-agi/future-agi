"""One evaluator-by-run trend read for a dataset's Experiments tab.

A projection of the Results run catalog: the same authorized, live, recorded
runs (quick tests excluded, as in the lists), with the catalog's stored
per-run evaluator summaries. Nothing is re-scored.
"""

from model_hub.services.results_catalog import list_results_runs

MAX_TREND_RUNS = 200
FINISHED = "completed"


def _kind(definition):
    return "pass_rate" if definition.get("output_type") == "pass_fail" else "mean"


def experiment_trend(request, dataset_id):
    """Points are oldest first; the catalog lists the newest ``MAX_TREND_RUNS``."""
    page = list_results_runs(
        request,
        dataset_id,
        {"include": ["metrics"], "limit": MAX_TREND_RUNS, "offset": 0},
    )
    baseline_run_id = page["baseline_run_id"]
    finished = [r for r in reversed(page["results"]) if r["status"] == FINISHED]
    runs = [
        {
            "run_id": str(r["run_id"]),
            "label": r.get("label"),
            "name": r.get("name"),
            "experiment_id": r.get("experiment_id"),
            "experiment_name": r.get("experiment_name"),
            "completed_at": r.get("completed_at"),
            "is_baseline": str(r["run_id"]) == baseline_run_id,
        }
        for r in finished
    ]
    evaluators = []
    for definition in page["metric_defs"]:
        points = []
        for r in finished:
            entry = (r.get("metrics") or {}).get(definition["key"])
            if entry is None:
                continue
            points.append(
                {
                    "run_id": str(r["run_id"]),
                    "value": entry["value"],
                    "n": entry["n"],
                }
            )
        if points:
            evaluators.append(
                {
                    "key": definition["key"],
                    "name": definition["name"],
                    "kind": _kind(definition),
                    "output_type": definition.get("output_type"),
                    "higher_is_better": definition.get("higher_is_better"),
                    "points": points,
                }
            )
    return {
        "dataset_id": str(dataset_id),
        "baseline_run_id": baseline_run_id,
        "truncated": page["has_more"],
        "runs": runs,
        "evaluators": evaluators,
    }
