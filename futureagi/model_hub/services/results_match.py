"""Match immutable input values; paired statistics never include missing values."""

import hashlib
import json
from math import isfinite

from model_hub.models.experiments import ExperimentRun
from model_hub.services.dataset_runs import run_label
from model_hub.services.evaluator_comparison_identity import comparison_signature
from model_hub.services.results_catalog import (
    ResultsReadError,
    bounded_list,
    live_runs,
    metric_definitions,
)
from model_hub.services.results_grid import mean, mean_interval
from model_hub.services.task_comparison import expected_value, selection, tokens
from model_hub.utils.workspace_scope import scoped_dataset_queryset


def fold(value):
    if value is None:
        return None
    raw = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return " ".join(raw.lower().split()) or None


def row_values(row):
    inputs, expected = row["inputs"], expected_value(row)
    values = dict(inputs) if isinstance(inputs, dict) else {"input": inputs}
    name = row["expected"].get("primary") or "expected"
    extra = expected if isinstance(expected, dict) else {name: expected}
    # Preserve input names when an SDK expected object uses the same name.
    return {**extra, **values}


def columns(selected):
    return sorted({k for row in selected.rows for k in row_values(row)})


def keyed(selected, match_by):
    rid = str(selected.runs[0].id)
    found, duplicates, no_key = {}, 0, 0
    names = sorted(
        {
            k
            for row in selected.rows
            if isinstance(row["inputs"], dict)
            for k in row["inputs"]
        }
    )
    for row in selected.rows:
        if not any(t["result_id"] for t in row["results"][rid]["trials_detail"]):
            continue
        inputs = row["inputs"]
        if match_by == "row_id":
            key = row["example_id"]
        elif match_by == "input_hash":
            values = (
                [inputs.get(k) for k in names] if isinstance(inputs, dict) else [inputs]
            )
            parts = [fold(v) or "" for v in values]
            key = (
                hashlib.sha256(json.dumps(parts).encode()).hexdigest()
                if any(parts)
                else None
            )
        else:
            key = fold(row_values(row).get(match_by))
        if key is None:
            no_key += 1
        elif key in found:
            duplicates += 1
        else:
            found[key] = row
    return found, duplicates, no_key


def value(selected, row, key):
    rid = str(selected.runs[0].id)
    cell = row["results"][rid]
    if key == "ops:tokens":
        return mean(
            [
                tokens(selected.items.get((rid, row["example_id"], t["trial_number"])))
                for t in cell["trials_detail"]
            ]
        )
    if key.startswith("ops:"):
        return cell["latency_ms" if key == "ops:latency" else "cost_usd"]
    return cell["scores"].get(key, {}).get("value")


def results_match(request, query):
    datasets = scoped_dataset_queryset(request)
    runs = list(
        ExperimentRun.no_workspace_objects.filter(
            id__in=query["runs"],
            deleted=False,
            dataset_version__deleted=False,
            dataset_version__dataset__in=datasets,
        ).select_related("dataset_version__dataset")
    )
    by_id = {str(run.id): run for run in runs}
    if set(by_id) != set(query["runs"]):
        raise ResultsReadError("Experiment run not found", 404)
    selected = [
        selection(request, by_id[rid].dataset_version.dataset_id, rid)
        for rid in query["runs"]
    ]
    options = None
    if len(selected) == 2:
        a, b = selected
        options = {
            "columns": sorted(set(columns(a)) & set(columns(b))),
            "input_hash": True,
            "row_id": a.dataset.id == b.dataset.id,
        }
    if "match_by" not in query:
        targets = []
        for dataset in bounded_list(datasets.order_by("id"), (), limit=500):
            available = bounded_list(
                live_runs(dataset).order_by("created_at", "id"), (), limit=500
            )
            targets.append(
                {
                    "id": str(dataset.id),
                    "name": dataset.name,
                    "runs": [
                        {
                            "run_id": str(run.id),
                            "label": run_label(run.ordinal),
                            "name": run.experiment.name if run.experiment else None,
                            "status": run.status,
                        }
                        for run in available
                    ],
                }
            )
        return {"targets": targets, "options": options}
    match_by = query["match_by"]
    if match_by == "row_id" and not options["row_id"]:
        raise ResultsReadError("Row id matches runs on the same dataset only.", 400)
    if match_by not in ["row_id", "input_hash", *options["columns"]]:
        raise ResultsReadError(f"Both datasets need a column named “{match_by}”.", 400)
    A, da, na = keyed(a, match_by)
    B, db, nb = keyed(b, match_by)
    shared = [k for k in A if k in B]
    defs_a = {d["key"]: d for d in metric_definitions(a.runs, comparison=True)}
    defs_b = {d["key"]: d for d in metric_definitions(b.runs, comparison=True)}
    pins_a, pins_b = (comparison_signature(s.runs[0]) for s in (a, b))
    definitions = [
        d
        for k, d in defs_a.items()
        if k in defs_b
        and pins_a.get(k) == pins_b.get(k)
        and d["higher_is_better"] == defs_b[k]["higher_is_better"]
    ]
    definitions += [
        {
            "key": f"ops:{key}",
            "name": name,
            "output_type": "float",
            "higher_is_better": False,
        }
        for key, name in (
            ("latency", "Latency"),
            ("cost", "Cost"),
            ("tokens", "Tokens"),
        )
    ]
    deltas = {k: {} for k in shared}
    metrics = []
    for definition in definitions:
        key = definition["key"]
        pairs = []
        for k in shared:
            x, y = value(a, A[k], key), value(b, B[k], key)
            if (
                type(x) in (bool, int, float)
                and type(y) in (bool, int, float)
                and isfinite(x)
                and isfinite(y)
                and isfinite(y - x)
            ):
                pairs.append((x, y))
                deltas[k][key] = y - x
        differences = [y - x for x, y in pairs]
        delta, interval = mean(differences), mean_interval(differences)
        ci = interval[1] / 2 - interval[0] / 2 if interval else None
        hib = definition["higher_is_better"]
        signed = (
            [d * (1 if hib else -1) for d in differences] if hib is not None else []
        )
        metrics.append(
            {
                k: definition[k]
                for k in (
                    "key",
                    "name",
                    "output_type",
                    "higher_is_better",
                )
            }
            | {
                "a": mean([x for x, _ in pairs]),
                "b": mean([y for _, y in pairs]),
                "n": len(pairs),
                "delta": delta,
                "ci": ci,
                "significant": ci is not None and abs(delta) > ci,
                "direction": ("better" if mean(signed) > 0 else "worse")
                if signed and mean(signed) != 0
                else None,
                "improved": sum(d > 0 for d in signed),
                "regressed": sum(d < 0 for d in signed),
            }
        )

    def side(s):
        run = s.runs[0]
        return {
            "run_id": str(run.id),
            "label": run_label(run.ordinal),
            "dataset_id": str(s.dataset.id),
            "dataset_name": s.dataset.name,
        }

    def row_side(s, row):
        return {
            "dataset_id": str(s.dataset.id),
            "example_id": row["example_id"],
            "row_order": row["row_order"],
        }

    return {
        "match_by": match_by,
        "a": side(a),
        "b": side(b),
        "matched": len(shared),
        "only_a": len(A.keys() - B.keys()),
        "only_b": len(B.keys() - A.keys()),
        "duplicates_a": da,
        "duplicates_b": db,
        "no_key_a": na,
        "no_key_b": nb,
        "metrics": metrics,
        "rows": [
            {
                "key": k,
                "a": row_side(a, A[k]),
                "b": row_side(b, B[k]),
                "delta": deltas[k],
            }
            for k in shared
        ],
    }
