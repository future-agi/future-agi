"""Side-by-side projections of bounded, immutable run evidence."""

import json
from typing import Any

from model_hub.services.dataset_runs import run_label
from model_hub.services.results_catalog import (
    ResultsReadError,
    bounded_list,
    live_runs,
    metric_definitions,
    scoped_dataset,
)
from model_hub.services.results_grid import attach_reasons
from model_hub.services.results_selection import select_results
from model_hub.services.task_legacy import example_row_id, is_legacy, legacy_lane
from model_hub.services.task_sessions import row_session_source, session_lane
from model_hub.services.task_trace_steps import TaskTraces


def selection(request, dataset_id, run_id):
    return select_results(request, dataset_id, {"runs": [run_id], "baseline": "none"})


def text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def expected_value(row):
    """Unwrap the results projection, not the user's named Expected values."""
    return row["expected"]["value"]


def tokens(item):
    usage = item.token_usage if item and isinstance(item.token_usage, dict) else {}
    return usage.get("total_tokens", usage.get("total"))


def trial_payload(trial, item):
    """A trial's persisted projection; its trace steps are added by expand."""
    scores = trial["scores"]
    scored = [s["passed"] for s in scores.values() if type(s["passed"]) is bool]
    outcome = trial["status"]
    if outcome == "completed":
        outcome = "fail" if False in scored else "pass" if scored else "unknown"
    payload = {
        "trial": trial["trial_number"],
        "outcome": outcome,
        "trace_id": trial["trace_id"],
        "cost_usd": trial["cost_usd"],
        "wall_ms": trial["wall_ms"],
        "tokens": tokens(item),
        "final_answer": text(trial["output"]) if trial["output"] is not None else None,
        "output": trial["output"],
        "error": trial["error"],
        "scores": scores,
        "checks": [
            {
                "key": k,
                "passed": s["passed"],
                "score": s["value"],
                "reason": s.get("explanation"),
            }
            for k, s in scores.items()
        ],
        "steps": [],
        "story": [],
        "tool_calls": 0,
        "tool_errors": 0,
        "no_trace_reason": (
            "Open the recorded trace for steps"
            if trial["trace_id"]
            else "No trace was recorded"
        ),
    }
    if 0 < len(scored) < len(scores):
        payload.update(
            partial=True,
            scored_checks=len(scored),
            unscored_checks=len(scores) - len(scored),
        )
    if trial.get("carried"):
        payload.update(outcome="carried", carried_outcome=outcome)
    return payload


def task_compare(request, dataset_id, query):
    dataset = scoped_dataset(request, dataset_id)
    row_id = example_row_id(dataset, str(query["row"]))
    traces = TaskTraces(request)
    lanes, row, checks = [], None, {}
    # (read order, payload, item): trial steps are read after every lane.
    pending: list[tuple[tuple[bool, bool, int], Any, Any]] = []
    for index, rid in enumerate(query["runs"]):
        if rid.startswith("session:"):
            if query["trials"].get(rid, 1) != 1:
                raise ResultsReadError("Trial not found on this row", 400)
            lanes.append(session_lane(request, dataset, row_id, rid, traces))
            continue
        if is_legacy(rid):
            picked = query["trials"].get(rid)
            lanes.append(legacy_lane(dataset, row_id, rid, index, picked))
            continue
        selected = selection(request, dataset_id, rid)
        run = selected.runs[0]
        found = next((r for r in selected.rows if r["example_id"] == row_id), None)
        row = row or found
        definitions = metric_definitions([run], comparison=True)
        checks.update(
            {
                d["key"]: {
                    "key": d["key"],
                    "name": d["name"],
                    "description": d["name"],
                    "kind": "check",
                }
                for d in definitions
            }
        )
        if found:
            attach_reasons(selected, [found])
        trials = found["results"][rid]["trials_detail"] if found else []
        picked = query["trials"].get(rid, trials[0]["trial_number"] if trials else 1)
        if rid in query["trials"] and picked not in [t["trial_number"] for t in trials]:
            raise ResultsReadError("Trial not found on this row", 400)
        siblings = [rid]
        if run.experiment_id:
            siblings = [
                str(s.id)
                for s in bounded_list(
                    live_runs(selected.dataset)
                    .filter(experiment_id=run.experiment_id)
                    .order_by("created_at", "id"),
                    (),
                    limit=500,
                )
            ]
        payloads: list[Any] = []
        for position, t in enumerate(trials):
            item = selected.items.get((rid, row_id, t["trial_number"]))
            payload = trial_payload(t, item)
            for check in payload["checks"]:
                # The key is the evaluator's id; the page shows its name.
                check["name"] = checks.get(check["key"], {}).get("name")
            # The page opens a failing lane on its first failed or errored try.
            outcome = payload.get("carried_outcome", payload["outcome"])
            order = (
                t["trial_number"] != picked,
                outcome not in ("fail", "error"),
                position,
            )
            pending.append((order, payload, item))
            payloads.append(payload)
        lanes.append(
            {
                "run_id": rid,
                "label": run_label(run.ordinal) or rid,
                "name": run.experiment.name if run.experiment else None,
                "kind": {"graph": "agent", "external": "model"}.get(
                    run.task_kind, "prompt"
                ),
                "color_index": index,
                "experiment_id": str(run.experiment_id) if run.experiment_id else None,
                "experiment_name": run.experiment.name if run.experiment else None,
                "sibling_run_ids": siblings,
                "dataset_version": None,
                "ran_row": any(t["result_id"] for t in trials),
                "not_run_reason": None if trials else "Run did not include this row",
                "selected_trial": picked,
                "trials": payloads,
            }
        )
    # Every lane's selected trial first, then failed tries, then the rest, taken
    # across lanes in turn: a spent read budget costs only the trials left their
    # steps (each keeps a reason), never the page.
    for _, payload, item in sorted(pending, key=lambda entry: entry[0]):
        traces.expand(payload, item)
    if row is None:
        from model_hub.models.dataset_versions import DatasetVersionItem

        example = (
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version__dataset=dataset,
                dataset_version__deleted=False,
                dataset_version__organization_id=dataset.organization_id,
                dataset_version__workspace_id=dataset.workspace_id,
                example_id=row_id,
                deleted=False,
            )
            .order_by("-created_at", "id")
            .first()
        )
        if example is None:
            raise ResultsReadError("Row not found", 404)
        row = {
            "inputs": example.input,
            "expected": {"value": example.expected},
            "row_label": example.external_id or row_id,
        }
    inputs = row["inputs"]
    values = list(inputs.values()) if isinstance(inputs, dict) else [inputs]
    title = text(next((v for v in values if v is not None), row["row_label"]))
    expected = expected_value(row)
    source = row_session_source(request, dataset, row_id)
    source_fields = (
        {
            "source": {
                "kind": "session",
                "ref": source.session_id,
                "trace_id": source.trace_id,
            }
        }
        if source
        else {}
    )
    return {
        "row": {
            "id": row_id,
            "label": row["row_label"],
            "title": title[:240],
            "category": None,
            "tags": [],
            "input_text": title,
            "expected_summary": text(expected) if expected is not None else None,
            "checks": list(checks.values()),
            **source_fields,
        },
        "lanes": lanes,
    }
